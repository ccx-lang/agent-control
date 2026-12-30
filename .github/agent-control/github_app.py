"""Act on GitHub as a collaboration role's GitHub App.

    python3 .github/agent-control/github_app.py ROLE COMMAND [ARG ...]

runs COMMAND, for example `gh` or `git`, with a one-hour installation token of the role's App that
covers only AGENT_CONTROL_REPO. The token reaches the command through its environment and is never
printed or saved. Private keys stay outside the repository, in AGENT_CONTROL_KEYS
(default: ~/.config/ccx-agent), as one SLUG.*.pem file per App.
"""

import base64
from datetime import datetime
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time
from urllib.error import HTTPError
from urllib.request import Request, urlopen


REPO = os.environ.get("AGENT_CONTROL_REPO", "ccx-lang/agent-control")
if not re.fullmatch(r"[a-zA-Z0-9-]+/[a-zA-Z0-9_.-]+", REPO) or REPO.endswith(("/.", "/..")):
    raise ValueError("AGENT_CONTROL_REPO must name a GitHub OWNER/REPO")
APPS = json.loads(Path(__file__).with_name("apps.json").read_text(encoding="utf-8"))
RENEW_BEFORE = 600
ISSUE_WORK_LABEL = "status:in-progress"
PULL_WORK_LABEL = "status:changes"
tokens = {}


def login(role):
    return f"{APPS[role]['slug']}[bot]"


def withdrawal_label(item):
    if "pull_request" not in item:
        return ISSUE_WORK_LABEL
    if (item.get("user") or {}).get("login") == login("implementer"):
        return PULL_WORK_LABEL
    return None


def awaiting_stop(item):
    label = withdrawal_label(item)
    statuses = [entry["name"] for entry in item["labels"] if entry["name"].startswith("status:")]
    if item.get("state") != "closed" or label is None or statuses != [label]:
        return False
    if "pull_request" in item:
        pull = item["pull_request"]
        return "merged_at" in pull and pull["merged_at"] is None
    return item.get("state_reason") == "not_planned"


def private_key(role):
    directory = Path(os.environ.get("AGENT_CONTROL_KEYS", "~/.config/ccx-agent")).expanduser()
    keys = sorted(directory.glob(f"{APPS[role]['slug']}.*pem"))
    if len(keys) != 1:
        raise RuntimeError(f"expected one {APPS[role]['slug']}.*pem in {directory}, found {len(keys)}")
    return keys[0]


def encode(data):
    return base64.urlsafe_b64encode(data).rstrip(b"=")


def app_jwt(role, now):
    claims = {"iat": int(now) - 60, "exp": int(now) + 300, "iss": APPS[role]["client_id"]}
    unsigned = encode(b'{"alg":"RS256","typ":"JWT"}') + b"." + encode(json.dumps(claims).encode())
    result = subprocess.run(["openssl", "dgst", "-sha256", "-sign", str(private_key(role))],
                            input=unsigned, capture_output=True, timeout=10)
    if result.returncode:
        raise RuntimeError(f"openssl cannot sign with {private_key(role)}")
    return (unsigned + b"." + encode(result.stdout)).decode()


def request(method, path, jwt, body=None):
    headers = {"Authorization": f"Bearer {jwt}", "Accept": "application/vnd.github+json",
               "Content-Type": "application/json", "User-Agent": "agent-control"}
    data = None if body is None else json.dumps(body).encode()
    try:
        with urlopen(Request(f"https://api.github.com/{path}", data, headers, method=method), timeout=30) as response:
            return json.load(response)
    except HTTPError as error:
        raise RuntimeError(f"GitHub {method} {path} returned {error.code}; check the App's client ID, "
                           f"private key and installation on {REPO}") from error


def installation_token(role):
    """Return a token of the role's App for REPO, renewed before it expires."""
    now = time.time()
    token, expires = tokens.get(role, (None, 0))
    if expires - now < RENEW_BEFORE:
        jwt = app_jwt(role, now)
        installation = request("GET", f"repos/{REPO}/installation", jwt)["id"]
        issued = request("POST", f"app/installations/{installation}/access_tokens", jwt,
                         {"repositories": [REPO.split("/", 1)[1]]})
        token = issued["token"]
        expires = datetime.fromisoformat(issued["expires_at"].replace("Z", "+00:00")).timestamp()
        tokens[role] = token, expires
    return token


def environment(role):
    """The current environment, with gh and git over HTTPS or SSH remotes acting as the role's App."""
    # An empty helper drops the user's own credential helpers for this command.
    config = (
        ("credential.https://github.com.helper", ""),
        ("credential.https://github.com.helper",
         '!f() { test "$1" = get && echo username=x-access-token && echo "password=$GH_TOKEN"; }; f'),
        ("url.https://github.com/.insteadOf", "git@github.com:"),
        ("url.https://github.com/.insteadOf", "ssh://git@github.com/"),
    )
    values = {**os.environ, "GH_TOKEN": installation_token(role), "GH_HOST": "github.com", "GH_REPO": REPO,
              "GH_PROMPT_DISABLED": "1", "GIT_TERMINAL_PROMPT": "0", "GIT_SSH_COMMAND": "false", "GIT_CONFIG_COUNT": str(len(config))}
    for index, (key, value) in enumerate(config):
        values[f"GIT_CONFIG_KEY_{index}"] = key
        values[f"GIT_CONFIG_VALUE_{index}"] = value
    return values


def main(arguments):
    if len(arguments) < 2 or arguments[0] not in APPS:
        sys.exit(f"usage: github_app.py {{{','.join(APPS)}}} COMMAND [ARG ...]")
    role, *command = arguments
    try:
        os.execvpe(command[0], command, environment(role))
    except (OSError, RuntimeError) as error:
        sys.exit(f"github_app: {error}")


if __name__ == "__main__":
    main(sys.argv[1:])
