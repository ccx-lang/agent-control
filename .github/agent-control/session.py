"""Open an agent session that cannot use the personal GitHub login by mistake.

    python3 .github/agent-control/session.py claude

runs the command with gh logged out and with every git credential turned off. Only commands run
through github_app.py reach GitHub with write access.
"""

import os
import sys

from github_app import key_directory


BLOCKED = {
    "GIT_SSH_COMMAND": "false",
    "GIT_ASKPASS": "false",
    "GIT_TERMINAL_PROMPT": "0",
    # An empty helper drops the helpers of every configuration file.
    "GIT_CONFIG_COUNT": "1",
    "GIT_CONFIG_KEY_0": "credential.helper",
    "GIT_CONFIG_VALUE_0": "",
}


def session_environment():
    logged_out = key_directory() / "no-login"
    logged_out.mkdir(mode=0o700, parents=True, exist_ok=True)
    values = {key: value for key, value in os.environ.items() if key not in {"GH_TOKEN", "GITHUB_TOKEN"}}
    return {**values, **BLOCKED, "GH_CONFIG_DIR": str(logged_out)}


if __name__ == "__main__":
    if len(sys.argv) < 2:
        sys.exit("usage: session.py COMMAND [ARG ...]")
    try:
        os.execvpe(sys.argv[1], sys.argv[1:], session_environment())
    except OSError as error:
        sys.exit(f"session: {error}")
