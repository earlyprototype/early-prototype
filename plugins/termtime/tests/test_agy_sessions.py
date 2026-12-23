"""Unit tests for agy-sessions (stdlib unittest only).

All tests run against a temp state dir: STATE_DIR/STATE_FILE/LOCK_FILE and
every other path global are monkeypatched in setUp. The real
~/.gemini/agy-sessions tree and the real summaries DB are never touched,
except read-only where a test explicitly needs real data (none do by default).
"""

import io
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

SCRIPT_DIR = Path(__file__).resolve().parent.parent / "scripts"
PLUGIN_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(SCRIPT_DIR))

import agy_sessions as core  # noqa: E402
import session_hook  # noqa: E402


# Fixed fake UUIDs (top-level + children).
TOP_A = "aaaaaaaa-1111-4444-8888-000000000001"
TOP_B = "bbbbbbbb-2222-4444-8888-000000000002"
TOP_C = "cccccccc-3333-4444-8888-000000000003"
CHILD_A1 = "a1a1a1a1-1111-4444-8888-000000000011"
CHILD_A2 = "a2a2a2a2-1111-4444-8888-000000000012"
GRAND_A1 = "a1b1c1d1-1111-4444-8888-000000000013"
GHOST_1 = "42426713-63e8-4cdb-bf6e-d2057ff77ff1"

FAKE_CTX = {
    "agyPid": 0,
    "shellPid": 0,
    "cursorMainPid": 1111,
    "cursorStartEpoch": 1797000000,
    "cursorStartedAt": "2026-12-13T00:00:00Z",
    "cursorSessionId": "cursor-1111-1797000000",
    "liveAgyProcs": [],
}


def make_db_row(cid, title="", parent="", depth=0, agent="", status="CASCADE_RUN_STATUS_IDLE",
                steps=5, mod="2026-12-13 10:00:00+00:00", ws=None, killed=0,
                not_idle=0, last_user="2026-12-13 09:00:00+00:00"):
    return {
        "conversation_id": cid,
        "title": title,
        "preview": f"preview of {title or cid[:8]}",
        "step_count": steps,
        "last_modified_time": mod,
        "workspace_uris": json.dumps(ws or []),
        "status": status,
        "agent_name": agent,
        "parent_conversation_id": parent,
        "nesting_depth": depth,
        "not_fully_idle": not_idle,
        "killed": killed,
        "last_user_input_time": last_user,
    }


class TempStateMixin(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        t = Path(self.tmp.name)
        self.state_dir = t / "state"
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.patches = []
        mapping = {
            "STATE_DIR": self.state_dir,
            "STATE_FILE": self.state_dir / "state.json",
            "LOCK_FILE": self.state_dir / "state.lock",
            "BRIDGE_DIR": self.state_dir / "bridge",
            "WINDOWS_DIR": self.state_dir / "bridge" / "windows",
            "REQUESTS_DIR": self.state_dir / "bridge" / "requests",
            "RESPONSES_DIR": self.state_dir / "bridge" / "responses",
            "UI_STATE_FILE": self.state_dir / "ui_server.json",
            "UI_LOG_FILE": self.state_dir / "ui_server.log",
            "SUMMARIES_DB": self.state_dir / "summaries.db",
        }
        for name, val in mapping.items():
            p = mock.patch.object(core, name, val)
            p.start()
            self.addCleanup(p.stop)
        # Deterministic Cursor context + no slow external calls by default.
        p = mock.patch.object(core, "detect_process_context", return_value=dict(FAKE_CTX))
        p.start()
        self.addCleanup(p.stop)
        p = mock.patch.object(core, "query_conversation_service", return_value={})
        p.start()
        self.addCleanup(p.stop)
        p = mock.patch.object(core, "query_agy_cli_conversations", return_value={})
        p.start()
        self.addCleanup(p.stop)
        self.addCleanup(mock.patch.stopall)

    def write_db(self, rows):
        db_path = core.SUMMARIES_DB
        if db_path.exists():
            db_path.unlink()
        con = sqlite3.connect(str(db_path))
        try:
            con.execute(
                """CREATE TABLE conversation_summaries (
                  conversation_id TEXT PRIMARY KEY, title TEXT, preview TEXT,
                  step_count INTEGER, last_modified_time TEXT, workspace_uris TEXT,
                  status TEXT, agent_name TEXT, parent_conversation_id TEXT,
                  nesting_depth INTEGER, not_fully_idle NUMERIC, killed NUMERIC,
                  last_user_input_time TEXT)"""
            )
            for r in rows:
                con.execute(
                    """INSERT INTO conversation_summaries
                       (conversation_id,title,preview,step_count,last_modified_time,
                        workspace_uris,status,agent_name,parent_conversation_id,
                        nesting_depth,not_fully_idle,killed,last_user_input_time)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (r["conversation_id"], r["title"], r["preview"], r["step_count"],
                     r["last_modified_time"], r["workspace_uris"], r["status"],
                     r["agent_name"], r["parent_conversation_id"], r["nesting_depth"],
                     r["not_fully_idle"], r["killed"], r["last_user_input_time"]),
                )
            con.commit()
        finally:
            con.close()
        return db_path

    def write_state(self, state):
        core.ensure_dirs()
        core.STATE_FILE.write_text(json.dumps(state), encoding="utf-8")

    def read_state(self):
        return json.loads(core.STATE_FILE.read_text(encoding="utf-8"))


class StateDirEnvTest(unittest.TestCase):
    def test_state_dir_env_override(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        target = str(Path(tmp.name) / "custom-state")
        env = os.environ.copy()
        env["PYTHONUTF8"] = "1"
        env["AGY_SESSIONS_STATE_DIR"] = target
        proc = subprocess.run(
            [sys.executable, "-c",
             "import agy_sessions; print(agy_sessions.STATE_DIR)"],
            stdin=subprocess.DEVNULL,
            capture_output=True, text=True, encoding="utf-8",
            errors="replace", timeout=30, env=env, cwd=str(SCRIPT_DIR),
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout.strip(), target)


class CrashSafeStateTest(TempStateMixin):
    def test_save_rotates_prev_and_daily(self):
        core.mutate_state(lambda s: s["conversations"].__setitem__("x", {"id": "x"}))
        first = core.STATE_FILE.read_text(encoding="utf-8")
        core.mutate_state(lambda s: s["conversations"].__setitem__("y", {"id": "y"}))
        prev = self.state_dir / "state.prev.json"
        self.assertTrue(prev.exists(), "state.prev.json must exist after second save")
        self.assertEqual(json.loads(prev.read_text(encoding="utf-8"))["conversations"].keys(), {"x"})
        dailies = sorted(self.state_dir.glob("state.2*.json"))
        self.assertTrue(dailies, "a daily backup state.YYYYMMDD.json must exist")

    def test_daily_backups_pruned_to_seven(self):
        for day in range(1, 12):
            (self.state_dir / f"state.202611{day:02d}.json").write_text('{"v":1}', encoding="utf-8")
        core.mutate_state(lambda s: None)
        dailies = sorted(self.state_dir.glob("state.2*.json"))
        # 7 kept max (plus possibly today's); never more than 8 total
        self.assertLessEqual(len(dailies), 8)
        names = [p.name for p in dailies]
        self.assertNotIn("state.20261101.json", names)
        self.assertNotIn("state.20261102.json", names)

    def test_load_falls_back_to_prev_on_corrupt(self):
        core.mutate_state(lambda s: s["conversations"].__setitem__("x", {"id": "x"}))
        core.mutate_state(lambda s: s["conversations"].__setitem__("y", {"id": "y"}))
        core.STATE_FILE.write_text("{corrupt!!!", encoding="utf-8")
        loaded = core.load_state()
        self.assertIn("x", loaded.get("conversations", {}))

    def test_load_falls_back_to_daily_when_prev_missing(self):
        sentinel = core.default_state()
        sentinel["conversations"] = {"z": {"id": "z"}}
        (self.state_dir / "state.20261201.json").write_text(
            json.dumps(sentinel), encoding="utf-8")
        core.STATE_FILE.write_text("{corrupt!!!", encoding="utf-8")
        loaded = core.load_state()
        self.assertIn("z", loaded.get("conversations", {}))

    def test_load_returns_default_only_when_no_backup(self):
        loaded = core.load_state()
        self.assertEqual(loaded.get("conversations"), {})
        self.assertEqual(loaded.get("cursorSessions"), {})

    def test_corrupt_save_never_clobbers_prev(self):
        core.mutate_state(lambda s: s["conversations"].__setitem__("x", {"id": "x"}))
        prev_text = (self.state_dir / "state.prev.json").read_text(encoding="utf-8") \
            if (self.state_dir / "state.prev.json").exists() else None
        core.STATE_FILE.write_text("{corrupt!!!", encoding="utf-8")
        core.mutate_state(lambda s: s["conversations"].__setitem__("w", {"id": "w"}))
        # prev must still hold valid JSON (not the corrupt payload)
        prev_now = self.state_dir / "state.prev.json"
        if prev_text is None:
            # No prev existed before; corrupt current must not become prev
            if prev_now.exists():
                json.loads(prev_now.read_text(encoding="utf-8"))
        else:
            self.assertEqual(prev_now.read_text(encoding="utf-8"), prev_text)


class FastSyncTest(TempStateMixin):
    def test_sync_prefers_db_and_skips_slow_paths(self):
        self.write_db([
            make_db_row(TOP_A, title="Alpha", status="CASCADE_RUN_STATUS_RUNNING"),
            make_db_row(TOP_B, title="Beta", status="CASCADE_RUN_STATUS_IDLE"),
            make_db_row(CHILD_A1, parent=TOP_A, depth=1, agent="research"),
        ])
        with mock.patch.object(core, "query_agy_cli_conversations",
                               side_effect=AssertionError("CLI must not run")) as cli, \
             mock.patch.object(core, "query_conversation_service",
                               side_effect=AssertionError("RPC must not run")) as rpc, \
             mock.patch.object(core, "snapshot_procs", return_value={}):
            view = core.sync_state()
        cli.assert_not_called()
        rpc.assert_not_called()
        live_ids = {it["id"] for it in view["live"]}
        self.assertIn(TOP_A, live_ids)
        self.assertNotIn(TOP_B, live_ids)
        self.assertNotIn(CHILD_A1, live_ids)
        state = self.read_state()
        self.assertNotIn(CHILD_A1, state["conversations"])

    def test_sync_falls_back_to_cli_when_db_missing(self):
        self.assertFalse(core.SUMMARIES_DB.exists())
        cli_data = {TOP_A: {"id": TOP_A, "size": "1 MB", "modifiedLocal": "2026-12-13 10:00",
                            "status": "active", "cliTitle": "Alpha"}}
        with mock.patch.object(core, "query_agy_cli_conversations",
                               return_value=cli_data) as cli, \
             mock.patch.object(core, "query_conversation_service",
                               return_value={}) as rpc, \
             mock.patch.object(core, "snapshot_procs", return_value={}):
            view = core.sync_state()
        cli.assert_called_once()
        rpc.assert_not_called()
        self.assertIn(TOP_A, {it["id"] for it in view["live"]})

    def test_sync_full_uses_cli_and_rpc(self):
        self.write_db([make_db_row(TOP_A, title="Alpha")])
        with mock.patch.object(core, "query_agy_cli_conversations",
                               return_value={}) as cli, \
             mock.patch.object(core, "query_conversation_service",
                               return_value={}) as rpc, \
             mock.patch.object(core, "snapshot_procs", return_value={}):
            core.sync_state(full=True)
        cli.assert_called_once()
        rpc.assert_called_once()

    def test_sync_pid_liveness_keeps_hooked_session_active(self):
        self.write_db([make_db_row(TOP_A, title="Alpha",
                                    status="CASCADE_RUN_STATUS_IDLE")])
        state = core.default_state()
        state["conversations"][TOP_A] = {"id": TOP_A, "title": "Alpha",
                                         "status": "active", "shellPid": 4242,
                                         "cwd": "C:\\proj"}
        self.write_state(state)
        procs = {4242: (100, "pwsh.exe"), 100: (1, "cursor.exe")}
        with mock.patch.object(core, "snapshot_procs", return_value=procs):
            view = core.sync_state()
        self.assertIn(TOP_A, {it["id"] for it in view["live"]})

    def test_sync_dead_pid_marks_idle(self):
        self.write_db([make_db_row(TOP_A, title="Alpha",
                                    status="CASCADE_RUN_STATUS_IDLE")])
        state = core.default_state()
        state["conversations"][TOP_A] = {"id": TOP_A, "title": "Alpha",
                                         "status": "active", "shellPid": 4242}
        self.write_state(state)
        with mock.patch.object(core, "snapshot_procs", return_value={}):
            view = core.sync_state()
        self.assertNotIn(TOP_A, {it["id"] for it in view["live"]})

    def test_sync_discovers_new_db_top_level(self):
        self.write_db([make_db_row(TOP_C, title="Gamma")])
        with mock.patch.object(core, "snapshot_procs", return_value={}):
            core.sync_state()
        state = self.read_state()
        self.assertIn(TOP_C, state["conversations"])
        self.assertEqual(state["conversations"][TOP_C]["title"], "Gamma")

    def test_view_items_carry_children_key(self):
        self.write_db([
            make_db_row(TOP_A, title="Alpha"),
            make_db_row(CHILD_A1, parent=TOP_A, depth=1, agent="research"),
        ])
        with mock.patch.object(core, "snapshot_procs", return_value={}):
            view = core.sync_state()
        for it in view["recent"]:
            self.assertIn("children", it)
        alpha = next(i for i in view["recent"] if i["id"] == TOP_A)
        self.assertEqual(len(alpha["children"]), 1)
        self.assertIn(CHILD_A1, view.get("childIds", []))


class ChildrenManifestTest(TempStateMixin):
    CHILD_FIELDS = {"id", "shortId", "agentName", "nestingDepth", "parentId",
                    "stepCount", "lastModifiedTime", "status", "killed",
                    "notFullyIdle", "wasRunningAtSnapshot"}

    def test_manifest_lists_descendants_any_depth(self):
        self.write_db([
            make_db_row(TOP_A, title="Alpha"),
            make_db_row(CHILD_A1, parent=TOP_A, depth=1, agent="research",
                        steps=11, status="CASCADE_RUN_STATUS_IDLE"),
            make_db_row(CHILD_A2, parent=TOP_A, depth=1, agent="monitor",
                        steps=3, status="CASCADE_RUN_STATUS_RUNNING"),
            make_db_row(GRAND_A1, parent=CHILD_A1, depth=2, agent="spec-verifier",
                        steps=7),
            make_db_row(TOP_B, title="Beta"),
        ])
        db_map = core.query_summaries_db()
        manifest = core.build_children_manifest(db_map)
        self.assertIn(TOP_A, manifest)
        got = {c["id"] for c in manifest[TOP_A]}
        self.assertEqual(got, {CHILD_A1, CHILD_A2, GRAND_A1})
        for c in manifest[TOP_A]:
            self.assertTrue(self.CHILD_FIELDS <= set(c.keys()), c.keys())
        running = next(c for c in manifest[TOP_A] if c["id"] == CHILD_A2)
        self.assertTrue(running["wasRunningAtSnapshot"])
        idle = next(c for c in manifest[TOP_A] if c["id"] == CHILD_A1)
        self.assertFalse(idle["wasRunningAtSnapshot"])
        grand = next(c for c in manifest[TOP_A] if c["id"] == GRAND_A1)
        self.assertEqual(grand["nestingDepth"], 2)
        self.assertEqual(grand["parentId"], CHILD_A1)
        self.assertNotIn(TOP_B, manifest)

    def test_sync_persists_manifest_and_strips_children_from_sessions(self):
        self.write_db([
            make_db_row(TOP_A, title="Alpha", status="CASCADE_RUN_STATUS_RUNNING"),
            make_db_row(CHILD_A1, parent=TOP_A, depth=1, agent="research"),
        ])
        state = core.default_state()
        state["conversations"][CHILD_A1] = {"id": CHILD_A1,
                                            "title": "Session 42426713",
                                            "status": "active"}
        state["cursorSessions"]["cursor-1111-1797000000"] = {
            "id": "cursor-1111-1797000000", "label": "X",
            "liveOpenIds": [CHILD_A1], "savedOpenIds": [TOP_A, CHILD_A1],
            "peakOpenIds": [TOP_A, CHILD_A1], "allSeenIds": [TOP_A, CHILD_A1],
        }
        self.write_state(state)
        with mock.patch.object(core, "snapshot_procs", return_value={}):
            core.sync_state()
        state = self.read_state()
        self.assertNotIn(CHILD_A1, state["conversations"])
        sess = state["cursorSessions"]["cursor-1111-1797000000"]
        for key in ("liveOpenIds", "savedOpenIds", "peakOpenIds"):
            self.assertNotIn(CHILD_A1, sess.get(key, []), key)
        self.assertIn(TOP_A, state.get("children", {}))

    def test_sets_save_default_excludes_children(self):
        self.write_db([
            make_db_row(TOP_A, title="Alpha", status="CASCADE_RUN_STATUS_RUNNING"),
            make_db_row(TOP_B, title="Beta", status="CASCADE_RUN_STATUS_RUNNING"),
            make_db_row(CHILD_A1, parent=TOP_A, depth=1, agent="research",
                        status="CASCADE_RUN_STATUS_RUNNING"),
        ])
        with mock.patch.object(core, "snapshot_procs", return_value={}):
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = core.main(["sets", "save", "myset"])
        self.assertEqual(rc, 0, buf.getvalue())
        state = self.read_state()
        ids = state["savedSets"]["myset"]["conversationIds"]
        self.assertEqual(set(ids), {TOP_A, TOP_B})

    def test_saved_sets_persist_children_snapshot(self):
        self.write_db([
            make_db_row(TOP_A, title="Alpha", status="CASCADE_RUN_STATUS_RUNNING"),
            make_db_row(CHILD_A1, parent=TOP_A, depth=1, agent="research"),
        ])
        with mock.patch.object(core, "snapshot_procs", return_value={}):
            core.sync_state()
            core.save_named_set("snap", [TOP_A])
        state = self.read_state()
        snap = state["savedSets"]["snap"].get("children", {})
        self.assertIn(TOP_A, snap)
        self.assertEqual(snap[TOP_A][0]["id"], CHILD_A1)

    def test_reload_open_never_include_children(self):
        self.write_db([
            make_db_row(TOP_A, title="Alpha", status="CASCADE_RUN_STATUS_RUNNING"),
            make_db_row(CHILD_A1, parent=TOP_A, depth=1, agent="research"),
        ])
        with mock.patch.object(core, "snapshot_procs", return_value={}):
            view = core.sync_state()
        label, items = core.resolve_reload_items(view, target="auto-latest")
        # child must not resolve as a reloadable conversation token
        matched = core.resolve_conversation_tokens(view, [CHILD_A1])
        self.assertEqual(matched, [])
        # dispatch defense-in-depth: isChild items are skipped, never opened
        res = core.dispatch_to_cursor(
            items=[{"id": CHILD_A1, "title": "kid", "isLive": False,
                    "isChild": True, "cwd": "", "tabName": "kid"}],
            windows=[], dry_run=True)
        self.assertEqual(res.get("planned", []), [])
        skip_reasons = [s.get("reason") for s in res.get("skipped", [])]
        self.assertTrue(any("child" in (r or "") for r in skip_reasons), skip_reasons)

    def test_reload_auto_latest_resolves_via_saved_sets(self):
        self.write_db([make_db_row(TOP_A, title="Alpha")])
        with mock.patch.object(core, "snapshot_procs", return_value={}):
            core.sync_state()
            core.save_named_set("auto-latest", [TOP_A])
            view = core.build_view(core.load_state())
        label, items = core.resolve_reload_items(view, target="auto-latest")
        self.assertEqual([i["id"] for i in items], [TOP_A])


class HookTest(TempStateMixin):
    def run_hook(self, cid):
        payload = json.dumps({"conversationId": cid, "cwd": "C:\\proj",
                              "workspacePaths": ["C:\\proj"],
                              "modelName": "m"}).encode("utf-8")
        stdin = io.TextIOWrapper(io.BytesIO(payload), encoding="utf-8")
        with mock.patch.object(sys, "stdin", stdin), \
             mock.patch.object(core, "snapshot_procs", return_value={}):
            session_hook.run()

    def test_hook_registers_top_level(self):
        self.write_db([make_db_row(TOP_A, title="Alpha")])
        self.run_hook(TOP_A)
        state = self.read_state()
        rec = state["conversations"][TOP_A]
        self.assertEqual(rec["status"], "active")
        sess = state["cursorSessions"]["cursor-1111-1797000000"]
        self.assertIn(TOP_A, sess["savedOpenIds"])
        self.assertIn(TOP_A, sess["liveOpenIds"])

    def test_hook_skips_child_registration(self):
        self.write_db([
            make_db_row(TOP_A, title="Alpha"),
            make_db_row(CHILD_A1, parent=TOP_A, depth=1, agent="research"),
        ])
        self.run_hook(CHILD_A1)
        state = self.read_state()
        self.assertNotIn(CHILD_A1, state.get("conversations", {}))
        for sess in state.get("cursorSessions", {}).values():
            for key in ("liveOpenIds", "savedOpenIds", "peakOpenIds"):
                self.assertNotIn(CHILD_A1, sess.get(key, []))
        # ... but the child is tracked in the manifest
        kids = (state.get("children", {}).get(TOP_A, []) or
                core.build_children_manifest(core.query_summaries_db()).get(TOP_A, []))
        self.assertTrue(any(c["id"] == CHILD_A1 for c in kids))

    def test_hook_fail_open_without_db(self):
        self.assertFalse(core.SUMMARIES_DB.exists())
        self.run_hook(TOP_A)
        state = self.read_state()
        self.assertIn(TOP_A, state.get("conversations", {}))


class MigrationTest(TempStateMixin):
    def test_load_purges_parented_ghosts(self):
        self.write_db([
            make_db_row(TOP_A, title="Alpha"),
            make_db_row(GHOST_1, parent=TOP_A, depth=1, agent="self"),
            make_db_row(TOP_B, title=""),
        ])
        state = core.default_state()
        state["conversations"][GHOST_1] = {"id": GHOST_1, "title": "Session 42426713",
                                           "status": "active"}
        state["conversations"][TOP_B] = {"id": TOP_B, "title": "Session bbbbbbbb",
                                         "status": "active"}
        state["conversations"][TOP_C] = {"id": TOP_C, "title": "Real Title",
                                         "status": "active"}
        state["cursorSessions"]["cursor-1111-1797000000"] = {
            "id": "cursor-1111-1797000000", "label": "X",
            "liveOpenIds": [GHOST_1, TOP_B], "savedOpenIds": [GHOST_1, TOP_B, TOP_C],
            "peakOpenIds": [GHOST_1, TOP_B, TOP_C],
        }
        self.write_state(state)
        loaded = core.load_state()
        self.assertNotIn(GHOST_1, loaded["conversations"])
        # parentless ghost + real title untouched
        self.assertIn(TOP_B, loaded["conversations"])
        self.assertIn(TOP_C, loaded["conversations"])
        sess = loaded["cursorSessions"]["cursor-1111-1797000000"]
        self.assertNotIn(GHOST_1, sess["savedOpenIds"])


class AutoProfilesTest(TempStateMixin):
    def seed_running_desk(self, tops, procs):
        rows = [make_db_row(t, title=f"Title-{t[:4]}",
                            status="CASCADE_RUN_STATUS_RUNNING",
                            ws=["file:///C:/proj"])
                for t in tops]
        self.write_db(rows)
        pids = {}
        state = core.default_state()
        for i, t in enumerate(tops):
            pid = 5000 + i
            pids[pid] = (100, "pwsh.exe")
            state["conversations"][t] = {"id": t, "title": f"Title-{t[:4]}",
                                         "status": "active", "shellPid": pid,
                                         "cwd": "C:\\proj"}
        pids.update(procs)
        self.write_state(state)
        return pids

    def test_promote_updates_auto_latest_with_two_terminal_backed(self):
        procs = self.seed_running_desk([TOP_A, TOP_B], {})
        with mock.patch.object(core, "snapshot_procs", return_value=procs):
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = core.main(["sync", "--quiet", "--promote"])
        self.assertEqual(rc, 0)
        state = self.read_state()
        auto = state["savedSets"].get("auto-latest")
        self.assertIsNotNone(auto, state["savedSets"].keys())
        self.assertTrue(auto.get("auto"))
        self.assertEqual(set(auto["conversationIds"]), {TOP_A, TOP_B})

    def test_promote_never_overwrites_with_trivial_desk(self):
        state = core.default_state()
        state["savedSets"]["auto-latest"] = {
            "name": "auto-latest", "auto": True,
            "conversationIds": [TOP_A, TOP_B],
            "createdAt": "2026-12-12T00:00:00Z",
            "updatedAt": "2026-12-12T00:00:00Z"}
        self.write_state(state)
        # Only one live tab -> must not clobber.
        self.write_db([make_db_row(TOP_A, title="Alpha",
                                    status="CASCADE_RUN_STATUS_RUNNING")])
        with mock.patch.object(core, "snapshot_procs", return_value={}):
            core.sync_state(promote=True)
        state = self.read_state()
        self.assertEqual(state["savedSets"]["auto-latest"]["conversationIds"],
                         [TOP_A, TOP_B])
        # Empty desk -> must not clobber either.
        self.write_db([make_db_row(TOP_A, title="Alpha",
                                    status="CASCADE_RUN_STATUS_IDLE")])
        with mock.patch.object(core, "snapshot_procs", return_value={}):
            core.sync_state(promote=True)
        state = self.read_state()
        self.assertEqual(state["savedSets"]["auto-latest"]["conversationIds"],
                         [TOP_A, TOP_B])

    def test_daily_checkpoint_upsert_and_prune(self):
        state = core.default_state()
        for day in range(1, 16):
            name = f"auto-2026-11-{day:02d}"
            state["savedSets"][name] = {"name": name, "auto": True,
                                        "conversationIds": [TOP_C],
                                        "createdAt": "2026-11-01T00:00:00Z",
                                        "updatedAt": "2026-11-01T00:00:00Z"}
        state["savedSets"]["manual"] = {"name": "manual",
                                        "conversationIds": [TOP_A, TOP_B],
                                        "createdAt": "x", "updatedAt": "x"}
        self.write_state(state)
        procs = self.seed_running_desk([TOP_A, TOP_B], {})
        # seed_running_desk rewrote state; re-add the sets
        state = self.read_state()
        for day in range(1, 16):
            name = f"auto-2026-11-{day:02d}"
            state["savedSets"][name] = {"name": name, "auto": True,
                                        "conversationIds": [TOP_C],
                                        "createdAt": "2026-11-01T00:00:00Z",
                                        "updatedAt": "2026-11-01T00:00:00Z"}
        state["savedSets"]["manual"] = {"name": "manual",
                                        "conversationIds": [TOP_A, TOP_B],
                                        "createdAt": "x", "updatedAt": "x"}
        self.write_state(state)
        with mock.patch.object(core, "snapshot_procs", return_value=procs):
            core.sync_state(promote=True)
        state = self.read_state()
        sets = state["savedSets"]
        self.assertIn("manual", sets)
        self.assertEqual(sets["manual"]["conversationIds"], [TOP_A, TOP_B])
        dated = sorted(n for n in sets if n.startswith("auto-2026-")
                       or (n.startswith("auto-2") and len(n) == 15))
        self.assertLessEqual(len(dated), 14, dated)
        self.assertNotIn("auto-2026-11-01", sets)
        self.assertNotIn("auto-2026-11-02", sets)

    def test_auto_ws_sets_created(self):
        self.write_db([
            make_db_row(TOP_A, title="Alpha", status="CASCADE_RUN_STATUS_RUNNING",
                        ws=["file:///C:/work/projA"]),
            make_db_row(TOP_B, title="Beta", status="CASCADE_RUN_STATUS_RUNNING",
                        ws=["file:///C:/work/projB"]),
        ])
        state = core.default_state()
        state["conversations"][TOP_A] = {"id": TOP_A, "title": "Alpha",
                                         "status": "active", "shellPid": 5001,
                                         "cwd": "C:\\work\\projA"}
        state["conversations"][TOP_B] = {"id": TOP_B, "title": "Beta",
                                         "status": "active", "shellPid": 5002,
                                         "cwd": "C:\\work\\projB"}
        self.write_state(state)
        procs = {5001: (100, "pwsh.exe"), 5002: (100, "pwsh.exe")}
        with mock.patch.object(core, "snapshot_procs", return_value=procs):
            core.sync_state(promote=True)
        state = self.read_state()
        names = list(state["savedSets"].keys())
        ws_sets = [n for n in names if n.startswith("auto-ws-")]
        self.assertTrue(ws_sets, names)
        for n in ws_sets:
            self.assertTrue(state["savedSets"][n].get("auto"), n)

    def test_sets_list_marks_auto_distinctly(self):
        self.write_db([make_db_row(TOP_A, title="Alpha")])
        with mock.patch.object(core, "snapshot_procs", return_value={}):
            core.sync_state()
            core.save_named_set("auto-latest", [TOP_A], auto=True)
            core.save_named_set("manual", [TOP_A])
            buf = io.StringIO()
            with redirect_stdout(buf):
                core.main(["sets", "list"])
            text = buf.getvalue()
            buf2 = io.StringIO()
            with redirect_stdout(buf2):
                core.main(["sets", "list", "--json"])
            payload = json.loads(buf2.getvalue())
        auto_line = next(l for l in text.splitlines() if "auto-latest" in l)
        manual_line = next(l for l in text.splitlines() if "manual" in l)
        self.assertIn("AUTO", auto_line)
        self.assertNotIn("AUTO", manual_line)
        by_name = {s["name"]: s for s in payload}
        self.assertTrue(by_name["auto-latest"].get("auto"))
        self.assertFalse(by_name["manual"].get("auto", False))


class RebootBriefChildrenCliTest(TempStateMixin):
    def seed_profiles(self):
        self.write_db([
            make_db_row(TOP_A, title="Alpha", status="CASCADE_RUN_STATUS_IDLE",
                        ws=["file:///C:/work/projA"]),
            make_db_row(TOP_B, title="Beta", status="CASCADE_RUN_STATUS_RUNNING",
                        ws=["file:///C:/work/projB"]),
            make_db_row(CHILD_A1, parent=TOP_A, depth=1, agent="research",
                        steps=9),
        ])
        state = core.default_state()
        for t, ws in ((TOP_A, "C:\\work\\projA"), (TOP_B, "C:\\work\\projB")):
            state["conversations"][t] = {"id": t, "title": f"Title-{t[:4]}",
                                         "cwd": ws, "workspacePaths": [ws],
                                         "status": "idle"}
        state["cursorSessions"]["cursor-old-1"] = {
            "id": "cursor-old-1", "label": "Old", "startedAt": "2026-12-10T00:00:00Z",
            "lastSeenAt": "2026-12-10T01:00:00Z",
            "savedOpenIds": [TOP_A, TOP_B], "liveOpenIds": [],
            "peakOpenIds": [TOP_A, TOP_B], "workspaces": ["C:\\work"],
        }
        self.write_state(state)
        with mock.patch.object(core, "snapshot_procs", return_value={}):
            core.sync_state()
            core.save_named_set("auto-latest", [TOP_A, TOP_B], auto=True)
            core.save_named_set("auto-2026-12-12", [TOP_A], auto=True)

    def test_reboot_prefers_auto_latest(self):
        self.seed_profiles()
        with mock.patch.object(core, "snapshot_procs", return_value={}):
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = core.main(["reboot", "--dry-run", "--json"])
            payload = json.loads(buf.getvalue())
        self.assertEqual(rc, 0)
        self.assertEqual(payload["profileName"], "auto-latest")
        planned = {p["conversationId"] for p in payload.get("planned", [])}
        # TOP_B is RUNNING/live -> only TOP_A planned, never force-duplicated
        self.assertEqual(planned, {TOP_A})

    def test_reboot_falls_back_to_daily_then_session(self):
        self.seed_profiles()
        state = self.read_state()
        del state["savedSets"]["auto-latest"]
        self.write_state(state)
        with mock.patch.object(core, "snapshot_procs", return_value={}):
            buf = io.StringIO()
            with redirect_stdout(buf):
                core.main(["reboot", "--dry-run", "--json"])
            payload = json.loads(buf.getvalue())
        self.assertEqual(payload["profileName"], "auto-2026-12-12")
        # Drop dailies too -> falls back to previous non-trivial session
        state = self.read_state()
        for n in [n for n in state["savedSets"] if n.startswith("auto-")]:
            del state["savedSets"][n]
        self.write_state(state)
        with mock.patch.object(core, "snapshot_procs", return_value={}):
            buf = io.StringIO()
            with redirect_stdout(buf):
                core.main(["reboot", "--dry-run", "--json"])
            payload2 = json.loads(buf.getvalue())
        self.assertEqual(payload2["profileKind"], "cursor-session")

    def test_brief_text_and_json(self):
        self.seed_profiles()
        with mock.patch.object(core, "snapshot_procs", return_value={}):
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = core.main(["brief", "auto-latest"])
            text = buf.getvalue()
            buf2 = io.StringIO()
            with redirect_stdout(buf2):
                core.main(["brief", "auto-latest", "--json"])
            payload = json.loads(buf2.getvalue())
        self.assertEqual(rc, 0)
        self.assertIn("Alpha", text)
        self.assertIn("research", text)
        tabs = {t["id"]: t for t in payload["tabs"]}
        self.assertEqual(set(tabs), {TOP_A, TOP_B})
        self.assertTrue(any(c["agentName"] == "research"
                            for c in tabs[TOP_A]["children"]))
        for t in payload["tabs"]:
            for key in ("title", "workspace", "lastModified", "summary",
                        "children"):
                self.assertIn(key, t)

    def test_children_cli(self):
        self.seed_profiles()
        with mock.patch.object(core, "snapshot_procs", return_value={}):
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = core.main(["children", "Alpha", "--json"])
            payload = json.loads(buf.getvalue())
            buf3 = io.StringIO()
            with redirect_stdout(buf3):
                core.main(["children", "Alpha"])
            text = buf3.getvalue()
        self.assertEqual(rc, 0)
        self.assertEqual(payload["id"], TOP_A)
        self.assertEqual([c["id"] for c in payload["children"]], [CHILD_A1])
        self.assertIn("research", text)


class ExtensionStaticTest(unittest.TestCase):
    def read_ext(self):
        return (PLUGIN_ROOT / "cursor-extension" / "extension.js").read_text(
            encoding="utf-8")

    def test_no_interval_sync_poll(self):
        src = self.read_ext()
        self.assertNotIn("syncInterval", src)
        self.assertNotIn("30000", src)

    def test_stability_timer_with_promote(self):
        src = self.read_ext()
        self.assertIn("--promote", src)
        self.assertTrue("120000" in src or "120 * 1000" in src or
                        "STABILITY" in src)

    def test_heartbeat_at_60s(self):
        src = self.read_ext()
        self.assertIn("60000", src)
        self.assertNotIn("10000", src)

    def test_menu_has_reboot_and_brief(self):
        src = self.read_ext()
        self.assertIn("Reload Last Known Good", src)
        self.assertIn("Show Crash Brief", src)
        self.assertIn("agySessions.reloadAutoLatest", src)
        self.assertIn("agySessions.showBrief", src)

    def test_package_json_version_and_commands(self):
        pkg = json.loads((PLUGIN_ROOT / "cursor-extension" / "package.json")
                         .read_text(encoding="utf-8"))
        self.assertEqual(pkg["version"], "1.2.0")
        self.assertEqual(pkg["publisher"], "earlyprototype")
        cmds = {c["command"] for c in pkg["contributes"]["commands"]}
        self.assertIn("agySessions.reloadAutoLatest", cmds)
        self.assertIn("agySessions.showBrief", cmds)


class ResumedAndHeartbeatRegressionTest(TempStateMixin):
    def test_resume_cmdline_parser_variants(self):
        self.assertEqual(
            core.extract_resume_conversation_id(
                f'"C:\\agy\\bin\\agy.exe" --resume {TOP_A}'
            ),
            TOP_A,
        )
        self.assertEqual(
            core.extract_resume_conversation_id(
                f'agy.exe --resume="{TOP_A.upper()}"'
            ),
            TOP_A,
        )
        self.assertEqual(
            core.extract_resume_conversation_id(f"agy -r {TOP_B}"),
            TOP_B,
        )
        self.assertEqual(
            core.extract_resume_conversation_id('"C:\\agy\\bin\\agy.exe"'),
            "",
        )

    def test_sync_detects_resumed_agy_processes_and_promotes_auto_latest(self):
        self.write_db([
            make_db_row(TOP_A, title="Alpha", status="CASCADE_RUN_STATUS_IDLE",
                        ws=["file:///C:/proj"]),
            make_db_row(TOP_B, title="Beta", status="CASCADE_RUN_STATUS_IDLE",
                        ws=["file:///C:/proj"]),
            make_db_row(TOP_C, title="Gamma", status="CASCADE_RUN_STATUS_IDLE",
                        ws=["file:///C:/proj"]),
        ])
        # Old dead PIDs from before crash
        state = core.default_state()
        state["conversations"][TOP_A] = {
            "id": TOP_A, "title": "Alpha", "status": "idle",
            "shellPid": 9991, "agyPid": 9992, "cwd": "C:\\proj",
        }
        state["conversations"][TOP_B] = {
            "id": TOP_B, "title": "Beta", "status": "idle",
            "shellPid": 9993, "agyPid": 9994, "cwd": "C:\\proj",
        }
        self.write_state(state)

        # Freshly relaunched Cursor terminals running `agy --resume <uuid>`
        procs = {
            1111: (1, "Cursor.exe"),
            2001: (1111, "pwsh.exe"),
            3001: (2001, "agy.exe"),
            2002: (1111, "pwsh.exe"),
            3002: (2002, "agy.exe"),
        }
        cmdlines = {
            3001: f'"C:\\agy\\agy.exe" --resume {TOP_A}',
            3002: f'"C:\\agy\\agy.exe" --resume "{TOP_B}"',
        }
        with mock.patch.object(core, "snapshot_procs", return_value=procs), \
             mock.patch.object(core, "read_process_cmdline",
                               side_effect=lambda pid: cmdlines.get(pid, "")), \
             mock.patch.object(core, "discover_presence_locked_ids",
                               return_value=set()), \
             mock.patch.object(core, "query_agy_cli_conversations",
                               side_effect=AssertionError("CLI must not run")):
            view = core.sync_state(promote=True)

        live_ids = {it["id"] for it in view["live"]}
        self.assertEqual(live_ids, {TOP_A, TOP_B})
        saved = self.read_state()
        self.assertEqual(saved["conversations"][TOP_A]["agyPid"], 3001)
        self.assertEqual(saved["conversations"][TOP_A]["shellPid"], 2001)
        self.assertEqual(saved["conversations"][TOP_B]["agyPid"], 3002)
        self.assertEqual(saved["conversations"][TOP_B]["shellPid"], 2002)
        auto = saved["savedSets"].get("auto-latest")
        self.assertIsNotNone(auto)
        self.assertEqual(set(auto["conversationIds"]), {TOP_A, TOP_B})

    def test_sync_detects_presence_locked_session_when_agy_live(self):
        self.write_db([
            make_db_row(TOP_A, title="Alpha", status="CASCADE_RUN_STATUS_IDLE",
                        ws=["file:///C:/proj"]),
            make_db_row(TOP_B, title="Beta", status="CASCADE_RUN_STATUS_IDLE",
                        ws=["file:///C:/proj"]),
            make_db_row(CHILD_A1, parent=TOP_A, depth=1, agent="research"),
        ])
        procs = {
            1111: (1, "Cursor.exe"),
            2001: (1111, "pwsh.exe"),
            3001: (2001, "agy.exe"),
            2002: (1111, "pwsh.exe"),
            3002: (2002, "agy.exe"),
        }
        with mock.patch.object(core, "snapshot_procs", return_value=procs), \
             mock.patch.object(core, "read_process_cmdline", return_value='"C:\\agy\\agy.exe"'), \
             mock.patch.object(core, "discover_presence_locked_ids",
                               return_value={TOP_A, TOP_B, CHILD_A1}):
            view = core.sync_state(promote=True)

        live_ids = {it["id"] for it in view["live"]}
        self.assertEqual(live_ids, {TOP_A, TOP_B})
        self.assertNotIn(CHILD_A1, live_ids)
        auto = self.read_state()["savedSets"].get("auto-latest")
        self.assertIsNotNone(auto)
        self.assertEqual(set(auto["conversationIds"]), {TOP_A, TOP_B})

    def test_presence_scan_skipped_when_no_agy_process_running(self):
        pres_dir = self.state_dir / "presence"
        pres_dir.mkdir(parents=True, exist_ok=True)
        (pres_dir / f"{TOP_A}.lock").write_text("", encoding="utf-8")
        with mock.patch.object(core, "PRESENCE_DIR", pres_dir), \
             mock.patch.object(core, "is_file_exclusively_locked",
                               side_effect=AssertionError("Must not probe when no agy proc")):
            got = core.discover_presence_locked_ids(procs={100: (1, "pwsh.exe")})
        self.assertEqual(got, set())

    def test_bridge_heartbeat_survives_60s_interval_and_evicts_dead_pid(self):
        import time
        from datetime import datetime, timezone

        self.assertGreaterEqual(core.WINDOW_STALE_SECONDS, 120)
        core.ensure_dirs()

        ts_55s_ago = datetime.fromtimestamp(
            time.time() - 55, tz=timezone.utc
        ).strftime("%Y-%m-%dT%H:%M:%SZ")
        ts_5s_ago = datetime.fromtimestamp(
            time.time() - 5, tz=timezone.utc
        ).strftime("%Y-%m-%dT%H:%M:%SZ")

        live_win = core.WINDOWS_DIR / "win-live.json"
        live_win.write_text(json.dumps({
            "windowId": "win-live",
            "pid": 4444,
            "ppid": 1111,
            "workspaceFolders": ["C:\\proj"],
            "focused": True,
            "updatedAt": ts_55s_ago,
            "terminals": [{"name": "agy", "processId": 2001}],
        }), encoding="utf-8")

        dead_win = core.WINDOWS_DIR / "win-dead.json"
        dead_win.write_text(json.dumps({
            "windowId": "win-dead",
            "pid": 9999,
            "ppid": 1111,
            "workspaceFolders": ["C:\\proj"],
            "focused": False,
            "updatedAt": ts_5s_ago,
            "terminals": [],
        }), encoding="utf-8")

        procs = {1111: (1, "Cursor.exe"), 4444: (1111, "Cursor.exe")}
        windows = core.read_bridge_windows(procs)
        self.assertEqual([w["windowId"] for w in windows], ["win-live"])
        self.assertTrue(live_win.exists(), "Live 55s heartbeat must not be deleted")
        self.assertFalse(dead_win.exists(), "Dead-PID heartbeat must be evicted")


if __name__ == "__main__":
    unittest.main()
