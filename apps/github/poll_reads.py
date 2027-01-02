"""Bounded read retries and shared rate-limit handling for one GitHub listener."""

from email.utils import parsedate_to_datetime
import json
import re
import subprocess
from threading import Lock
import time
from urllib.parse import urlsplit


ATTEMPTS = 5
REQUEST_TIMEOUT = 12
QUERY_TIMEOUT = 90
TRANSIENT = re.compile(
    r"\beof\b|connection (?:reset|closed|refused|aborted|interrupted)|broken pipe|"
    r"timeout|timed out|temporary failure|temporarily unavailable|no such host|"
    r"network is unreachable|no route to host|http2: client connection lost|error connecting to api\.github\.com",
    re.IGNORECASE,
)
NEXT_PAGE = re.compile(r'<([^>]+)>\s*;\s*rel="next"')


class ReadError(RuntimeError):
    def __init__(self, message, *, status=None, retry=False):
        super().__init__(message)
        self.status = status
        self.retry = retry


class RateLimited(ReadError):
    pass


def check_running(stopped):
    if stopped is not None and stopped.is_set():
        raise ReadError("GitHub polling stopped")


def headers_and_body(output):
    header, _, body = output.replace("\r\n", "\n").partition("\n\n")
    status_line, _, fields = header.partition("\n")
    match = re.match(r"HTTP/\S+ (\d{3})\b", status_line)
    if not match:
        return None, {}, ""
    headers = {}
    for line in fields.splitlines():
        name, separator, value = line.partition(":")
        if separator:
            headers[name.casefold()] = value.strip()
    return int(match[1]), headers, body


def http_time(value, default=None):
    try:
        date = parsedate_to_datetime(value)
        if date.tzinfo is not None:
            return date.timestamp()
    except (TypeError, ValueError):
        pass
    return default


def resume_delay(status, headers, error, fallback):
    after = headers.get("retry-after", "")
    reset = headers.get("x-ratelimit-reset", "")
    exhausted = headers.get("x-ratelimit-remaining") == "0"
    limited = status == 429 or (status == 403 and (after or exhausted or "rate limit" in error.casefold()))
    if not (limited or exhausted or (status == 503 and after)):
        return None
    now = http_time(headers.get("date", ""), time.time())
    deadlines = []
    if after.isascii() and after.isdecimal() and len(after) <= 10:
        deadlines.append(int(after))
    elif after and (date := http_time(after)) is not None:
        deadlines.append(date - now)
    if exhausted and reset.isascii() and reset.isdecimal() and len(reset) <= 12:
        deadlines.append(int(reset) - now)
    return max(1, *deadlines) if deadlines else fallback


class PollReads:
    def __init__(self):
        self.lock = Lock()
        self.resume_at = 0
        self.rate_error = ""
        self.fallback = 60

    def read(self, command, path, environment, *, silent=False, deadline=None, stopped=None):
        if deadline is None:
            deadline = time.monotonic() + QUERY_TIMEOUT
        request_timeout = REQUEST_TIMEOUT
        for attempt in range(ATTEMPTS):
            try:
                return self.read_once(command, path, environment, silent=silent, deadline=deadline,
                                      request_timeout=request_timeout, stopped=stopped)
            except subprocess.TimeoutExpired:
                if attempt == ATTEMPTS - 1 or time.monotonic() >= deadline:
                    raise ReadError(f"GitHub GET {path}: request timed out") from None
                # A large page on a slow connection can use the rest of the original query budget.
                request_timeout = QUERY_TIMEOUT
            except ReadError as error:
                if not error.retry or attempt == ATTEMPTS - 1:
                    raise
            check_running(stopped)
            time.sleep(min(0.25 * 2 ** attempt, max(0, deadline - time.monotonic())))

    def read_once(self, command, path, environment, *, silent, deadline, request_timeout, stopped):
        check_running(stopped)
        with self.lock:
            check_running(stopped)
            if time.monotonic() < self.resume_at:
                raise RateLimited(self.rate_error)
            timeout = min(request_timeout, deadline - time.monotonic())
            if timeout <= 0:
                raise ReadError(f"GitHub GET {path}: query exceeded {QUERY_TIMEOUT} seconds")
            flags = ["--silent", "--header", "Cache-Control: no-cache"] if silent else []
            try:
                credentials = environment()
                check_running(stopped)
                result = subprocess.run([command, "api", "--method", "GET", "--include", *flags, path],
                                        capture_output=True, text=True, timeout=timeout, env=credentials)
            except OSError as error:
                transient = isinstance(error, (ConnectionError, TimeoutError)) or TRANSIENT.search(str(error)) is not None
                raise ReadError(f"GitHub GET {path}: {error}", retry=transient) from error
            check_running(stopped)
            status, headers, body = headers_and_body(result.stdout)
            error = getattr(result, "stderr", "").strip()[:300]
            delay = resume_delay(status, headers, error, self.fallback)
            if delay is not None:
                self.resume_at = time.monotonic() + delay
                retry = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + delay))
                self.rate_error = f"GitHub rate limit (HTTP {status}); retry after {retry}"
                self.fallback = min(900, self.fallback * 2)
                if result.returncode:
                    raise RateLimited(self.rate_error, status=status)
            if result.returncode:
                transport_error = status is None or 200 <= status < 300
                retry = status in {500, 502, 503, 504} or (transport_error and TRANSIENT.search(error) is not None)
                raise ReadError(f"GitHub GET {path}: {error or f'HTTP {status}'}", status=status, retry=retry)
            if status is None:
                raise ReadError(f"GitHub GET {path}: missing HTTP response headers")
            if delay is None:
                self.fallback = 60
            return headers, body

    def query(self, command, path, environment, *, paginate, stopped=None):
        rows = []
        visited = set()
        deadline = time.monotonic() + QUERY_TIMEOUT
        while path not in visited:
            visited.add(path)
            headers, body = self.read(command, path, environment, deadline=deadline, stopped=stopped)
            try:
                result = json.loads(body)
            except ValueError:
                raise ReadError(f"GitHub GET {path}: expected a complete JSON response") from None
            if not paginate:
                return result
            rows.extend(result if isinstance(result, list) else [result])
            link = NEXT_PAGE.search(headers.get("link", ""))
            if not link:
                return rows
            next_page = urlsplit(link[1])
            if next_page.scheme != "https" or next_page.netloc != "api.github.com" or not next_page.path:
                raise ReadError(f"GitHub GET {path}: unexpected pagination link")
            path = next_page.path.lstrip("/") + ("?" + next_page.query if next_page.query else "")
        raise ReadError(f"GitHub GET {path}: pagination did not complete")
