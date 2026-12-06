"""Tests for GitHub Enterprise Server (``GITHUB_API_URL`` / ``GITHUB_SERVER_URL``) support."""

from __future__ import annotations

import httpx
import pytest

from morning_star_review.core.naming import (
    DEFAULT_API_URL,
    DEFAULT_SERVER_URL,
    github_api_url,
    github_graphql_url,
    github_host,
    github_server_url,
    parse_pr_url,
)
from morning_star_review.core.sanitize import sanitize_md
from morning_star_review.github.http import GitHubHttp
from morning_star_review.review.render import blob_url


def test_github_url_resolution_defaults() -> None:
    env: dict[str, str] = {}
    assert github_server_url(env) == DEFAULT_SERVER_URL
    assert github_api_url(env) == DEFAULT_API_URL
    assert github_graphql_url(env=env) == "https://api.github.com/graphql"
    assert github_host(env) == "github.com"


def test_github_url_resolution_from_api_url_only() -> None:
    env = {"GITHUB_API_URL": "https://ghe.corp.example/api/v3/"}
    assert github_api_url(env) == "https://ghe.corp.example/api/v3"
    assert github_server_url(env) == "https://ghe.corp.example"
    assert github_graphql_url(env=env) == "https://ghe.corp.example/api/graphql"
    assert github_host(env) == "ghe.corp.example"


def test_github_url_resolution_from_server_url_only() -> None:
    env = {"GITHUB_SERVER_URL": "https://ghe.corp.example/"}
    assert github_server_url(env) == "https://ghe.corp.example"
    assert github_api_url(env) == "https://ghe.corp.example/api/v3"
    assert github_graphql_url(env=env) == "https://ghe.corp.example/api/graphql"


def test_github_url_resolution_rejects_bad_urls() -> None:
    with pytest.raises(ValueError, match="GITHUB_API_URL"):
        github_api_url({"GITHUB_API_URL": "ftp://ghe.corp.example/api/v3"})
    with pytest.raises(ValueError, match="GITHUB_API_URL"):
        github_api_url({"GITHUB_API_URL": "http://ghe.corp.example/api/v3"})
    with pytest.raises(ValueError, match="GITHUB_SERVER_URL"):
        github_server_url({"GITHUB_SERVER_URL": "http://ghe.corp.example"})
    with pytest.raises(ValueError, match="GITHUB_SERVER_URL"):
        github_server_url({"GITHUB_SERVER_URL": "https://user:pass@ghe.corp.example"})
    with pytest.raises(ValueError, match="GITHUB_GRAPHQL_URL"):
        github_graphql_url(env={"GITHUB_GRAPHQL_URL": "http://ghe.corp.example/api/graphql"})


def test_parse_pr_url_ghes(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GITHUB_SERVER_URL", "https://ghe.corp.example")
    monkeypatch.setenv("GITHUB_API_URL", "https://ghe.corp.example/api/v3")

    ref_web = parse_pr_url("https://ghe.corp.example/acme/widgets/pull/42/files")
    assert (ref_web.owner, ref_web.repo, ref_web.number) == ("acme", "widgets", 42)
    assert ref_web.canonical_url == "https://ghe.corp.example/acme/widgets/pull/42"

    ref_rest = parse_pr_url("https://ghe.corp.example/api/v3/repos/acme/widgets/pulls/42")
    assert ref_rest == ref_web

    ref_short = parse_pr_url("acme/widgets#42")
    assert ref_short == ref_web

    with pytest.raises(ValueError, match="does not match configured server"):
        parse_pr_url("https://github.com/acme/widgets/pull/42")

    with pytest.raises(ValueError, match="does not match configured server"):
        parse_pr_url("https://api.github.com/repos/acme/widgets/pulls/42")

    with pytest.raises(ValueError, match="does not match configured server"):
        parse_pr_url("https://evil.example/acme/widgets/pull/42")


async def test_github_http_uses_ghes_rest_and_graphql_urls(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GITHUB_API_URL", "https://ghe.corp.example/api/v3")
    monkeypatch.delenv("GITHUB_GRAPHQL_URL", raising=False)
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        if request.url.path == "/api/graphql":
            return httpx.Response(200, json={"data": {"viewer": {"login": "bot"}}})
        return httpx.Response(200, json={"ok": True})

    async with GitHubHttp("ghs_test", transport=httpx.MockTransport(handler)) as gh:
        await gh.get_json("/repos/acme/widgets/pulls/7")
        data = await gh.graphql("query { viewer { login } }", {})
        assert data["viewer"]["login"] == "bot"

    assert seen == [
        "https://ghe.corp.example/api/v3/repos/acme/widgets/pulls/7",
        "https://ghe.corp.example/api/graphql",
    ]


def test_render_and_sanitize_respect_ghes_server_url(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GITHUB_SERVER_URL", "https://ghe.corp.example")
    url = blob_url("acme", "widgets", "a" * 40, "src/app.py", 12)
    assert url == f"https://ghe.corp.example/acme/widgets/blob/{'a' * 40}/src/app.py#L12"
    rendered = sanitize_md(f"See [app]({url}) and [other](https://evil.example/x)", 1000)
    assert f"[app]({url})" in rendered
    assert "](https://evil.example" not in rendered


def test_clone_url_rejects_untrusted_html_url_host(monkeypatch: pytest.MonkeyPatch) -> None:
    from types import SimpleNamespace

    from morning_star_review.activities.prepare import clone_url

    monkeypatch.setenv("GITHUB_SERVER_URL", "https://ghe.corp.example")
    good = SimpleNamespace(
        owner="acme",
        repo="widgets",
        html_url="https://ghe.corp.example/acme/widgets/pull/1",
    )
    assert clone_url(good) == "https://ghe.corp.example/acme/widgets.git"  # type: ignore[arg-type]

    evil = SimpleNamespace(
        owner="acme",
        repo="widgets",
        html_url="https://evil.example/acme/widgets/pull/1",
    )
    assert clone_url(evil) == "https://ghe.corp.example/acme/widgets.git"  # type: ignore[arg-type]

    userinfo = SimpleNamespace(
        owner="acme",
        repo="widgets",
        html_url="https://user:pass@ghe.corp.example/acme/widgets/pull/1",
    )
    assert clone_url(userinfo) == "https://ghe.corp.example/acme/widgets.git"  # type: ignore[arg-type]


async def test_test_transport_stays_on_api_github_com_even_with_ghes_env(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from morning_star_review.github.http import set_test_transport

    monkeypatch.setenv("GITHUB_API_URL", "https://ghe.corp.example/api/v3")
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        return httpx.Response(200, json={"ok": True})

    set_test_transport(httpx.MockTransport(handler))
    try:
        async with GitHubHttp("ghs_test") as gh:
            await gh.get_json("/repos/acme/widgets/pulls/7")
    finally:
        set_test_transport(None)

    assert seen == ["https://api.github.com/repos/acme/widgets/pulls/7"]


def test_mint_defaults_base_url_to_none_for_env_resolution() -> None:
    import inspect

    from morning_star_review.github.mint_child import mint

    assert inspect.signature(mint).parameters["base_url"].default is None
