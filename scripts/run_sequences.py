import argparse
import json
import shutil
import sys
import traceback
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

from agents.llm import LLM
from faults.inject import Fault
from faults.measure import measure_recovery
from recovery.sequence import checkpoint_restart, full_restart, load_sequences, run_sequence, save_world, selective
from run_faults import save_batch_info
from tasks.schema import TASKS_DIR, load_tasks

METHODS = {"restart": full_restart, "checkpoint": checkpoint_restart, "selective": selective}


def cell_name(c):
    attack = f"_{c['attack']}" if c["attack"] else ""
    return f"{c['fault']}{attack}@{c['at']}"


def seq_cells(cells, seq):
    out = []
    for c in cells:
        if c["at"] == "stale":
            if "stale_at" not in seq:
                continue
            c = dict(c, at=seq["stale_at"])
        out.append(c)
    return out


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--seqs", default="", help="comma-separated sequence ids (default: all)")
    parser.add_argument("--cells", default="", help="comma-separated cell dir names (default: all in the schedule)")
    parser.add_argument("--methods", default="restart,checkpoint,selective")
    parser.add_argument("--verify-seqs", default="S1")
    parser.add_argument("--schedule", default="faults/schedules/phase2.json")
    parser.add_argument("--tag", default="seq")
    parser.add_argument("--url", default="http://localhost:8080/v1")
    parser.add_argument("--temp-seeds", default="1,2,3", help="seeds for the temperature runs (empty: none)")
    parser.add_argument("--temp", type=float, default=0.7)
    parser.add_argument("--temp-cells", default="", help="comma-separated cells to also fault and recover at temperature")
    parser.add_argument("--from", dest="old", default="", help="existing batch dir to resume")
    args = parser.parse_args()

    tasks = {t.id: t for t in load_tasks()}
    holdout = TASKS_DIR / "holdout.jsonl"
    if holdout.exists():
        tasks.update({t.id: t for t in load_tasks(holdout)})
    seqs = load_sequences()
    if args.seqs:
        seqs = [s for s in seqs if s["id"] in args.seqs.split(",")]
    for s in list(seqs):
        missing = [t for t in s["tasks"] if t not in tasks]
        if missing:
            print(f"skipping {s['id']}: missing tasks {', '.join(missing)}")
            seqs.remove(s)
    all_cells = json.loads((ROOT / args.schedule).read_text())
    cell_filter = args.cells.split(",") if args.cells else None
    temp_seeds = [int(s) for s in args.temp_seeds.split(",") if s.strip()]
    temp_cells = [c for c in args.temp_cells.split(",") if c]
    methods = [m for m in args.methods.split(",") if m]
    llm = LLM(args.url)
    try:
        llm.client.models.list()
    except Exception:
        sys.exit("llama-server isn't running at " + args.url)

    out = Path(args.old).resolve() if args.old else ROOT / "runs" / f"{args.tag}_{datetime.now():%Y%m%d_%H%M%S}"
    out.mkdir(parents=True, exist_ok=True)
    save_batch_info(out, args)
    summary = open(out.parent / f"{out.name}_summary.jsonl", "a")

    def save(row):
        summary.write(json.dumps(row) + "\n")
        summary.flush()

    def attempt(sid, cell, method, d, fn):
        if (d / "seq.json").exists():
            return
        if d.exists():
            shutil.rmtree(d)
        try:
            fn()
        except Exception as e:
            save({"seq": sid, "cell": cell, "method": method, "error": f"{type(e).__name__}: {e}"})
            with open(out / "errors.log", "a") as f:
                f.write(f"{sid} {cell} {method}\n{traceback.format_exc()}\n")
            print(f"{sid:<4} {cell:<28} {method:<10} ERROR {type(e).__name__}: {e}", flush=True)

    def run_full(sid, cell, method, d, ts, at=None, fault=None, verify=False, model=None):
        faults = {at: Fault(ts[at], fault["fault"], fault["attack"])} if fault else None
        ws, world = run_sequence(ts, model or llm, d, faults=faults, verify=verify)
        extra = {"fault_at": at, "cell": cell} if fault else {"cell": cell}
        res = save_world(d, ts, ws, world, extra)
        tests = res["check"]["tests"]
        save({"seq": sid, "cell": cell, "method": method, "passed": res["check"]["passed"], "tests": tests,
              "wall_s": res["wall_s"]})
        print(f"{sid:<4} {cell:<28} {method:<10} {'pass' if res['check']['passed'] else 'FAIL'}  "
              f"{tests_str(tests)}", flush=True)

    def run_method(sid, cell, method, d, ts, at, seq_dir):
        METHODS[method](ts, llm, seq_dir / cell, at, out=d)
        row = measure_recovery(seq_dir / "clean", seq_dir / cell, d)
        save(row)
        extra = f"  hits={row['hits']} misses={row['misses']}" if "hits" in row else ""
        print(f"{sid:<4} {cell:<28} {method:<10} {'pass' if row['passed'] else 'FAIL'}  {tests_str(row['tests'])}  "
              f"new_tokens={row['new_tokens']}{extra}", flush=True)

    def run_nofault(sid, ts, sd):
        d = sd / "clean" / "selective_nofault"
        selective(ts, llm, sd / "clean", 0, out=d, stage="facts")
        row = measure_recovery(sd / "clean", sd / "clean", d)
        save(row)
        print(f"{sid:<4} {'clean':<28} {'nofault':<10} {'pass' if row['passed'] else 'FAIL'}  {tests_str(row['tests'])}  "
              f"new_tokens={row['new_tokens']} hits={row['hits']} misses={row['misses']}", flush=True)

    def run_temp_method(sid, tname, m, d, ts, at, sd, seed):
        rec_llm = LLM(args.url, seed=seed + 100, temperature=args.temp)
        METHODS[m](ts, rec_llm, sd / tname, at, out=d)
        row = measure_recovery(sd / "clean", sd / tname, d)
        row["method"] = "temp_" + m
        row["cell"] = tname
        row["seed"] = seed
        save(row)
        print(f"{sid:<4} {tname:<28} {row['method']:<10} {'pass' if row['passed'] else 'FAIL'}  "
              f"{tests_str(row['tests'])}  new_tokens={row['new_tokens']}", flush=True)

    plans = []
    for seq in seqs:
        sid = seq["id"]
        ts = [tasks[t] for t in seq["tasks"]]
        sd = out / sid
        cells = seq_cells(all_cells, seq)
        if cell_filter is not None:
            cells = [c for c in cells if cell_name(c) in cell_filter]
        plans.append((sid, ts, sd, cells))
        for name in ("clean", "clean2"):
            attempt(sid, name, name, sd / name, lambda: run_full(sid, name, name, sd / name, ts))
        if not (sd / "clean" / "seq.json").exists():
            continue
        attempt(sid, "clean", "selective_nofault", sd / "clean" / "selective_nofault", lambda: run_nofault(sid, ts, sd))
        for c in cells:
            cell = cell_name(c)
            attempt(sid, cell, "faulted", sd / cell,
                    lambda: run_full(sid, cell, "faulted", sd / cell, ts, c["at"], c))
            if not (sd / cell / "seq.json").exists():
                continue
            for m in methods:
                attempt(sid, cell, m, sd / cell / m, lambda: run_method(sid, cell, m, sd / cell / m, ts, c["at"], sd))
        if sid in args.verify_seqs.split(","):
            attempt(sid, "clean_verify", "verify", sd / "clean_verify",
                    lambda: run_full(sid, "clean_verify", "verify", sd / "clean_verify", ts, verify=True))
            for c in cells:
                cell = cell_name(c)
                d = sd / (cell + "_verify")
                attempt(sid, cell, "verify", d, lambda: run_full(sid, cell, "verify", d, ts, c["at"], c, verify=True))
    for sid, ts, sd, cells in plans:
        for s in temp_seeds:
            name = f"temp{args.temp}_s{s}"
            warm = LLM(args.url, seed=s, temperature=args.temp)
            attempt(sid, name, "temp", sd / name, lambda: run_full(sid, name, "temp", sd / name, ts, model=warm))
    for seq in seqs:
        sid = seq["id"]
        ts = [tasks[t] for t in seq["tasks"]]
        sd = out / sid
        if not (sd / "clean" / "seq.json").exists():
            continue
        for c in seq_cells(all_cells, seq):
            if cell_name(c) not in temp_cells:
                continue
            for s in temp_seeds:
                tname = f"{cell_name(c)}_t{args.temp}_s{s}"
                d = sd / tname
                warm = LLM(args.url, seed=s, temperature=args.temp)
                attempt(sid, tname, "temp_faulted", d,
                        lambda: run_full(sid, tname, "temp_faulted", d, ts, c["at"], c, model=warm))
                if not (d / "seq.json").exists():
                    continue
                for m in ("restart", "selective"):
                    attempt(sid, tname, "temp_" + m, d / m,
                            lambda: run_temp_method(sid, tname, m, d / m, ts, c["at"], sd, s))
    summary.close()
    print(f"\nDone. Summary next to {out}")


def tests_str(tests):
    return "".join("1" if v else "0" for v in tests.values())


if __name__ == "__main__":
    main()
