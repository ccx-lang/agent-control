"""Parse the small Markdown workflow format; application logic lives in Python."""

from dataclasses import dataclass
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
CAPACITY = re.compile(r"\s*([\w.-]+)\s*[:：]\s*(-?\d+)\s*")
LEGACY_CAPACITY = re.compile(r"\s*-\s+(?:capacity|组名额)\s*[:：]\s*([\w.-]+)\s*=\s*(-?\d+)\s*")
REMINDER = re.compile(
    r"(\d+)\s*(秒|分钟|小时|[smh])\s*[,，]\s*(?:最多\s*)?(\d+)\s*(?:次)?"
    r"(?:\s*[,，]\s*然后上报)?"
)


NOTICE_INSTRUCTION_LIMIT = 100


@dataclass(frozen=True)
class Step:
    id: str
    title: str
    condition: str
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


@dataclass(frozen=True)
class Workflow:
    steps: tuple
    groups: dict


@dataclass(frozen=True)
class Application:
    root: Path
    controller: Controller
    workflow: Workflow
    script: Optional[Path] = None


def split_values(value):
    return tuple(item.strip() for item in re.split("[,，]", value) if item.strip())


def read_step(title, settings, body, controller, groups):
    if "id" not in settings:
        raise ValueError("explicit step id (编号) is required")
    condition = settings.get("condition")
    if condition not in controller.conditions:
        raise ValueError(f"unknown condition: {condition!r}")
    mode = settings.get("notify_only", "false")
    if mode not in {"false", "true", "否", "是"}:
        raise ValueError("notify_only must be true or false")
    notify_only = mode in {"true", "是"}
    track = settings.get("track")
    if not notify_only and track not in controller.tracking:
        raise ValueError(f"unknown tracking callback: {track!r}")
    if notify_only and (track or "reminder" in settings or "report_to" in settings):
        raise ValueError("notify_only steps use only the first notification")
    needs = split_values(settings.get("needs", ""))
    if not needs:
        example = next(iter(controller.sources), "<source>")
        raise ValueError(f"missing step dependencies; register the required sources and add '- 依赖: {example}' "
                         "(or '- needs: ...')")
    unknown = set(needs) - controller.sources.keys()
    if unknown:
        raise ValueError(f"unknown sources: {', '.join(sorted(unknown))}")
    refs = split_values(settings.get("refs", ""))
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
                report_to, notify_only, "\n".join(body).strip())


def parse_workflow(path, controller):
    lines = path.read_text(encoding="utf-8").splitlines()
    groups = {}
    sections = []
    fenced = False
    for number, line in enumerate(lines, 1):
        if line.lstrip().startswith("```"):
            fenced = not fenced
        if line.startswith("## ") and not fenced:
            sections.append((number, line[3:].strip(), []))
        elif sections:
            sections[-1][2].append(line)
        elif not fenced and (match := CAPACITY.fullmatch(line) or LEGACY_CAPACITY.fullmatch(line)):
            group = name(match[1])
            if group in groups or int(match[2]) < 1:
                raise ValueError(f"{path}:{number}: invalid capacity for {group}")
            groups[group] = int(match[2])
    if not sections:
        raise ValueError(f"{path}: expected at least one level-two workflow heading")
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
            step = read_step(title, settings, lines[index:], controller, groups)
            if any(previous.id == step.id for previous in steps):
                raise ValueError(f"duplicate step id: {step.id}")
        except ValueError as error:
            raise ValueError(f"{path}:{number}: {error}") from error
        steps.append(step)
    return Workflow(tuple(steps), groups)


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
