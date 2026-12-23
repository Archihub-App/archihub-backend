"""Workers and beat log like the web process: same format, one id per job."""

from __future__ import annotations

import json
import subprocess
import sys

PROGRAM = """
import logging, sys
from archihub.worker.celery_app import celery_app
from celery.signals import task_prerun, task_postrun

celery_app.log.setup(loglevel="{level}", redirect_stdouts=False)
logger = logging.getLogger("archihub.some.task")
logger.info("startup")
task_prerun.send(sender=None, task_id="task-1")
logger.warning("working")
task_postrun.send(sender=None, task_id="task-1")
logger.warning("idle")
"""


def _lines(level):
    import os

    env = {**os.environ, "FASTAPI_ENV": "PROD", "PYTHONPATH": os.pathsep.join(p for p in sys.path if p)}
    result = subprocess.run(
        [sys.executable, "-c", PROGRAM.format(level=level)],
        capture_output=True, text=True, check=True, env=env,
    )
    return [json.loads(line) for line in result.stdout.splitlines() if line.strip()]


def test_a_jobs_lines_carry_its_id_and_the_others_do_not():
    lines = [line for line in _lines("INFO") if line["logger"] == "archihub.some.task"]
    assert [(line["message"], line["request_id"]) for line in lines] == [
        ("startup", "-"), ("working", "task-1"), ("idle", "-"),
    ]


def test_the_level_asked_of_celery_is_the_one_applied():
    messages = [line["message"] for line in _lines("WARNING")]
    assert "startup" not in messages and "working" in messages
