from __future__ import annotations

import os
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
TESTS_DIR = REPO_ROOT / "tests"

OPT_IN_DIRS = {
    "platform": "MSREVIEW_PLATFORM_TESTS",
    "e2e": "MSREVIEW_E2E",
    "canary": "MSREVIEW_CANARY",
}


def _top_dir(path: Path) -> str | None:
    try:
        rel = path.resolve().relative_to(TESTS_DIR)
    except ValueError:
        return None
    return rel.parts[0] if len(rel.parts) > 1 else None


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    del config
    for item in items:
        top = _top_dir(item.path)
        if top is None:
            continue
        if top in OPT_IN_DIRS:
            item.add_marker(getattr(pytest.mark, top))
            env_var = OPT_IN_DIRS[top]
            if os.environ.get(env_var) != "1":
                item.add_marker(pytest.mark.skip(reason=f"opt-in suite; set {env_var}=1"))
        if top == "scripted" or item.path.is_relative_to(TESTS_DIR / "unit" / "agent"):
            item.add_marker(pytest.mark.agent)


@pytest.fixture(autouse=True)
def _isolated_cwd(
    tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path_factory.mktemp("cwd"))


@pytest.fixture(scope="session")
def repo_root() -> Path:
    return REPO_ROOT
