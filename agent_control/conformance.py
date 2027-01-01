"""Run application fixtures through the production decision function offline."""

from copy import deepcopy
import json

from .api import Event, MISSING, SourceResult, json_text
from .engine import TERMINAL, decide, validated_message
from .runner import public_notice
from .store import event_fingerprint, source_record
from .workflow import ObjectPairs, unique_json_keys


VERSION = 1
FIELDS = {
    "suite": ("version", "cases"),
    "case": ("name", "moments"),
    "moment": ("at", "queries", "push", "expect"),
    "query": ("input", "error"),
    "expect": ("observations", "events", "tasks", "notices"),
    "observations": ("source", "item", "key", "event", "message"),
    "tasks": ("source", "step", "key", "state", "blocked", "reason", "message"),
    "notices": ("step", "key", "kind", "event", "message", "origin"),
}
REQUIREMENTS = {
    "lifecycle": "派发并结束映射事件",
    "step_lifecycle": "派发该步骤的待办并使它进入终态",
    "repeat": "重复输入且无新增通知",
    "query_failure": "查询失败后保留待办",
    "orphan_done": "无对应待办的完成事件不产生任务",
}


class FixtureFailure(ValueError):
    def __init__(self, field, detail, expected=MISSING, actual=MISSING):
        super().__init__(detail)
        self.report = {"field": field, "detail": detail}
        if expected is not MISSING:
            self.report["expected"] = expected
        if actual is not MISSING:
            self.report["actual"] = actual


def fields(value, shape, path):
    required = set(FIELDS[shape])
    optional = {"prompts"} if shape == "notices" else set()
    if not isinstance(value, dict):
        raise FixtureFailure(path, "填写 JSON 对象", sorted(required), value)
    for key in sorted(required - value.keys()):
        raise FixtureFailure(f"{path}.{key}", "补齐必填字段")
    for key in sorted(value.keys() - required - optional):
        raise FixtureFailure(f"{path}.{key}", "删除未知字段或修正字段名")


def array(value, path):
    if not isinstance(value, list):
        raise FixtureFailure(path, "填写数组，没有内容时填写 []", "array", value)
    return value


def compare(expected, actual, path):
    if isinstance(expected, list) and isinstance(actual, list) and len(expected) == len(actual):
        for number, (left, right) in enumerate(zip(expected, actual), 1):
            compare(left, right, f"{path}[{number}]")
    elif isinstance(expected, dict) and isinstance(actual, dict) and expected.keys() == actual.keys():
        for key in sorted(expected):
            compare(expected[key], actual[key], f"{path}.{key}")
    elif json_text(expected) != json_text(actual):
        raise FixtureFailure(path, "核对应用输出与本时刻的预期", expected, actual)


def task_view(task):
    return {"source": task.get("route_source"), "step": task["step"], "key": task["key"],
            "state": task["state"], "blocked": task["blocked"], "reason": task.get("detail", ""),
            "message": task.get("message")}


def notice_view(notice, task, controller):
    public = public_notice(notice, task, task["step_ref"], controller.role, notice_message=controller.notice_message)
    return {"step": public["step"], "key": task["key"], "kind": public.get("kind", "new"),
            "event": public.get("event"), "message": public.get("message"), "origin": public.get("origin"),
            **({"prompts": public["prompts"]} if "prompts" in public else {})}


def event_for(raw, controller, path):
    try:
        event = Event.parse(raw)
    except (TypeError, ValueError, RecursionError) as error:
        raise FixtureFailure(path, f"按事件协议修正事件：{error}") from error
    if event.source not in controller.sources:
        raise FixtureFailure(path + ".source", "使用已注册的来源", sorted(controller.sources), event.source)
    return event


class Simulation:
    def __init__(self, application):
        self.application = application
        self.controller = application.controller
        self.sources = {key: {"available": spec.collect is None} for key, spec in self.controller.sources.items()}
        self.pending = {}
        self.seen = {}
        self.wakeups = {}
        self.tasks = {}
        self.consumed = set()
        self.started = {}
        self.covered = set()
        self.previous_inputs = None
        self.last_time = -1
        self.routes = {(route.source, route.event): route for step in application.workflow.steps for route in step.routes}
        self.done_events = {(source, route.done) for (source, _), route in self.routes.items() if route.done is not None}
        self.mapped_sources = {source for source, _ in application.workflow.known_events}
        self.dependencies = {step.id: step.needs for step in application.workflow.steps}

    def query(self, source, query, at, path):
        fields(query, "query", path)
        spec = self.controller.sources.get(source)
        if spec is None or spec.collect is None:
            raise FixtureFailure(path, "使用已注册的查询来源")
        error = query["error"]
        if error is not None and (not isinstance(error, str) or not error.strip()):
            raise FixtureFailure(path + ".error", "填写预期查询错误或 null")
        if spec.fixture is None:
            raise FixtureFailure(path, "为查询来源注册离线 fixture 回调")
        try:
            result = spec.fixture(deepcopy(query["input"]), self.sources[source].get("cursor"), at)
        except Exception as failure:
            message = f"{type(failure).__name__}: {failure}"
            if error is None:
                raise FixtureFailure(path + ".input", f"修正离线输入或应用转换函数：{message}") from failure
            compare(error, message, path + ".error")
            self.sources[source] = source_record(self.sources[source], None, at, message)
            return []
        if error is not None:
            raise FixtureFailure(path + ".error", "输入应使查询失败；检查应用是否把失败报告为成功", error, None)
        if not isinstance(result, SourceResult):
            raise FixtureFailure(path + ".input", "应用转换函数必须返回 SourceResult")
        if not isinstance(result.events, (list, tuple)) or type(result.coalesce) is not bool:
            raise FixtureFailure(path + ".input", "SourceResult.events 应为事件数组，coalesce 应为布尔值")
        try:
            self.sources[source] = json.loads(json_text(source_record(self.sources[source], result, at)))
        except (TypeError, ValueError, RecursionError) as error:
            raise FixtureFailure(path + ".input", f"使查询快照和游标可序列化为 JSON：{error}") from error
        if result.coalesce and len(result.events) != 1:
            raise FixtureFailure(path + ".input", "可替换信号必须只有一条事件")
        events = []
        for number, event in enumerate(result.events, 1):
            location = f"{path}.events[{number}]"
            if not isinstance(event, Event) or event.source != source:
                raise FixtureFailure(location, "由应用返回本来源的 Event 对象")
            event = event_for(event.as_dict(), self.controller, location)
            events.append(event.as_dict())
            if result.coalesce:
                self.wakeups[source] = events[-1]
            else:
                self.receive(event, location)
        return events

    def receive(self, event, path):
        content = event.as_dict()
        digest = event_fingerprint(content)
        if event.key in self.seen and self.seen[event.key] != digest:
            raise FixtureFailure(path + ".id", "同一来源和事件 ID 的内容必须一致")
        if event.key not in self.seen:
            self.pending[event.key] = content
            self.seen[event.key] = digest

    def observations(self, at, path):
        result = []
        for source, record in sorted(self.sources.items()):
            spec = self.controller.sources[source]
            observed = record.get("observed_at", record.get("checked_at"))
            if spec.fresh_for is not None and observed is not None and at - observed > spec.fresh_for:
                record["available"] = False
            rows = record.get("snapshot")
            if not record["available"] or source not in self.mapped_sources or spec.collect is None:
                continue
            if not isinstance(rows, dict):
                raise FixtureFailure(f"{path}.{source}", "查询映射来源应返回按事项标识索引的快照")
            keys = set()
            for identity, row in sorted(rows.items()):
                location = f"{path}.{source}.{identity}"
                if not isinstance(row, dict):
                    raise FixtureFailure(location, "查询事项应为 JSON 对象")
                event = row.get("event")
                if event is None:
                    continue
                if not isinstance(event, str) or (source, event) not in self.application.workflow.known_events:
                    raise FixtureFailure(location + ".event", "为派发事件配置流程步骤，或修正应用返回的事件名", actual=event)
                key = row.get("key", identity)
                if not isinstance(key, str) or not key or key in keys:
                    raise FixtureFailure(location + ".key", "返回非空且在本来源唯一的任务键", actual=key)
                keys.add(key)
                try:
                    message = validated_message(row.get("message"), "message")
                except ValueError as error:
                    raise FixtureFailure(location + ".message", str(error)) from error
                result.append({"source": source, "item": identity, "key": key, "event": event, "message": message})
        return result

    def moment(self, moment, number):
        path = f"moments[{number}]"
        fields(moment, "moment", path)
        at = moment["at"]
        if type(at) not in (int, float) or not 0 <= at < float("inf") or at < self.last_time:
            raise FixtureFailure(path + ".at", "填写按顺序排列的非负有限秒数", actual=at)
        self.last_time = at
        queries, push, expected = moment["queries"], array(moment["push"], path + ".push"), moment["expect"]
        if not isinstance(queries, dict):
            raise FixtureFailure(path + ".queries", "填写按来源命名的对象，没有查询时填写 {}")
        fields(expected, "expect", path + ".expect")
        for group in FIELDS["expect"]:
            values = array(expected[group], f"{path}.expect.{group}")
            if group in FIELDS:
                for index, value in enumerate(values, 1):
                    fields(value, group, f"{path}.expect.{group}[{index}]")
        outputs = []
        for source, query in sorted(queries.items()):
            outputs.extend(self.query(source, query, at, f"{path}.queries.{source}"))
        pushed = []
        for index, raw in enumerate(push, 1):
            location = f"{path}.push[{index}]"
            event = event_for(raw, self.controller, location)
            if not self.controller.sources[event.source].accept_push:
                raise FixtureFailure(location + ".source", "此来源只接受查询生成的事件")
            if (self.controller.sources[event.source].collect is None and event.source in self.mapped_sources
                    and (event.source, event.type) not in self.application.workflow.known_events):
                raise FixtureFailure(location + ".type", "为推送事件配置步骤或完成事件，或修正事件名", actual=event.type)
            self.receive(event, location)
            pushed.append(event)
        observations = self.observations(at, path + ".queries")
        result = decide(self.application, {"now": at, "sources": self.sources, "events": list(self.pending.values()),
                                          "tasks": self.tasks, "consumed": sorted(self.consumed), "wakeups": self.wakeups})
        for step, reason in sorted(result.reasons.items()):
            if reason.startswith(("callback failed:", "skipped invalid events:")):
                raise FixtureFailure(f"{path}.steps.{step}", f"修正应用输出或测试事件：{reason}")
        actual = {"events": outputs, "observations": observations,
                  "tasks": sorted((task_view(task) for task in result.tasks.values()),
                                  key=lambda task: (task["source"] or "", task["step"], task["key"])),
                  "notices": [notice_view(notice, result.tasks[notice["task"]], self.controller)
                              for notice in result.notices]}
        for group in FIELDS["expect"]:
            compare(expected[group], actual[group], f"{path}.expect.{group}")
        self.record_coverage(result, queries, push, pushed)
        self.tasks = json.loads(json_text(result.tasks))
        self.consumed.update(result.consumed)
        for key in result.retired:
            self.pending.pop(key, None)
        return actual

    def record_coverage(self, result, queries, push, pushed):
        active = {ident: task for ident, task in self.tasks.items() if task["state"] not in TERMINAL}
        for ident in active:
            if ident not in result.tasks:
                raise FixtureFailure("tasks", "检查前的待办必须保留或进入终态", ident, None)
        repeated = (queries, push) == self.previous_inputs
        if repeated and self.tasks and not result.notices and self.tasks.keys() <= result.tasks.keys():
            self.covered.add(("repeat",))
        self.previous_inputs = queries, push
        for source, query in queries.items():
            if query["error"] is None:
                continue
            existing = [ident for ident, task in active.items() if source in self.dependencies[task["step"]]]
            if existing:
                if any(result.tasks[ident]["state"] in TERMINAL or not result.tasks[ident]["blocked"] for ident in existing):
                    raise FixtureFailure(f"tasks.{source}", "查询失败时保留并阻塞待办")
                self.covered.add(("query_failure", source))
        for notice in result.notices:
            if notice["kind"] == "new":
                previous = self.tasks.get(notice["task"])
                if previous and previous["activated"]:
                    raise FixtureFailure("notices", "已经派发过的任务不能重复产生首次通知", actual=notice["task"])
                task = result.tasks[notice["task"]]
                pair = task.get("route_source"), task.get("event")
                self.started[task["id"]] = task["step"], pair
        for ident, (step, pair) in self.started.items():
            if result.tasks[ident]["state"] in TERMINAL:
                self.covered.add(("step_lifecycle", step))
                if pair in self.routes:
                    self.covered.add(("lifecycle", *pair))
        for event in pushed:
            if (event.source, event.type) in self.done_events and not any(
                task.get("route_source") == event.source and task["key"] == event.data.get("key")
                for task in result.tasks.values()
            ):
                self.covered.add(("orphan_done", event.source))


def requirements(application):
    routes = [route for step in application.workflow.steps for route in step.routes]
    result = {("repeat",)}
    result.update(("step_lifecycle", step.id) for step in application.workflow.steps)
    result.update(("lifecycle", route.source, route.event) for route in routes)
    result.update(("orphan_done", route.source) for route in routes if route.done is not None)
    result.update(("query_failure", source)
                  for step in application.workflow.steps if not step.notify_only
                  for source in step.needs if application.controller.sources[source].collect is not None)
    return result


def run_suite(application, path):
    reports = []
    covered = set()
    try:
        pairs = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=ObjectPairs)
        suite = unique_json_keys(pairs, path)
        fields(suite, "suite", "suite")
        if type(suite["version"]) is not int or suite["version"] != VERSION:
            raise FixtureFailure("suite.version", "使用框架支持的测试数据版本", VERSION, suite["version"])
        cases = array(suite["cases"], "suite.cases")
        names = set()
        for index, case in enumerate(cases, 1):
            location = f"cases[{index}]"
            fields(case, "case", location)
            name = case["name"]
            if not isinstance(name, str) or not name.strip() or name in names:
                raise FixtureFailure(location + ".name", "填写唯一的非空用例名", actual=name)
            names.add(name)
            moments = array(case["moments"], location + ".moments")
            first = Simulation(application)
            second = Simulation(application)
            try:
                if not moments:
                    raise FixtureFailure("moments", "至少填写一个时刻")
                for number, moment in enumerate(moments, 1):
                    actual = first.moment(moment, number)
                    compare(actual, second.moment(moment, number), f"moments[{number}].repeatability")
            except FixtureFailure as error:
                reports.append({"case": name, "status": "failed", **error.report})
            else:
                reports.append({"case": name, "status": "passed"})
                covered.update(first.covered)
    except FixtureFailure as error:
        reports.append({"status": "failed", "file": str(path), **error.report})
    except (OSError, ValueError) as error:
        reports.append({"status": "failed", "file": str(path), "detail": str(error)})
    for requirement in sorted(requirements(application)):
        identifier, *target = requirement
        report = {"requirement": identifier, "target": target,
                  "status": "passed" if requirement in covered else "missing"}
        if requirement not in covered:
            report["detail"] = f"补充能验证此要求的用例：{REQUIREMENTS[identifier]}"
        reports.append(report)
    return reports


def run_publication_suite(app, version, fixture):
    """Exercise an application's offline publication through the real role lifecycle."""
    from io import StringIO
    import json
    from pathlib import Path
    from tempfile import TemporaryDirectory
    from threading import Event
    from unittest.mock import patch

    from .api import Controller
    from .deployment import Deployment, run_published_role
    from .runner import run
    from .store import Store
    from .workflow import Application, Workflow

    with TemporaryDirectory(prefix="agent-control-publication-test-") as temporary:
        root = Path(temporary)
        source, publish, validate = fixture(root)
        deployment = Deployment(app, source.target, data_directory=root / "data")
        original = deployment.deploy(source)
        store = Store(root / "role.sqlite3")
        role = "publication-test"
        baseline = source.latest(original["branch"])
        compare((original["branch"], original["commit"]), baseline, "initial published version")

        timeout = 5

        def wait(record, updates, resumed):
            application = Application(Path(record["configuration"]), Controller(role), Workflow((), {}), deployment=record)
            return run(application, store, Event(), once=True, timeout=timeout, interval=0.1, out=out, updates=updates)

        files = publish()
        branch, commit = source.latest(original["branch"])
        if branch != original["branch"] or commit == original["commit"] or not files:
            raise FixtureFailure("publication fixture", "publish a changed configuration on the same branch")
        pin = original["runtime_url"], original["runtime_commit"]
        with patch("agent_control.deployment.installed_source", return_value=pin):
            out = StringIO()
            result = run_published_role(deployment, source, role, version, validate, wait, store, once=True)
            compare(0, result, "first wait exit")
            notices = list(map(json.loads, out.getvalue().splitlines()))
            compare(1, len(notices), "number of update notices")
            notice = notices[0]
            compare("deployment_update", notice.get("kind"), "update notice kind")
            compare(sorted(files), notice["message"]["files"], "changed configuration files")
            compare(commit, deployment.role_status(role)["commit"], "activated publication")
            out = StringIO()
            timeout = 0
            result = run_published_role(deployment, source, role, version, validate, wait, store, once=True)
            compare(3, result, "restarted wait exit")
            compare("", out.getvalue(), "restarted wait output")
            running, task, written, _ = store.deployment_update()
            compare(commit, running["commit"], "running publication")
            compare(("done", notice["task"], True), (task["state"], task["id"], written), "completed update task")
    return {"case": "published configuration update", "status": "passed"}
