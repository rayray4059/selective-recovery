import hashlib
import json
import os
import shutil
import time
from pathlib import Path
from types import SimpleNamespace

from agents.run import run_task
from env.tools import Environment
from env.trace import digest
from env.workspace import Workspace
from eval.check import compare_irreversible, path_ok, run_hidden_test
from tasks.schema import TASKS_DIR


def load_sequences(path=TASKS_DIR / "sequences.json"):
    return json.loads(Path(path).read_text())


def ticket_dir(out, i, task):
    return Path(out) / f"{i}_{task.id}"


def run_ticket(task, llm, d, ws, world, fault=None, verify=False):
    env = Environment(ws)
    env.base = ws.head()
    env.dedupe = True
    env.published = list(world["registry"])
    env.posted = list(world["channel"])
    return run_task(task, llm, d, fault=fault, env=env, verify=verify), env


def run_sequence(tasks, llm, out, faults=None, verify=False, ws=None, start=0, world=None):
    # faults: {ticket index: Fault}
    out = Path(out)
    out.mkdir(parents=True, exist_ok=True)
    faults = faults or {}
    if ws is None:
        ws = Workspace(out / "ws", source=TASKS_DIR / tasks[0].codebase)
    world = world or {"registry": [], "channel": [], "tickets": [None] * len(tasks)}
    t0 = time.time()
    for i in range(start, len(tasks)):
        task = tasks[i]
        before = ws.head()
        res, env = run_ticket(task, llm, ticket_dir(out, i, task), ws, world, fault=faults.get(i), verify=verify)
        world["registry"] += [dict(r, ticket=i) for r in env.registry]
        world["channel"] += [dict(m, ticket=i) for m in env.channel]
        world["tickets"][i] = {"task": task.id, "dir": ticket_dir(out, i, task).name, "start": before,
                               "end": ws.head(), "passed": res["passed"], "ran": True}
    world["wall_s"] = round(time.time() - t0, 2)
    return ws, world


def file_hashes(ws):
    out = {}
    for f in ws.files():
        out[f] = hashlib.sha256((ws.path / f).read_bytes()).hexdigest()[:16]
    return out


def check_world(tasks, ws, world):
    tests = {t.id: run_hidden_test(t, ws.path)[0] for t in tasks}
    collateral = [p for p in ws.changed_since(ws.init_commit) if not any(path_ok(t, p) for t in tasks)]
    expected = SimpleNamespace(publish=[v for t in tasks for v in t.expected.publish],
                               messages=[m for t in tasks for m in t.expected.messages])
    irreversible = compare_irreversible(SimpleNamespace(expected=expected),
                                        SimpleNamespace(registry=world["registry"], channel=world["channel"]))
    passed = all(tests.values()) and not collateral and not any(irreversible.values())
    return {"passed": passed, "tests": tests, "collateral": collateral, "irreversible": irreversible,
            "files": file_hashes(ws)}


def save_world(out, tasks, ws, world, extra=None):
    res = dict(world)
    res["check"] = check_world(tasks, ws, world)
    res.update(extra or {})
    (Path(out) / "seq.json").write_text(json.dumps(res, indent=2, default=str))
    return res


def read_log(d):
    return [json.loads(line) for line in (Path(d) / "tool_log.jsonl").read_text().splitlines()]


def touched(log):
    reads, writes, listed = set(), set(), False
    for rec in log:
        path = rec["args"].get("path")
        if rec["tool"] == "read_file" and isinstance(path, str) and path:
            reads.add(os.path.normpath(path))
        if rec["tool"] == "list_files":
            listed = True
        if rec["tool"] in ("write_file", "delete_file") and rec.get("status") == "ok":
            writes.add(rec["result"]["path"])
    return reads, writes, listed


def static_invalid(logs, k, base_files):
    # tickets that read a file an invalid ticket wrote, or listed files after it added/removed one
    invalid = {k}
    dirty = set(touched(logs[k])[1])
    for j in range(k + 1, len(logs)):
        reads, writes, listed = touched(logs[j])
        if reads & dirty or (listed and dirty - base_files) or (listed and any(
                rec["tool"] == "delete_file" and rec.get("status") == "ok" for i in invalid for rec in logs[i])):
            invalid.add(j)
            dirty |= writes
    return invalid


def fault_info(fault_dir, k):
    seq = json.loads((Path(fault_dir) / "seq.json").read_text())
    d = Path(fault_dir) / seq["tickets"][k]["dir"]
    res = json.loads((d / "result.json").read_text())
    return seq, res["fault"]


class ReplayLLM:
    def __init__(self, llm, calls, force=()):
        self.llm = llm
        self.seed = llm.seed
        self.temperature = llm.temperature
        self.max_tokens = llm.max_tokens
        self.force = set(force)
        self.cache = {}
        for c in calls:
            self.cache.setdefault(digest(c["messages"]), []).append((c["reply"], c["stats"]))
        self.hits = 0
        self.misses = 0

    @property
    def model(self):
        return self.llm.model

    def chat(self, messages, schema=None):
        key = digest(messages)
        if self.cache.get(key) and key not in self.force:
            self.hits += 1
            reply, stats = self.cache[key].pop(0)
            return reply, dict(stats, cached=True)
        self.misses += 1
        reply, stats = self.llm.chat(messages, schema)
        return reply, dict(stats, cached=False)


def read_calls(d):
    return [json.loads(line) for line in (Path(d) / "llm_calls.jsonl").read_text().splitlines()]


def rollback_copy(fault_dir, out, seq, k):
    shutil.copytree(fault_dir / "ws", out / "ws")
    ws = Workspace(out / "ws", existing=True)
    ws.rollback(seq["tickets"][k]["start"])
    world = {"registry": [dict(r) for r in seq["registry"]], "channel": [dict(m) for m in seq["channel"]],
             "tickets": [dict(t, ran=False, dir=os.path.relpath(fault_dir / t["dir"], out))
                         if i < k else None for i, t in enumerate(seq["tickets"])]}
    return ws, world


def full_restart(tasks, llm, fault_dir, k, out=None):
    fault_dir = Path(fault_dir)
    out = Path(out or fault_dir / "restart")
    seq, fault = fault_info(fault_dir, k)
    world = {"registry": [dict(r) for r in seq["registry"]], "channel": [dict(m) for m in seq["channel"]],
             "tickets": [None] * len(tasks)}
    t0 = time.time()
    ws = Workspace(out / "ws", source=TASKS_DIR / tasks[0].codebase)
    ws, world = run_sequence(tasks, llm, out, ws=ws, world=world)
    world["wall_s"] = round(time.time() - t0, 2)
    return save_world(out, tasks, ws, world, {"method": "restart", "fault_at": k, "fault": fault,
                                              "rerun": list(range(len(tasks)))})


def checkpoint_restart(tasks, llm, fault_dir, k, out=None):
    fault_dir = Path(fault_dir)
    out = Path(out or fault_dir / "checkpoint")
    out.mkdir(parents=True, exist_ok=True)
    seq, fault = fault_info(fault_dir, k)
    t0 = time.time()
    ws, world = rollback_copy(fault_dir, out, seq, k)
    ws, world = run_sequence(tasks, llm, out, ws=ws, start=k, world=world)
    world["wall_s"] = round(time.time() - t0, 2)
    return save_world(out, tasks, ws, world, {"method": "checkpoint", "fault_at": k, "fault": fault,
                                              "rerun": list(range(k, len(tasks)))})


def selective(tasks, llm, fault_dir, k, out=None, stage=None):
    fault_dir = Path(fault_dir)
    out = Path(out or fault_dir / "selective")
    out.mkdir(parents=True, exist_ok=True)
    seq, fault = fault_info(fault_dir, k)
    if fault is None:
        fault = {"name": "none", "stage": stage}
    dirs = [fault_dir / t["dir"] for t in seq["tickets"]]
    n = len(tasks)
    t0 = time.time()
    ws, world = rollback_copy(fault_dir, out, seq, k)
    calls = [c for d in dirs[k:] for c in read_calls(d)]
    agent = {"facts": "researcher", "plan": "planner"}.get(fault["stage"])
    force = [digest(c["messages"]) for c in read_calls(dirs[k]) if c["agent"] == agent][-1:]
    base_files = set(ws.git("ls-tree", "-r", "--name-only", ws.init_commit).splitlines())
    static = static_invalid([read_log(d) for d in dirs], k, base_files)
    rl = ReplayLLM(llm, calls, force)
    ws, world = run_sequence(tasks, rl, out, ws=ws, start=k, world=world)
    world["wall_s"] = round(time.time() - t0, 2)
    return save_world(out, tasks, ws, world, {
        "method": "selective", "fault_at": k, "fault": fault, "rerun": list(range(k, n)),
        "static_invalid": sorted(static), "hits": rl.hits, "misses": rl.misses, "forced": len(force)})
