from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from morning_star_review import setup_agent
from morning_star_review._version import __version__


def test_check_reports_a_missing_environment(tmp_path: Path) -> None:
    with pytest.raises(setup_agent.SetupError, match="does not exist"):
        setup_agent.check_agent_python(tmp_path / "bin" / "python")
    assert setup_agent.run_setup(check=True, venv=tmp_path / "v") == 1


def test_check_accepts_a_working_interpreter(tmp_path: Path) -> None:
    py = tmp_path / "v" / "bin" / "python"
    py.parent.mkdir(parents=True)
    answer = json.dumps({"version": __version__, "mistralai": "3.7.0"})
    py.write_text(f"#!/bin/sh\necho '{answer}'\n")
    py.chmod(0o755)
    assert setup_agent.check_agent_python(py) == {"version": __version__, "mistralai": "3.7.0"}
    assert setup_agent.run_setup(check=True, venv=tmp_path / "v") == 0


def test_run_setup_verifies_current_interpreter() -> None:
    versions = setup_agent.check_agent_python(Path(sys.executable))
    assert versions["version"] == __version__
    assert versions["mistralai"]
    assert setup_agent.run_setup() == 0
