"""Run a committed project check on a disposable checkout before the App pushes."""

import csv
from io import StringIO
import json
import os
from pathlib import Path
import selectors
import shutil
import signal
import subprocess
import time
from uuid import uuid4


CONFIG = ".agent-control/github/pre-push.json"
OUTPUT_LIMIT = 8192


def configuration(git, head):
    entry = git("ls-tree", head, "--", CONFIG)
    if not entry:
        return None
    if not entry.startswith(("100644 blob ", "100755 blob ")):
        raise ValueError(f"{CONFIG}: commit a regular JSON file")
    reference = f"{head}:{CONFIG}"
    if int(git("cat-file", "-s", reference)) > 16384:
        raise ValueError(f"{CONFIG}: keep the configuration within 16 KiB")
    try:
        config = json.loads(git("cat-file", "blob", reference))
    except ValueError as error:
        raise ValueError(f"{CONFIG}: invalid JSON ({error})") from error
    if not isinstance(config, dict) or config.keys() - {"image", "command", "timeout_seconds"}:
        raise ValueError(f"{CONFIG}: use an object with image, command and optional timeout_seconds")
    image, argv = config.get("image"), config.get("command")
    timeout = config.get("timeout_seconds", 1800)
    if not isinstance(image, str) or not image or image.startswith("-") or any(c.isspace() or c == "\0" for c in image):
        raise ValueError(f"{CONFIG}: image must name a locally installed Docker image")
    if (not isinstance(argv, list) or not argv or not all(isinstance(arg, str) and "\0" not in arg for arg in argv)
            or not argv[0] or argv[0].startswith("-")):
        raise ValueError(f"{CONFIG}: command must be a nonempty list containing an executable and its arguments")
    if type(timeout) is not int or not 0 < timeout <= 2**31 - 1:
        raise ValueError(f"{CONFIG}: timeout_seconds must be a positive integer of at most 2,147,483,647")
    return image, argv, timeout


def docker_client(tool_path, directory):
    executable = shutil.which("docker", path=tool_path)
    if executable is None:
        raise RuntimeError("pre-push check requires Docker; install Docker on the implementer's machine")
    env = {key: os.environ[key] for key in ("HOME", "DOCKER_CONFIG", "DOCKER_CONTEXT", "DOCKER_HOST") if key in os.environ}
    result = subprocess.run([executable, "context", "inspect", "--format", '{{(index .Endpoints "docker").Host}}'],
                            env={**env, "PATH": tool_path}, capture_output=True, text=True, timeout=10)
    endpoint = result.stdout.strip()
    if result.returncode or not endpoint.startswith("unix:///"):
        raise RuntimeError("pre-push check requires a local Docker engine; select a context with a Unix socket")
    # The ordinary Docker client config can automatically add proxy credentials to the container.
    return [executable, "--host", endpoint, "--config", str(directory)], {"PATH": tool_path}


def read_output(command, env, timeout, output):
    deadline = time.monotonic() + timeout
    with subprocess.Popen(command, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                          stderr=subprocess.STDOUT) as process, selectors.DefaultSelector() as streams:
        streams.register(process.stdout, selectors.EVENT_READ)
        try:
            while True:
                remaining = deadline - time.monotonic()
                # Some poll implementations accept only a 32-bit millisecond timeout.
                if remaining <= 0:
                    raise subprocess.TimeoutExpired(command, timeout)
                if not streams.select(min(remaining, 60)):
                    continue
                chunk = os.read(process.stdout.fileno(), 65536)
                if not chunk:
                    return process.wait(timeout=max(0, deadline - time.monotonic()))
                output.extend(chunk)
                del output[:-OUTPUT_LIMIT]
        finally:
            if process.poll() is None:
                process.kill()


def interrupt(signum, frame):
    raise SystemExit(128 + signum)


def run_container(checkout, image, argv, timeout, tool_path):
    config_dir = checkout.with_name("docker-config")
    config_dir.mkdir()
    docker, env = docker_client(tool_path, config_dir)
    container = f"agent-control-check-{uuid4().hex}"
    mount = StringIO()
    csv.writer(mount, lineterminator="").writerow(["type=bind", f"source={checkout}", "target=/commit", "readonly"])
    # The disposable working directory is writable, while the staged copy stays read-only.
    script = 'cp -R /commit/. /work/ || exit 125; command -v "$1" >/dev/null || exit 127; exec "$@"'
    command = [*docker, "run", "--name", container, "--rm", "--pull=never", "--network=none", "--read-only",
               "--cap-drop=ALL", "--security-opt=no-new-privileges", "--log-driver=none", "--init", "--user=0:0",
               "--mount", mount.getvalue(), "--tmpfs", "/work:exec", "--tmpfs", "/tmp:exec", "--workdir", "/work",
               "--env", "HOME=/tmp", "--entrypoint", "/bin/sh", "--", image, "-c", script, "pre-push", *argv]
    output = bytearray()
    handler = signal.signal(signal.SIGTERM, interrupt)
    try:
        status = read_output(command, env, timeout, output)
    except (subprocess.TimeoutExpired, KeyboardInterrupt, SystemExit) as error:
        try:
            removed = subprocess.run([*docker, "rm", "--force", "--volumes", container], env=env,
                                     capture_output=True, text=True, timeout=8)
        except subprocess.TimeoutExpired:
            raise RuntimeError(f"pre-push check cleanup timed out; remove Docker container {container} and retry") from error
        if removed.returncode and "No such container" not in removed.stderr:
            raise RuntimeError(f"pre-push check cleanup failed; remove Docker container {container} and retry") from error
        if not isinstance(error, subprocess.TimeoutExpired):
            raise
        message = f"pre-push check timed out after {timeout} seconds (timeout_seconds in {CONFIG})"
    else:
        if status == 0:
            return
        if status == 127:
            message = f"pre-push check command not found or could not start: {argv[0]!r} in {image}"
        elif status == 125:
            message = f"pre-push check could not start in Docker; check the local image {image} and checkout sharing"
        else:
            message = f"pre-push check failed (exit {status})"
    finally:
        signal.signal(signal.SIGTERM, handler)
    details = output.decode(errors="replace").strip()
    raise RuntimeError(f"{message}\n{details}" if details else message)


def check(git, directory, head, config, tool_path):
    bare = directory / "push.git"
    checkout = directory / "check"
    git("init", "--template=", str(checkout))
    git("-C", str(checkout), "fetch", "--depth=1", "--no-tags", "--no-recurse-submodules", str(bare), head)
    git("-C", str(checkout), "checkout", "--detach", head)
    run_container(checkout, *config, tool_path)
