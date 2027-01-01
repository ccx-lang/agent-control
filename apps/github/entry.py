"""Run the packaged collaboration against its deployed configuration."""

import argparse
import os
from pathlib import Path
import subprocess
import sys
import time
from tempfile import TemporaryDirectory

from agent_control import cli
from agent_control.applications import configuration_root, read_metadata
from agent_control.deployment import (Deployment, GitPublication, PublishedUpdates, RuntimeMismatch,
                                      installed_runtime, matches_runtime, runtime_command, validate_references)
from agent_control.store import Store
from agent_control.workflow import Application, Workflow, parse_workflow

from . import github_app


COMMAND = ("agent-control", "apps", "run", "github")


def publication(project):
    repository, remote = github_app.checkout_origin(project)
    github_app.verify_repository_setting(repository)
    return GitPublication(repository, f"https://github.com/{repository}", remote)


def role_application(directory, role, *, read_workflow=True, offline=False, deployment=None):
    from .control import COMMENT_SOURCE, controller_for

    controller = controller_for(role, directory / "labels.json", read_workflow=read_workflow, offline=offline)
    workflow = parse_workflow(directory / controller.workflow, controller) if read_workflow else Workflow((), {})
    if not any(COMMENT_SOURCE in step.needs for step in workflow.steps):
        controller.sources.pop(COMMENT_SOURCE)
    command = (*runtime_command(), *COMMAND[1:], "role", role)
    return Application(directory, controller, workflow, command=command, deployment=deployment)


def validate_candidate(directory, project):
    github_app.configure(directory, project)
    for role in github_app.ROLES:
        validate_references(role_application(directory, role))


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
        return role_application(directory, role, read_workflow=read_workflow, offline=mode == "test",
                                deployment=deployment)

    return cli.main([role, *arguments], application_loader=load, updates=updates)


def run_publication(deployment, source, role, version, validate, invoke, arguments, *, once=False,
                    report=None, install=None, store=None):
    restarted = False
    while True:
        try:
            with deployment.use(version, role=role, pin=True) as record:
                updates = PublishedUpdates(deployment, source, role, record, validate, report=report, install=install)
                if restarted:
                    updates.next_poll = time.monotonic() + 60
                result = invoke(record, updates, restarted)
        except RuntimeMismatch:
            # A manually installed tool only adopts a matching release from the official branch.
            current = deployment.role_status(role)
            branch, commit = source.latest()
            if branch != current["branch"] or commit == current["commit"]:
                raise
            with deployment.prepare(source, branch, commit) as (stage, record, _):
                if not matches_runtime(record, installed_runtime(version)):
                    raise
                validate(stage)
                with store.claim():
                    deployment.apply(stage, record, role)
            continue
        if not updates.reload:
            return result
        try:
            with store.claim():
                applied = updates.apply(updates.reload)
        except (ValueError, OSError, subprocess.SubprocessError) as error:
            print(f"github: cannot apply publication update: {error}", file=sys.stderr)
            if not isinstance(error, RuntimeMismatch):
                updates.reload["data"]["error"] = str(error)
                store.save_deployment_update(updates.reload)
            applied = False
        if once:
            return result
        if applied:
            launcher = (str(updates.launcher),) if updates.launcher else runtime_command()
            command = (*launcher, *COMMAND[1:], "role", role, *resumed_arguments(arguments))
            os.execvp(command[0], command)
        restarted = True


def resumed_arguments(arguments):
    arguments = [argument for argument in arguments if argument != "--announce-ready"]
    if "--no-recovery" not in arguments:
        arguments.append("--no-recovery")
    return arguments


def run(argv):
    parser = argparse.ArgumentParser(prog=" ".join(COMMAND))
    parser.add_argument("--preview", action="store_true", help="read unpublished checkout configuration for validation")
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
        print("github: preview using unpublished checkout configuration", file=sys.stderr)
        return run_with_configuration(args, configuration_root("github", project), project, fixture=fixture)
    source = publication(project)
    deployment = Deployment("github", source.target, project)
    version = read_metadata(Path(__file__).resolve().parent)["version"]
    role = args.role if args.mode == "role" else "lead" if args.mode == "versions" else None
    if args.mode == "act" and args.arguments and args.arguments[0] in github_app.ROLES:
        role = args.arguments[0]
    if role is not None and deployment.role_pointer(role).is_symlink():
        selected = deployment.role_status(role)
        launcher = deployment.launcher(selected)
        if launcher and not matches_runtime(selected, installed_runtime(version)):
            os.execv(str(launcher), (str(launcher), *COMMAND[1:], *argv))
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

            def install(record, stage):
                return deployment.install_program(record, stage, validate)

        def validate(path, python=None):
            validate_publication(path, project, python)

        def invoke(record, updates, restarted):
            if restarted:
                args.arguments = resumed_arguments(args.arguments)
            return run_with_configuration(args, Path(record["configuration"]), project,
                                          deployment=record, updates=updates)

        state = cli.parse([args.role, *args.arguments]).state
        if state is None:
            state = Path.home() / ".local/state/agent-control" / source.target / f"{args.role}.sqlite3"
        return run_publication(deployment, source, args.role, version, validate, invoke, watch_arguments,
                               once=wait, report=report, install=install, store=Store(state))
    with deployment.use(version, role=role) as record:
        directory = Path(record["configuration"])
        print(f"github: deployed {record['commit']} from {record['branch']} "
              f"(framework {record['framework']}, app {record['app_version']}) at {directory}", file=sys.stderr)
        if args.mode == "versions":
            from .versions import running_versions

            github_app.configure(directory, project)
            cli.emit_json(running_versions(*source.latest()))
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
