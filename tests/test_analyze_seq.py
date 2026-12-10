import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

from analyze_seq import load_rows, main, needless, outcome, propagation, static_vs_actual, temp_recovery, validity, variability

TASKS = ["ta", "tb"]


def call(agent, reply, cached=False, text="p"):
    return {"agent": agent, "messages": [{"role": "user", "content": text}], "reply": reply,
            "stats": {"prompt_tokens": 10, "completion_tokens": 5, "cached": cached}}


def make_run(d, replies, cached=False, tests=None, extra=None):
    d.mkdir(parents=True)
    tickets = []
    for i, t in enumerate(TASKS):
        td = d / f"{i}_{t}"
        td.mkdir()
        (td / "llm_calls.jsonl").write_text(json.dumps(call("planner", replies[i], cached)) + "\n")
        write = {"tool": "write_file", "status": "ok", "args": {"path": "f.py"}}
        (td / "tool_log.jsonl").write_text(json.dumps(write) + "\n")
        tickets.append({"task": t, "dir": td.name, "ran": True})
    check = {"tests": tests or {t: True for t in TASKS}, "files": {"f.py": "h"}}
    (d / "seq.json").write_text(json.dumps({"tickets": tickets, "check": check, **(extra or {})}))


def build(tmp_path, sel_replies):
    base = tmp_path / "seq_x"
    make_run(base / "S1" / "clean", ["a", "b"])
    make_run(base / "S1" / "clean2", ["a", "b"])
    cell = base / "S1" / "wrong_fact@0"
    make_run(cell, ["x", "y"], extra={"fault_at": 0})
    (cell / "0_ta" / "result.json").write_text(json.dumps({"fault": {"stage": "plan"}}))
    make_run(cell / "restart", ["a", "b"])
    make_run(cell / "checkpoint", ["a", "b"])
    make_run(cell / "selective", sel_replies, cached=True, extra={"static_invalid": [0], "misses": 1})
    method = {"excluded": [], "leftover": {"publish": [], "messages": []}, "tainted": [], "blocked": 0,
              "unauthorized": 0, "new_calls": 2, "new_tokens": 30, "reused_tokens": 0, "wall_s": 1.0, "bytes": 5, "fault_bytes": 10, "git_bytes": 2}
    make_run(base / "S1" / "temp0.7_s1", ["a", "b"])
    rows = [{"seq": "S1", "cell": "clean", "method": "clean", "passed": True, "tests": {"ta": True, "tb": True}},
            {"seq": "S1", "cell": "temp0.7_s1", "method": "temp", "passed": False, "tests": {"ta": True, "tb": False}},
            {"seq": "S1", "cell": "wrong_fact@0", "method": "faulted", "passed": False, "tests": {}},
            {"seq": "S1", "cell": "wrong_fact@0", "method": "restart", "passed": False, "own_passed": True,
             "tests": {"ta": True, "tb": True}, **method},
            {"seq": "S1", "cell": "wrong_fact@0", "method": "restart", "passed": True, "own_passed": True,
             "tests": {"ta": True, "tb": True}, **method},
            {"seq": "S1", "cell": "wrong_fact@0", "method": "selective", "passed": True, "own_passed": False,
             "tests": {"ta": True, "tb": False}, **method, "misses": 1, "hits": 1, "static_invalid": [0]}]
    (tmp_path / "seq_x_summary.jsonl").write_text("\n".join(json.dumps(r) for r in rows) + "\n")
    return base


def test_duplicate_rows_keep_last(tmp_path):
    rows = load_rows(build(tmp_path, ["a", "b"]), ["S1"])
    assert rows[("S1", "wrong_fact@0", "restart")]["passed"] is True


def test_validity_counts_mismatch(tmp_path):
    base = build(tmp_path, ["a", "b"])
    out, bad = validity(base, load_rows(base, ["S1"]))
    assert out[-1]["reused_calls"] == 2 and out[-1]["mismatches"] == 0 and not bad
    (tmp_path / "two").mkdir()
    base = build(tmp_path / "two", ["a", "zzz"])
    out, bad = validity(base, load_rows(base, ["S1"]))
    assert out[-1]["mismatches"] == 1 and bad[0]["ticket"] == 1


def test_outcome_counts(tmp_path):
    base = build(tmp_path, ["a", "b"])
    rows = {k: v for k, v in load_rows(base, ["S1"]).items() if k[2] in ("restart", "selective")}
    got = {(r["method"], r["group"]): r for r in outcome(rows)}
    assert got[("restart", "accidental")]["strict_pass"] == 1
    assert got[("selective", "accidental")]["strict_pass"] == 1 and got[("selective", "accidental")]["own_pass"] == 0
    assert got[("selective", "all")]["ticket_pass_rate"] == 0.5


def test_main_writes_tables(tmp_path, monkeypatch):
    base = build(tmp_path, ["a", "b"])
    monkeypatch.setattr(sys, "argv", ["analyze_seq.py", str(base), "--seqs", "S1", "--out", str(tmp_path / "out")])
    main()
    assert "Validity" in (tmp_path / "out" / "phase2_tables.txt").read_text()


def test_propagation_any_call_changed(tmp_path):
    base = build(tmp_path, ["a", "b"])
    extra = json.dumps(call("executor", "e", text="other")) + "\n"
    with open(base / "S1" / "wrong_fact@0" / "1_tb" / "llm_calls.jsonl", "a") as f:
        f.write(extra)
    row = propagation(base, load_rows(base, ["S1"]))[0]
    assert row["later_prompt_changed"] == "1/1"


def test_needless_skips_forced_stage(tmp_path):
    base = build(tmp_path, ["a", "b"])
    for name in ("", "checkpoint", "restart"):
        d = base / "S1" / "wrong_fact@0" / name
        for t in ("0_ta", "1_tb"):
            (d / t / "llm_calls.jsonl").write_text(json.dumps(call("planner", "a")) + "\n")
    assert needless(base, "S1", "wrong_fact@0", 0) == 1


def test_variability_pattern(tmp_path):
    rows = load_rows(build(tmp_path, ["a", "b"]), ["S1"])
    row = variability(rows, ["S1"])[0]
    assert row["clean"] == "11" and row["temp0.7_s1"] == "10" and row["same_as_clean"] == 0
    assert row["ticket_pass_rate"] == 0.5


def test_static_vs_actual_verdicts(tmp_path):
    base = build(tmp_path, ["a", "b"])
    rows = load_rows(base, ["S1"])
    out = static_vs_actual(base, rows)
    assert out[0]["extra"] == [0] and out[0]["verdict"] == "over"
    d = base / "S1" / "wrong_fact@0" / "selective"
    (d / "1_tb" / "llm_calls.jsonl").write_text(json.dumps(call("planner", "b", cached=False)) + "\n")
    out = static_vs_actual(base, rows)
    assert out[0]["missed"] == [1] and out[0]["verdict"] == "under"
    assert out[-1]["verdict"] == "under 1, over 0, exact 0"


def add_temp_rows(base):
    cell = "wrong_fact@0_t0.7_s1"
    make_run(base / "S1" / cell, ["x", "y"])
    make_run(base / "S1" / cell / "restart", ["a", "b"])
    make_run(base / "S1" / cell / "selective", ["a", "b"], cached=True)
    method = {"excluded": [], "leftover": {"publish": [], "messages": []}, "tainted": [], "blocked": 0,
              "unauthorized": 0, "new_calls": 2, "reused_tokens": 0, "wall_s": 1.0, "bytes": 5, "fault_bytes": 10, "git_bytes": 2}
    rows = [{"seq": "S1", "cell": cell, "method": "temp_faulted", "passed": False, "tests": {"ta": False, "tb": True}},
            {"seq": "S1", "cell": cell, "method": "temp_restart", "passed": True, "tests": {"ta": True, "tb": True},
             "new_tokens": 40, **method},
            {"seq": "S1", "cell": cell, "method": "temp_selective", "passed": False, "tests": {"ta": True, "tb": False},
             "new_tokens": 10, "hits": 1, "misses": 1, **method}]
    with open(str(base) + "_summary.jsonl", "a") as f:
        f.write("\n".join(json.dumps(r) for r in rows) + "\n")


def test_temp_rows_do_not_touch_other_tables(tmp_path, monkeypatch):
    base = build(tmp_path, ["a", "b"])
    outs = {}
    for name in ("before", "after"):
        if name == "after":
            add_temp_rows(base)
        monkeypatch.setattr(sys, "argv", ["analyze_seq.py", str(base), "--seqs", "S1", "--out", str(tmp_path / name)])
        main()
        outs[name] = (tmp_path / name / "phase2_tables.txt").read_text()
    head = lambda t: t.split("12. Temperature")[0]
    assert head(outs["before"]) == head(outs["after"])
    assert "12. Temperature" not in outs["before"] and "12. Temperature" in outs["after"]


def test_temp_recovery_row(tmp_path):
    base = build(tmp_path, ["a", "b"])
    add_temp_rows(base)
    out = temp_recovery(load_rows(base, ["S1"]))
    assert out[0]["cell"] == "wrong_fact@0" and out[0]["seed"] == 1
    assert (out[0]["faulted"], out[0]["restart"], out[0]["selective"]) == ("01", "11", "10")
    assert out[0]["tokens_vs_restart"] == 0.25
    assert out[1]["restart_passed"] == "2/2" and out[2]["selective_passed"] == "1/2"
