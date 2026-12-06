"""Verify the Python interpreter used to run agent subprocesses.

Since v0.5 the agent runs directly on the Apache-2.0 ``mistralai`` SDK inside the
main Python environment, so no separate agent virtualenv is needed. ``msreview setup``
is kept as a quick verification command for backwards compatibility.
"""

from __future__ import annotations

import json
import subprocess
import sys
from collections.abc import Mapping
from pathlib import Path

from morning_star_review._version import __version__
from morning_star_review.core.errors import MsreviewError

__all__ = [
    "DIST_NAME",
    "REPO_URL",
    "SetupError",
    "check_agent_python",
    "run_setup",
]

DIST_NAME = "morning-star-code-reviews"
REPO_URL = "https://github.com/ThomsenDrake/morning-star-code-reviews"

_CHECK_CODE = (
    "import json, mistralai, morning_star_review.agent; "
    "from morning_star_review._version import __version__ as v; "
    "import importlib.metadata as m; "
    "print(json.dumps({'version': v, 'mistralai': m.version('mistralai')}))"
)


class SetupError(MsreviewError):
    """Setup verification failed (the message is safe to show)."""


def check_agent_python(python: Path) -> dict[str, str]:
    """Import the agent runner in ``python``; return the versions it reports."""
    if not python.exists():
        raise SetupError(f"{python} does not exist")
    try:
        res = subprocess.run(
            [str(python), "-c", _CHECK_CODE],
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
            cwd=str(python.parent),
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise SetupError(f"the agent python did not run ({type(exc).__name__})") from None
    if res.returncode != 0:
        tail = res.stderr.strip().splitlines()[-1:] or ["no output"]
        raise SetupError(f"the agent environment is broken: {tail[0][:300]}")
    try:
        data = json.loads(res.stdout.strip().splitlines()[-1])
    except (ValueError, IndexError):
        raise SetupError("the agent environment returned unexpected output") from None
    if not isinstance(data, dict):
        raise SetupError("the agent environment returned unexpected output")
    return {str(k): str(v) for k, v in data.items()}


def run_setup(
    *,
    source: str | None = None,
    force: bool = False,
    check: bool = False,
    venv: Path | None = None,
    env: Mapping[str, str] | None = None,
) -> int:
    """Verify the active agent interpreter (no separate environment is needed in v0.5+)."""
    del source, force, check, env
    python = (venv / "bin" / "python") if venv is not None else Path(sys.executable)
    try:
        versions = check_agent_python(python)
    except SetupError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    same = versions.get("version") == __version__
    print(
        f"Agent runtime ready at {python} "
        f"(msreview {versions.get('version')}, mistralai {versions.get('mistralai')})."
    )
    if not same:
        print(
            f"warning: interpreter reports msreview {versions.get('version')} "
            f"(expected {__version__}).",
            file=sys.stderr,
        )
        return 1
    return 0
