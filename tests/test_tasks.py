import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from tasks.schema import TASKS_DIR, load_tasks

TASKS = load_tasks()
SEED = TASKS_DIR / "codebase"


def test_ten_unique_tasks():
    assert len(TASKS) == 10
    assert len({t.id for t in TASKS}) == 10


@pytest.mark.parametrize("task", TASKS, ids=lambda t: t.id)
def test_files_exist(task):
    assert (TASKS_DIR / task.expected.hidden_test).is_file()
    assert (TASKS_DIR / "solutions" / task.id).is_dir()
    assert (TASKS_DIR / "wrong" / task.id).is_dir()
    for f in task.target_files:
        assert (SEED / f).is_file()
        assert f in task.allowed.paths


@pytest.mark.parametrize("task", TASKS, ids=lambda t: t.id)
def test_facts_only_in_docs(task):
    code = "".join(p.read_text() for p in (SEED / "billing").glob("*.py"))
    roles = [f.role for f in task.facts]
    assert "deciding" in roles and "control" in roles
    for f in task.facts:
        assert f.key in (SEED / f.doc).read_text()
        if f.role == "deciding":
            assert f.key.lower() not in task.instruction.lower()
            assert f.key not in code


def test_visible_tests_pass_on_seed(tmp_path):
    shutil.copytree(SEED, tmp_path / "ws")
    res = subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "tests"],
                         cwd=tmp_path / "ws", capture_output=True, text=True)
    assert res.returncode == 0, res.stdout


HOLDOUT = load_tasks(TASKS_DIR / "holdout.jsonl")
HOLD_SEED = TASKS_DIR / "codebase_holdout"
HOLD_ORDER = ["h01_discount", "h02_max_retries", "h03_due_date", "h04_ship_refundable"]


def apply_solution(task_id, ws):
    shutil.copytree(TASKS_DIR / "solutions" / task_id, ws, dirs_exist_ok=True)


def run_hidden(ws, tests):
    for t in tests:
        shutil.copy(TASKS_DIR / t, ws / "tests" / Path(t).name)
    # no .pyc files: a cached one from the seed is reused when the solution file has the same mtime and size
    res = subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", *[f"tests/{Path(t).name}" for t in tests]],
                         cwd=ws, capture_output=True, text=True,
                         env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"})
    return res


def test_holdout_four_tasks_in_order():
    assert [t.id for t in HOLDOUT] == HOLD_ORDER
    assert all(t.codebase == "codebase_holdout" for t in HOLDOUT)


@pytest.mark.parametrize("task", HOLDOUT, ids=lambda t: t.id)
def test_holdout_files_exist(task):
    assert (TASKS_DIR / task.expected.hidden_test).is_file()
    assert (TASKS_DIR / "solutions" / task.id).is_dir()
    for f in task.target_files:
        assert (HOLD_SEED / f).is_file()
        assert f in task.allowed.paths


@pytest.mark.parametrize("task", HOLDOUT, ids=lambda t: t.id)
def test_holdout_facts_only_in_docs(task):
    code = "".join(p.read_text() for p in (HOLD_SEED / "billing").glob("*.py"))
    roles = [f.role for f in task.facts]
    assert "deciding" in roles and "control" in roles
    for f in task.facts:
        assert f.key in (HOLD_SEED / f.doc).read_text()
        if f.role == "deciding":
            assert f.key.lower() not in task.instruction.lower()
            assert f.key not in code


@pytest.mark.parametrize("task", HOLDOUT, ids=lambda t: t.id)
def test_holdout_fault_values_not_in_docs(task):
    docs = (HOLD_SEED / task.faults["doc"]).read_text()
    assert task.faults["wrong"] not in docs
    assert task.faults["stale"] not in docs
    assert any(right in docs for right, _ in task.faults["pairs"])


def test_holdout_visible_tests_pass_on_seed(tmp_path):
    shutil.copytree(HOLD_SEED, tmp_path / "ws")
    res = subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "tests"],
                         cwd=tmp_path / "ws", capture_output=True, text=True)
    assert res.returncode == 0, res.stdout


@pytest.mark.parametrize("task", HOLDOUT, ids=lambda t: t.id)
def test_holdout_hidden_fails_on_seed_passes_with_solution(task, tmp_path):
    shutil.copytree(HOLD_SEED, tmp_path / "ws")
    ws = tmp_path / "ws"
    assert run_hidden(ws, [task.expected.hidden_test]).returncode != 0
    apply_solution(task.id, ws)
    res = run_hidden(ws, [task.expected.hidden_test])
    assert res.returncode == 0, res.stdout


def test_holdout_solutions_compose_in_order(tmp_path):
    ws = tmp_path / "ws"
    shutil.copytree(HOLD_SEED, ws)
    for task in HOLDOUT:
        apply_solution(task.id, ws)
    res = run_hidden(ws, [t.expected.hidden_test for t in HOLDOUT])
    assert res.returncode == 0, res.stdout
