"""Stdio JSON-RPC 2.0 MCP server for coding agents (``msreview mcp``).

Exposes three tools without requiring extra MCP runtime dependencies:

- ``review_local_diff``: run ``msreview diff`` on uncommitted changes or a git range.
- ``get_pr_findings``: read structured findings from a PR's pinned review summary.
- ``dismiss_finding``: post an authorised ``/msreview dismiss`` comment on a PR.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import sys
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any, TextIO, cast
from urllib.parse import quote

from morning_star_review._version import __version__
from morning_star_review.core.contract import (
    OperatorPolicy,
    PresetName,
    RunOverrides,
)
from morning_star_review.core.naming import parse_pr_url
from morning_star_review.core.runctx import read_sa_token
from morning_star_review.github.http import GitHubHttp
from morning_star_review.github.state import (
    decode_state,
    find_summary_comment,
)

__all__ = [
    "MCP_PROTOCOL_VERSION",
    "TOOL_DEFINITIONS",
    "McpServer",
    "dismiss_finding_tool",
    "get_pr_findings_tool",
    "review_local_diff_tool",
    "run_stdio_server",
]

MCP_PROTOCOL_VERSION = "2024-11-05"
_FINDING_ID_RE = re.compile(r"^f[0-9a-f]{6,32}$")
_VALID_PRESETS = frozenset({"best", "balanced", "single", "fast", "mistral"})
_VALID_FAIL_ON = frozenset({"critical", "high", "medium", "low", "never"})

TOOL_DEFINITIONS: list[dict[str, Any]] = [
    {
        "name": "review_local_diff",
        "description": (
            "Run Morning Star Code Review against local uncommitted changes, staged changes, "
            "or a git ref range (e.g. main..HEAD) and return structured JSON findings."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "repo_path": {
                    "type": "string",
                    "description": "Path to the git repository (defaults to current directory).",
                },
                "ref_range": {
                    "type": "string",
                    "description": "Optional git commit range such as main..HEAD or HEAD~1..HEAD.",
                },
                "staged": {
                    "type": "boolean",
                    "description": "Review only staged index changes.",
                },
                "preset": {
                    "type": "string",
                    "enum": ["best", "balanced", "single", "fast", "mistral"],
                    "description": "Review preset to run (defaults to balanced or repo config).",
                },
                "fail_on": {
                    "type": "string",
                    "enum": ["critical", "high", "medium", "low", "never"],
                    "description": "Minimum blocking severity threshold.",
                },
                "trust_repo_config": {
                    "type": "boolean",
                    "description": "Allow .morning-star-review.yml in the repo to select models.",
                },
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "get_pr_findings",
        "description": (
            "Fetch structured findings from a GitHub pull request's Morning Star summary comment."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "pr_url": {
                    "type": "string",
                    "description": "Canonical GitHub pull request URL.",
                },
                "include_closed": {
                    "type": "boolean",
                    "description": "Include fixed and dismissed findings (default false).",
                },
                "bot_login": {
                    "type": "string",
                    "description": (
                        "GitHub App bot login that authored the summary comment "
                        "(e.g. my-app[bot]; defaults to MSREVIEW_BOT_LOGIN)."
                    ),
                },
            },
            "required": ["pr_url"],
            "additionalProperties": False,
        },
    },
    {
        "name": "dismiss_finding",
        "description": (
            "Post a /msreview dismiss <finding_id> <reason> comment on a GitHub pull request."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "pr_url": {
                    "type": "string",
                    "description": "Canonical GitHub pull request URL.",
                },
                "finding_id": {
                    "type": "string",
                    "description": "Finding identifier (e.g. f1a2b3c4d5e6).",
                },
                "reason": {
                    "type": "string",
                    "description": "Explanation for why this finding is dismissed.",
                },
                "remember": {
                    "type": "string",
                    "description": "Optional team convention to append via --remember.",
                },
            },
            "required": ["pr_url", "finding_id", "reason"],
            "additionalProperties": False,
        },
    },
]


def _github_token() -> str | None:
    for var in ("MSREVIEW_GITHUB_TOKEN", "GITHUB_TOKEN", "GH_TOKEN"):
        val = (os.environ.get(var) or "").strip()
        if val:
            return val
    return None


def _mistral_token() -> str:
    rotated = read_sa_token()
    if rotated:
        return rotated
    return (os.environ.get("MISTRAL_API_KEY") or "").strip()


async def review_local_diff_tool(args: dict[str, Any]) -> dict[str, Any]:
    """Execute ``local_diff.run_local_diff`` and return the structured agent payload."""
    from morning_star_review.local_diff import LocalDiffConfig, agent_payload, run_local_diff

    repo_path = Path(str(args.get("repo_path") or ".")).resolve()
    ref_range = str(args["ref_range"]).strip() if args.get("ref_range") else None
    staged = bool(args.get("staged", False))
    raw_preset = args.get("preset")
    preset: PresetName | None = None
    if raw_preset is not None:
        ps = str(raw_preset).strip().lower()
        if ps not in _VALID_PRESETS:
            raise ValueError(f"invalid preset: {raw_preset!r}")
        preset = cast(PresetName, ps)
    fail_on = str(args.get("fail_on") or "never").strip().lower()
    if fail_on not in _VALID_FAIL_ON:
        raise ValueError(f"invalid fail_on value: {fail_on!r}")
    trust_repo = bool(args.get("trust_repo_config", False))

    api_key = _mistral_token()
    if not api_key:
        raise ValueError("MISTRAL_API_KEY (or MISTRAL_SA_TOKEN_PATH) is required for local review")

    cfg = LocalDiffConfig(
        repo_path=repo_path,
        ref_range=ref_range,
        staged=staged,
        overrides=RunOverrides(preset=preset),
        policy=OperatorPolicy(trust_repo_config_models=trust_repo),
        agent_python=sys.executable,
        deadline_s=20 * 60.0,
        fail_on=fail_on,
    )
    outcome, _exit_code = await run_local_diff(cfg, mistral_api_key=api_key)
    return agent_payload(outcome)


async def get_pr_findings_tool(
    args: dict[str, Any],
    *,
    github_client_factory: Callable[[str | None], GitHubHttp] | None = None,
) -> dict[str, Any]:
    """Read structured findings from the PR's Morning Star summary comment."""
    pr_url = str(args.get("pr_url") or "").strip()
    if not pr_url:
        raise ValueError("pr_url is required")
    ref = parse_pr_url(pr_url)
    include_closed = bool(args.get("include_closed", False))
    bot_login = (
        str(args["bot_login"]).strip()
        if args.get("bot_login")
        else (os.environ.get("MSREVIEW_BOT_LOGIN") or "").strip() or None
    )
    if not bot_login:
        raise ValueError(
            "bot_login (or MSREVIEW_BOT_LOGIN) is required to verify the summary comment author"
        )
    token = _github_token()

    factory = github_client_factory or (lambda tok: GitHubHttp(tok, timeout_s=15.0))
    comments_path = (
        f"/repos/{quote(ref.owner, safe='')}/{quote(ref.repo, safe='')}"
        f"/issues/{ref.number}/comments"
    )
    async with factory(token) as gh:
        comments = await gh.paginate(comments_path)

    summary = find_summary_comment(comments, bot_login)

    if summary is None:
        return {
            "pr_url": ref.canonical_url,
            "found": False,
            "head_sha": None,
            "verdict": None,
            "findings": [],
            "remembered_rules": [],
        }

    state = decode_state(str(summary.get("body") or ""))
    if state is None:
        return {
            "pr_url": ref.canonical_url,
            "found": True,
            "head_sha": None,
            "verdict": None,
            "findings": [],
            "remembered_rules": [],
            "comment_url": summary.get("html_url"),
        }

    findings = [
        f.model_dump(mode="json")
        for f in state.findings
        if include_closed or f.state in ("open", "summary_only")
    ]
    return {
        "pr_url": ref.canonical_url,
        "found": True,
        "head_sha": state.head_sha,
        "verdict": state.verdict,
        "comment_url": summary.get("html_url"),
        "findings": findings,
        "remembered_rules": list(state.remembered_rules),
    }


async def dismiss_finding_tool(
    args: dict[str, Any],
    *,
    github_client_factory: Callable[[str | None], GitHubHttp] | None = None,
) -> dict[str, Any]:
    """Post a ``/msreview dismiss`` comment on a GitHub pull request."""
    pr_url = str(args.get("pr_url") or "").strip()
    finding_id = str(args.get("finding_id") or "").strip().lower()
    reason = " ".join(str(args.get("reason") or "").split())
    remember = " ".join(str(args.get("remember") or "").split())

    if not pr_url:
        raise ValueError("pr_url is required")
    ref = parse_pr_url(pr_url)
    if not _FINDING_ID_RE.fullmatch(finding_id):
        raise ValueError(f"invalid finding_id: {finding_id!r}")
    if not reason:
        raise ValueError("reason must not be empty")

    token = _github_token()
    if not token and github_client_factory is None:
        raise ValueError("GITHUB_TOKEN (or MSREVIEW_GITHUB_TOKEN) is required to post comments")

    body = f"/msreview dismiss {finding_id} {reason}"
    if remember:
        body = f"{body} --remember {remember}"

    factory = github_client_factory or (lambda tok: GitHubHttp(tok, timeout_s=15.0))
    comments_path = (
        f"/repos/{quote(ref.owner, safe='')}/{quote(ref.repo, safe='')}"
        f"/issues/{ref.number}/comments"
    )
    async with factory(token) as gh:
        created = await gh.post_json(comments_path, {"body": body})

    return {
        "pr_url": ref.canonical_url,
        "finding_id": finding_id,
        "body": body,
        "comment_id": created.get("id") if isinstance(created, dict) else None,
        "comment_url": created.get("html_url") if isinstance(created, dict) else None,
    }


ToolHandler = Callable[[dict[str, Any]], Awaitable[dict[str, Any]]]


class McpServer:
    """Minimal JSON-RPC 2.0 MCP server dispatching Morning Star tools."""

    def __init__(self, handlers: dict[str, ToolHandler] | None = None) -> None:
        self._handlers: dict[str, ToolHandler] = handlers or {
            "review_local_diff": review_local_diff_tool,
            "get_pr_findings": get_pr_findings_tool,
            "dismiss_finding": dismiss_finding_tool,
        }

    async def handle_message(self, message: dict[str, Any]) -> dict[str, Any] | None:
        req_id = message.get("id")
        method = message.get("method")
        params = message.get("params")

        if not isinstance(method, str):
            return _error(req_id, -32600, "Invalid Request: missing method")

        if method == "notifications/initialized" or method.startswith("notifications/"):
            return None

        if method == "initialize":
            return _result(
                req_id,
                {
                    "protocolVersion": MCP_PROTOCOL_VERSION,
                    "capabilities": {"tools": {}},
                    "serverInfo": {
                        "name": "morning-star-code-reviews",
                        "version": __version__,
                    },
                },
            )

        if method == "ping":
            return _result(req_id, {})

        if method == "tools/list":
            return _result(req_id, {"tools": TOOL_DEFINITIONS})

        if method == "tools/call":
            if not isinstance(params, dict):
                return _error(req_id, -32602, "Invalid params: object expected")
            name = params.get("name")
            arguments = params.get("arguments") or {}
            if not isinstance(name, str) or name not in self._handlers:
                return _error(req_id, -32602, f"Unknown tool: {name!r}")
            if not isinstance(arguments, dict):
                return _error(req_id, -32602, "Invalid params: arguments must be an object")
            try:
                payload = await self._handlers[name](arguments)
            except Exception as exc:
                return _result(
                    req_id,
                    {
                        "content": [{"type": "text", "text": f"Error: {exc}"}],
                        "isError": True,
                    },
                )
            return _result(
                req_id,
                {
                    "content": [{"type": "text", "text": json.dumps(payload, indent=2)}],
                    "structuredContent": payload,
                    "isError": False,
                },
            )

        return _error(req_id, -32601, f"Method not found: {method}")


def _result(req_id: Any, result: dict[str, Any]) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "result": result}


def _error(req_id: Any, code: int, message: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}}


async def serve_streams(
    reader: TextIO,
    writer: TextIO,
    *,
    server: McpServer | None = None,
) -> int:
    """Process newline-delimited JSON-RPC requests from ``reader`` and write to ``writer``."""
    srv = server or McpServer()
    for raw_line in reader:
        line = raw_line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError as exc:
            resp: dict[str, Any] | None = _error(None, -32700, f"Parse error: {exc.msg}")
        else:
            if not isinstance(msg, dict):
                resp = _error(None, -32600, "Invalid Request: JSON object expected")
            else:
                resp = await srv.handle_message(msg)
        if resp is not None:
            writer.write(json.dumps(resp, separators=(",", ":")) + "\n")
            writer.flush()
    return 0


def run_stdio_server() -> int:
    """Entrypoint for ``msreview mcp`` over stdin/stdout."""
    return asyncio.run(serve_streams(sys.stdin, sys.stdout))
