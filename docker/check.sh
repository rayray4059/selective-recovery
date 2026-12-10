set -e
git init -q && git add -A && git commit -qm snapshot
python3 -m pytest -q tests
mkdir -p runs
tar xzf data/phase1_runs.tar.gz -C runs
tar xzf data/phase2_runs.tar.gz -C runs
batch=runs/seq_20261208_204038
python3 scripts/analyze.py --out /tmp/p1 > /dev/null
python3 scripts/analyze_seq.py $batch --seqs S1,S2,S3 --out /tmp/p2 > /dev/null
python3 scripts/analyze_seq.py $batch --seqs S4 --out /tmp/p2s4 > /dev/null
diff /tmp/p1/tables.txt results/tables.txt
diff /tmp/p2/phase2_tables.txt results/phase2_tables.txt
diff /tmp/p2s4/phase2_tables.txt results/s4/phase2_tables.txt
echo tables match
