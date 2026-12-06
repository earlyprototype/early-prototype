"""Packaged uvx stdio smoke for the prior marketplace wrapper.

Manifest checks always run. The live check launches the exact pinned uvx
command over MCP stdio against isolated temporary Cursor, Codex, Antigravity,
and Muse fixture stores. Environment overrides redirect every source root into
the temporary tree, so real home directories stay untouched. The live check
needs uvx on PATH plus network access for the first fetch.

Repository access: earlyprototype/prior-mcp is private, so resolving the
pinned git source needs read access. Local runs use ambient git credentials
that need no prompt, such as cached helper credentials. Any setup can set
PRIOR_MCP_READ_TOKEN to a token with read access to that repository; the
test passes it to git only through a scoped insteadOf rewrite, never on a
command line, and never prints it. CI live runs always use that variable.
CI also runs a manifest-only gate with --skip-uvx on every change, so a
missing token skips the live job instead of silently testing nothing.

Usage:
  python plugins/prior/tests/smoke_mcp.py
  python plugins/prior/tests/smoke_mcp.py --skip-uvx
"""

import argparse
import asyncio
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
from contextlib import asynccontextmanager, closing
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory


ROOT = Path(__file__).resolve().parents[3]
SOURCE_SHA = "e527e83199f18be234b0ac407d2eaa81d5961cbe"
PINNED_URL = f"git+https://github.com/earlyprototype/prior-mcp.git@{SOURCE_SHA}"
PLUGIN_VERSION = "0.1.0"
TOOLS = {"list_sessions", "get_session", "search_sessions"}
EXPECTED_NAMES = {
    "early-prototype", "peer-board", "dewormer", "papertime", "baton",
    "drdoc", "graphtime", "kanbanger", "prior",
}
NEEDLE = "smoke-needle-prior-7"
SECRET_SK = "sk-synthetic-smoke-9876543210abcdef"
SECRET_VALUE = "juniper-valerian-synthetic"
SECRET_ASSIGN = f'SERVICE_API_KEY="{SECRET_VALUE}"'
MASK = "[REDACTED]"
WORKSPACE_URI = "file:///work/smoke"
SEEN_TEXTS = []
UPSTREAM_URL = "https://github.com/earlyprototype/prior-mcp.git"
TOKEN_ENV_VAR = "PRIOR_MCP_READ_TOKEN"


def read_token():
    return os.environ.get(TOKEN_ENV_VAR, "").strip()


def git_auth_env(base):
    """Extra child env that authenticates github https fetches with the token.

    The rewrite is scoped to github https URLs. It keeps the launched uvx
    argv byte identical to the manifest while git resolves the private
    upstream. Empty when no token is set, so local runs keep ambient auth.
    """
    token = read_token()
    if not token:
        return {}
    try:
        count = int(base.get("GIT_CONFIG_COUNT", "0"))
    except ValueError:
        count = 0
    return {
        "GIT_CONFIG_COUNT": str(count + 1),
        f"GIT_CONFIG_KEY_{count}":
            "url.https://x-access-token:%s@github.com/.insteadOf" % token,
        f"GIT_CONFIG_VALUE_{count}": "https://github.com/",
    }


def redact(text):
    token = read_token()
    if token and text:
        return text.replace(token, MASK)
    return text


def check_upstream_reachable(env):
    """Fail clearly when the pinned upstream is unreadable.

    This runs before MCP startup under the same environment the server
    child will use, so a private repository without usable credentials
    reports its cause instead of hanging on a prompt or surfacing as a
    bare connection failure from the client.
    """
    try:
        proc = subprocess.run(
            ["git", "ls-remote", UPSTREAM_URL, "HEAD"],
            env=env, capture_output=True, text=True, timeout=120,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise SystemExit(
            "ERROR: cannot reach %s (%s). The live check needs network "
            "access and read access to the private upstream. Use cached "
            "helper credentials or set %s." % (
                UPSTREAM_URL, exc, TOKEN_ENV_VAR))
    if proc.returncode != 0 or not (proc.stdout or "").strip():
        detail = redact((proc.stderr or "").strip() or "empty response")
        raise SystemExit(
            "ERROR: cannot read the private upstream %s (git ls-remote "
            "exit %s: %s). The server child runs with no prompts, so use "
            "cached helper credentials or set %s to a token with read "
            "access to that repository." % (
                UPSTREAM_URL, proc.returncode, detail, TOKEN_ENV_VAR))
    print("PASS upstream is readable", flush=True)


def child_env(roots):
    """Environment for the server child and the reachability preflight.

    Every source root points into the temporary tree. Git prompts stay
    disabled so missing credentials fail fast with a clear message; the
    token rewrite below is the only credential added.
    """
    home, config, data, appdata, claude, codex, anti, muse, process_cwd, uv_cache = roots
    env = dict(os.environ)
    for key in list(env):
        if key.upper() in {
            "GITHUB_TOKEN", "GH_TOKEN", "CLAUDE_CONFIG_DIR", "CODEX_HOME",
            "PRIOR_ANTIGRAVITY_DIR", "PRIOR_MUSE_DIR", "XDG_CONFIG_HOME",
            "XDG_DATA_HOME", "APPDATA", "HOME", "USERPROFILE", "PYTHONPATH",
            "GIT_ASKPASS", "SSH_ASKPASS", TOKEN_ENV_VAR,
        }:
            del env[key]
    env.update({
        "HOME": str(home),
        "USERPROFILE": str(home),
        "XDG_CONFIG_HOME": str(config),
        "XDG_DATA_HOME": str(data),
        "APPDATA": str(appdata),
        "CLAUDE_CONFIG_DIR": str(claude),
        "CODEX_HOME": str(codex),
        "PRIOR_ANTIGRAVITY_DIR": str(anti),
        "PRIOR_MUSE_DIR": str(muse),
        "UV_PYTHON": sys.executable,
        "UV_CACHE_DIR": str(uv_cache / "cache"),
        "UV_TOOL_DIR": str(uv_cache / "tools"),
        "GIT_TERMINAL_PROMPT": "0",
        "GCM_INTERACTIVE": "never",
    })
    # Scoped git auth for the private upstream. The raw token stays out of
    # the child environment; only the insteadOf rewrite carries it to git.
    env.update(git_auth_env(env))
    return env


def launch_config():
    plugin = json.loads((ROOT / "plugins/prior/.claude-plugin/plugin.json").read_text(encoding="utf-8"))
    catalog = json.loads((ROOT / ".claude-plugin/marketplace.json").read_text(encoding="utf-8"))
    names = [entry["name"] for entry in catalog["plugins"]]
    assert len(names) == len(set(names)), "Duplicate marketplace plugin name"
    assert set(names) == EXPECTED_NAMES, f"Unexpected marketplace set: {sorted(names)}"
    entry = next(item for item in catalog["plugins"] if item["name"] == "prior")
    assert entry["version"] == plugin["version"] == PLUGIN_VERSION
    assert entry["source"] == "./plugins/prior"
    assert plugin["name"] == "prior"
    server = plugin["mcpServers"]["prior"]
    assert server["command"] == "uvx"
    assert server["args"] == ["--from", PINNED_URL, "prior-mcp"], "Packaged launch must use the tested immutable source"
    assert re.fullmatch(r"[0-9a-f]{40}", SOURCE_SHA)
    assert "env" not in server, "Manifest must carry no environment or secrets"
    manual_path = ROOT / "plugins/prior/mcp_config.json"
    manual = json.loads(manual_path.read_text(encoding="utf-8"))
    assert manual["mcpServers"]["prior"] == {"command": "uvx", "args": ["--from", PINNED_URL, "prior-mcp"]}
    manual_text = manual_path.read_text(encoding="utf-8")
    for marker in ("token", "secret", "password", "passwd", "bearer", "private",
                   "C:\\", "C:/", "/home/", "/Users/", "Users\\"):
        assert marker.lower() not in manual_text.lower(), f"Manual MCP entry leaks {marker!r}"
    guide = (ROOT / "plugins/prior/README.md").read_text(encoding="utf-8")
    assert PINNED_URL in guide, "Guide must document the pinned source URL"
    assert PLUGIN_VERSION in guide
    return server


def write_lines(path, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as stream:
        for row in rows:
            stream.write(json.dumps(row) + "\n")


def make_cursor(db, sid):
    db.parent.mkdir(parents=True, exist_ok=True)
    workspace = db.parent.parent / "workspaceStorage" / "abc" / "workspace.json"
    workspace.parent.mkdir(parents=True, exist_ok=True)
    workspace.write_text(json.dumps({"folder": WORKSPACE_URI}), encoding="utf-8")
    user = {"_v": 3, "type": 1, "text": f"first {NEEDLE} question about deploys",
            "createdAt": "2026-11-01T10:00:00Z", "workspaceId": "abc"}
    reply = {"_v": 3, "type": 2, "text": f"deploy with {SECRET_ASSIGN} and key {SECRET_SK}",
             "createdAt": "2026-11-01T10:05:00Z", "workspaceUris": [WORKSPACE_URI],
             "modelInfo": {"modelName": "model A"}, "tokenCount": 7}
    with closing(sqlite3.connect(db)) as conn:
        for table in ("ItemTable", "cursorDiskKV"):
            conn.execute("CREATE TABLE %s(key TEXT PRIMARY KEY, value BLOB)" % table)
        for table in ("ItemTable", "cursorDiskKV"):
            conn.execute("INSERT INTO %s VALUES (?, ?)" % table,
                         (f"bubbleId:{sid}:a", json.dumps(user)))
            conn.execute("INSERT INTO %s VALUES (?, ?)" % table,
                         (f"bubbleId:{sid}:b", json.dumps(reply)))
        conn.commit()


def rollout(kind, payload, time="2026-11-02T10:00:00Z"):
    return {"timestamp": time, "type": kind, "payload": payload}


def make_codex(home, sid):
    write_lines(home / "sessions" / "smoke.jsonl", [
        rollout("session_meta", {"id": sid, "cwd": "/work/smoke"}),
        rollout("turn_context", {"model": "model C", "turn_id": "turn-1"}),
        rollout("event_msg", {"type": "user_message",
                              "message": f"find {NEEDLE} in codex history"}),
        rollout("response_item", {"type": "message", "role": "assistant",
                                  "content": [{"type": "output_text",
                                               "text": f"found {NEEDLE} here"}]}),
    ])


def make_antigravity(root, sid):
    write_lines(root / sid / ".system_generated" / "logs" / "transcript.jsonl", [
        {"type": "USER_INPUT", "text": f"antigravity {NEEDLE} question",
         "timestamp": "2026-11-03T10:00:00Z", "cwd": "/work/smoke", "id": "step-1"},
        {"type": "PLANNER_RESPONSE", "text": "antigravity reply with the deploy notes",
         "timestamp": "2026-11-03T10:01:00Z", "id": "step-2"},
    ])


def make_muse(root, sid):
    write_lines(root / "2026" / "11" / "04" / sid / "session.jsonl", [
        {"payload_type": "runtime.session.metadata", "id": "meta-1",
         "recorded_at": "2026-11-04T10:00:00Z",
         "payload": {"record": {"workspace_root": "/work/smoke",
                                "model_id": "model D"}}},
        {"payload_type": "runtime.user_intent.accepted", "id": "u-1",
         "recorded_at": "2026-11-04T10:01:00Z",
         "payload": {"intent_id": "intent-1",
                     "refill_blocks": [{"type": "text",
                                        "text": f"muse {NEEDLE} question"}]}},
        {"payload_type": "runtime.session", "id": "a-1",
         "recorded_at": "2026-11-04T10:02:00Z",
         "payload": {"kind": "run",
                     "event": {"kind": "assistant_message_committed",
                               "text": "muse reply with the deploy notes"}}},
    ])


def snapshot_fixtures(entries):
    snap = {}
    for entry in entries:
        if entry.is_file():
            snap[str(entry)] = entry.read_bytes()
        elif entry.is_dir():
            for path in sorted(entry.rglob("*")):
                if path.is_file():
                    snap[str(path)] = path.read_bytes()
    return snap


@asynccontextmanager
async def connect(server, roots):
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    process_cwd = roots[8]
    env = child_env(roots)
    params = StdioServerParameters(
        command=server["command"], args=server["args"], env=env,
        cwd=str(process_cwd),
    )
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write, read_timeout_seconds=timedelta(seconds=180)) as session:
            await session.initialize()
            yield session


async def call(session, name, arguments=None):
    result = await session.call_tool(name, arguments or {})
    text = "\n".join(block.text for block in result.content if hasattr(block, "text"))
    assert not result.isError, f"{name}: MCP tool error: {text}"
    SEEN_TEXTS.append(text)
    return json.loads(text)


async def check_live(server, base):
    home = base / "home"
    config = base / "config"
    data = base / "data"
    appdata = base / "appdata"
    claude = base / "claude-empty"
    codex = base / "codex-home"
    anti = base / "antigravity"
    muse = base / "muse-sessions"
    process_cwd = base / "server-cwd"
    uv_cache = base / "uv-cache"
    for directory in (home, config, data, appdata, claude, codex, anti, muse, process_cwd, uv_cache):
        directory.mkdir()
    roots = (home, config, data, appdata, claude, codex, anti, muse, process_cwd, uv_cache)
    check_upstream_reachable(child_env(roots))
    if sys.platform == "win32":
        cursor_db = appdata / "Cursor/User/globalStorage/state.vscdb"
    elif sys.platform == "darwin":
        cursor_db = home / "Library/Application Support/Cursor/User/globalStorage/state.vscdb"
    else:
        cursor_db = config / "Cursor/User/globalStorage/state.vscdb"
    make_cursor(cursor_db, "smoke")
    make_codex(codex, "smoke-codex")
    make_antigravity(anti, "smoke-conv")
    make_muse(muse, "smoke-muse")
    fixtures = [cursor_db, cursor_db.parent.parent / "workspaceStorage",
                codex, anti, muse, claude]
    before = snapshot_fixtures(fixtures)
    assert before, "Fixture snapshot is empty"
    async with connect(server, roots) as session:
        tools = (await session.list_tools()).tools
        assert {tool.name for tool in tools} == TOOLS, "Unexpected MCP tool surface"
        schemas = {tool.name: tool.inputSchema for tool in tools}
        assert schemas["get_session"].get("required") == ["composer_id"]
        assert schemas["search_sessions"].get("required") == ["query"]
        print("PASS tool surface and schemas", flush=True)

        listed = await call(session, "list_sessions", {"limit": 50})
        ids = [row["session_id"] for row in listed["sessions"]]
        assert listed["next_offset"] is None, listed
        for prefix in ("cursor:", "codex:", "antigravity:", "muse:"):
            assert any(item.startswith(prefix) for item in ids), f"No {prefix} session in {ids}"
        assert len(ids) == 4, f"Isolation leak or missing fixture: {ids}"
        print(f"PASS list_sessions across four sources: {sorted(ids)}", flush=True)

        filtered = await call(session, "list_sessions", {"since": "2026-11-02"})
        kept = [row["session_id"] for row in filtered["sessions"]]
        assert len(kept) == 3, kept
        assert not any(item.startswith("cursor:") for item in kept), kept
        print("PASS list_sessions date filter", flush=True)

        cursor_id = next(item for item in ids if item.startswith("cursor:"))
        timeline = await call(session, "get_session", {"composer_id": cursor_id})
        texts = [turn["text"] for turn in timeline["turns"]]
        assert any(NEEDLE in text for text in texts), texts
        assert any(MASK in text for text in texts), "Credential turn lost its mask"
        print("PASS get_session timeline with masked credential", flush=True)

        raw = await call(session, "get_session", {"composer_id": cursor_id, "format": "raw", "max_turns": 1})
        assert raw["turns"] and "raw" in raw["turns"][0], raw
        summary = await call(session, "get_session", {"composer_id": cursor_id, "format": "summary"})
        assert summary["summary"]["session_id"] == cursor_id, summary
        codex_id = next(item for item in ids if item.startswith("codex:"))
        arcs = await call(session, "get_session", {"composer_id": codex_id, "format": "arc"})
        assert arcs["arcs"], arcs
        print("PASS get_session raw, summary, and arc formats", flush=True)

        hits = await call(session, "search_sessions", {"query": NEEDLE})
        assert hits["hits"], hits
        assert {hit["session_id"] for hit in hits["hits"]} <= set(ids)
        assert any(NEEDLE in hit["snippet"] for hit in hits["hits"] if hit["snippet"]), hits
        print(f"PASS search_sessions literal: {len(hits['hits'])} hits", flush=True)

        hybrid = await call(session, "search_sessions", {"query": "deploys", "ranking": "hybrid"})
        assert hybrid["hits"], hybrid
        print("PASS search_sessions hybrid", flush=True)

        for secret_query in (SECRET_SK, SECRET_VALUE, "synthetic"):
            empty = await call(session, "search_sessions", {"query": secret_query})
            assert empty["hits"] == [], f"Raw secret is searchable: {secret_query}"
        print("PASS secrets are unsearchable after redaction", flush=True)

        rejected = await session.call_tool("search_sessions", {"query": "  "})
        assert rejected.isError, "Blank query was accepted"
        print("PASS invalid input rejected", flush=True)

    for text in SEEN_TEXTS:
        assert SECRET_SK not in text, "Raw secret key leaked into tool output"
        assert SECRET_VALUE not in text, "Raw secret value leaked into tool output"
    assert any(MASK in text for text in SEEN_TEXTS), "No masked value observed"
    after = snapshot_fixtures(fixtures)
    if after != before:
        added = sorted(set(after) - set(before))
        removed = sorted(set(before) - set(after))
        changed = sorted(key for key in set(after) & set(before) if after[key] != before[key])
        raise AssertionError(
            f"Server wrote into the fixture tree: added={added} removed={removed} changed={changed}")
    assert not any(process_cwd.iterdir()), "Server wrote into its working directory"
    print("PASS redaction sweep and read-only fixtures", flush=True)


def main(argv=None):
    parser = argparse.ArgumentParser(description="Prior packaged uvx stdio smoke test.")
    parser.add_argument("--skip-uvx", action="store_true",
                        help="Run manifest checks only. CI uses this for its "
                             "offline gate; a separate live job runs the full check.")
    args = parser.parse_args(argv)
    server = launch_config()
    print(f"PASS manifest parity for plugin {PLUGIN_VERSION} and pinned source {SOURCE_SHA}", flush=True)
    if args.skip_uvx:
        print("SKIP live uvx stdio check (--skip-uvx)", flush=True)
        return
    if shutil.which("uvx") is None:
        if os.environ.get("CI"):
            parser.exit(2, "ERROR: CI requires live uvx but uvx is missing from PATH.\n")
        parser.exit(2, "ERROR: uvx was not found on PATH. Install uv from "
                       "https://docs.astral.sh/uv/getting-started/installation/ and retry, "
                       "or rerun with --skip-uvx for manifest checks only.\n")

    async def bounded():
        async with asyncio.timeout(600):
            with TemporaryDirectory(prefix="prior-packaged-") as temp:
                await check_live(server, Path(temp).resolve())

    asyncio.run(bounded())
    print(f"PASS packaged source {SOURCE_SHA}; isolated fixtures; home untouched", flush=True)


if __name__ == "__main__":
    main()
