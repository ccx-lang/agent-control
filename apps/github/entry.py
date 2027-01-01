"""Run the packaged collaboration against its deployed configuration."""

import argparse
from pathlib import Path
import sys
from tempfile import TemporaryDirectory

from agent_control import cli
from agent_control.applications import configuration_root, read_metadata
from agent_control.deployment import Deployment, GitPublication
from agent_control.workflow import Application, Workflow, parse_workflow

from . import github_app


COMMAND = ("agent-control", "apps", "run", "github")


def publication(project):
    repository, remote = github_app.checkout_origin(project)
    github_app.verify_repository_setting(repository)
    return GitPublication(repository, f"https://github.com/{repository}", remote)


def run_role(directory, role, arguments, *, deployment=None):
    mode = arguments[0] if arguments and not arguments[0].startswith("-") else "watch"
    if mode == "test" and len(arguments) == 1:
        arguments = ["test", str(directory / f"{role}.conformance.json")]
    if mode != "test" and "--state" not in arguments and not any(item.startswith("--state=") for item in arguments):
        state = Path.home() / ".local/state/agent-control" / github_app.REPO / f"{role}.sqlite3"
        arguments = [*arguments, "--state", str(state)]
    from .control import COMMENT_SOURCE, controller_for

    def load(_, *, read_workflow=True):
        controller = controller_for(role, directory / "labels.json", read_workflow=read_workflow, offline=mode == "test")
        workflow = parse_workflow(directory / controller.workflow, controller) if read_workflow else Workflow((), {})
        if not any(COMMENT_SOURCE in step.needs for step in workflow.steps):
            controller.sources.pop(COMMENT_SOURCE)
        return Application(directory, controller, workflow, command=(*COMMAND, "role", role), deployment=deployment)

    return cli.main([role, *arguments], application_loader=load)


def run(argv):
    parser = argparse.ArgumentParser(prog=" ".join(COMMAND))
    parser.add_argument("--preview", action="store_true", help="read unpublished checkout configuration for validation")
    modes = parser.add_subparsers(dest="mode", required=True)
    setup = modes.add_parser("setup-check", help="report GitHub setup gaps without changing configuration")
    setup.add_argument("--role", choices=github_app.ROLES, help="check local keys and GitHub access for one role")
    modes.add_parser("test", help="verify the installed workflow for each role using synthetic data")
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
    with deployment.use(version) as record:
        directory = Path(record["configuration"])
        print(f"github: deployed {record['commit']} from {record['branch']} "
              f"(framework {record['framework']}, app {record['app_version']}) at {directory}", file=sys.stderr)
        return run_with_configuration(args, directory, project, deployment=record)


def run_with_configuration(args, directory, project, *, fixture=False, deployment=None):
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
        return run_role(directory, args.role, args.arguments, deployment=deployment)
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
