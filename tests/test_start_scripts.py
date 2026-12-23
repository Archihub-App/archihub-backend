"""The container entrypoints: what a stop and a restart do to the process they run."""

from __future__ import annotations

import os
import shutil
import signal
import subprocess
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent

pytestmark = pytest.mark.skipif(shutil.which("bash") is None, reason="needs bash")

#: Stands in for uvicorn and celery: takes a moment to finish what it is doing.
CHILD = """#!/bin/bash
echo "start $$" >> "$EVENTS"
trap 'sleep 0.6; echo "end $$" >> "$EVENTS"; exit 0' TERM
while true; do sleep 0.05; done
"""


@pytest.fixture
def run(tmp_path):
    events = tmp_path / "events"
    events.write_text("")
    binaries = tmp_path / "bin"
    binaries.mkdir()
    for name in ("uvicorn", "celery"):
        path = binaries / name
        path.write_text(CHILD)
        path.chmod(0o755)

    started = []

    def launch(script, **env):
        base = {k: v for k, v in os.environ.items() if not k.startswith(("ELASTIC", "CELERY"))}
        process = subprocess.Popen(
            ["bash", str(ROOT / script)],
            cwd=tmp_path,
            env={**base, "PATH": f"{binaries}:{os.environ['PATH']}", "EVENTS": str(events),
                 "FASTAPI_ENV": "PROD", **env},
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True,
        )
        started.append(process)
        return process, lambda: [line.split()[0] for line in events.read_text().splitlines()]

    yield launch
    for process in started:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        process.wait(5)


def _until(condition, seconds=5):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.02)
    return False


@pytest.mark.parametrize("script", ["start.sh", "start_celery.sh"])
def test_a_stop_waits_for_the_work_in_progress(run, script):
    process, events = run(script)
    assert _until(lambda: events() == ["start"])
    time.sleep(0.2)

    process.send_signal(signal.SIGTERM)
    process.wait(5)
    assert events() == ["start", "end"]


def test_the_backend_is_replaced_only_once_it_has_released_the_port(run):
    process, events = run("start.sh")
    assert _until(lambda: events() == ["start"])
    time.sleep(0.2)

    process.send_signal(signal.SIGHUP)
    assert _until(lambda: len(events()) >= 3)
    assert events() == ["start", "end", "start"]


def test_a_stop_during_a_worker_restart_waits_for_both_workers(run):
    process, events = run("start_celery.sh")
    assert _until(lambda: events() == ["start"])
    time.sleep(0.2)

    process.send_signal(signal.SIGHUP)
    assert _until(lambda: events().count("start") == 2)
    time.sleep(0.2)
    process.send_signal(signal.SIGTERM)
    process.wait(5)
    assert events().count("end") == 2


@pytest.mark.parametrize("script", ["start.sh", "start_celery.sh"])
def test_a_stop_while_waiting_for_the_index_does_not_start_anything(run, script):
    process, events = run(script, ELASTIC_DOMAIN="http://127.0.0.9", ELASTIC_PORT="9")
    time.sleep(0.5)
    process.send_signal(signal.SIGTERM)
    process.wait(8)
    assert events() == []
