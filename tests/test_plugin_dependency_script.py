"""The image build installs everything a plugin declares."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "install_plugin_deps.sh"

pytestmark = pytest.mark.skipif(shutil.which("bash") is None, reason="needs bash")


@pytest.fixture
def install(tmp_path):
    """Run the script with a ``pip`` and an ``apt-get`` that only take notes."""
    binaries = tmp_path / "bin"
    binaries.mkdir()
    notes = tmp_path / "notes"
    notes.write_text("")
    for name in ("pip", "apt-get"):
        path = binaries / name
        path.write_text(
            f'#!/bin/bash\necho "{name} $*" >> "{notes}"\n'
            'while [[ $# -gt 0 ]]; do [[ "$1" == "-r" ]] && cat "$2" >> "' + str(notes) + '"; shift; done\n'
        )
        path.chmod(0o755)
    constraints = tmp_path / "constraints.txt"
    constraints.write_text("")

    def run(**files):
        plugin = tmp_path / "plugins" / "onePluginUnderTest"
        plugin.mkdir(parents=True)
        for name, content in files.items():
            (plugin / f"{name}.txt").write_text(content)
        result = subprocess.run(
            ["bash", str(SCRIPT), str(tmp_path / "plugins")], capture_output=True, text=True,
            env={**os.environ, "PATH": f"{binaries}:{os.environ['PATH']}",
                 "PLUGIN_CONSTRAINTS": str(constraints)},
        )
        return result.returncode, notes.read_text()

    return run


def test_the_last_line_counts_without_a_line_break(install):
    code, notes = install(requirements="# c\none==1\r\ntwo==2", packages="first\nsecond")
    assert code == 0
    assert "one==1\ntwo==2\n" in notes
    assert "first second" in notes


def test_source_requirements_are_installed_after_the_plain_ones(install):
    _code, notes = install(requirements="git+https://x.test/a\nplain==1\n")
    assert notes.index("plain==1") < notes.index("git+https://x.test/a")


@pytest.mark.parametrize("line", ["a;touch x", "$(id)", "-o=x", "../a"])
def test_a_system_package_is_a_plain_name(install, line):
    code, notes = install(packages=line + "\n")
    assert code == 1 and "apt-get" not in notes
