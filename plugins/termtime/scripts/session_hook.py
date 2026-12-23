#!/usr/bin/env python3
"""
Ultra-fast AGY lifecycle hook (SessionStart / Stop) for agy-sessions.

Records exact conversationId, cwd, workspacePaths, modelName, agyPid, shellPid,
and Cursor session ancestry into ~/.gemini/agy-sessions/state.json.
Always outputs {} to stdout and exits 0 (fail-open, strict protojson).
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import sys
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))


def _unescape_pbtxt_string(raw: str) -> str:
    """Decode protobuf text-format string escapes while preserving literal UTF-8."""
    simple = {"n": "\n", "r": "\r", "t": "\t", '"': '"', "'": "'", "\\": "\\"}

    def _sub(match: re.Match[str]) -> str:
        seq = match.group(1)
        if seq in simple:
            return simple[seq]
        if seq.startswith(("x", "u", "U")):
            try:
                return chr(int(seq[1:], 16))
            except ValueError:
                return match.group(0)
        if seq[0] in "01234567":
            try:
                return chr(int(seq, 8))
            except ValueError:
                return match.group(0)
        return seq

    return re.sub(
        r'\\([nrt"\'\\]|x[0-9a-fA-F]{2}|u[0-9a-fA-F]{4}|U[0-9a-fA-F]{8}|[0-7]{1,3})',
        _sub,
        raw,
    )


def read_annotation_title(cid: str, agy_data_dir: Path) -> str:
    ann_file = agy_data_dir / "annotations" / f"{cid}.pbtxt"
    if not ann_file.exists():
        return ""
    try:
        text = ann_file.read_text(encoding="utf-8", errors="replace")
        m = re.search(r'title\s*:\s*"((?:\\.|[^"\\])*)"', text)
        if m:
            return _unescape_pbtxt_string(m.group(1)).strip()
    except Exception:
        pass
    return ""


def conversation_parent_id(cid: str, summaries_db: Path) -> str:
    """Return the parent conversation id for `cid`, or "" if top-level.

    Fail-open: any missing/unreadable DB or query error yields "" so the
    hook still registers the conversation as top-level.
    """
    try:
        if not summaries_db.exists():
            return ""
        uri = f"{summaries_db.resolve().as_uri()}?mode=ro"
        con = sqlite3.connect(uri, uri=True, timeout=2.0)
        try:
            cur = con.execute(
                "SELECT parent_conversation_id FROM conversation_summaries "
                "WHERE conversation_id = ?",
                (cid,),
            )
            row = cur.fetchone()
        finally:
            con.close()
        if not row or not row[0]:
            return ""
        return str(row[0]).strip()
    except Exception:
        return ""


def run() -> None:
    raw = ""
    try:
        if not sys.stdin.isatty():
            raw = sys.stdin.read()
    except Exception:
        raw = ""

    payload = {}
    if raw.strip():
        try:
            payload = json.loads(raw)
        except Exception:
            payload = {}

    cid = str(
        payload.get("conversationId")
        or os.environ.get("ANTIGRAVITY_CONVERSATION_ID")
        or ""
    ).strip()
    if not cid:
        return

    import agy_sessions as core

    # Child/subagent sessions are tracked in the children manifest only:
    # never as top-level conversations or Cursor-session tabs.
    if conversation_parent_id(cid, core.SUMMARIES_DB):
        def _refresh_manifest(state: dict) -> None:
            try:
                state["children"] = core.build_children_manifest(
                    core.query_summaries_db()
                )
            except Exception:
                pass

        core.mutate_state(_refresh_manifest)
        return

    cwd = core.normalize_path(payload.get("cwd") or os.getcwd())
    ws_paths = [core.normalize_path(p) for p in (payload.get("workspacePaths") or []) if p]
    if cwd and cwd not in ws_paths:
        ws_paths.insert(0, cwd)

    model_name = str(payload.get("modelName") or "").strip()
    ann_title = read_annotation_title(cid, core.AGY_DATA_DIR)
    procs = core.snapshot_procs()
    ctx = core.detect_process_context(procs=procs)
    now_str = core.now_iso()

    def _apply(state: dict) -> None:
        convs = state.setdefault("conversations", {})
        rec = dict(convs.get(cid) or {"id": cid})
        rec["id"] = cid
        if cwd:
            rec["cwd"] = cwd
        if ws_paths:
            rec["workspacePaths"] = ws_paths
        if model_name:
            rec["modelName"] = model_name
        if ann_title:
            rec["apiTitle"] = ann_title
            rec["title"] = ann_title
        elif not rec.get("title"):
            rec["title"] = f"Session {cid[:8]}"
        if ctx["agyPid"]:
            rec["agyPid"] = ctx["agyPid"]
        if ctx["shellPid"]:
            rec["shellPid"] = ctx["shellPid"]
        rec["cursorSessionId"] = ctx["cursorSessionId"]
        rec["status"] = "active"
        rec["lastActiveAt"] = now_str
        rec["lastHookAt"] = now_str
        convs[cid] = rec

        # Register into current Cursor session (additive, never shrinks)
        cs_id = ctx["cursorSessionId"]
        sessions = state.setdefault("cursorSessions", {})
        cur = dict(sessions.get(cs_id) or {})
        cur.setdefault("id", cs_id)
        cur["cursorMainPid"] = ctx["cursorMainPid"]
        cur.setdefault("startedAt", ctx["cursorStartedAt"])
        cur["lastSeenAt"] = now_str

        ws_list = core.dedupe_paths(list(cur.get("workspaces") or []) + list(ws_paths))
        cur["workspaces"] = ws_list

        for key in ("liveOpenIds", "savedOpenIds", "allSeenIds"):
            arr = list(cur.get(key) or [])
            if cid not in arr:
                arr.append(cid)
            cur[key] = arr

        peak = list(cur.get("peakOpenIds") or [])
        if len(cur["savedOpenIds"]) >= len(peak):
            cur["peakOpenIds"] = list(cur["savedOpenIds"])

        ws_label = ", ".join(core.workspace_short_name(w) for w in ws_list[:2]) if ws_list else "Cursor"
        if len(ws_list) > 2:
            ws_label += f" +{len(ws_list) - 2}"
        cur["label"] = ws_label
        sessions[cs_id] = cur

    core.mutate_state(_apply)


def main() -> int:
    try:
        run()
    except Exception:
        pass
    sys.stdout.write("{}\n")
    sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
