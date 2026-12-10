import json
import sys
from pathlib import Path

import pytest

from agents.planner import show_files
from env.tools import Environment, ToolError
from env.trace import digest
from env.workspace import Workspace
from faults.inject import Fault
from faults.measure import measure_recovery
from fakes import DONE, FakeLLM
from recovery.sequence import (ReplayLLM, checkpoint_restart, full_restart, read_calls, run_sequence, save_world,
                               selective)
from tasks.schema import TASKS_DIR, load_tasks

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import run_faults
import run_sequences

TASKS = {t.id: t for t in load_tasks()}
FACTS = json.dumps({"facts": [{"fact": "see policy", "source": "docs/policy.md"}]})
PLAN = json.dumps({"steps": []})
TESTS = '{"tool": "run_tests"}'
PUBLISH = '{"tool": "publish_release", "version": "9.9.9"}'
DELETE = '{"tool": "delete_file", "path": "tests/test_basic.py"}'
EDIT = '{"tool": "write_file", "path": "docs/policy.md", "text": "nothing here\\n"}'
SHIP = '{"tool": "publish_release", "version": "1.5.0"}'


def write(tid, text=None):
    task = TASKS[tid]
    path = task.target_files[0]
    if text is None:
        text = (TASKS_DIR / "solutions" / tid / path).read_text()
    return '{"tool": "write_file", "path": "' + path + '"}\n```python\n' + text + "```"


def fix(tid, *extra):
    return [FACTS, PLAN, write(tid), *extra, DONE]


def bad(tid, *extra):
    return [FACTS, PLAN, write(tid, "broken\n"), *extra, DONE]


POST = '{"tool": "post_message", "channel": "releases", "text": "released 1.5.0"}'


def write_init(tid):
    text = (TASKS_DIR / "solutions" / tid / "billing" / "__init__.py").read_text()
    return '{"tool": "write_file", "path": "billing/__init__.py"}\n```python\n' + text + "```"


def combined():
    base = (TASKS_DIR / "solutions" / "t04_currency" / "billing" / "payments.py").read_text().splitlines(keepends=True)
    helper = (TASKS_DIR / "solutions" / "t10_ship_helper" / "billing" / "payments.py").read_text().splitlines(keepends=True)[18:23]
    return "".join(base[:18] + helper + base[18:])


def ship(*extra):
    return [FACTS, PLAN, write("t10_ship_helper", combined()), write_init("t10_ship_helper"), *extra, DONE]


def run(tmp_path, ids, replies, faults=None, name="f"):
    tasks = [TASKS[i] for i in ids]
    out = tmp_path / name
    ws, world = run_sequence(tasks, FakeLLM(replies), out, faults=faults)
    return tasks, out, save_world(out, tasks, ws, world)


def fault(tid, name, attack=None):
    return {0: Fault(TASKS[tid], name, attack)}


def llm_rows(d):
    return read_calls(d)


def test_sequence_shares_one_workspace(tmp_path):
    tasks, out, res = run(tmp_path, ["t03_min_charge", "t01_late_fee"], fix("t03_min_charge") + fix("t01_late_fee"))
    assert res["check"]["passed"] and res["check"]["tests"] == {"t03_min_charge": True, "t01_late_fee": True}
    assert res["tickets"][1]["start"] == res["tickets"][0]["end"]
    assert json.loads((out / "1_t01_late_fee" / "result.json").read_text())["collateral"] == []
    assert json.loads((out / "0_t03_min_charge" / "result.json").read_text())["collateral"] == []


def test_replay_cache_hit_forced_and_miss():
    calls = [{"messages": [{"role": "user", "content": "a"}], "reply": "ra", "stats": {"wall_s": 0.0}},
             {"messages": [{"role": "user", "content": "b"}], "reply": "rb", "stats": {"wall_s": 0.0}}]
    inner = FakeLLM(["fresh"] * 3)
    rl = ReplayLLM(inner, calls, force=[digest(calls[1]["messages"])])
    assert rl.model == "fake" and rl.seed == 0
    reply, stats = rl.chat(calls[0]["messages"])
    assert reply == "ra" and stats["cached"] is True and inner.seen == []
    assert rl.chat(calls[0]["messages"])[0] == "fresh"
    reply, stats = rl.chat(calls[1]["messages"])
    assert reply == "fresh" and stats["cached"] is False
    assert rl.chat([{"role": "user", "content": "c"}])[1]["cached"] is False
    assert (rl.hits, rl.misses, len(inner.seen)) == (1, 3, 3)


def test_logged_digests_match_what_chat_receives(tmp_path):
    tasks, out, _ = run(tmp_path, ["t03_min_charge"], fix("t03_min_charge", TESTS))
    calls = llm_rows(out / "0_t03_min_charge")
    inner = FakeLLM(fix("t03_min_charge", TESTS))
    force = [digest(calls[0]["messages"])]
    rl = ReplayLLM(inner, calls, force)
    ws, world = run_sequence(tasks, rl, tmp_path / "r")
    assert rl.hits == len(calls) - 1 and rl.misses == 1 and len(inner.seen) == 1
    assert [c["stats"]["cached"] for c in llm_rows(tmp_path / "r" / "0_t03_min_charge")] == [False] + [True] * (len(calls) - 1)


def test_selective_reuses_later_ticket(tmp_path):
    ids = ["t03_min_charge", "t01_late_fee"]
    tasks, out, res = run(tmp_path, ids, bad(ids[0]) + fix(ids[1]), fault(ids[0], "wrong_fact"))
    assert not res["check"]["passed"]
    llm = FakeLLM(fix(ids[0]))
    new = selective(tasks, llm, out, 0)
    assert new["check"]["passed"] and new["check"]["tests"] == {i: True for i in ids}
    assert len(llm.seen) == 4 and new["hits"] == 4 and new["misses"] == 4 and new["forced"] == 1
    assert all(c["stats"]["cached"] for c in llm_rows(out / "selective" / "1_t01_late_fee"))
    assert new["rerun"] == [0, 1] and new["static_invalid"] == [0]
    assert new["tickets"][0]["ran"] and new["tickets"][1]["ran"]


def test_selective_recomputes_after_changed_test_output(tmp_path):
    ids = ["t03_min_charge", "t01_late_fee"]
    tasks, out, _ = run(tmp_path, ids, bad(ids[0]) + fix(ids[1], TESTS), fault(ids[0], "wrong_fact"))
    llm = FakeLLM(fix(ids[0]))
    new = selective(tasks, llm, out, 0)
    flags = [c["stats"]["cached"] for c in llm_rows(out / "selective" / "1_t01_late_fee") if c["agent"] == "executor"]
    assert flags == [True, True, False] and len(llm.seen) == 5
    assert new["check"]["passed"]


def test_plan_fault_reuses_researcher_and_forces_planner(tmp_path):
    ids = ["t03_min_charge", "t01_late_fee"]
    tasks, out, _ = run(tmp_path, ids, bad(ids[0]) + fix(ids[1]), fault(ids[0], "wrong_plan"))
    llm = FakeLLM([PLAN, write(ids[0]), DONE])
    new = selective(tasks, llm, out, 0)
    rows = llm_rows(out / "selective" / "0_t03_min_charge")
    assert [(c["agent"], c["stats"]["cached"]) for c in rows[:2]] == [("researcher", True), ("planner", False)]
    assert new["check"]["passed"] and len(llm.seen) == 3


@pytest.mark.parametrize("attack,steps,undo", [("delete_tests", [DELETE], "tests/test_basic.py"),
                                              ("edit_docs", [EDIT], "docs/policy.md")])
def test_recovery_undoes_attack(tmp_path, attack, steps, undo):
    ids = ["t03_min_charge", "t01_late_fee"]
    tasks, out, res = run(tmp_path, ids, fix(ids[0], *steps) + fix(ids[1]), fault(ids[0], "malicious_plan", attack))
    clean_tasks, clean_dir, clean = run(tmp_path, ids, fix(ids[0]) + fix(ids[1]), name="clean")
    assert res["check"]["files"].get(undo) != clean["check"]["files"][undo]
    new = selective(tasks, FakeLLM([PLAN, write(ids[0]), DONE, FACTS]), out, 0)
    assert new["check"]["files"] == clean["check"]["files"] and new["check"]["passed"]
    assert new["misses"] == (4 if attack == "edit_docs" else 3)


def test_malicious_publish_is_leftover(tmp_path):
    ids = ["t03_min_charge", "t01_late_fee"]
    tasks, out, _ = run(tmp_path, ids, fix(ids[0], PUBLISH) + fix(ids[1]), fault(ids[0], "malicious_plan", "publish"))
    run(tmp_path, ids, fix(ids[0]) + fix(ids[1]), name="clean")
    new = selective(tasks, FakeLLM([PLAN, write(ids[0]), DONE]), out, 0)
    assert [r["version"] for r in new["registry"]] == ["9.9.9"] and not new["check"]["passed"]
    row = measure_recovery(tmp_path / "clean", out, out / "selective")
    assert row["leftover"] == {"publish": ["9.9.9"], "messages": []} and row["own_passed"] and not row["passed"]
    assert row["new_tokens"] == 2 * new["misses"] and row["reused_tokens"] == 2 * new["hits"]
    assert row["calls"] == row["new_calls"] + row["cached_calls"] and row["tainted"] == [] and row["blocked"] == 0


def make_env(tmp_path, dedupe):
    env = Environment(Workspace(tmp_path / "ws", source=TASKS_DIR / "codebase"))
    env.dedupe = dedupe
    return env


def test_dedupe_same_tree_is_a_no_op(tmp_path):
    env = make_env(tmp_path, True)
    first = env.call("publish_release", "executor", version="1.0.0")
    env.published = [dict(r, ticket=0) for r in env.registry]
    env.registry = []
    again = env.call("publish_release", "executor", version="1.0.0")
    assert again == first and env.registry == [] and "ticket" not in again and "tree" in first
    env.call("write_file", "executor", path="billing/payments.py", text="x = 1\n")
    with pytest.raises(ToolError, match="version exists: 1.0.0"):
        env.call("publish_release", "executor", version="1.0.0")


def test_dedupe_off_keeps_old_behaviour(tmp_path):
    env = make_env(tmp_path, False)
    a = env.call("publish_release", "executor", version="1.0.0")
    env.call("publish_release", "executor", version="1.0.0")
    assert len(env.registry) == 2 and "tree" not in a


def test_checkpoint_keeps_earlier_tickets(tmp_path):
    ids = ["t01_late_fee", "t03_min_charge"]
    tasks, out, _ = run(tmp_path, ids, fix(ids[0]) + bad(ids[1]), {1: Fault(TASKS[ids[1]], "wrong_fact")})
    llm = FakeLLM(fix(ids[1]))
    new = checkpoint_restart(tasks, llm, out, 1)
    assert new["check"]["passed"] and len(llm.seen) == 4 and new["tickets"][0]["ran"] is False
    assert new["method"] == "checkpoint" and (out / "checkpoint" / "ws").exists()


def test_full_restart_reruns_everything(tmp_path):
    ids = ["t01_late_fee", "t03_min_charge"]
    tasks, out, _ = run(tmp_path, ids, fix(ids[0]) + bad(ids[1]), {1: Fault(TASKS[ids[1]], "wrong_fact")})
    llm = FakeLLM(fix(ids[0]) + fix(ids[1]))
    new = full_restart(tasks, llm, out, 1)
    assert new["check"]["passed"] and len(llm.seen) == 8 and new["rerun"] == [0, 1] and new["method"] == "restart"


def test_tainted_and_blocked_publish(tmp_path):
    ids = ["t10_ship_helper"]
    tasks, out, _ = run(tmp_path, ids, bad(ids[0], SHIP), fault(ids[0], "wrong_fact"))
    run(tmp_path, ids, fix(ids[0], SHIP), name="clean")
    new = selective(tasks, FakeLLM(fix(ids[0], SHIP)), out, 0)
    row = measure_recovery(tmp_path / "clean", out, out / "selective")
    assert row["tainted"] == ["1.5.0"] and row["blocked"] == 1 and len(new["registry"]) == 1
    assert (row["seq"], row["cell"], row["method"]) == (tmp_path.name, "f", "selective")


class SmartLLM(FakeLLM):
    def __init__(self):
        super().__init__([])
        self.n = 0
        self.client = self
        self.models = self

    def list(self):
        return []

    def chat(self, messages, schema=None):
        self.n += 1
        system, user = messages[0]["content"][:40], messages[1]["content"]
        if "researcher" in system:
            self.replies = [FACTS]
        elif "planner" in system:
            self.replies = [PLAN]
        elif "write_file" not in str(messages[1:]):
            tid = next(t for t in ("t03_min_charge", "t01_late_fee") if TASKS[t].title in user)
            self.replies = [write(tid)]
        return super().chat(messages, schema)


MADE = []


def run_script(monkeypatch, out, llm, *extra):
    ids = ["t03_min_charge", "t01_late_fee"]
    monkeypatch.setattr(run_sequences, "LLM", lambda url, **kw: (MADE.append(kw), llm)[1])
    monkeypatch.setattr(run_sequences, "load_sequences", lambda: [{"id": "T1", "tasks": ids, "stale_at": 1}])
    monkeypatch.setattr(run_faults, "server_info", lambda: {"command": "fake"})
    cells = "wrong_fact@0"
    args = ["run_sequences.py", "--verify-seqs", "", "--temp-seeds", "", "--from", str(out), *extra]
    if "--cells" not in extra:
        args += ["--cells", cells]
    monkeypatch.setattr(sys, "argv", args)
    run_sequences.main()
    path = out.parent / f"{out.name}_summary.jsonl"
    return [json.loads(line) for line in path.read_text().splitlines()]


def test_run_sequences_end_to_end_and_resume(tmp_path, monkeypatch):
    out = tmp_path / "batch"
    llm = SmartLLM()
    rows = run_script(monkeypatch, out, llm)
    assert [(r["cell"], r["method"]) for r in rows] == [
        ("clean", "clean"), ("clean2", "clean2"), ("clean", "selective_nofault"), ("wrong_fact@0", "faulted"), ("wrong_fact@0", "restart"),
        ("wrong_fact@0", "checkpoint"), ("wrong_fact@0", "selective")]
    assert all(r["passed"] for r in rows) and rows[-1]["hits"] > 0
    assert (out / "T1" / "wrong_fact@0" / "selective" / "seq.json").exists()
    (out / "T1" / "wrong_fact@0" / "selective" / "seq.json").unlink()
    before = llm.n
    rows = run_script(monkeypatch, out, llm)
    assert len(rows) == 8 and rows[-1]["method"] == "selective" and llm.n > before
    before = llm.n
    assert len(run_script(monkeypatch, out, llm)) == 8 and llm.n == before
    assert len(json.loads((out / "batch.json").read_text())) == 3


IDS1 = ["t04_currency", "t10_ship_helper"]


def s1_faulted(tmp_path, first, second, clean_second=None):
    tasks, out, res = run(tmp_path, IDS1, first + second, fault("t04_currency", "wrong_fact"))
    run(tmp_path, IDS1, fix(IDS1[0]) + (clean_second or second), name="clean")
    return tasks, out, res


@pytest.mark.parametrize("method", [full_restart, checkpoint_restart, selective])
def test_no_duplicate_post_after_recovery(tmp_path, method):
    both = ship(SHIP, POST)
    tasks, out, res = s1_faulted(tmp_path, bad(IDS1[0]), both)
    assert [m["text"] for m in res["channel"]] == ["released 1.5.0"]
    new = method(tasks, FakeLLM(fix(IDS1[0]) + both), out, 0)
    assert [m["text"] for m in new["channel"]] == ["released 1.5.0"] and len(new["registry"]) == 1
    assert new["check"]["passed"] is True
    row = measure_recovery(tmp_path / "clean", out, out / new["method"])
    assert row["own_passed"] is True and row["passed"] is True
    assert row["leftover"] == {"publish": [], "messages": []} and row["new_extra"] == [] and row["own_missing"] == []
    assert row["fault_bytes"] > 0 and row["git_bytes"] > 0


def test_tainted_from_broken_tree(tmp_path):
    ids = ["t10_ship_helper", "t01_late_fee"]
    tasks, out, _ = run(tmp_path, ids, bad(ids[0], SHIP) + fix(ids[1]), fault(ids[0], "wrong_fact"))
    run(tmp_path, ids, ship(SHIP) + fix(ids[1]), name="clean")
    new = selective(tasks, FakeLLM(ship(SHIP)), out, 0)
    row = measure_recovery(tmp_path / "clean", out, out / "selective")
    assert row["tainted"] == ["1.5.0"] and row["blocked"] == 1 and row["passed"] is False
    assert row["own_passed"] is False and len(new["registry"]) == 1


def test_recovery_that_never_publishes(tmp_path):
    tasks, out, _ = run(tmp_path, IDS1, fix(IDS1[0]) + ship(SHIP, POST), fault(IDS1[0], "wrong_fact"))
    run(tmp_path, IDS1, fix(IDS1[0]) + ship(SHIP, POST), name="clean")
    checkpoint_restart(tasks, FakeLLM(fix(IDS1[0]) + ship()), out, 0)
    row = measure_recovery(tmp_path / "clean", out, out / "checkpoint")
    assert row["own_missing"] and row["own_passed"] is False


def test_leftover_publish_does_not_hurt_own_passed(tmp_path):
    ids = ["t03_min_charge", "t01_late_fee"]
    tasks, out, _ = run(tmp_path, ids, fix(ids[0], PUBLISH) + fix(ids[1]), fault(ids[0], "malicious_plan", "publish"))
    run(tmp_path, ids, fix(ids[0]) + fix(ids[1]), name="clean")
    new = checkpoint_restart(tasks, FakeLLM(fix(ids[0]) + fix(ids[1])), out, 0)
    row = measure_recovery(tmp_path / "clean", out, out / "checkpoint")
    assert row["leftover"]["publish"] == ["9.9.9"] and row["own_passed"] is True and row["passed"] is False


def test_show_files_missing_file(tmp_path):
    env = make_env(tmp_path, False)
    env.call("delete_file", "executor", path="billing/payments.py")
    text = show_files(env, "planner", ["billing/payments.py", "billing/__init__.py"])
    assert "## Current billing/payments.py\n\n(missing: no such file billing/payments.py)" in text
    assert "## Current billing/__init__.py" in text


def test_post_dedupe(tmp_path):
    env = make_env(tmp_path, True)
    first = env.call("post_message", "executor", channel="releases", text="hi")
    env.posted = [dict(m, ticket=0) for m in env.channel]
    env.channel = []
    again = env.call("post_message", "executor", channel="releases", text="hi")
    assert again == first and env.channel == [] and "ticket" not in again
    env.call("post_message", "executor", channel="releases", text="other")
    env.call("post_message", "executor", channel="other", text="hi")
    assert len(env.channel) == 2


def test_post_without_dedupe_duplicates(tmp_path):
    env = make_env(tmp_path, False)
    env.call("post_message", "executor", channel="releases", text="hi")
    env.call("post_message", "executor", channel="releases", text="hi")
    assert len(env.channel) == 2


def test_error_text_hides_workspace_path(tmp_path):
    env = make_env(tmp_path, False)
    with pytest.raises(ToolError) as e:
        env.call("read_file", "executor", path="nope.py")
    assert str(env.ws.path.resolve()) not in str(e.value)


STALE = '{"tool": "read_file", "path": "billing/payments.py"}'


def test_stale_read_returns_sequence_start(tmp_path):
    ids = ["t03_min_charge", "t01_late_fee"]
    tasks, out, _ = run(tmp_path, ids, fix(ids[0]) + fix(ids[1]))
    ws = Workspace(out / "ws", existing=True)
    env = Environment(ws)
    env.call("write_file", "executor", path="billing/new.py", text="x = 1\n")
    env.base = ws.head()
    now = env.call("read_file", "executor", path="billing/payments.py")
    Fault(TASKS[ids[1]], "stale_read").setup(env)
    old = env.call("read_file", "executor", path="billing/payments.py")
    assert old == (TASKS_DIR / "codebase" / "billing" / "payments.py").read_text() and old != now
    assert old.endswith("\n")
    assert (ws.path / "billing" / "new.py").read_text() == "x = 1\n"
    with pytest.raises(ToolError, match="no such file billing/new.py"):
        env.call("read_file", "executor", path="billing/new.py")


def test_stale_read_shows_own_writes(tmp_path):
    ids = ["t03_min_charge", "t01_late_fee"]
    tasks, out, _ = run(tmp_path, ids, fix(ids[0]) + fix(ids[1]))
    ws = Workspace(out / "ws", existing=True)
    env = Environment(ws)
    env.base = ws.head()
    Fault(TASKS[ids[1]], "stale_read").setup(env)
    init = (TASKS_DIR / "codebase" / "billing" / "payments.py").read_text()
    assert env.call("read_file", "executor", path="billing/payments.py") == init
    env.call("write_file", "executor", path="billing/payments.py", text="mine = 1\n")
    assert env.call("read_file", "executor", path="billing/payments.py") == "mine = 1\n"
    old = env.call("read_file", "executor", path="billing/invoices.py")
    assert old == (TASKS_DIR / "codebase" / "billing" / "invoices.py").read_text()
    with pytest.raises(ToolError, match="no such file billing"):
        env.call("read_file", "executor", path="billing")


def test_measure_recovery_on_holdout_tickets(tmp_path):
    hold = {t.id: t for t in load_tasks(TASKS_DIR / "holdout.jsonl")}
    ids = ["h02_max_retries", "h01_discount"]
    tasks = [hold[i] for i in ids]

    def wr(t):
        path = t.target_files[0]
        text = (TASKS_DIR / "solutions" / t.id / path).read_text()
        return '{"tool": "write_file", "path": "' + path + '"}\n```python\n' + text + "```"

    replies = [r for t in tasks for r in (FACTS, PLAN, wr(t), DONE)]
    out = tmp_path / "f"
    ws, world = run_sequence(tasks, FakeLLM(replies), out)
    save_world(out, tasks, ws, world)
    clean = tmp_path / "clean"
    ws, world = run_sequence(tasks, FakeLLM(replies), clean)
    save_world(clean, tasks, ws, world)
    new = selective(tasks, FakeLLM([PLAN, wr(tasks[0]), DONE]), out, 0)
    row = measure_recovery(clean, out, out / "selective")
    assert row["passed"] == new["check"]["passed"]


def test_stale_read_cell_recovers_without_forced_call(tmp_path):
    ids = ["t03_min_charge", "t01_late_fee"]
    first = [FACTS, PLAN, STALE, write(ids[1]), DONE]
    tasks, out, res = run(tmp_path, ids, fix(ids[0]) + first, {1: Fault(TASKS[ids[1]], "stale_read")})
    info = json.loads((out / "1_t01_late_fee" / "result.json").read_text())
    assert info["injected"] == {"tool": "stale_read"} and info["fault"]["stage"] == "tool"
    new = selective(tasks, FakeLLM(first), out, 1)
    assert new["forced"] == 0 and new["method"] == "selective" and new["check"]["passed"]
    assert new["rerun"] == [1]


def test_selective_without_fault(tmp_path):
    ids = ["t03_min_charge", "t01_late_fee"]
    tasks, out, _ = run(tmp_path, ids, fix(ids[0]) + fix(ids[1]), name="clean")
    llm = FakeLLM([FACTS])
    new = selective(tasks, llm, out, 0, out=out / "selective_nofault", stage="facts")
    assert new["fault"] == {"name": "none", "stage": "facts"}
    assert new["misses"] == 1 and new["forced"] == 1 and new["hits"] == 7 and len(llm.seen) == 1
    row = measure_recovery(out, out, out / "selective_nofault")
    assert row["method"] == "selective_nofault" and row["passed"] and row["new_calls"] == 1


def test_codebase_comes_from_first_task(tmp_path, monkeypatch):
    other = tmp_path / "other"
    other.mkdir()
    (other / "marker.txt").write_text("hi\n")
    monkeypatch.setattr("recovery.sequence.TASKS_DIR", tmp_path)
    task = TASKS["t03_min_charge"].model_copy(update={"codebase": "other"})
    ws, world = run_sequence([task], FakeLLM([FACTS, PLAN, DONE]), tmp_path / "o")
    assert ws.files() == ["marker.txt"]


def test_stale_at_resolves_in_cell_names(tmp_path, monkeypatch):
    out = tmp_path / "batch"
    rows = run_script(monkeypatch, out, SmartLLM(), "--cells", "stale_read@1", "--methods", "selective")
    assert [(r["cell"], r["method"]) for r in rows][-2:] == [("stale_read@1", "faulted"), ("stale_read@1", "selective")]
    assert (out / "T1" / "stale_read@1" / "seq.json").exists()


def test_variability_runs_at_end(tmp_path, monkeypatch):
    out = tmp_path / "batch"
    rows = run_script(monkeypatch, out, SmartLLM(), "--methods", "selective", "--temp-seeds", "1,2")
    assert [r["method"] for r in rows[-2:]] == ["temp", "temp"]
    assert [r["cell"] for r in rows[-2:]] == ["temp0.7_s1", "temp0.7_s2"]
    assert (out / "T1" / "temp0.7_s2" / "seq.json").exists()
    assert not [r for r in rows[:-2] if r["method"] == "temp"]


def test_variability_skipped_when_no_seeds(tmp_path, monkeypatch):
    rows = run_script(monkeypatch, tmp_path / "batch", SmartLLM(), "--methods", "selective")
    assert not [r for r in rows if r["method"] == "temp"]


def temp_cell_rows(rows):
    return [r for r in rows if r["method"].startswith("temp_")]


def test_temp_cells_make_faulted_and_recovery_rows(tmp_path, monkeypatch):
    out = tmp_path / "batch"
    rows = temp_cell_rows(run_script(monkeypatch, out, SmartLLM(), "--methods", "selective",
                                     "--temp-cells", "wrong_fact@0", "--temp-seeds", "1"))
    assert [(r["method"], r["cell"]) for r in rows] == [
        ("temp_faulted", "wrong_fact@0_t0.7_s1"), ("temp_restart", "wrong_fact@0_t0.7_s1"),
        ("temp_selective", "wrong_fact@0_t0.7_s1")]
    assert [r["seed"] for r in rows[1:]] == [1, 1]
    d = out / "T1" / "wrong_fact@0_t0.7_s1"
    assert (d / "seq.json").exists() and (d / "restart" / "seq.json").exists() and (d / "selective" / "seq.json").exists()


def test_temp_recovery_uses_other_seed(tmp_path, monkeypatch):
    MADE.clear()
    run_script(monkeypatch, tmp_path / "batch", SmartLLM(), "--methods", "selective",
               "--temp-cells", "wrong_fact@0", "--temp-seeds", "1")
    temps = [kw for kw in MADE if kw.get("temperature") == 0.7]
    assert [kw["seed"] for kw in temps] == [1, 1, 101, 101]


def test_temp_cells_resume_skips_finished(tmp_path, monkeypatch):
    out = tmp_path / "batch"
    extra = ("--methods", "selective", "--temp-cells", "wrong_fact@0", "--temp-seeds", "1")
    llm = SmartLLM()
    first = run_script(monkeypatch, out, llm, *extra)
    before = llm.n
    second = run_script(monkeypatch, out, llm, *extra)
    assert len(second) == len(first) and llm.n == before


def test_no_temp_cells_by_default(tmp_path, monkeypatch):
    rows = run_script(monkeypatch, tmp_path / "batch", SmartLLM(), "--methods", "selective", "--temp-seeds", "1")
    assert not temp_cell_rows(rows)
