"""Run the packaged collaboration against its deployed configuration."""

import argparse
import os
from pathlib import Path
from shutil import copytree
import subprocess
import sys
import time
from tempfile import TemporaryDirectory

from agent_control import __version__, cli
from agent_control.applications import configuration_root, read_metadata
from agent_control.deployment import (Deployment, GitPublication, git, installed_runtime, maintenance_program, matches_runtime,
                                      publication_next_action, run_published_role, running_launcher, runtime_command,
                                      validate_references)
from agent_control.store import Store
from agent_control.workflow import Application, Workflow, parse_workflow

from . import github_app


COMMAND = ("agent-control", "apps", "run", "github")


def publication(project):
    repository, remote = github_app.checkout_origin(project)
    github_app.verify_repository_setting(repository)
    return GitPublication(repository, f"https://github.com/{repository}", remote)


def role_application(directory, role, *, read_workflow=True, offline=False, deployment=None, announce=True):
    from . import control

    # A previous configuration check can have imported the controller with fixture identities.
    control.REPO, control.APPS = github_app.REPO, github_app.APPS
    controller = control.controller_for(role, directory / "labels.json", read_workflow=read_workflow, offline=offline,
                                        announce=announce)
    workflow = parse_workflow(directory / controller.workflow, controller) if read_workflow else Workflow((), {})
    if not any(control.COMMENT_SOURCE in step.needs for step in workflow.steps):
        controller.sources.pop(control.COMMENT_SOURCE)
    command = (*runtime_command(), *COMMAND[1:], "role", role)
    return Application(directory, controller, workflow, command=command, deployment=deployment)


def validate_candidate(directory, project, *, offline=False):
    github_app.configure(directory, project, fixture=offline)
    for role in github_app.ROLES:
        validate_references(role_application(directory, role, offline=offline, announce=False))


def publication_fixture(directory):
    from agent_control.api import json_text

    checkout = directory / "publisher"
    checkout.mkdir()
    git(checkout, "init", "-q", "-b", "main", "--template=")
    package = Path(__file__).resolve().parent
    config = checkout / ".agent-control/github"
    copytree(package / "config", config)
    url = "https://github.com/example/fixture"
    manifest = {"name": "github", "version": read_metadata(package)["version"], "files": {},
                "runtime": {"framework": __version__, "url": url, "commit": "a" * 40}}
    (config / ".installed.json").write_text(json_text(manifest), encoding="utf-8")

    def commit(message):
        git(checkout, "add", ".agent-control")
        git(checkout, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
            "commit", "-qm", message)

    commit("Publish initial GitHub configuration")

    def publish():
        guide = config / "github-skills.md"
        guide.write_text(guide.read_text(encoding="utf-8") + "\n## Publication test\n\nRead again.\n", encoding="utf-8")
        commit("Publish revised skills")
        return ["github-skills.md"]

    def validate(candidate):
        validate_candidate(candidate, checkout, offline=True)

    return GitPublication("example/fixture", url, str(checkout)), publish, validate


def validate_publication(directory, project, python=None):
    script = ("from pathlib import Path; import sys; from agent_control._apps.github.entry "
              "import validate_candidate; validate_candidate(Path(sys.argv[1]), Path(sys.argv[2]))")
    result = subprocess.run([str(python or sys.executable), "-I", "-c", script, str(directory), str(project)],
                            capture_output=True, text=True, timeout=15)
    if result.returncode:
        detail = result.stderr.strip().splitlines()
        raise ValueError(detail[-1] if detail else "published GitHub configuration failed validation")


def run_role(directory, role, arguments, *, deployment=None, updates=None):
    mode = arguments[0] if arguments and not arguments[0].startswith("-") else "watch"
    if mode == "test" and len(arguments) == 1:
        arguments = ["test", str(directory / f"{role}.conformance.json")]
    if mode != "test" and "--state" not in arguments and not any(item.startswith("--state=") for item in arguments):
        state = Path.home() / ".local/state/agent-control" / github_app.REPO / f"{role}.sqlite3"
        arguments = [*arguments, "--state", str(state)]
    def load(_, *, read_workflow=True):
        application = role_application(directory, role, read_workflow=read_workflow, offline=mode == "test",
                                       deployment=deployment)
        if mode == "test" and application.controller.prompt_refs:
            from .control import FIXTURE_IDLE_PROMPTS

            # The workflow has already validated the project's real prompt document.
            application.controller.prompt_refs = tuple(dict.fromkeys(
                (*application.controller.prompt_refs, *FIXTURE_IDLE_PROMPTS)
            ))
        return application

    return cli.main([role, *arguments], application_loader=load, updates=updates)


def resumed_arguments(arguments):
    arguments = [argument for argument in arguments if argument != "--announce-ready"]
    if "--no-recovery" not in arguments:
        arguments.append("--no-recovery")
    return arguments


def run(argv):
    parser = argparse.ArgumentParser(prog=" ".join(COMMAND))
    parser.add_argument("--preview", action="store_true", help="read unpublished checkout configuration for validation")
    parser.add_argument("--use-invoked-program", action="store_true",
                        help="use this executable for preview or offline tests instead of the deployed program")
    modes = parser.add_subparsers(dest="mode", required=True)
    setup = modes.add_parser("setup-check", help="report GitHub setup gaps without changing configuration")
    setup.add_argument("--role", choices=github_app.ROLES, help="check local keys and GitHub access for one role")
    modes.add_parser("test", help="verify the installed workflow for each role using synthetic data")
    modes.add_parser("versions", help="show each role's reported running version on the target branch")
    role_command = modes.add_parser("role", help="use a role's controller")
    role_command.add_argument("role", choices=github_app.ROLES)
    role_command.add_argument("arguments", nargs=argparse.REMAINDER)
    action = modes.add_parser("act", help="perform a GitHub role action")
    action.add_argument("arguments", nargs=argparse.REMAINDER)
    webhook = modes.add_parser("webhook", help="receive signed GitHub wakeups on loopback")
    webhook.add_argument("--port", type=int, default=8080)
    args = parser.parse_args(argv)
    project = Path.cwd()
    fixture = args.mode == "test" or (args.mode == "role" and args.arguments[:1] == ["test"])
    if fixture or args.preview:
        role_read = args.mode == "role" and args.arguments[:1] in (["check"], ["status"])
        act_read = args.mode == "act" and len(args.arguments) >= 2 and args.arguments[1] == "state-path"
        act_help = args.mode == "act" and len(args.arguments) == 2 and args.arguments[1] in {"--help", "-h"}
        if not (fixture or args.mode == "setup-check" or role_read or act_read or act_help):
            raise ValueError("--preview is for tests and read-only setup checks, not for running roles or writing GitHub")
        role = getattr(args, "role", None)
        if (act_read or act_help) and args.arguments[0] in github_app.ROLES:
            role = args.arguments[0]
        version = read_metadata(Path(__file__).resolve().parent)["version"]
        maintenance_program("github", version, (*COMMAND[1:], *argv), publication, project, role=role,
                            use_invoked=args.use_invoked_program)
        print("github: preview using unpublished checkout configuration", file=sys.stderr)
        return run_with_configuration(args, configuration_root("github", project), project, fixture=fixture)
    if args.use_invoked_program:
        raise ValueError("--use-invoked-program requires --preview or test")
    source = publication(project)
    deployment = Deployment("github", source.target, project)
    version = read_metadata(Path(__file__).resolve().parent)["version"]
    role = args.role if args.mode == "role" else "lead" if args.mode == "versions" else None
    if args.mode == "act" and args.arguments and args.arguments[0] in github_app.ROLES:
        role = args.arguments[0]
    if role is not None and deployment.role_pointer(role).is_symlink():
        selected = deployment.role_status(role)
        launcher = deployment.launcher(selected)
        if launcher and not running_launcher(launcher) and not matches_runtime(selected, installed_runtime(version)):
            os.execv(str(launcher), (str(launcher), *COMMAND[1:], *argv))
    if args.mode == "role" and args.arguments[:1] == ["status"]:
        parsed = cli.parse([role, *args.arguments])
        state = parsed.state or Path.home() / ".local/state/agent-control" / source.target / f"{role}.sqlite3"
        with deployment.locked():
            record = deployment.role_status(role) if deployment.role_pointer(role).is_symlink() else deployment.status()
        action = publication_next_action(record, source, installed_runtime(version))
        if action and action["action"] == "install":
            raise ValueError(f"published GitHub release {action['commit']} needs program {action['runtime_commit']}. "
                             f"Stop roles using this tool environment, then run {action['command']}")
        status = cli.listener_status(Store(state), record)
        if action:
            status["next_action"] = action
        cli.emit_json(status)
        return 0
    watch = args.mode == "role" and (not args.arguments or args.arguments[0] == "watch"
                                     or args.arguments[0].startswith("-"))
    wait = args.mode == "role" and args.arguments[:1] == ["wait"]
    if watch or wait:
        watch_arguments = args.arguments.copy()
        report = None
        if "--report-version" in args.arguments:
            from .versions import report as report_version

            args.arguments.remove("--report-version")

            def report(commit, record):
                report_version(args.role, commit, record)

        install = None
        if "--auto-install" in args.arguments:
            args.arguments.remove("--auto-install")

            def install(record, stage, lifetime):
                return deployment.install_program(record, stage, validate, lifetime=lifetime)

        def validate(path, python=None):
            validate_publication(path, project, python)

        parsed = cli.parse([args.role, *args.arguments])
        deadline = time.monotonic() + parsed.timeout if wait and parsed.timeout is not None else None

        def remaining_arguments(arguments):
            if not wait:
                return resumed_arguments(arguments)
            if deadline is None:
                return arguments
            return [*arguments, "--timeout", str(max(0, deadline - time.monotonic()))]

        def invoke(record, updates, restarted):
            if restarted:
                args.arguments = remaining_arguments(args.arguments)
            return run_with_configuration(args, Path(record["configuration"]), project,
                                          deployment=record, updates=updates)

        def restart(managed_launcher):
            launcher = (str(managed_launcher),) if managed_launcher else runtime_command()
            command = (*launcher, *COMMAND[1:], "role", args.role, *remaining_arguments(watch_arguments))
            os.execvp(command[0], command)

        state = parsed.state
        if state is None:
            state = Path.home() / ".local/state/agent-control" / source.target / f"{args.role}.sqlite3"
        return run_published_role(deployment, source, args.role, version, validate, invoke, Store(state),
                                  once=wait, deadline=deadline, restart=restart, report=report, install=install)
    with deployment.use(version, role=role) as record:
        directory = Path(record["configuration"])
        print(f"github: deployed {record['commit']} from {record['branch']} "
              f"(framework {record['framework']}, app {record['app_version']}) at {directory}", file=sys.stderr)
        if args.mode == "versions":
            from .versions import running_versions

            github_app.configure(directory, project)
            cli.emit_json(running_versions(*source.latest(record["branch"])))
            return 0
        return run_with_configuration(args, directory, project, deployment=record)


def run_with_configuration(args, directory, project, *, fixture=False, deployment=None, updates=None):
    if args.mode == "setup-check":
        from .setup_check import check

        return check(project, (args.role,) if args.role else github_app.ROLES,
                     directory=directory if deployment else None)
    if not directory.is_dir():
        raise ValueError(f"{directory}: run agent-control apps install github from this checkout")
    github_app.configure(directory, project, fixture=fixture)
    if args.mode == "test":
        return max(run_role(directory, role, ["test"]) for role in github_app.ROLES)
    if args.mode == "role":
        if args.preview and args.arguments[:1] == ["check"]:
            if any(item == "--state" or item.startswith("--state=") for item in args.arguments):
                raise ValueError("preview checks use a temporary state file; remove --state")
            with TemporaryDirectory(prefix="agent-control-preview-") as temporary:
                return run_role(directory, args.role, [*args.arguments, "--state", str(Path(temporary) / "state.sqlite3")])
        return run_role(directory, args.role, args.arguments, deployment=deployment, updates=updates)
    if args.mode == "act":
        from .act import main as act
        from .draft_release import start_timeout

        return act(args.arguments, release_timeout=start_timeout(directory))
    from .webhook import main as receive_webhook

    return receive_webhook(["--port", str(args.port)])


def main(argv):
    try:
        return run(argv)
    except (OSError, RuntimeError, ValueError) as error:
        print(f"github: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
