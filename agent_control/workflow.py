"""Parse the small Markdown workflow format; application logic lives in Python."""

from dataclasses import dataclass
from difflib import get_close_matches
import json
from pathlib import Path
import os
import re
import runpy
import sys
from typing import Optional

from .api import Controller, name


SETTINGS = {
    "条件": "condition", "完成": "track", "依赖": "needs", "触发": "on",
    "技能": "refs", "组": "group", "提醒": "reminder", "上报": "report_to",
    "只通知": "notify_only", "编号": "id",
}
REFERENCE = re.compile(r"@[^#\s]+#[^#\r\n]+")
ATX_HEADING = re.compile(r" {0,3}(#{1,6})(?:[ \t]+(.*))?")
SETEXT_UNDERLINE = re.compile(r" {0,3}(=+|-+)[ \t]*")
FENCE = re.compile(r" {0,3}(`{3,}|~{3,})(.*)")
CAPACITY = re.compile(r"\s*([\w.-]+)\s*[:：]\s*(-?\d+)\s*")
LEGACY_CAPACITY = re.compile(r"\s*-\s+(?:capacity|组名额)\s*[:：]\s*([\w.-]+)\s*=\s*(-?\d+)\s*")
REMINDER = re.compile(
    r"(\d+)\s*(秒|分钟|小时|[smh])\s*[,，]\s*(?:最多\s*)?(\d+)\s*(?:次)?"
    r"(?:\s*[,，]\s*然后上报)?"
)


@dataclass(frozen=True)
class EventRoute:
    source: str
    event: str
    done: Optional[str]
    entry: str


@dataclass(frozen=True)
class Step:
    id: str
    title: str
    condition: Optional[str]
    track: Optional[str]
    needs: tuple
    on: tuple
    refs: tuple
    group: Optional[str]
    reminder: int
    attempts: int
    report_to: Optional[str]
    notify_only: bool
    instruction: str
    reference: str
    routes: tuple = ()


@dataclass(frozen=True)
class Workflow:
    steps: tuple
    groups: dict
    known_events: frozenset = frozenset()


@dataclass(frozen=True)
class Application:
    root: Path
    controller: Controller
    workflow: Workflow
    script: Optional[Path] = None
    command: tuple = ()
    deployment: Optional[dict] = None


def split_values(value):
    return tuple(item.strip() for item in re.split("[,，]", value) if item.strip())


def read_step(title, settings, body, controller, groups, filename, routes):
    if "id" not in settings:
        raise ValueError("explicit step id (编号) is required")
    condition = settings.get("condition")
    if routes and (condition or "track" in settings):
        raise ValueError(f"{routes[0].entry}: mapped step also has a condition or tracking callback")
    if not routes:
        if condition is None and controller.event_table is not None:
            raise ValueError("step requires an event table entry or condition")
        if condition not in controller.conditions:
            raise ValueError(f"unknown condition: {condition!r}{suggest(condition, controller.conditions)}")
    mode = settings.get("notify_only", "false")
    if mode not in {"false", "true", "否", "是"}:
        raise ValueError("notify_only must be true or false")
    notify_only = mode in {"true", "是"}
    track = settings.get("track")
    if not routes and not notify_only and track not in controller.tracking:
        raise ValueError(f"unknown tracking callback: {track!r}")
    if notify_only and (track or "reminder" in settings or "report_to" in settings):
        raise ValueError("notify_only steps use only the first notification")
    needs = split_values(settings.get("needs", ""))
    if not needs:
        example = next(iter(controller.sources), "<source>")
        raise ValueError(f"missing step dependencies; register the required sources and add '- 依赖: {example}' "
                         "(or '- needs: ...')")
    for route in routes:
        if route.source not in needs:
            raise ValueError(f"{route.entry}: source {route.source!r} is not in the step's dependencies "
                             f"({', '.join(needs)}); correct the source name or update the dependencies")
    unknown = set(needs) - controller.sources.keys()
    if unknown:
        raise ValueError(f"unknown sources: {', '.join(sorted(unknown))}")
    references = settings.get("refs", "").rstrip(",， \t")
    refs = tuple(ref.strip() for ref in re.split(r"[,，]\s*(?=@)", references) if ref.strip())
    if any(not REFERENCE.fullmatch(ref) for ref in refs):
        raise ValueError("references must use @file#section")
    group = settings.get("group")
    if group and group not in groups:
        raise ValueError(f"unknown concurrency group: {group}")
    interval = attempts = 0
    report_to = settings.get("report_to")
    if report_to:
        name(report_to)
    if reminder := settings.get("reminder"):
        match = REMINDER.fullmatch(reminder)
        if not match or int(match[1]) == 0:
            raise ValueError("reminder must use a positive duration and a count, for example 10m, 2")
        interval = int(match[1]) * {"秒": 1, "s": 1, "分钟": 60, "m": 60, "小时": 3600, "h": 3600}[match[2]]
        attempts = int(match[3])
        if "然后上报" in reminder and not report_to:
            report_to = controller.role
    if report_to and not interval:
        raise ValueError("report_to requires a reminder interval")
    return Step(settings["id"], title, condition, track, needs,
                split_values(settings.get("on", "")), refs, group, interval, attempts,
                report_to, notify_only, "\n".join(body).strip(), f"@{filename}#{title}", tuple(routes))


def title_key(title):
    return " ".join(title.split()).casefold()


def markdown_lines(lines):
    fence = ""
    for number, line in enumerate(lines, 1):
        marker = FENCE.fullmatch(line)
        outside = not fence and marker is None
        if fence:
            if marker and marker[1].startswith(fence) and not marker[2].strip():
                fence = ""
        elif marker:
            fence = marker[1]
        yield number, line, outside


def atx_title(match):
    return re.sub(r"[ \t]+#+[ \t]*$", "", match[2] or "").strip()


def markdown_headings(lines):
    previous = None
    for number, line, outside in markdown_lines(lines):
        if not outside or not line.strip():
            previous = None
        elif match := ATX_HEADING.fullmatch(line):
            yield number, atx_title(match)
            previous = None
        elif SETEXT_UNDERLINE.fullmatch(line):
            if previous:
                yield previous
            previous = None
        else:
            previous = (number, line.strip()) if line == line.lstrip() else None


def workflow_sections(lines):
    sections = []
    preamble = []
    for number, line, outside in markdown_lines(lines):
        match = ATX_HEADING.fullmatch(line) if outside else None
        if match and match[1] == "##":
            sections.append((number, atx_title(match), []))
        elif sections:
            sections[-1][2].append(line)
        elif outside:
            preamble.append((number, line))
    return sections, preamble


def suggest(value, choices):
    matches = get_close_matches(value, choices, n=3) if isinstance(value, str) else []
    return f"; did you mean {', '.join(matches)}?" if matches else ""


def read_prompt_refs(root, filename):
    if not isinstance(filename, str) or Path(filename).name != filename or not REFERENCE.fullmatch(f"@{filename}#Prompt"):
        raise ValueError("prompt_file must name a Markdown file alongside the workflow")
    path = root / filename
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError as error:
        raise ValueError(f"{path}: cannot read prompts; restore the prompt file: {error}") from error
    sections, _ = workflow_sections(lines)
    if not sections:
        raise ValueError(f"{path}: add a level-two heading with text for each prompt")
    references = {}
    for line, title, body in sections:
        reference = f"@{filename}#{title}"
        if not title or not REFERENCE.fullmatch(reference):
            raise ValueError(f"{path}:{line}: use a nonempty prompt title without '#'")
        if not any(text.strip() for text in body):
            raise ValueError(f"{path}:{line}: empty prompt {title!r}; add its instructions")
        key = title_key(title)
        if key in references:
            raise ValueError(f"{path}:{line}: duplicate prompt heading {reference}; use a distinct title")
        references[key] = reference
    return tuple(references.values())


class ObjectPairs(list):
    """Distinguish a JSON object with its original keys from a JSON array."""


def unique_json_keys(value, path, parent=()):
    if not isinstance(value, ObjectPairs):
        if isinstance(value, list):
            return [unique_json_keys(item, path, (*parent, f"[{index}]")) for index, item in enumerate(value, 1)]
        return value
    result = {}
    for key, item in value:
        entry = (*parent, key)
        if key in result:
            raise ValueError(f"{path}: {'.'.join(entry)}: duplicate key {key!r}; keep one entry")
        result[key] = unique_json_keys(item, path, entry)
    return result


def read_event_table(table_path, workflow_path, sections, controller):
    try:
        pairs = json.loads(table_path.read_text(encoding="utf-8"), object_pairs_hook=ObjectPairs)
    except json.JSONDecodeError as error:
        raise ValueError(f"{table_path}:{error.lineno}:{error.colno}: invalid JSON: {error.msg}") from error
    table = unique_json_keys(pairs, table_path)
    if not isinstance(table, dict):
        raise ValueError(f"{table_path}: expected an object keyed by source")
    headings = {workflow_path.name: [title for _, title, _ in sections]}
    routes = {}
    known_events = set()
    for source, entries in table.items():
        if not isinstance(entries, dict):
            raise ValueError(f"{table_path}: {source}: expected an object keyed by event")
        for event, value in entries.items():
            entry = f"{table_path}: {source}.{event}"
            if not event.strip():
                raise ValueError(f"{entry}: expected a nonempty event name")
            done = None
            if isinstance(value, dict):
                done = value.get("done")
                if set(value) != {"step", "done"} or not isinstance(done, str) or not done.strip() or done == event:
                    raise ValueError(f"{entry}: expected a step and a distinct, nonempty done event")
                value = value["step"]
            if not isinstance(value, str) or not REFERENCE.fullmatch(value):
                raise ValueError(f"{entry}: expected @workflow-file#step-title")
            filename, title = value[1:].split("#", 1)
            if filename not in headings:
                peer = workflow_path.parent / filename
                if (peer.name != filename or not peer.is_file()
                        or peer.resolve().parent != workflow_path.parent.resolve()):
                    choices = [file.name for file in workflow_path.parent.glob("*.md")]
                    raise ValueError(f"{entry}: {value}: unknown workflow file {filename!r}{suggest(filename, choices)}")
                peer_sections, _ = workflow_sections(peer.read_text(encoding="utf-8").splitlines())
                headings[filename] = [heading for _, heading, _ in peer_sections]
            matches = [heading for heading in headings[filename] if title_key(heading) == title_key(title)]
            if not matches:
                raise ValueError(f"{entry}: {value}: unknown step {title!r}{suggest(title, headings[filename])}")
            if len(matches) != 1:
                raise ValueError(f"{entry}: {value}: ambiguous step title in {filename}; use a unique title")
            title, = matches
            known_events.add((source, event))
            if done is not None:
                known_events.add((source, done))
            if filename != workflow_path.name:
                continue
            if source not in controller.sources:
                if done is None:
                    raise ValueError(f"{entry}: source {source!r} is not registered{suggest(source, controller.sources)}")
                try:
                    controller.source(source)
                except ValueError as error:
                    raise ValueError(f"{entry}: {error}") from error
            queried = controller.sources[source].collect is not None
            if queried != (done is None):
                expected = "a step reference" if queried else "a step and a done event"
                raise ValueError(f"{entry}: source {source!r} requires {expected}")
            if queried and controller.sources[source].status is None:
                raise ValueError(f"{entry}: query source {source!r} requires a status callback")
            routes.setdefault(title, []).append(EventRoute(source, event, done, entry))
    return routes, frozenset(known_events)


def parse_workflow(path, controller):
    if controller.prompt_file is not None:
        try:
            controller.prompt_refs = read_prompt_refs(path.parent, controller.prompt_file)
        except ValueError as error:
            raise ValueError(f"{path}: {error}") from error
    sections, preamble = workflow_sections(path.read_text(encoding="utf-8").splitlines())
    groups = {}
    for number, line in preamble:
        if match := CAPACITY.fullmatch(line) or LEGACY_CAPACITY.fullmatch(line):
            group = name(match[1])
            if group in groups or int(match[2]) < 1:
                raise ValueError(f"{path}:{number}: invalid capacity for {group}")
            groups[group] = int(match[2])
    if not sections:
        raise ValueError(f"{path}: expected at least one level-two workflow heading")
    routes = {}
    known_events = frozenset()
    if controller.event_table is not None:
        routes, known_events = read_event_table(path.parent / controller.event_table, path, sections, controller)
    steps = []
    for number, title, lines in sections:
        settings = {}
        index = 0
        try:
            while index < len(lines):
                line = lines[index]
                if not line.strip():
                    if settings:
                        break
                    index += 1
                    continue
                setting = re.fullmatch(r"-\s+([^:：]+)[:：]\s*(.*)", line)
                if not setting:
                    break
                key = SETTINGS.get(setting[1].strip(), setting[1].strip())
                if key not in SETTINGS.values():
                    raise ValueError(f"unknown setting: {setting[1]}")
                if key in settings:
                    raise ValueError(f"duplicate setting: {setting[1]}")
                if not setting[2].strip() and key != "needs":
                    raise ValueError(f"empty setting: {setting[1]}")
                settings[key] = setting[2].strip()
                index += 1
            step = read_step(title, settings, lines[index:], controller, groups, path.name, routes.get(title, ()))
            if any(previous.id == step.id for previous in steps):
                raise ValueError(f"duplicate step id: {step.id}")
        except ValueError as error:
            raise ValueError(f"{path}:{number}: {error}") from error
        steps.append(step)
    return Workflow(tuple(steps), groups, known_events)


def load_application(script, *, read_workflow=True):
    script = Path(script).resolve()
    os.chdir(script.parent)
    sys.path.insert(0, str(script.parent))
    definitions = runpy.run_path(str(script))
    controllers = {id(value): value for value in definitions.values() if isinstance(value, Controller)}
    if len(controllers) != 1:
        raise ValueError(f"{script}: register exactly one Controller")
    controller = next(iter(controllers.values()))
    workflow = parse_workflow(script.parent / controller.workflow, controller) if read_workflow else Workflow((), {})
    return Application(script.parent, controller, workflow, script)
