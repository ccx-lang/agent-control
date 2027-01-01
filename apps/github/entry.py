"""Run the packaged collaboration against a checkout's declarative configuration."""

import argparse
from pathlib import Path
import sys

from agent_control import cli
from agent_control.applications import configuration_root
from agent_control.workflow import Application, Workflow, parse_workflow

from . import github_app


COMMAND = ("agent-control", "apps", "run", "github")


def run_role(directory, role, arguments):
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
        return Application(directory, controller, workflow, command=(*COMMAND, "role", role))

    return cli.main([role, *arguments], application_loader=load)


def run(argv):
    parser = argparse.ArgumentParser(prog=" ".join(COMMAND))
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
    if args.mode == "setup-check":
        from .setup_check import check

        return check(project, (args.role,) if args.role else github_app.ROLES)
    directory = configuration_root("github", project)
    if not directory.is_dir():
        raise ValueError(f"{directory}: run agent-control apps install github from this checkout")
    fixture = args.mode == "test" or (args.mode == "role" and args.arguments[:1] == ["test"])
    github_app.configure(directory, project, fixture=fixture)
    if args.mode == "test":
        return max(run_role(directory, role, ["test"]) for role in github_app.ROLES)
    if args.mode == "role":
        return run_role(directory, args.role, args.arguments)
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
