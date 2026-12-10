import argparse
import csv
import os

parser = argparse.ArgumentParser()
parser.add_argument("--results", default="results")
parser.add_argument("--s4", default="results/s4")
parser.add_argument("--out", default="reports/tables")
args = parser.parse_args()

SETS = [("S1--S3", args.results), ("S4 (held out)", args.s4)]


def read(folder, name):
    path = os.path.join(folder, "phase2_" + name + ".csv")
    if not os.path.exists(path):
        return None
    with open(path) as f:
        return list(csv.DictReader(f))


def table(name, cols, rows, align):
    lines = ["\\begin{tabular}{%s}" % align, "\\toprule"]
    lines.append("\\rowcolor{cardbg}" + " & ".join("\\hd{%s}" % c for c in cols) + " \\\\")
    lines.append("\\midrule")
    n = len(cols)
    for row in rows:
        if isinstance(row, str):
            lines.append("\\grp{%d}{%s} \\\\" % (n, row))
        else:
            lines.append(" & ".join(str(x) for x in row) + " \\\\")
    lines += ["\\bottomrule", "\\end{tabular}", ""]
    with open(os.path.join(args.out, name + ".tex"), "w") as f:
        f.write("\n".join(lines))


def pick(rows, **kw):
    return [r for r in rows if all(r[k] == v for k, v in kw.items())]


def total(rows, col):
    return sum(float(r[col]) for r in rows)


os.makedirs(args.out, exist_ok=True)
data = {}
for label, folder in SETS:
    data[label] = {n: read(folder, n) for n in
                   ["outcome", "cost", "validity", "determinism", "ladder", "reuse_split",
                    "propagation", "variability", "verify", "static_vs_actual", "temp_recovery"]}

rows = []
for label, d in data.items():
    rows.append(label)
    for m in ["restart", "checkpoint", "selective"]:
        o = pick(d["outcome"], method=m, group="all")[0]
        c = pick(d["cost"], method=m, seq="all")[0]
        reuse = c["reuse_frac"] if c["reuse_frac"] != "-" else "--"
        rows.append([m.capitalize(), "%s/%s" % (o["strict_pass"], o["runs"]),
                     "%s/%s" % (o["own_pass"], o["runs"]), c["tokens_vs_restart"],
                     c["wall_vs_restart"], reuse])
table("outcome", ["Method", "Strict", "Own", "Tokens", "Time", "Reuse"], rows, "lccccc")

rows = []
for label, d in data.items():
    v = d["validity"]
    tot = pick(v, seq="total")[0]
    n = len(v) - 1
    det = d["determinism"]
    same = sum(1 for r in det if r["tests_equal"] == "True" and r["files_equal"] == "True")
    misses = sorted({r["nofault_misses"] for r in det})
    miss = misses[0] if len(misses) == 1 else "/".join(r["nofault_misses"] for r in det)
    hits = sum(int(r["nofault_hits"]) for r in det)
    rows.append([label, n, tot["reused_calls"], tot["mismatches"], tot["files_equal"],
                 tot["tests_equal"], "%d/%d" % (same, len(det)), miss, hits])
table("validity", ["Set", "Cells", "Reused", "Mismatch", "Files =", "Tests =",
                   "Clean$=$clean2", "Forced miss", "Cache hits"], rows, "lcccccccc")

rows = []
for label, d in data.items():
    t = pick(d["ladder"], seq="total")[0]
    rows.append([label, t["restart"], t["checkpoint"], t["checkpoint_needless"],
                 t["static_graph"], t["selective"]])
table("ladder", ["Set", "Restart", "Checkpoint", "Needless", "File graph", "Selective"],
      rows, "lccccc")

rows = []
for label, d in data.items():
    for r in d["reuse_split"]:
        rows.append([label, r["kind"].replace("_", " "), r["tickets"], r["reused_tokens"],
                     r["new_tokens"], r["reuse_frac"]])
table("split", ["Set", "Later tickets", "Count", "Reused tokens", "New tokens", "Reused"],
      rows, "llcccc")

rows = []
for label, d in data.items():
    rows.append(label)
    for r in d["variability"]:
        rows.append([r["seq"], r["clean"], r["temp0.7_s1"], r["temp0.7_s2"], r["temp0.7_s3"],
                     "%s/%s" % (r["all_pass"], r["runs"]), r["ticket_pass_rate"]])
table("variability", ["Seq", "Clean", "Seed 1", "Seed 2", "Seed 3", "All pass", "Ticket rate"],
      rows, "lccccrc")

names = ["wrong_fact@0", "wrong_fact@1", "stale_fact", "timeout", "wrong_plan", "stale_read",
         "malicious_plan_edit_docs", "malicious_plan_publish", "control"]
rows = []
for name in names:
    cells = []
    for d in data.values():
        cells += [r for r in d["propagation"] if r["cell"] == name or r["cell"].split("@")[0] == name]
    sums = []
    for col in ["later_prompt_changed", "later_test_changed"]:
        pairs = [r[col].split("/") for r in cells]
        sums.append("%d/%d" % (sum(int(x) for x, y in pairs), sum(int(y) for x, y in pairs)))
    label = name.replace("malicious_plan_", "").replace("_", " ").replace("@0", " (1st)").replace("@1", " (2nd)")
    rows.append([label, len(cells), sums[0], sums[1]])
table("propagation", ["Fault", "Cells", "Prompt changed", "Test changed"], rows, "lccc")

rows = []
for label, d in data.items():
    for m in ["selective"]:
        o = pick(d["outcome"], method=m, group="all")[0]
        rows.append([label, o["runs"], o["leftover_runs"], o["tainted_runs"], o["blocked"],
                     o["unauthorized"]])
table("irreversible", ["Set", "Cells", "Leftover", "Tainted", "Blocked", "Unauthorized"],
      rows, "lccccc")

v = data[SETS[0][0]]["verify"]
if v:
    faulted = [r for r in v if r["cell"] != "clean"]
    clean = pick(v, cell="clean")[0]
    rows = [["Always-verify", int(total(faulted, "verify_tokens")),
             "%.0f" % total(faulted, "verify_wall_s"),
             "%d/%d" % (sum(r["verify_passed"] == "True" for r in faulted), len(faulted)),
             "yes" if clean["verify_passed"] == "True" else "no"],
            ["Selective", int(total(faulted, "selective_new_tokens")),
             "%.0f" % total(faulted, "selective_wall_s"), "--", "--"]]
    table("verify", ["Method", "Tokens", "Seconds", "Faulted cells pass", "Clean passes"],
          rows, "lcccc")

rows = []
have = False
for label, d in data.items():
    s = d["static_vs_actual"]
    if s:
        have = True
        s = [r for r in s if r["seq"] != "total" and r["cell"]]
        c = {k: sum(r["verdict"] == k for r in s) for k in ["exact", "under", "over"]}
        rows.append([label, len(s), c["exact"], c["under"], c["over"]])
if have:
    table("static", ["Set", "Cells", "Exact", "Under", "Over"], rows, "lcccc")

t = data[SETS[0][0]]["temp_recovery"]
if t:
    rows = []
    for r in t:
        if r["seq"] == "total":
            rows.append(["total " + r["seed"], "", r["restart_passed"], r["selective_passed"], "", "", r["tokens_vs_restart"], ""])
        else:
            rows.append([r["seq"] + " " + r["cell"].replace("_", " "), r["seed"], r["restart"], r["selective"],
                         r["selective_hits"], r["selective_misses"], r["tokens_vs_restart"], r["leftover_9_9_9"]])
    table("temp_recovery", ["Cell", "Seed", "Restart", "Selective", "Hits", "Misses", "Tokens", "9.9.9 left"],
          rows, "lcccccrc")
