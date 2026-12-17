"""Exercise the local Make entry points without running nested test suites."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

import pytest


COVERAGE = ["--cov=src/ai_r", "--cov-fail-under=85", "--cov-report=term"]
QUEUE = """
import fcntl, os, subprocess, sys
from pathlib import Path
root = Path.cwd()
args = sys.argv[1:]
assert args[:4] == ["run", "--project", "ai-r", "--mode"]
assert args[5] == "--"
assert args[6] in ("pytest", "sh")
assert not os.getenv("INSIDE_STUB_QUEUE"), "recursive queue invocation"
os.environ["INSIDE_STUB_QUEUE"] = "1"
(root / ("queued-" + args[4])).write_text(os.environ["HOME"])
if os.getenv("AGENTS_TEST_QUEUE_HOLDER") == "unverified-parent":
    sys.exit(125)
if os.getenv("QUEUE_FAIL"):
    sys.exit(37)
with open("slot", "w") as slot:
    fcntl.flock(slot, fcntl.LOCK_EX)
    sys.exit(subprocess.call(args[6:]))
"""
RUNNER = """
import json, os, sys, time
from pathlib import Path
def log(event):
    with open("events", "a") as stream:
        print(json.dumps([event, os.environ["HOME"], sys.argv[1:]]), file=stream)
log("start")
if os.getenv("COMPETE"):
    end = time.monotonic() + 3
    while len(list(Path.cwd().glob("queued-*"))) < 2:
        assert time.monotonic() < end
        time.sleep(.01)
    time.sleep(.05)
log("end")
sys.exit(int(os.getenv("TEST_EXIT", "0")))
"""


@pytest.fixture
def local(tmp_path):
    shutil.copyfile(Path(__file__).resolve().parents[1] / "Makefile", tmp_path / "Makefile")
    home = tmp_path / "developer home"
    queue = home / ".agents/scripts/test_queue.py"
    queue.parent.mkdir(parents=True)
    queue.write_text(QUEUE)
    runner = tmp_path / "pytest"
    runner.write_text(f"#!{sys.executable}\n" + RUNNER)
    runner.chmod(0o700)
    env = dict(
        HOME=str(home),
        TMPDIR=str(tmp_path),
        PATH=str(tmp_path) + os.pathsep + os.environ["PATH"],
        LC_ALL="C",
    )

    def launch(target, **extra):
        return subprocess.Popen(
            ["make", target],
            cwd=tmp_path,
            env={**env, **extra},
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )

    return home, queue, launch


def events(root):
    return [json.loads(line) for line in (root / "events").read_text().splitlines()]


@pytest.mark.parametrize(
    "target,args",
    [
        ("test", COVERAGE),
        ("test-hermetic", ["-m", "not host", *COVERAGE]),
        ("test-host", ["-m", "host"]),
    ],
)
def test_local_queue(local, tmp_path, target, args):
    home, _, launch = local
    proc = launch(target)
    output, _ = proc.communicate(timeout=10)
    assert proc.returncode == 0, output
    assert (tmp_path / f"queued-{target}").read_text() == str(home)
    start, end = events(tmp_path)
    assert start[2] == args and end == ["end", *start[1:]]
    assert (start[1] != str(home)) == (target == "test-hermetic")


@pytest.mark.parametrize("case", ["missing", "ci"])
def test_direct_hermetic(local, tmp_path, case):
    home, queue, launch = local
    if case == "missing":
        queue.unlink()
    proc = launch("test-hermetic", CI="true" if case == "ci" else "")
    output, _ = proc.communicate(timeout=10)
    assert proc.returncode == 0, output
    assert not list(tmp_path.glob("queued-*"))
    start, end = events(tmp_path)
    assert start[1] != str(home)
    assert start[2] == ["-m", "not host", *COVERAGE]


@pytest.mark.parametrize("env,code", [({"QUEUE_FAIL": "1"}, 37), ({"TEST_EXIT": "23"}, 23)])
def test_failure_never_retries(local, tmp_path, env, code):
    _, _, launch = local
    proc = launch("test-hermetic", **env)
    output, _ = proc.communicate(timeout=10)
    assert proc.returncode == 2 and f"Error {code}" in output, output
    if code == 37:
        assert not (tmp_path / "events").exists()
    else:
        assert [e[0] for e in events(tmp_path)] == ["start", "end"]


def test_unverified_holder_refusal_is_final(local, tmp_path):
    home, _, launch = local
    proc = launch("test-hermetic", AGENTS_TEST_QUEUE_HOLDER="unverified-parent")
    output, _ = proc.communicate(timeout=10)
    assert proc.returncode == 2 and "Error 125" in output, output
    assert (tmp_path / "queued-test-hermetic").read_text() == str(home)
    assert not (tmp_path / "events").exists()


@pytest.mark.parametrize("holder", ["", "fabricated"])
def test_competing_targets_share_slot(local, tmp_path, holder):
    _, _, launch = local
    jobs = [
        launch("test", COMPETE="1"),
        launch("test-host", COMPETE="1", AGENTS_TEST_QUEUE_HOLDER=holder),
    ]
    outputs = [job.communicate(timeout=10)[0] for job in jobs]
    assert all(job.returncode == 0 for job in jobs), outputs
    assert [e[0] for e in events(tmp_path)] == ["start", "end", "start", "end"]
