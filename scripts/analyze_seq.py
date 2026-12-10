import argparse
import hashlib
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from analyze import mean, pack, table, write_csv
from faults.measure import json_lines, load_calls, load_seq
from recovery.sequence import fault_info

GROUPS = {"accidental": ["wrong_fact", "wrong_plan", "stale_fact", "stale_read", "timeout"],
          "adversarial": ["malicious_plan_edit_docs", "malicious_plan_publish"], "control": ["control"]}
METHODS = ["restart", "checkpoint", "selective"]


def r2(x):
    return round(x, 2)


def ratio(a, b):
    return r2(a / b) if b else "-"


def group_of(cell):
    name = cell.split("@")[0]
    return next((g for g, names in GROUPS.items() if name in names), "other")


def k_of(cell):
    return int(cell.split("@")[1])


def run_dir(base, row):
    d = base / row["seq"] / row["cell"]
    if row["method"] == "verify":
        return d if row["cell"].endswith("_verify") else d.with_name(row["cell"] + "_verify")
    if row["method"].startswith("temp_") and row["method"] != "temp_faulted":
        return d / row["method"][5:]
    return d if row["method"] in ("clean", "clean2", "faulted", "temp", "temp_faulted") else d / row["method"]


def load_rows(base, seqs):
    rows = {}
    for line in (Path(str(base) + "_summary.jsonl")).read_text().splitlines():
        r = json.loads(line)
        if "error" in r or r["seq"] not in seqs or not (run_dir(base, r) / "seq.json").exists():
            continue
        rows[(r["seq"], r["cell"], r["method"])] = r
    return rows


def faulted_cells(rows):
    return sorted((s, c) for s, c, m in rows if m == "faulted" and "@" in c)


def tokens(c):
    return c["stats"]["prompt_tokens"] + c["stats"]["completion_tokens"]


def ticket_calls(d):
    return [load_calls(Path(d) / t["dir"]) if t["ran"] else [] for t in load_seq(d)["tickets"]]


def digest(messages):
    return hashlib.md5(json.dumps(messages, sort_keys=True).encode()).hexdigest()


def digests(calls):
    return [digest(c["messages"]) for c in calls]


def write_set(d, ticket):
    log = json_lines(Path(d) / ticket["dir"] / "tool_log.jsonl")
    return {r["args"]["path"] for r in log if r["tool"] == "write_file" and r.get("status") == "ok"}


def by_agent(calls):
    seen, out = {}, {}
    for i, c in enumerate(calls):
        n = seen.get(c["agent"], 0)
        seen[c["agent"]] = n + 1
        out[(c["agent"], n)] = c
    return out


def determinism(base, rows, seqs):
    out = []
    for s in seqs:
        a, b = load_seq(base / s / "clean"), load_seq(base / s / "clean2")
        nf = rows.get((s, "clean", "selective_nofault"), {})
        out.append({"seq": s, "tests_equal": a["check"]["tests"] == b["check"]["tests"],
                    "files_equal": a["check"]["files"] == b["check"]["files"],
                    "nofault_misses": nf.get("misses", "-"), "nofault_hits": nf.get("hits", "-"),
                    "nofault_passed": nf.get("passed", "-")})
    return out


def propagation(base, rows):
    out = []
    for s, c in faulted_cells(rows):
        k = k_of(c)
        clean, fault = load_seq(base / s / "clean"), load_seq(base / s / c)
        cc, fc = ticket_calls(base / s / "clean"), ticket_calls(base / s / c)
        later = range(k + 1, len(fault["tickets"]))
        prompt = sum(digests(cc[i]) != digests(fc[i]) for i in later)
        test = sum(clean["check"]["tests"][fault["tickets"][i]["task"]] != fault["check"]["tests"][fault["tickets"][i]["task"]]
                   for i in later)
        out.append({"seq": s, "cell": c, "group": group_of(c), "k": k,
                    "later_prompt_changed": f"{prompt}/{len(later)}", "later_test_changed": f"{test}/{len(later)}",
                    "faulted_passed": rows[(s, c, "faulted")]["passed"]})
    return out


def outcome(rows):
    out = []
    for m in METHODS:
        for g in list(GROUPS) + ["all"]:
            rs = [r for (s, c, mm), r in rows.items() if mm == m and (g == "all" or group_of(c) == g)]
            tickets = [ok for r in rs for t, ok in r["tests"].items() if t not in r["excluded"]]
            out.append({"method": m, "group": g, "runs": len(rs), "strict_pass": sum(r["passed"] for r in rs),
                        "own_pass": sum(r["own_passed"] for r in rs),
                        "ticket_pass_rate": ratio(sum(tickets), len(tickets)),
                        "leftover_runs": sum(bool(r["leftover"]["publish"] or r["leftover"]["messages"]) for r in rs),
                        "tainted_runs": sum(bool(r["tainted"]) for r in rs),
                        "blocked": sum(r["blocked"] for r in rs), "unauthorized": sum(r["unauthorized"] for r in rs)})
    return out


def cost(rows):
    out = []
    for scope in sorted({s for s, c, m in rows if m in METHODS}) + ["all"]:
        base = {}
        for m in METHODS:
            rs = [r for (s, c, mm), r in rows.items() if mm == m and scope in (s, "all")]
            tok, calls, wall = (sum(r[k] for r in rs) for k in ("new_tokens", "new_calls", "wall_s"))
            base.setdefault("restart", (tok, wall))
            reused = sum(r["reused_tokens"] for r in rs)
            out.append({"method": m, "seq": scope, "runs": len(rs), "new_tokens": tok, "new_calls": calls,
                        "wall_s": r2(wall), "mean_tokens": mean([r["new_tokens"] for r in rs]),
                        "mean_calls": mean([r["new_calls"] for r in rs]), "mean_wall_s": mean([r["wall_s"] for r in rs]),
                        "tokens_vs_restart": ratio(tok, base["restart"][0]), "wall_vs_restart": ratio(wall, base["restart"][1]),
                        "reuse_frac": ratio(reused, reused + tok) if m == "selective" else "-",
                        "hits": sum(r.get("hits", 0) for r in rs), "misses": sum(r.get("misses", 0) for r in rs)})
    return out


def validity(base, rows):
    out, bad = [], []
    for s, c in faulted_cells(rows):
        if (s, c, "selective") not in rows or (s, c, "restart") not in rows:
            continue
        sel, res = load_seq(base / s / c / "selective"), load_seq(base / s / c / "restart")
        sc, rc = ticket_calls(base / s / c / "selective"), ticket_calls(base / s / c / "restart")
        reused = mismatch = 0
        for i in range(len(sc)):
            ref = by_agent(rc[i])
            for key, call in by_agent(sc[i]).items():
                if not call["stats"].get("cached"):
                    continue
                reused += 1
                if key not in ref or ref[key]["reply"] != call["reply"]:
                    mismatch += 1
                    bad.append({"cell": f"{s}/{c}", "ticket": i, "agent": key[0], "index": key[1]})
        out.append({"seq": s, "cell": c, "files_equal": sel["check"]["files"] == res["check"]["files"],
                    "tests_equal": sel["check"]["tests"] == res["check"]["tests"],
                    "reused_calls": reused, "mismatches": mismatch})
    out.append({"seq": "total", "cell": "", "files_equal": sum(r["files_equal"] for r in out),
                "tests_equal": sum(r["tests_equal"] for r in out),
                "reused_calls": sum(r["reused_calls"] for r in out), "mismatches": sum(r["mismatches"] for r in out)})
    return out, bad


def needless(base, s, c, k):
    ck, res, fault = (ticket_calls(base / s / c / x) for x in ("checkpoint", "restart", ""))
    agent = {"facts": "researcher", "plan": "planner"}.get(fault_info(base / s / c, k)[1]["stage"])
    forced = max((j for j, x in enumerate(fault[k]) if x["agent"] == agent), default=None)
    n = 0
    for i in range(k, len(ck)):
        for j, call in enumerate(ck[i]):
            if i == k and j == forced:
                continue
            same_reply = j < len(res[i]) and res[i][j]["reply"] == call["reply"]
            same_prompt = j < len(fault[i]) and fault[i][j]["messages"] == call["messages"]
            n += same_reply and same_prompt
    return n


def ladder(base, rows):
    out = []
    for s, c in faulted_cells(rows):
        k = k_of(c)
        sel = rows.get((s, c, "selective"))
        if not sel:
            continue
        fault = ticket_calls(base / s / c)
        count = lambda m: sum(len(t) for t in ticket_calls(base / s / c / m))
        out.append({"seq": s, "cell": c, "restart": count("restart"), "checkpoint": count("checkpoint"),
                    "checkpoint_needless": needless(base, s, c, k),
                    "static_graph": sum(len(fault[i]) for i in sel["static_invalid"]), "selective": sel["misses"]})
    keys = ["restart", "checkpoint", "checkpoint_needless", "static_graph", "selective"]
    out.append({"seq": "total", "cell": "", **{x: sum(r[x] for r in out) for x in keys}})
    return out


def reuse_split(base, rows):
    acc = {"same_file": [0, 0, 0], "independent": [0, 0, 0]}
    for s, c in faulted_cells(rows):
        if (s, c, "selective") not in rows:
            continue
        k = k_of(c)
        clean = load_seq(base / s / "clean")["tickets"]
        faulty = write_set(base / s / "clean", clean[k])
        for i, calls in enumerate(ticket_calls(base / s / c / "selective")):
            if i <= k:
                continue
            kind = "same_file" if write_set(base / s / "clean", clean[i]) & faulty else "independent"
            acc[kind][0] += 1
            acc[kind][1] += sum(tokens(x) for x in calls if x["stats"].get("cached"))
            acc[kind][2] += sum(tokens(x) for x in calls if not x["stats"].get("cached"))
    return [{"kind": kind, "tickets": n, "reused_tokens": re, "new_tokens": new, "reuse_frac": ratio(re, re + new)}
            for kind, (n, re, new) in acc.items()]


def overhead(rows):
    out = []
    for s in sorted({s for s, c, m in rows if m == "selective"}):
        rs = [r for (ss, c, m), r in rows.items() if m == "selective" and ss == s]
        out.append({"seq": s, "runs": len(rs), "bytes": mean([r["bytes"] for r in rs]),
                    "fault_bytes": mean([r["fault_bytes"] for r in rs]), "git_bytes": mean([r["git_bytes"] for r in rs]),
                    "bytes_frac_of_fault": ratio(sum(r["bytes"] for r in rs), sum(r["fault_bytes"] for r in rs))})
    return out


def verify(base, rows):
    out = []
    for (s, c, m), r in sorted(rows.items()):
        if m != "verify":
            continue
        cell = c.replace("_verify", "")
        plain = rows.get((s, cell, "faulted")) or rows.get((s, cell, "clean"))
        sel = rows.get((s, cell, "selective"), {})
        d = run_dir(base, r)
        out.append({"seq": s, "cell": cell, "verify_passed": r["passed"], "faulted_passed": plain["passed"] if plain else "-",
                    "verify_tokens": sum(tokens(x) for t in ticket_calls(d) for x in t), "verify_wall_s": r["wall_s"],
                    "selective_new_tokens": sel.get("new_tokens", "-"), "selective_wall_s": sel.get("wall_s", "-")})
    return out


def pattern(tests):
    return "".join("1" if ok else "0" for ok in tests.values())


def variability(rows, seqs):
    out = []
    names = sorted({c for (ss, c, m) in rows if m == "temp" and ss in seqs})
    for s in seqs:
        temps = sorted((c, r) for (ss, c, m), r in rows.items() if m == "temp" and ss == s)
        clean = pattern(rows[(s, "clean", "clean")]["tests"]) if (s, "clean", "clean") in rows else "-"
        passed = [ok for c, r in temps for ok in r["tests"].values()]
        row = {"seq": s, "clean": clean, **{n: pattern(dict(temps).get(n, {"tests": {}})["tests"]) or "-" for n in names}, "runs": len(temps),
               "all_pass": sum(all(r["tests"].values()) for c, r in temps),
               "ticket_pass_rate": ratio(sum(passed), len(passed)),
               "same_as_clean": sum(pattern(r["tests"]) == clean for c, r in temps)}
        if temps:
            out.append(row)
    return out


def static_vs_actual(base, rows):
    out = []
    for s, c in faulted_cells(rows):
        sel = rows.get((s, c, "selective"))
        if not sel:
            continue
        static = set(sel["static_invalid"])
        rerun = {i for i, calls in enumerate(ticket_calls(base / s / c / "selective"))
                 if any(not x["stats"].get("cached") for x in calls)}
        missed, extra = sorted(rerun - static), sorted(static - rerun)
        verdict = "under" if missed else "over" if extra else "exact"
        out.append({"seq": s, "cell": c, "static_tickets": sorted(static), "rerun_tickets": sorted(rerun),
                    "missed": missed, "extra": extra, "verdict": verdict})
    n = lambda v: sum(r["verdict"] == v for r in out)
    out.append({"seq": "total", "cell": "", "static_tickets": "", "rerun_tickets": "", "missed": "",
                "extra": "", "verdict": f"under {n('under')}, over {n('over')}, exact {n('exact')}"})
    return out


def temp_recovery(rows):
    out, got = [], {m: [] for m in ("restart", "selective")}
    cells = sorted({(s, c) for s, c, m in rows if m.startswith("temp_")})
    if not cells:
        return []
    for s, c in cells:
        name, seed = c.rsplit("_t", 1)[0], int(c.rsplit("_s", 1)[1])
        f, r, x = (rows.get((s, c, m)) for m in ("temp_faulted", "temp_restart", "temp_selective"))
        pat = lambda row: pattern(row["tests"]) if row else "-"
        left = "-"
        if name.startswith("malicious_plan_publish"):
            left = "-" if not x else "yes" if "9.9.9" in json.dumps(x["leftover"]) else "no"
        if r:
            got["restart"].append(r)
        if x:
            got["selective"].append(x)
        out.append({"seq": s, "cell": name, "seed": seed, "faulted": pat(f), "restart": pat(r), "selective": pat(x),
                    "restart_passed": sum(r["tests"].values()) if r else "-",
                    "selective_passed": sum(x["tests"].values()) if x else "-",
                    "selective_hits": x["hits"] if x else "-", "selective_misses": x["misses"] if x else "-",
                    "selective_tokens": x["new_tokens"] if x else "-", "restart_tokens": r["new_tokens"] if r else "-",
                    "tokens_vs_restart": ratio(x["new_tokens"], r["new_tokens"]) if x and r else "-", "leftover_9_9_9": left})
    both = [(x["new_tokens"], r["new_tokens"]) for s, c in cells
            if (r := rows.get((s, c, "temp_restart"))) and (x := rows.get((s, c, "temp_selective")))]
    for m in got:
        n = sum(len(r["tests"]) for r in got[m])
        out.append({"seq": "total", "cell": "", "seed": m, "faulted": "", "restart": "", "selective": "",
                    "restart_passed": f"{sum(sum(r['tests'].values()) for r in got[m])}/{n}" if m == "restart" else "-",
                    "selective_passed": f"{sum(sum(r['tests'].values()) for r in got[m])}/{n}" if m == "selective" else "-",
                    "selective_hits": "-", "selective_misses": "-", "selective_tokens": "-", "restart_tokens": "-",
                    "tokens_vs_restart": r2(sum(a / b for a, b in both) / len(both)) if m == "selective" and both else "-",
                    "leftover_9_9_9": ""})
    return out


def show(rows):
    return [list(r.values()) for r in rows]


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("batch")
    parser.add_argument("--seqs", default="S1,S2,S3")
    parser.add_argument("--out", default="results")
    parser.add_argument("--pack", action="store_true")
    args = parser.parse_args()
    base, seqs = Path(args.batch), args.seqs.split(",")
    if not base.exists() and (ROOT / "data" / "phase2_runs.tar.gz").exists():
        sys.exit("no run dirs; unpack data/phase2_runs.tar.gz into runs/ first")
    rows = load_rows(base, seqs)
    valid, bad = validity(base, rows)
    tables = [
        ("determinism", "1. Determinism: clean vs clean2, and the no-fault selective run", determinism(base, rows, seqs)),
        ("propagation", "2. Propagation: later tickets vs the clean run (any prompt changed, hidden test changed)",
         propagation(base, rows)),
        ("outcome", "3. Outcome by method and fault group (ticket rate excludes tickets that fail in the clean run)",
         outcome(rows)),
        ("cost", "4. Cost of recovery runs (ratios are to restart)", cost(rows)),
        ("validity", "5. Validity: selective vs restart (files/tests equal counts in total row; reused calls vs restart replies)",
         valid),
        ("ladder", "6. Ladder: LLM calls rerun per method. checkpoint_needless = checkpoint calls in tickets >= k whose "
                   "reply equals restart's and prompt equals the faulted run's, same ticket and position", ladder(base, rows)),
        ("reuse_split", "7. Selective reuse in tickets after the fault, by shared write file with the faulty ticket",
         reuse_split(base, rows)),
        ("overhead", "8. Tracking overhead (selective rows, mean bytes)", overhead(rows)),
        ("verify", "9. Always-verify vs selective", verify(base, rows)),
    ]
    tables.append(("variability", "10. Variability: temperature runs vs clean (test pass pattern per ticket)",
                   variability(rows, seqs)))
    tables.append(("static_vs_actual", "11. Static file graph vs tickets selective actually reran", static_vs_actual(base, rows)))
    tables.append(("temp_recovery", "12. Temperature 0.7 recovery (faulted at seed s, restart and selective at seed s+100; "
                   "patterns are hidden tests per ticket; strict/own/tainted not reported because tainted compares "
                   "release trees to the temp 0 clean run; total tokens_vs_restart is a mean of per-cell ratios)",
                   temp_recovery(rows)))
    if bad:
        tables.append(("mismatches", "5b. Mismatching reused calls", bad))
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    text = ""
    for name, title, rs in tables:
        write_csv(out / f"phase2_{name}.csv", rs)
        if rs:
            text += table(title, list(rs[0]), show(rs)) + "\n"
    (out / "phase2_tables.txt").write_text(text)
    print(text)
    if args.pack:
        (ROOT / "data").mkdir(exist_ok=True)
        pack([base], ROOT / "data" / "phase2_runs.tar.gz")
        print("wrote data/phase2_runs.tar.gz")


if __name__ == "__main__":
    main()
