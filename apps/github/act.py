"""Carry out one step of the GitHub collaboration as a role's App.

    agent-control apps run github act ROLE ACTION [NUMBER] [OPTIONS]

Each action first checks the role, the status label and the commit. It changes nothing and says why
when one of them does not fit. `agent-control apps run github act ROLE --help` lists the actions.
"""

import argparse
import json
from pathlib import Path
import re
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
from urllib.parse import quote

from . import draft_release
from .action_retry import action_attempt, without_marker
from .github_app import (HANDOFF_MARKER, REPO, awaiting_stop, closed_issues, environment, git_environment,
                         login, review_boundary, tool, verify_checkout, withdrawal_label)


PASSED = {"success", "neutral", "skipped"}
UPDATE_REQUEST = "<!-- agent-control:base-update "
COMMIT_SHA = re.compile(r"[0-9a-f]{40}")


class Refused(Exception):
    pass


def run(role, command, body=None):
    command = [tool(command[0]), *command[1:]]
    result = subprocess.run(command, input=body, capture_output=True, text=True, timeout=120, env=environment(role))
    if result.returncode:
        raise Refused(f"{' '.join(command[:4])}: {(result.stderr or result.stdout).strip()[:500]}")
    return result.stdout


def api(role, method, path, body=None):
    command = ["gh", "api", "--method", method, path]
    if method == "GET":
        pages = json.loads(run(role, [*command, "--paginate", "--slurp"]))
        return [entry for page in pages for entry in page] if isinstance(pages[0], list) else pages[0]
    text = run(role, [*command, "--input", "-"], json.dumps(body or {}))
    return json.loads(text) if text.strip() else None


def git(*arguments, env=None, binary=False):
    command = [tool("git"), "-c", "core.fsmonitor=false", "-c", "core.hooksPath=/dev/null"]
    process_env = env if env is not None else git_environment()
    result = subprocess.run([*command, *arguments], env=process_env, capture_output=True, text=not binary, timeout=30)
    if result.returncode:
        error = result.stderr.decode(errors="replace") if binary else result.stderr
        raise Refused(f"git {arguments[0]}: {error.strip()[:500]}")
    return result.stdout if binary else result.stdout.strip()


def require(condition, message):
    if not condition:
        raise Refused(message)


def read_text(path):
    text = sys.stdin.read() if path == "-" else input_file(path).read_text(encoding="utf-8")
    require(text.strip(), f"{path} is empty")
    return text.strip()


def input_file(path):
    content = Path(path).resolve()
    require(content.is_relative_to(Path.cwd().resolve()) and content.is_file(),
            f"{path}: use a regular file inside this checkout, or explicitly approved standard input")
    return content


def item(args, kind, *statuses, allow_closed=False, number=None):
    """Read an Issue or pull request and check its state and status label."""
    if number is None:
        number = args.number
    raw = api(args.role, "GET", f"repos/{REPO}/issues/{number}")
    actual = "pull" if "pull_request" in raw else "issue"
    require(kind in (None, actual), f"#{number} is not {'a pull request' if kind == 'pull' else 'an Issue'}")
    require(allow_closed or raw["state"] == "open", f"#{number} is closed")
    found = status_labels(raw)
    require(not statuses or (len(found) == 1 and found[0] in statuses),
            f"#{number} has {', '.join(found) or 'no status label'}; {args.action} needs {' or '.join(statuses)}")
    return {**raw, "kind": actual, "status": found[0] if found else None}


def pull(args, *statuses):
    raw = item(args, "pull", *statuses)
    detail = api(args.role, "GET", f"repos/{REPO}/pulls/{args.number}")
    return {**raw, "head": detail["head"]["sha"], "branch": detail["head"]["ref"],
            "head_repo": (detail["head"].get("repo") or {}).get("full_name"),
            "base": detail["base"]["ref"],
            "draft": detail.get("draft", False), "node_id": detail.get("node_id")}


def discussion_fields(raw, *fields):
    entry = {field: raw[field] for field in fields if field in raw}
    if author := (raw.get("user") or {}).get("login"):
        entry["author"] = author
    if "html_url" in raw:
        entry["url"] = raw["html_url"]
    return entry


def inspect(args):
    raw = item(args, None, allow_closed=True)
    summary = discussion_fields(raw, "number", "kind", "state", "status", "title", "body")
    comments = api(args.role, "GET", f"repos/{REPO}/issues/{args.number}/comments?per_page=100")
    result = {
        "item": summary,
        "comments": [discussion_fields(entry, "id", "body", "created_at") for entry in comments],
    }
    if raw["kind"] == "pull":
        path = f"repos/{REPO}/pulls/{args.number}"
        detail = api(args.role, "GET", path)
        summary["head"] = detail["head"]["sha"]
        reviews = api(args.role, "GET", f"{path}/reviews?per_page=100")
        inline_comments = api(args.role, "GET", f"{path}/comments?per_page=100")
        result["reviews"] = [discussion_fields(entry, "id", "body", "state", "commit_id", "submitted_at") for entry in reviews]
        result["inline_comments"] = [discussion_fields(entry, "id", "body", "path", "line", "original_line", "created_at")
                                     for entry in inline_comments]
    return result


def status_labels(raw):
    return [label["name"] for label in raw["labels"] if label["name"].startswith("status:")]


FINAL_LABELS = {
    "ready": "status:ready", "claim": "status:in-progress", "submit": "status:review",
    "submit-update": "status:review", "release": "status:approved", "return": "status:changes",
    "request-update": "status:changes", "block": "status:blocked",
}


def retry_scope(args):
    if getattr(args, "number", None) is None:
        return []
    try:
        target = item(args, None, allow_closed=True)
        revision = None
        if target["kind"] == "pull":
            detail = api(args.role, "GET", f"repos/{REPO}/pulls/{args.number}")
            revision = [detail["head"]["sha"], detail["base"]["ref"]]
        history = timeline_for(args)
    except (OSError, Refused, RuntimeError, ValueError, subprocess.SubprocessError) as error:
        raise Refused(f"cannot verify the current round for #{args.number}: {error}; retry the same command") from error
    actor = login(args.role)
    final = f"status:{args.to}" if args.action == "unblock" else FINAL_LABELS.get(args.action)
    boundary = verdict = None
    for entry in history:
        event = entry.get("event")
        if event == "reviewed":
            if not marked_by(entry, actor, args.attempt.marker):
                verdict = [entry.get("id"), entry.get("state"), entry.get("commit_id")]
        elif event == "review_dismissed":
            verdict = [entry.get("id"), event]
        if event in {"reopened", "head_ref_force_pushed", "base_ref_changed"} or (event == "closed" and args.action != "cancel"):
            boundary = [event, entry.get("id")]
        if event == "labeled":
            label = (entry.get("label") or {}).get("name", "")
            own_transition = label == final and (entry.get("actor") or {}).get("login") == actor
            if label.startswith("status:") and not own_transition:
                boundary = [event, entry.get("id")]
    # Label removal alone also changes the context for commands that keep their target's status.
    status = status_labels(target) if args.action in {"comment", "approve", "request-changes"} else None
    return [revision, boundary, verdict, status]


def remember_write(args, **fields):
    if "scope" not in args.attempt.record:
        fields["scope"] = retry_scope(args)
    args.attempt.save(**fields)


def expect_status(args, raw, status, result):
    head = raw.get("head")
    remember_write(args, final={"number": raw["number"], "state": raw["state"],
                                "before": status_labels(raw), "status": status,
                                "head": head["sha"] if isinstance(head, dict) else head,
                                "merged": args.action == "merge", "result": result})


def posted_result(args, status, entry):
    if args.action in {"approve", "request-changes"}:
        url = entry.get("html_url") if isinstance(entry, dict) else None
        require(isinstance(url, str) and url, "GitHub returned no review link; retry the same command")
        return args.number, status, {"review_url": url}
    return args.number, status


def confirmed_result(args):
    post = args.attempt.record.get("final_post")
    if post and (entry := published(args, post["path"])):
        return posted_result(args, post["result"], entry)
    final = args.attempt.record.get("final")
    if not final:
        return None
    number = final["number"]
    raw = api(args.role, "GET", f"repos/{REPO}/issues/{number}")
    statuses = status_labels(raw)
    expected = [final["status"]] if final["status"] else []
    if raw["state"] != final["state"] or statuses not in (expected, final["before"]):
        args.attempt.restart()
        return None
    if final["head"] or final["merged"]:
        pull_request = api(args.role, "GET", f"repos/{REPO}/pulls/{number}")
        if ((final["head"] and pull_request["head"]["sha"] != final["head"])
                or (final["merged"] and not pull_request["merged"])):
            args.attempt.restart()
            return None
    return (number, final["result"]) if statuses == expected else None


def set_status(args, raw, status, *, finish=True, result=None):
    if finish:
        expect_status(args, raw, status, result if result is not None else status)
    # One request replaces the label, so that no listener sees two status labels or none.
    labels = [label["name"] for label in raw["labels"] if not label["name"].startswith("status:")]
    api(args.role, "PUT", f"repos/{REPO}/issues/{raw['number']}/labels", {"labels": [*labels, *([status] if status else [])]})


def marked_by(entry, actor, marker):
    return ((entry.get("user") or entry.get("actor") or {}).get("login") == actor
            and marker in (entry.get("body") or "").splitlines())


def published(args, path, *, body=None):
    marker = args.attempt.marker
    actor = login(args.role)
    return next((entry for entry in api(args.role, "GET", path)
                 if marked_by(entry, actor, marker) and (body is None or entry.get("body") == body)), None)


def publish(args, path, fields, *, lookup=None, final=None):
    lookup = lookup or f"{path}?per_page=100"
    suffix = f"\n\n{HANDOFF_MARKER}"
    text = fields["body"].removesuffix(suffix) + f"\n\n{args.attempt.marker}"
    if fields["body"].endswith(suffix):
        text += suffix
    if args.attempt.resuming and (entry := published(args, lookup, body=text)):
        return entry
    if final is None:
        remember_write(args)
    else:
        remember_write(args, final_post={"path": lookup, "result": final[0]})
    return api(args.role, "POST", path, {**fields, "body": text})


def comment(args, text, number=None, *, notify=False, final=None):
    body = text if notify else handoff_text(text)
    publish(args, f"repos/{REPO}/issues/{number or args.number}/comments", {"body": body}, final=final)


def handoff_text(text):
    return f"{text}\n\n{HANDOFF_MARKER}"


def require_approval(args, raw, *, timeline=None):
    reviews = [review for review in api(args.role, "GET", f"repos/{REPO}/pulls/{args.number}/reviews?per_page=100")
               if (review.get("user") or {}).get("login") == login("reviewer") and review["commit_id"] == raw["head"]
               and review["state"] in {"APPROVED", "CHANGES_REQUESTED", "DISMISSED"}]
    require(reviews and reviews[-1]["state"] == "APPROVED",
            f"{login('reviewer')} has not approved the current head {raw['head'][:10]}")
    approval = reviews[-1]["id"]
    # GitHub can move an old review's commit_id to the new head after a rebase.
    for event in reversed(timeline if timeline is not None else timeline_for(args)):
        if review_boundary(event):
            break
        if event.get("event") == "reviewed" and event.get("id") == approval:
            return approval
    raise Refused("the current review round needs a new approval")


def open_threads(args, *, merging=None):
    owner, name = REPO.split("/")
    query = """query($owner:String!,$name:String!,$number:Int!){repository(owner:$owner,name:$name){
      pullRequest(number:$number){headRefOid mergeStateStatus reviewThreads(first:100){pageInfo{hasNextPage}
        nodes{id isResolved comments(first:1){nodes{author{__typename login} url}}}}}}}"""
    answer = api(args.role, "POST", "graphql",
                 {"query": query, "variables": {"owner": owner, "name": name, "number": args.number}})
    pull_request = answer["data"]["repository"]["pullRequest"]
    if merging is not None and pull_request.get("mergeStateStatus") == "BEHIND":
        raise Refused(f"#{args.number} is behind {merging['base']}. Request an update with "
                      f"lead request-update {args.number} --head {merging['head']}")
    threads = pull_request["reviewThreads"]
    require(not threads["pageInfo"]["hasNextPage"], "more than 100 review threads; resolve them on GitHub")
    result = []
    for thread in threads["nodes"]:
        if not thread["isResolved"]:
            first = thread["comments"]["nodes"][0]
            author = first["author"] or {}
            # GraphQL omits the [bot] suffix that REST logins carry.
            by_reviewer = author.get("__typename") == "Bot" and f"{author['login']}[bot]" == login("reviewer")
            result.append((thread["id"], by_reviewer, first["url"]))
    return result


def push(args, base=None, *, update=None):
    branch = git("branch", "--show-current")
    default = api(args.role, "GET", f"repos/{REPO}")["default_branch"]
    require(branch and branch not in {base, default}, f"switch to a feature branch; the current one is {branch or 'detached'}")
    head = git("rev-parse", "HEAD")
    lease = []
    if update is not None:
        expected_branch, expected_head, previous_head = update
        require((branch, head) == (expected_branch, expected_head), "the checkout changed after the update was checked")
        lease.append(f"--force-with-lease=refs/heads/{branch}:{previous_head}")
    target = f"https://github.com/{REPO}.git"
    # Read the checkout's index and objects using a temporary Git config and an inert hook path.
    objects = str(Path(git("rev-parse", "--git-path", "objects")).resolve())
    index = str(Path(git("rev-parse", "--git-path", "index")).resolve())
    with TemporaryDirectory(prefix="agent-control-push-") as directory:
        git("init", "--bare", "--template=", directory)
        location = f"--git-dir={directory}"
        values = {**git_environment(), "GIT_ALTERNATE_OBJECT_DIRECTORIES": objects,
                  "GIT_INDEX_FILE": index, "GIT_OPTIONAL_LOCKS": "0"}
        git(location, "update-ref", "HEAD", head, env=values)
        require(not git(location, f"--work-tree={Path.cwd()}", "status", "--porcelain", "--untracked-files=no",
                        "--ignore-submodules=all", env=values), "commit the changes first")
        command = [tool("git"), location, "push", *lease, target, f"{head}:refs/heads/{branch}"]
        result = subprocess.run(command, env={**values, **environment(args.role)},
                                capture_output=True, text=True, timeout=120)
        require(result.returncode == 0, f"git push: {(result.stderr or result.stdout).strip()[:500]}")
    return branch, head


def create(args):
    path = f"repos/{REPO}/issues"
    raw = publish(args, path, {"title": args.title, "body": args.text},
                  lookup=f"{path}?state=all&creator={quote(login(args.role), safe='')}&per_page=100")
    return raw["number"], None


def issue_queue(args):
    issues = api(args.role, "GET", f"repos/{REPO}/issues?state=open&per_page=100")
    active, queued = [], []
    for issue in sorted(issues, key=lambda row: row["number"]):
        if "pull_request" in issue:
            continue
        status = [label["name"] for label in issue["labels"] if label["name"].startswith("status:")]
        row = {**discussion_fields(issue, "number", "title"), "statuses": status}
        (active if status else queued).append(row)
    return {"repo": REPO, "active": active, "queued": queued}


def ready(args):
    raw = item(args, "issue")
    require(raw["status"] is None, f"#{args.number} already has {raw['status']}")
    require_issue_slot(args)
    set_status(args, raw, "status:ready")
    return args.number, "status:ready"


def require_issue_slot(args):
    active = [row for row in issue_queue(args)["active"] if row["statuses"] != ["status:blocked"]]
    require(not active, "finish or take back the open Issue(s) first: " +
            ", ".join(f"#{row['number']}" for row in active))


def take_back(args):
    raw = item(args, "issue", "status:ready")
    expect_status(args, raw, None, None)
    label = quote("status:ready", safe="")
    remaining = api(args.role, "DELETE", f"repos/{REPO}/issues/{args.number}/labels/{label}") or []
    require(not any(row["name"].startswith("status:") for row in remaining),
            f"#{args.number} changed status while taking it back")
    return args.number, None


def claim(args):
    raw = item(args, "issue", "status:ready", "status:in-progress")
    if raw["status"] == "status:in-progress":
        comments = api(args.role, "GET", f"repos/{REPO}/issues/{args.number}/comments?per_page=100")
        require(any((entry.get("user") or {}).get("login") == login(args.role) for entry in comments),
                f"#{args.number} is in progress but was not claimed by {login(args.role)}")
    else:
        # The comment proves the claim, so an interrupted one can be repeated.
        comment(args, "已领取，开始实现。")
        set_status(args, raw, "status:in-progress")
    return args.number, "status:in-progress"


def set_draft(args, raw, draft):
    if raw.get("draft") is draft:
        return
    mutation = "convertPullRequestToDraft" if draft else "markPullRequestReadyForReview"
    input_type = "ConvertPullRequestToDraftInput" if draft else "MarkPullRequestReadyForReviewInput"
    answer = api(args.role, "POST", "graphql", {
        "query": f"mutation($input:{input_type}!){{{mutation}(input:$input){{pullRequest{{isDraft headRefOid}}}}}}",
        "variables": {"input": {"pullRequestId": raw["node_id"]}},
    })
    result = (((answer or {}).get("data") or {}).get(mutation) or {}).get("pullRequest") or {}
    require(result.get("isDraft") is draft, "GitHub did not confirm the draft change; check the PR and try again")
    head = raw["head"]
    expected = head["sha"] if isinstance(head, dict) else head
    require(result.get("headRefOid") == expected, "the PR head changed during the draft change")


def open_pull(args):
    body = args.text if args.number is None else f"Closes #{args.number}\n\n{args.text}"
    if args.role == "implementer":
        item(args, "issue", "status:in-progress")
    else:
        for number in dict.fromkeys(closed_issues(body)):
            statuses = status_labels(item(args, "issue", number=number))
            require("status:in-progress" not in statuses,
                    f"#{number} was already claimed by the implementer; coordinate with the implementer or open for different work")
            require("status:ready" not in statuses,
                    f"#{number} is ready for the implementer; use lead take-back {number} before opening this PR")
    branch = git("branch", "--show-current")
    require(branch, "switch to a feature branch; HEAD is detached")
    owner = REPO.split("/")[0]
    existing = api(args.role, "GET", f"repos/{REPO}/pulls?state=open&head={owner}:{quote(branch)}&per_page=100")
    for raw in existing:
        statuses = status_labels(raw)
        same_work = (raw["title"] == args.title and raw["body"] == body if args.number is None
                     else args.number in closed_issues(raw["body"]))
        require(raw["user"]["login"] == login(args.role) and same_work,
                f"{branch} already has pull request #{raw['number']}")
        if args.role == "lead" or args.release_timeout:
            require(raw["base"]["ref"] == args.base, "the PR targets a different base branch")
        # An unlabeled pull request remains after an interrupted open.
        if args.release_timeout and statuses == ["status:review"] and raw["head"]["sha"] == git("rev-parse", "HEAD"):
            set_draft(args, raw, True)
            return raw["number"], "status:review"
        require(not statuses, f"{branch} already has pull request #{raw['number']}")
        if args.release_timeout:
            set_draft(args, raw, True)
    push(args, args.base)
    fields = {"title": args.title, "head": branch, "base": args.base, "body": body}
    if args.release_timeout:
        fields["draft"] = True
    raw = existing[0] if existing else api(args.role, "POST", f"repos/{REPO}/pulls", fields)
    set_status(args, raw, "status:review")
    return raw["number"], "status:review"


def submit(args):
    statuses = ("status:changes", "status:review") if args.release_timeout else ("status:changes",)
    raw = pull(args, *statuses)
    require(raw["user"]["login"] == login(args.role), f"#{args.number} was not opened by {login(args.role)}")
    require(git("branch", "--show-current") == raw["branch"], f"switch to {raw['branch']}, the branch of #{args.number}")
    if args.release_timeout:
        if raw["status"] == "status:review":
            require(raw["head"] == git("rev-parse", "HEAD"), "the PR is under review; wait for a return before pushing")
            set_draft(args, raw, True)
            return args.number, "status:review"
        set_draft(args, raw, True)
    _, head = push(args)
    comment(args, f"头提交：{head}\n\n{args.text}")
    set_status(args, {**raw, "head": head}, "status:review")
    return args.number, "status:review"


def review(args):
    raw = pull(args, "status:review")
    require(raw["user"]["login"] != login(args.role), "a reviewer cannot review its own pull request")
    require(not args.release_timeout or raw["draft"], "the PR must be a draft during review; ask the lead to return it")
    require(raw["head"] == args.head, f"the head is now {raw['head']}; review that commit")
    event = "APPROVE" if args.action == "approve" else "REQUEST_CHANGES"
    body = {"event": event, "commit_id": args.head, "body": handoff_text(args.text)}
    if args.inline is not None:
        body["comments"] = [{**row, "body": handoff_text(row["body"])} for row in args.inline]
    status = f"{event}; the lead continues"
    entry = publish(args, f"repos/{REPO}/pulls/{args.number}/reviews", body, final=(status,))
    return posted_result(args, status, entry)


def send_back(args):
    statuses = ("status:review", "status:approved")
    if args.release_timeout:
        statuses += ("status:changes",)
    raw = pull(args, *statuses)
    if args.release_timeout:
        set_draft(args, raw, True)
        if raw["status"] == "status:changes":
            return args.number, "status:changes"
    comment(args, args.text)
    set_status(args, raw, "status:changes")
    return args.number, "status:changes"


def timeline_for(args):
    return api(args.role, "GET", f"repos/{REPO}/issues/{args.number}/timeline?per_page=100")


def require_update_branch(args, raw):
    default = api(args.role, "GET", f"repos/{REPO}")["default_branch"]
    require((raw["head_repo"] or "").casefold() == REPO.casefold(), "the PR branch must belong to this repository")
    require(raw["branch"] and raw["branch"] not in {raw["base"], default}, "the PR must use a feature branch")


def target_head(args, base):
    # The PR's base SHA can still point at an older commit after the branch advances.
    ref = api(args.role, "GET", f"repos/{REPO}/git/ref/heads/{quote(base, safe='')}")
    head = (ref.get("object") or {}).get("sha")
    require(ref.get("ref") == f"refs/heads/{base}" and isinstance(head, str) and COMMIT_SHA.fullmatch(head),
            f"GitHub did not report the current commit of {base}")
    return head


def authorized_update(args, raw):
    for event in reversed(timeline_for(args)):
        if event.get("event") == "reopened":
            break
        if event.get("event") == "labeled" and event["label"]["name"] in {"status:review", "status:approved"}:
            break
        if event.get("event") != "commented" or (event.get("user") or {}).get("login") != login("lead"):
            continue
        body = (event.get("body") or "").strip()
        if not body.endswith(HANDOFF_MARKER):
            continue
        marker = next((line for line in body.splitlines() if line.startswith(UPDATE_REQUEST) and line.endswith(" -->")), "")
        if marker:
            request = json.loads(marker[len(UPDATE_REQUEST):-4])
            if (isinstance(request, dict) and (request.get("base"), request.get("branch")) == (raw["base"], raw["branch"])
                    and all(isinstance(request.get(field), str) and COMMIT_SHA.fullmatch(request[field])
                            for field in ("head", "old_base"))):
                approval = request.get("approval")
                require(approval is None or (type(approval) is int and approval > 0),
                        "the update request has an invalid prior approval ID")
                return request
        break
    raise Refused("no active update authorization from the lead for this PR")


def request_update(args):
    raw = pull(args, "status:review", "status:approved", "status:changes")
    require_update_branch(args, raw)
    require(args.head == raw["head"], f"the head is now {raw['head']}; verify the current head before requesting an update")
    if raw["status"] == "status:changes":
        require(authorized_update(args, raw)["head"] == args.head, "the authorized head has changed")
        return args.number, "status:changes"
    approval = require_approval(args, raw)
    base_head = target_head(args, raw["base"])
    comparison = api(args.role, "GET", f"repos/{REPO}/compare/{base_head}...{raw['head']}")
    require(comparison["behind_by"] > 0, f"the PR already contains {raw['base']}")
    old_base = comparison["merge_base_commit"]["sha"]
    require(COMMIT_SHA.fullmatch(old_base), "GitHub did not report the common ancestor")
    request = {"head": raw["head"], "old_base": old_base, "base": raw["base"], "branch": raw["branch"],
               "approval": approval}
    if args.release_timeout:
        set_draft(args, raw, True)
    comment(args, f"请将已审核的提交 `{raw['head']}` 同步到目标分支 `{raw['base']}`，并用 `submit-update` 送审。"
            f"\n\n{UPDATE_REQUEST}{json.dumps(request, separators=(',', ':'))} -->")
    set_status(args, raw, "status:changes")
    return args.number, "status:changes"


def submit_update(args):
    raw = pull(args, "status:changes")
    require_update_branch(args, raw)
    require(raw["user"]["login"] == login(args.role), f"#{args.number} was not opened by {login(args.role)}")
    request = authorized_update(args, raw)
    branch = git("branch", "--show-current")
    require(branch == raw["branch"], f"finish the rebase on feature branch {raw['branch']} before submitting")
    head = git("rev-parse", "HEAD")
    before, old_base = request["head"], request["old_base"]
    require(raw["head"] in {before, head}, "the remote branch advanced; inspect the new commits and ask the lead to review again")
    require(head != before, "rebase the approved head before submitting the update")
    base_head = target_head(args, raw["base"])
    require(git("--no-replace-objects", "merge-base", base_head, head) == base_head,
            f"fetch and rebase onto the current {raw['base']}")
    diff = ("--no-replace-objects", "diff-tree", "--no-commit-id", "--raw", "--no-abbrev", "--no-renames", "-r", "-z")
    old_changes = git(*diff, old_base, before, "--", binary=True)
    new_changes = git(*diff, base_head, head, "--", binary=True)
    if old_changes == new_changes:
        result = "差异一致，审核者复核依据后确认新提交。"
    else:
        result = (f"差异变化，先用 `git --no-replace-objects range-diff {old_base}..{before} {base_head}..{head}` "
                  "比较两组补丁，再按审核者指南确定复核范围。")
    if args.release_timeout:
        set_draft(args, raw, True)
    if raw["head"] == before:
        push(args, raw["base"], update=(branch, head, before))
    current = pull(args, "status:changes")
    require((current["head"], current["base"], current["branch"]) == (head, raw["base"], branch),
            "the PR changed during the update; check the new head and target branch")
    approval = request.get("approval")
    previous_review = (f"\n- [原批准](https://github.com/{REPO}/pull/{args.number}#pullrequestreview-{approval})"
                       if approval else "")
    comment(args, f"目标分支同步送审。{result}\n\n"
            f"- 原头提交 `{before}`，比较基准 `{old_base}`\n"
            f"- 新头提交 `{head}`，比较基准 `{base_head}`{previous_review}\n\n{args.text}")
    set_status(args, current, "status:review")
    return args.number, "status:review"


def release(args):
    statuses = ("status:review", "status:approved") if args.release_timeout else ("status:review",)
    raw = pull(args, *statuses)
    timeline = timeline_for(args)
    if args.release_timeout:
        if raw["status"] == "status:approved" and not raw["draft"]:
            require(draft_release.released(timeline, login("lead"), raw["head"], raw["base"]) is not None,
                    "no release recorded for the current head; return the PR before releasing it again")
            return args.number, "status:approved"
        require(raw["draft"], "the PR is already ready; return it to draft before releasing")
        cycle = draft_release.review_round(timeline)
        require(cycle is not None, "GitHub has not reported the review label yet; retry")
    approval = require_approval(args, raw, timeline=timeline)
    # The approval confirms the reviewer's own threads. Threads of other people stay open.
    for thread, by_reviewer, _ in open_threads(args):
        if by_reviewer:
            api(args.role, "POST", "graphql", {"variables": {"id": thread}, "query":
                "mutation($id:ID!){resolveReviewThread(input:{threadId:$id}){thread{isResolved}}}"})
    if args.release_timeout:
        prepared = draft_release.preparation(timeline, login("lead"), raw["head"], raw["base"])
        if prepared is None or any(entry.get("event") == "reviewed" and entry.get("id") == approval
                                   for entry in timeline[prepared[0] + 1:]):
            read = draft_release.reader(REPO, args.role)
            checks = draft_release.commit_checks(read, raw["head"])
            comment(args, draft_release.release_comment(raw["head"], raw["base"], cycle, checks))
    if raw["status"] != "status:approved":
        set_status(args, raw, "status:approved", finish=not args.release_timeout)
    if args.release_timeout:
        current = pull(args, "status:approved")
        require((current["head"], current["base"]) == (raw["head"], raw["base"]),
                "the PR changed while it was being released; return it for review")
        set_draft(args, current, False)
    return args.number, "status:approved"


def require_checks(args, head):
    runs = json.loads(run(args.role, ["gh", "api", f"repos/{REPO}/commits/{head}/check-runs?per_page=100",
                                      "--paginate", "--slurp"]))
    failed = [check["name"] for page in runs for check in page["check_runs"] if check["conclusion"] not in PASSED]
    status = api(args.role, "GET", f"repos/{REPO}/commits/{head}/status")
    if status["total_count"] and status["state"] != "success":
        failed.append(f"commit status {status['state']}")
    require(not failed, f"checks have not passed: {', '.join(failed)}")


def merge(args):
    detail = api(args.role, "GET", f"repos/{REPO}/pulls/{args.number}")
    if detail["merged"]:
        # The label goes last, so it marks a merge whose cleanup was interrupted.
        require(any(label["name"] == "status:approved" for label in detail["labels"]),
                f"#{args.number} is already merged and cleaned up")
    else:
        raw = pull(args, "status:approved")
        timeline = timeline_for(args)
        require_approval(args, raw, timeline=timeline)
        blocking = [url for _, _, url in open_threads(args, merging=raw)]
        require(not blocking, f"unresolved review threads: {', '.join(blocking)}")
        if args.release_timeout:
            require(not raw["draft"], "the PR is still a draft; release it before merging")
            gate = draft_release.inspect_release(raw, timeline, login("lead"),
                                                 draft_release.reader(REPO, args.role), time.time(), args.release_timeout)
            details = sorted({name for field in ("missing", "running", "failed") for name in gate.get(field, [])})
            suffix = f" ({', '.join(details)})" if details else ""
            older = ", ".join(f"{entry['name']} [{entry['id']}, {entry['state']}]"
                              for entry in gate.get("blocked_before_release", []))
            if older:
                suffix += f". Blocking checks from before release: {older}"
            require(gate["state"] == "passed", f"release checks have not passed: {gate['state']}{suffix}")
        else:
            require_checks(args, raw["head"])
        merged = api(args.role, "PUT", f"repos/{REPO}/pulls/{args.number}/merge", {
            "merge_method": "squash", "sha": raw["head"], "commit_message": args.text,
            "commit_title": f"{raw['title']} (#{args.number})"})
        require(not args.release_timeout or (merged or {}).get("merged") is True, "GitHub did not merge the PR")
    for number in dict.fromkeys(closed_issues(detail["body"])):
        issue = api(args.role, "GET", f"repos/{REPO}/issues/{number}")
        if status_labels(issue):
            set_status(args, issue, None, finish=False)
        if issue["state"] == "open":
            comment(args, f"已由 #{args.number} 完成，合并到 `{detail['base']['ref']}`。", number)
            api(args.role, "PATCH", f"repos/{REPO}/issues/{number}", {"state": "closed", "state_reason": "completed"})
    head = detail["head"]
    head_repository = (head["repo"] or {}).get("full_name")
    if isinstance(head_repository, str) and head_repository.casefold() == REPO:
        # Leave a branch that moved on after the merge.
        branches = api(args.role, "GET", f"repos/{REPO}/git/matching-refs/heads/{quote(head['ref'])}")
        if any(ref["ref"] == f"refs/heads/{head['ref']}" and ref["object"]["sha"] == head["sha"] for ref in branches):
            api(args.role, "DELETE", f"repos/{REPO}/git/refs/heads/{quote(head['ref'])}")
    set_status(args, {**detail, "state": "closed"}, None, result="merged")
    return args.number, "merged"


def add_comment(args):
    raw = item(args, None)
    require(args.role != "reviewer" or raw["kind"] == "pull", "the reviewer comments on pull requests only")
    comment(args, args.text, notify=True, final=(raw["status"],))
    return args.number, raw["status"]


def block(args):
    raw = item(args, None)
    require(raw["status"] not in {None, "status:blocked"}, f"#{args.number} has {raw['status'] or 'no status label'}")
    comment(args, f"受阻，原状态 `{raw['status']}`。\n\n{args.text}")
    set_status(args, raw, "status:blocked")
    return args.number, "status:blocked"


def unblock(args):
    raw = item(args, None, "status:blocked")
    allowed = {"issue": {"ready", "in-progress"}, "pull": {"review", "changes"}}[raw["kind"]]
    require(args.to in allowed, f"--to must be {' or '.join(sorted(allowed))} for #{args.number}")
    if raw["kind"] == "issue":
        require_issue_slot(args)
    elif args.release_timeout:
        set_draft(args, pull(args, "status:blocked"), True)
    comment(args, args.text)
    set_status(args, raw, f"status:{args.to}")
    return args.number, f"status:{args.to}"


def cancel(args):
    raw = item(args, None, allow_closed=True)
    reason = f"撤回原因\n\n{args.text}"
    changes = {"state": "closed"}
    path = f"repos/{REPO}/issues/{args.number}"
    pull_request = raw["kind"] == "pull"
    if pull_request:
        path = f"repos/{REPO}/pulls/{args.number}"
        require(api(args.role, "GET", path).get("merged") is False, f"#{args.number} is already merged")
    else:
        require(raw["state"] == "open" or raw.get("state_reason") == "not_planned",
                f"#{args.number} is already closed as {raw.get('state_reason') or 'completed'}")
        changes["state_reason"] = "not_planned"
    if raw["state"] == "open" or awaiting_stop(raw):
        comments = api(args.role, "GET", f"repos/{REPO}/issues/{args.number}/comments?per_page=100")
        latest = comments[-1] if comments else {}
        if ((latest.get("user") or {}).get("login") != login(args.role)
                or without_marker(latest.get("body")) not in {reason, handoff_text(reason)}):
            comment(args, reason)
    if raw["state"] == "open":
        closed = api(args.role, "PATCH", path, changes)
        require(not pull_request or closed.get("merged") is False, f"#{args.number} is already merged")
        raw["labels"] = closed["labels"]
        raw["state"] = "closed"
    statuses = status_labels(raw)
    keep = withdrawal_label(raw)
    if keep not in statuses:
        keep = None
    if statuses != ([keep] if keep else []):
        set_status(args, raw, keep, result="closed")
    return args.number, "closed"


def stop(args):
    raw = item(args, None, allow_closed=True)
    pending = awaiting_stop(raw)
    if pending and raw["kind"] == "pull":
        detail = api(args.role, "GET", f"repos/{REPO}/pulls/{args.number}")
        pending = detail["state"] == "closed" and detail.get("merged") is False
    require(pending, f"#{args.number} is not awaiting acknowledgment of a withdrawal")
    if args.text is not None:
        note = f"停止确认\n\n{args.text}"
        comments = api(args.role, "GET", f"repos/{REPO}/issues/{args.number}/comments?per_page=100")
        closed_at = raw.get("closed_at") or ""
        account = login(args.role)
        posted = any(without_marker(entry.get("body")) == handoff_text(note)
                     and (entry.get("user") or {}).get("login") == account
                     and (entry.get("created_at") or "") >= closed_at for entry in comments)
        if not posted:
            comment(args, note)
    set_status(args, raw, None, result="stopped")
    return args.number, "stopped"


def state_path(args):
    return (Path.home() / ".local/state/agent-control" / REPO / f"{args.role}.sqlite3").resolve()


BODY = ("--body-file", {"required": True, "metavar": "FILE", "help": "Markdown text, or - for standard input"})
TITLE = ("--title", {"required": True})
HEAD = ("--head", {"required": True, "metavar": "SHA", "help": "the full commit that was reviewed"})
COMMENTS = ("--comments", {"metavar": "FILE", "help": "JSON list of {path, line, body} inline comments"})
ACTIONS = {
    "inspect": (("lead", "implementer", "reviewer"), inspect, "read an Issue or pull request and its discussion", ()),
    "state-path": (("lead", "implementer", "reviewer"), state_path, "show the role's usual state file", ()),
    "create": (("lead",), create, "record an Issue in the queue", (TITLE, BODY)),
    "queue": (("lead",), issue_queue, "list open and queued Issues in number order", ()),
    "take-back": (("lead",), take_back, "return an unclaimed Issue to the queue", ()),
    "ready": (("lead",), ready, "make an existing Issue ready to claim", ()),
    "claim": (("implementer",), claim, "claim a ready Issue, or confirm an earlier claim", ()),
    "open": (("lead", "implementer"), open_pull, "push the current branch and open a pull request",
             (("--base", {"required": True, "metavar": "BRANCH", "help": "target branch for the pull request"}), TITLE, BODY)),
    "submit": (("lead", "implementer"), submit, "push the revision of a returned pull request and ask for review", (BODY,)),
    "submit-update": (("lead", "implementer"), submit_update,
                      "push a rebased branch for an authorized target update", (BODY,)),
    "approve": (("reviewer",), review, "approve the reviewed commit", (HEAD, BODY)),
    "request-changes": (("reviewer",), review, "ask for changes to the reviewed commit", (HEAD, BODY, COMMENTS)),
    "comment": (("lead", "implementer", "reviewer"), add_comment,
                "comment on an open item without changing its status", (BODY,)),
    "return": (("lead",), send_back, "return a pull request to its author", (BODY,)),
    "request-update": (("lead",), request_update, "ask to rebase an approved PR onto the target branch", (HEAD,)),
    "release": (("lead",), release, "release an approved pull request for merging", ()),
    "merge": (("lead",), merge, "merge a released pull request and clean up", (BODY,)),
    "block": (("lead", "implementer"), block, "mark an item as blocked", (BODY,)),
    "unblock": (("lead",), unblock, "resume a blocked item",
                (("--to", {"required": True, "choices": ("ready", "in-progress", "review", "changes")}), BODY)),
    "cancel": (("lead",), cancel, "withdraw an Issue or pull request and record why", (BODY,)),
    "stop": (("implementer",), stop, "acknowledge a withdrawn Issue or pull request",
             ((BODY[0], {**BODY[1], "required": False}),)),
}


def parse(arguments):
    listing = "\n".join(f"  {'all' if len(roles) == 3 else '/'.join(roles):17} {name:16} {text}" for name, (roles, _, text, _) in ACTIONS.items())
    parser = argparse.ArgumentParser(prog="agent-control apps run github act", epilog=f"actions:\n{listing}",
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("role", choices=("lead", "implementer", "reviewer"))
    actions = parser.add_subparsers(dest="action", required=True, metavar="ACTION")
    for name, (_, _, text, options) in ACTIONS.items():
        action = actions.add_parser(name, description=text)
        if name == "open":
            action.add_argument("number", type=int, nargs="?", help="Issue number (required for the implementer)")
        elif name not in {"create", "state-path", "queue"}:
            action.add_argument("number", type=int, help="Issue or pull request")
        action.add_argument("--repo", metavar="OWNER/REPO", help="verify the checkout against the repository in the notice")
        for flag, settings in options:
            action.add_argument(flag, **settings)
    args = parser.parse_args(arguments)
    roles = ACTIONS[args.action][0]
    if args.role not in roles:
        parser.error(f"{args.action} is done by the {' or '.join(roles)}, not the {args.role}")
    if args.role == "implementer" and args.action == "open" and args.number is None:
        parser.error("implementer open requires the number of the claimed Issue")
    return args


def perform(args):
    action = ACTIONS[args.action][1]
    if args.action in {"inspect", "queue", "state-path"}:
        return action(args)
    body = getattr(args, "body_file", None)
    args.text = read_text(body) if body is not None else None
    args.inline = None
    if comments := getattr(args, "comments", None):
        args.inline = json.loads(input_file(comments).read_text(encoding="utf-8"))
        require(isinstance(args.inline, list) and all(isinstance(row, dict) and isinstance(row.get("body"), str)
                                                     for row in args.inline),
                "--comments must contain objects with body text")
    signature = {name: value for name, value in vars(args).items() if name not in {"body_file", "comments", "repo"}}
    signature["app"] = login(args.role)
    if args.action in {"open", "submit", "submit-update"}:
        signature["checkout"] = (git("branch", "--show-current"), git("rev-parse", "HEAD"))
    with action_attempt(state_path(args), signature) as attempt:
        args.attempt = attempt
        if attempt.resuming and retry_scope(args) != attempt.record.get("scope"):
            attempt.restart()
        result = confirmed_result(args) or action(args)
        attempt.finish()
        return result


def main(arguments=None, *, release_timeout=None):
    args = parse(arguments)
    args.release_timeout = release_timeout
    try:
        verify_checkout(Path.cwd())
        if args.repo is not None and args.repo.casefold() != REPO:
            raise Refused(f"--repo names {args.repo}, but this checkout is {REPO}; run from the checkout named in the notice")
        print(f"GitHub repository: {REPO} ({args.role})", file=sys.stderr, flush=True)
        result = perform(args)
    except (OSError, Refused, RuntimeError, ValueError, subprocess.SubprocessError) as error:
        print(f"act: {args.action} stopped: {error}", file=sys.stderr)
        return 1
    if args.action in {"inspect", "queue"}:
        print(json.dumps(result, ensure_ascii=False))
        return 0
    if args.action == "state-path":
        print(result)
        return 0
    number, status, *details = result
    # GitHub redirects between both forms when a comment, block or unblock was on the other kind.
    on_issue = args.action in {"create", "ready", "take-back", "claim", "comment", "block", "unblock", "cancel", "stop"}
    payload = {"action": args.action, "number": number, "status": status,
               "url": f"https://github.com/{REPO}/{'issues' if on_issue else 'pull'}/{number}"}
    if details:
        payload.update(details[0])
    print(json.dumps(payload))
    return 0
