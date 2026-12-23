"""Portability, hook-runner, installer, and marketplace package tests for Termtime."""

from __future__ import annotations

import ast
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

PLUGIN = Path(__file__).resolve().parents[1]
ROOT = PLUGIN.parents[1]
SCRIPTS = PLUGIN / "scripts"
sys.path.insert(0, str(SCRIPTS))

import agy_sessions as core  # noqa: E402


TOP_A = "aaaaaaaa-1111-4444-8888-000000000001"
TOP_B = "bbbbbbbb-2222-4444-8888-000000000002"


class MarketplacePackageTests(unittest.TestCase):
    def test_marketplace_and_manifests_match(self):
        catalog = json.loads(
            (ROOT / ".claude-plugin" / "marketplace.json").read_text(encoding="utf-8")
        )
        entries = [e for e in catalog["plugins"] if e["name"] == "termtime"]
        self.assertEqual(len(entries), 1, "marketplace.json must list termtime once")
        entry = entries[0]
        self.assertEqual((ROOT / entry["source"]).resolve(), PLUGIN.resolve())

        claude_manifest = json.loads(
            (PLUGIN / ".claude-plugin" / "plugin.json").read_text(encoding="utf-8")
        )
        agy_manifest = json.loads(
            (PLUGIN / "plugin.json").read_text(encoding="utf-8")
        )
        for label, manifest in (("claude", claude_manifest), ("agy", agy_manifest)):
            with self.subTest(manifest=label):
                self.assertEqual(manifest["name"], "termtime")
                self.assertEqual(manifest["version"], entry["version"])
                self.assertEqual(manifest.get("license"), "MIT")

        self.assertTrue((PLUGIN / "LICENSE").is_file())
        self.assertTrue((PLUGIN / "README.md").is_file())

    def test_root_and_plugin_readmes_document_termtime(self):
        root_readme = (ROOT / "README.md").read_text(encoding="utf-8")
        plugin_readme = (PLUGIN / "README.md").read_text(encoding="utf-8")
        self.assertIn("termtime", root_readme)
        self.assertIn("/termtime", plugin_readme)
        self.assertIn("install.py", plugin_readme)

    def test_skill_frontmatter_is_valid(self):
        skill = PLUGIN / "skills" / "termtime" / "SKILL.md"
        self.assertTrue(skill.is_file())
        text = skill.read_text(encoding="utf-8")
        start, meta, _ = text.split("---\n", 2)
        self.assertEqual(start, "")
        self.assertIn("name: termtime", meta.splitlines())
        self.assertRegex(meta, r"(?m)^description:\s*\S")

    def test_no_machine_specific_paths_or_personal_handles_shipped(self):
        forbidden = [
            re.compile(r"C:\\\\?Users\\\\?", re.IGNORECASE),
            re.compile(r"/Users/[A-Za-z0-9_.-]+/"),
            re.compile(r"fctho", re.IGNORECASE),
            re.compile(r"Python311", re.IGNORECASE),
            re.compile(r'"publisher"\s*:\s*"thom"', re.IGNORECASE),
        ]
        skip_dirs = {"tests", "__pycache__"}
        for path in PLUGIN.rglob("*"):
            if not path.is_file():
                continue
            if any(part in skip_dirs for part in path.relative_to(PLUGIN).parts):
                continue
            if path.suffix.lower() in {".vsix", ".pyc", ".png", ".jpg"}:
                continue
            content = path.read_text(encoding="utf-8", errors="replace")
            for pat in forbidden:
                self.assertIsNone(
                    pat.search(content),
                    f"Forbidden pattern {pat.pattern!r} found in {path.relative_to(PLUGIN)}",
                )

    def test_no_unconditional_wintypes_import(self):
        tree = ast.parse((SCRIPTS / "agy_sessions.py").read_text(encoding="utf-8"))
        for node in tree.body:
            if isinstance(node, ast.Import):
                for alias in node.names:
                    self.assertFalse(
                        alias.name.startswith("ctypes.wintypes"),
                        "ctypes.wintypes must only be imported under os.name == 'nt'",
                    )
            elif isinstance(node, ast.ImportFrom):
                mod = node.module or ""
                self.assertFalse(
                    mod.startswith("ctypes.wintypes"),
                    "ctypes.wintypes must only be imported under os.name == 'nt'",
                )


class PosixPortabilityTests(unittest.TestCase):
    def test_parse_ps_procs_output_linux_and_macos(self):
        sample = "\n".join([
            "   1     0 /sbin/launchd",
            " 420     1 /Applications/Cursor.app/Contents/MacOS/Cursor",
            " 510   420 /Applications/Cursor.app/Contents/Frameworks/Cursor Helper.app/Contents/MacOS/Cursor Helper",
            " 600   510 -zsh",
            " 700   600 agy",
        ])
        procs = core.parse_ps_procs_output(sample)
        self.assertEqual(procs[420], (1, "Cursor"))
        self.assertEqual(procs[600], (510, "zsh"))
        self.assertEqual(procs[700], (600, "agy"))

    def test_parse_ps_lstart(self):
        epoch = core.parse_ps_lstart("Wed Dec 23 17:45:10 2026")
        self.assertGreater(epoch, 1_700_000_000)
        self.assertEqual(core.parse_ps_lstart("not-a-date"), 0)

    def test_detect_process_context_posix_cursor_ancestry(self):
        procs = {
            1: (0, "launchd"),
            420: (1, "Cursor"),
            510: (420, "Cursor"),
            600: (510, "zsh"),
            700: (600, "agy"),
            800: (700, "python3"),
        }
        with mock.patch.object(core, "get_process_start_epoch", return_value=1798046000):
            ctx = core.detect_process_context(start_pid=800, procs=procs)
        self.assertEqual(ctx["agyPid"], 700)
        self.assertEqual(ctx["shellPid"], 600)
        self.assertEqual(ctx["cursorMainPid"], 420)
        self.assertEqual(ctx["cursorSessionId"], "cursor-420-1798046000")
        self.assertEqual(len(ctx["liveAgyProcs"]), 1)
        self.assertEqual(ctx["liveAgyProcs"][0]["agyPid"], 700)

    def test_discover_resumed_agy_procs_posix_cursor(self):
        procs = {
            1: (0, "systemd"),
            420: (1, "cursor"),
            600: (420, "bash"),
            700: (600, "agy"),
        }
        with mock.patch.object(
            core,
            "read_process_cmdline",
            return_value=f"/usr/local/bin/agy --resume {TOP_A}",
        ):
            found = core.discover_resumed_agy_procs(procs)
        self.assertIn(TOP_A, found)
        self.assertEqual(found[TOP_A]["agyPid"], 700)
        self.assertEqual(found[TOP_A]["shellPid"], 600)
        self.assertEqual(found[TOP_A]["cursorMainPid"], 420)


class PortableHookRunnerTests(unittest.TestCase):
    def test_hooks_json_uses_portable_node_runner(self):
        hooks = json.loads((PLUGIN / "hooks.json").read_text(encoding="utf-8"))
        spec = hooks["termtime-tracker"]
        for event in ("SessionStart", "Stop"):
            handlers = spec[event]
            self.assertEqual(len(handlers), 1)
            self.assertEqual(handlers[0]["command"], "node ./scripts/run_hook.js")

    def test_run_hook_js_fail_open_and_strict_protojson(self):
        node = shutil.which("node")
        if not node:
            self.skipTest("node not installed")
        runner = SCRIPTS / "run_hook.js"
        self.assertTrue(runner.is_file())

        with tempfile.TemporaryDirectory() as tmp:
            env = os.environ.copy()
            env["AGY_SESSIONS_STATE_DIR"] = str(Path(tmp) / "state")
            env["ANTIGRAVITY_APP_DATA_DIR"] = str(Path(tmp) / "agy")

            # 1. Valid payload
            payload = json.dumps({
                "conversationId": TOP_A,
                "cwd": tmp,
                "workspacePaths": [tmp],
                "modelName": "test-model",
            })
            proc = subprocess.run(
                [node, str(runner)],
                input=payload,
                capture_output=True,
                text=True,
                encoding="utf-8",
                cwd=str(PLUGIN),
                env=env,
                timeout=15,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(json.loads(proc.stdout.strip()), {})
            state_file = Path(tmp) / "state" / "state.json"
            self.assertTrue(state_file.exists())
            state = json.loads(state_file.read_text(encoding="utf-8"))
            self.assertIn(TOP_A, state["conversations"])

            # 2. Malformed stdin still fails open with {}
            proc_bad = subprocess.run(
                [node, str(runner)],
                input="{not-json",
                capture_output=True,
                text=True,
                encoding="utf-8",
                cwd=str(PLUGIN),
                env=env,
                timeout=15,
            )
            self.assertEqual(proc_bad.returncode, 0)
            self.assertEqual(json.loads(proc_bad.stdout.strip()), {})

            # 3. Missing python still fails open with {}
            env_bad_py = dict(env)
            env_bad_py["TERMTIME_PYTHON"] = str(Path(tmp) / "no-such-python")
            env_bad_py["PATH"] = ""
            proc_nopy = subprocess.run(
                [node, str(runner)],
                input="{}",
                capture_output=True,
                text=True,
                encoding="utf-8",
                cwd=str(PLUGIN),
                env=env_bad_py,
                timeout=15,
            )
            self.assertEqual(proc_nopy.returncode, 0)
            self.assertEqual(json.loads(proc_nopy.stdout.strip()), {})


class ExtensionAndInstallerTests(unittest.TestCase):
    def test_extension_manifest_and_vsix_build(self):
        ext_dir = PLUGIN / "cursor-extension"
        pkg = json.loads((ext_dir / "package.json").read_text(encoding="utf-8"))
        self.assertEqual(pkg["publisher"], "earlyprototype")
        self.assertEqual(pkg["version"], "1.2.0")
        self.assertEqual(pkg.get("license"), "MIT")

        node = shutil.which("node")
        if node:
            chk = subprocess.run(
                [node, "--check", str(ext_dir / "extension.js")],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=10,
            )
            self.assertEqual(chk.returncode, 0, chk.stderr)

        with tempfile.TemporaryDirectory() as tmp:
            out_vsix = Path(tmp) / "test.vsix"
            res = subprocess.run(
                [sys.executable, str(ext_dir / "build_vsix.py"), "--out", str(out_vsix)],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=15,
            )
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertTrue(out_vsix.is_file())
            with zipfile.ZipFile(out_vsix, "r") as zf:
                names = set(zf.namelist())
            self.assertTrue(
                {
                    "[Content_Types].xml",
                    "extension.vsixmanifest",
                    "extension/package.json",
                    "extension/extension.js",
                    "extension/README.md",
                }
                <= names,
                names,
            )

    def test_installer_dry_run_and_isolated_install(self):
        installer = SCRIPTS / "install.py"
        self.assertTrue(installer.is_file())
        with tempfile.TemporaryDirectory() as tmp:
            plugin_dst = Path(tmp) / "plugins" / "termtime"
            bin_dst = Path(tmp) / "bin"
            iso_env = dict(os.environ)
            iso_env["AGY_SESSIONS_STATE_DIR"] = str(Path(tmp) / "state")

            dry = subprocess.run(
                [
                    sys.executable,
                    str(installer),
                    "--dry-run",
                    "--plugin-dir",
                    str(plugin_dst),
                    "--bin-dir",
                    str(bin_dst),
                ],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                env=iso_env,
                timeout=15,
            )
            self.assertEqual(dry.returncode, 0, dry.stderr)
            self.assertFalse(plugin_dst.exists())
            self.assertFalse(bin_dst.exists())

            real = subprocess.run(
                [
                    sys.executable,
                    str(installer),
                    "--skip-cursor",
                    "--plugin-dir",
                    str(plugin_dst),
                    "--bin-dir",
                    str(bin_dst),
                ],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                env=iso_env,
                timeout=20,
            )
            self.assertEqual(real.returncode, 0, real.stderr)
            self.assertTrue((Path(tmp) / "state" / "plugin_path.txt").is_file())
            self.assertTrue((plugin_dst / "plugin.json").is_file())
            self.assertTrue((plugin_dst / "hooks.json").is_file())
            self.assertTrue((plugin_dst / "scripts" / "agy_sessions.py").is_file())
            self.assertTrue((plugin_dst / "scripts" / "run_hook.js").is_file())
            self.assertFalse((plugin_dst / "tests").exists())

            shim_name = "termtime.cmd" if os.name == "nt" else "termtime"
            alias_name = "agy-sessions.cmd" if os.name == "nt" else "agy-sessions"
            self.assertTrue((bin_dst / shim_name).is_file())
            self.assertTrue((bin_dst / alias_name).is_file())

            # Smoke test the generated shim directly
            cmd = (
                ["cmd", "/c", str(bin_dst / shim_name), "--help"]
                if os.name == "nt"
                else [str(bin_dst / shim_name), "--help"]
            )
            help_res = subprocess.run(
                cmd,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=15,
            )
            self.assertEqual(help_res.returncode, 0, help_res.stderr)
            self.assertIn("reboot", help_res.stdout)


class PrReviewRegressionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.t = Path(self.tmp.name)
        self.state_dir = self.t / "state"
        self.state_dir.mkdir(parents=True, exist_ok=True)
        for name, val in {
            "STATE_DIR": self.state_dir,
            "STATE_FILE": self.state_dir / "state.json",
            "LOCK_FILE": self.state_dir / "state.lock",
            "BRIDGE_DIR": self.state_dir / "bridge",
            "WINDOWS_DIR": self.state_dir / "bridge" / "windows",
            "REQUESTS_DIR": self.state_dir / "bridge" / "requests",
            "RESPONSES_DIR": self.state_dir / "bridge" / "responses",
            "SUMMARIES_DB": self.state_dir / "summaries.db",
        }.items():
            p = mock.patch.object(core, name, val)
            p.start()
            self.addCleanup(p.stop)
        p = mock.patch.object(
            core,
            "detect_process_context",
            return_value={
                "agyPid": 0,
                "shellPid": 0,
                "cursorMainPid": 1111,
                "cursorStartEpoch": 1797000000,
                "cursorStartedAt": "2026-12-13T00:00:00Z",
                "cursorSessionId": "cursor-1111-1797000000",
                "liveAgyProcs": [],
            },
        )
        p.start()
        self.addCleanup(p.stop)
        p = mock.patch.object(core, "query_agy_cli_conversations", return_value={})
        p.start()
        self.addCleanup(p.stop)
        p = mock.patch.object(core, "query_conversation_service", return_value={})
        p.start()
        self.addCleanup(p.stop)

    def _write_db(self, db_path: Path, rows: list[dict]):
        import sqlite3
        db_path.parent.mkdir(parents=True, exist_ok=True)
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
                    """INSERT INTO conversation_summaries VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (
                        r["id"], r.get("title", ""), r.get("preview", ""),
                        r.get("steps", 1), r.get("mod", "2026-12-13 10:00:00+00:00"),
                        json.dumps(r.get("ws", [])), r.get("status", "CASCADE_RUN_STATUS_IDLE"),
                        r.get("agent", ""), r.get("parent", ""), r.get("depth", 0),
                        0, 0, "2026-12-13 09:00:00+00:00",
                    ),
                )
            con.commit()
        finally:
            con.close()

    def test_file_lock_raises_on_timeout(self):
        lock = self.state_dir / "held.lock"
        lock.write_text("99999:0\n", encoding="utf-8")
        with self.assertRaises(TimeoutError):
            with core.FileLock(lock, timeout=0.05):
                self.fail("Must not enter lock block after timeout")

    def test_dead_agy_pid_with_surviving_shell_is_marked_idle(self):
        self._write_db(core.SUMMARIES_DB, [{"id": TOP_A, "title": "Alpha"}])
        state = core.default_state()
        state["conversations"][TOP_A] = {
            "id": TOP_A, "title": "Alpha", "status": "active",
            "agyPid": 3001, "shellPid": 2001, "cwd": str(self.t),
        }
        core.ensure_dirs()
        core.STATE_FILE.write_text(json.dumps(state), encoding="utf-8")
        # Shell 2001 is alive in Cursor, but AGY process 3001 has exited
        procs = {1111: (1, "Cursor.exe"), 2001: (1111, "pwsh.exe")}
        with mock.patch.object(core, "snapshot_procs", return_value=procs), \
             mock.patch.object(
                 core,
                 "read_bridge_windows",
                 return_value=[{
                     "windowId": "win-1", "pid": 1111, "workspaceFolders": [str(self.t)],
                     "terminals": [{"name": "agy", "processId": 2001}],
                 }],
             ):
            view = core.sync_state()
        self.assertNotIn(TOP_A, {it["id"] for it in view["live"]})

    def test_sync_preserves_hook_workspace_paths_during_db_enrichment(self):
        main_dir = self.t / "main"
        extra_dir = self.t / "extra"
        main_dir.mkdir()
        extra_dir.mkdir()
        self._write_db(core.SUMMARIES_DB, [{"id": TOP_A, "title": "Alpha", "ws": [main_dir.as_uri()]}])
        state = core.default_state()
        state["conversations"][TOP_A] = {
            "id": TOP_A, "title": "Alpha", "status": "idle",
            "cwd": str(main_dir), "workspacePaths": [str(main_dir), str(extra_dir)],
        }
        core.ensure_dirs()
        core.STATE_FILE.write_text(json.dumps(state), encoding="utf-8")
        with mock.patch.object(core, "snapshot_procs", return_value={}):
            core.sync_state()
        saved = json.loads(core.STATE_FILE.read_text(encoding="utf-8"))
        ws = saved["conversations"][TOP_A]["workspacePaths"]
        self.assertEqual(len(ws), 2, ws)
        self.assertIn(core.normalize_path(str(extra_dir)), ws)

    def test_sync_clears_shrink_candidate_when_observation_empty(self):
        self._write_db(core.SUMMARIES_DB, [{"id": TOP_A, "title": "Alpha"}])
        state = core.default_state()
        state["cursorSessions"]["cursor-1111-1797000000"] = {
            "id": "cursor-1111-1797000000", "label": "X",
            "savedOpenIds": [TOP_A, TOP_B], "liveOpenIds": [TOP_A],
            "shrinkCandidateIds": [TOP_A], "shrinkSince": "2020-01-01T00:00:00Z",
        }
        core.ensure_dirs()
        core.STATE_FILE.write_text(json.dumps(state), encoding="utf-8")
        with mock.patch.object(core, "snapshot_procs", return_value={}):
            core.sync_state()
        saved = json.loads(core.STATE_FILE.read_text(encoding="utf-8"))
        sess = saved["cursorSessions"]["cursor-1111-1797000000"]
        self.assertNotIn("shrinkCandidateIds", sess)
        self.assertNotIn("shrinkSince", sess)

    def test_saved_set_hydrates_frozen_children_when_db_lacks_them(self):
        state = core.default_state()
        state["conversations"][TOP_A] = {"id": TOP_A, "title": "Alpha", "status": "idle"}
        state["savedSets"]["snap"] = {
            "name": "snap", "conversationIds": [TOP_A],
            "children": {TOP_A: [{"id": "child-1", "agentName": "research", "nestingDepth": 1}]},
            "createdAt": "2026-12-13T00:00:00Z", "updatedAt": "2026-12-13T00:00:00Z",
        }
        with mock.patch.object(core, "snapshot_procs", return_value={}):
            view = core.build_view(state)
        snap = next(s for s in view["savedSets"] if s["name"] == "snap")
        self.assertEqual(len(snap["items"][0]["children"]), 1)
        self.assertEqual(snap["items"][0]["children"][0]["agentName"], "research")

    def test_resolve_conversation_tokens_finds_beyond_80_recent(self):
        state = core.default_state()
        oldest = "00000000-0000-4000-8000-000000000000"
        state["conversations"][oldest] = {
            "id": oldest, "title": "Ancient Conversation", "status": "idle",
            "lastModifiedTime": "2025-01-01 00:00:00+00:00",
        }
        for i in range(1, 90):
            cid = f"00000000-0000-4000-8000-{i:012d}"
            state["conversations"][cid] = {
                "id": cid, "title": f"Newer {i}", "status": "idle",
                "lastModifiedTime": f"2026-12-13 00:{i // 60:02d}:{i % 60:02d}+00:00",
            }
        core.ensure_dirs()
        core.STATE_FILE.write_text(json.dumps(state), encoding="utf-8")
        with mock.patch.object(core, "snapshot_procs", return_value={}):
            view = core.build_view(state)
        matched = core.resolve_conversation_tokens(view, [oldest])
        self.assertEqual([m["id"] for m in matched], [oldest])

    def test_summaries_db_path_with_hash_opens_readonly(self):
        hash_db = self.t / "dir#with#hash" / "summaries.db"
        self._write_db(hash_db, [{"id": TOP_A, "title": "HashTitle"}])
        with mock.patch.object(core, "SUMMARIES_DB", hash_db):
            rows = core.query_summaries_db()
        self.assertIn(TOP_A, rows)
        self.assertEqual(rows[TOP_A]["dbTitle"], "HashTitle")

    def test_norm_key_preserves_case_on_posix(self):
        with mock.patch.object(core.os, "name", "posix"):
            self.assertNotEqual(core.norm_key("/work/App"), core.norm_key("/work/app"))

    def test_build_resume_command_posix_single_quotes_special_dirs(self):
        special_dir = self.t / "extra$VAR"
        special_dir.mkdir()
        main_dir = self.t / "main"
        main_dir.mkdir()
        item = {
            "id": TOP_A,
            "cwd": str(main_dir),
            "workspacePaths": [str(main_dir), str(special_dir)],
        }
        with mock.patch.object(core.os, "name", "posix"):
            cmd = core.build_resume_command(item)
        # POSIX shlex.quote wraps $VAR in single quotes, preventing expansion
        self.assertIn(f"'{special_dir}'", cmd)

    def test_session_hook_preserves_unicode_annotation_title(self):
        import session_hook
        agy_dir = self.t / "agy_uni"
        ann_dir = agy_dir / "annotations"
        ann_dir.mkdir(parents=True)
        (ann_dir / f"{TOP_A}.pbtxt").write_text(
            'title: "Caf\u00e9 \\"Note\\""\n', encoding="utf-8"
        )
        got = session_hook.read_annotation_title(TOP_A, agy_dir)
        self.assertEqual(got, 'Café "Note"')

    def test_ui_csrf_guard_and_safe_html_attributes(self):
        # Validate CSRF helper directly
        self.assertTrue(
            core.is_authorized_ui_post(
                headers={"X-Termtime-Token": "tok123", "Origin": "http://127.0.0.1:8080", "Content-Type": "application/json"},
                expected_token="tok123",
                port=8080,
            )
        )
        self.assertFalse(
            core.is_authorized_ui_post(
                headers={"Origin": "http://127.0.0.1:8080", "Content-Type": "application/json"},
                expected_token="tok123",
                port=8080,
            )
        )
        self.assertFalse(
            core.is_authorized_ui_post(
                headers={"X-Termtime-Token": "tok123", "Origin": "http://evil.example", "Content-Type": "application/json"},
                expected_token="tok123",
                port=8080,
            )
        )
        self.assertFalse(
            core.is_authorized_ui_post(
                headers={"X-Termtime-Token": "tok123", "Content-Type": "text/plain"},
                expected_token="tok123",
                port=8080,
            )
        )
        # Verify HTML does not embed raw unescaped JSON strings in single-quoted onclick
        self.assertNotIn("onclick='deleteSet(${JSON.stringify", core.DASHBOARD_HTML)
        self.assertIn("X-Termtime-Token", core.DASHBOARD_HTML)

    def test_install_skip_plugin_and_relative_plugin_dir_resolve_absolute_shim(self):
        installer = SCRIPTS / "install.py"
        bin_dst = self.t / "bin_skip"
        fake_home = self.t / "fake_home"
        fake_home.mkdir()
        iso_env = dict(os.environ)
        iso_env["AGY_SESSIONS_STATE_DIR"] = str(self.t / "iso_state")
        iso_env["HOME"] = str(fake_home)
        iso_env["USERPROFILE"] = str(fake_home)
        res = subprocess.run(
            [
                sys.executable,
                str(installer),
                "--skip-plugin",
                "--skip-cursor",
                "--bin-dir",
                str(bin_dst),
            ],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            env=iso_env,
            timeout=15,
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        shim = bin_dst / ("termtime.cmd" if os.name == "nt" else "termtime")
        content = shim.read_text(encoding="utf-8")
        self.assertIn(str((PLUGIN / "scripts" / "agy_sessions.py").resolve()), content)
        # Verify shim propagates non-zero exit status cleanly
        cmd = ["cmd", "/c", str(shim), "unknown-subcmd-xyz"] if os.name == "nt" else [str(shim), "unknown-subcmd-xyz"]
        bad = subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True, text=True, env=iso_env, timeout=15)
        self.assertNotEqual(bad.returncode, 0)

    def test_extension_review_fixes_present(self):
        ext_src = (PLUGIN / "cursor-extension" / "extension.js").read_text(encoding="utf-8")
        self.assertIn("AGY_SESSIONS_STATE_DIR", ext_src)
        self.assertIn("plugin_path.txt", ext_src)
        self.assertIn("it.command", ext_src)
        self.assertIn("allowNonZeroJson", ext_src)

    def test_file_lock_releases_fd_and_file_when_write_fails(self):
        lock = self.state_dir / "writefail.lock"
        with mock.patch.object(core.os, "write", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                with core.FileLock(lock, timeout=0.1):
                    pass
        self.assertFalse(lock.exists(), "Lock file must be removed when os.write fails")

    def test_dashboard_api_checks_http_status_and_install_pointer_errors(self):
        self.assertIn("if (!res.ok", core.DASHBOARD_HTML)
        import install as inst
        bad_state = self.t / "bad_state"
        # Make plugin_path.txt a directory so write_text fails with OSError
        (bad_state / "plugin_path.txt").mkdir(parents=True)
        with mock.patch.dict(os.environ, {"AGY_SESSIONS_STATE_DIR": str(bad_state)}):
            self.assertFalse(inst.record_plugin_pointer(PLUGIN, dry_run=False))
        # Verify POSIX shim quotes paths containing $ characters safely
        dollar_plugin = self.t / "dir$var"
        (dollar_plugin / "scripts").mkdir(parents=True)
        (dollar_plugin / "scripts" / "agy_sessions.py").write_text("", encoding="utf-8")
        posix_bin = self.t / "posix_bin"
        with mock.patch.object(inst.os, "name", "posix"):
            inst.install_shims(dollar_plugin, posix_bin, dry_run=False)
        shim_text = (posix_bin / "termtime").read_text(encoding="utf-8")
        self.assertIn("SCRIPT='", shim_text)


if __name__ == "__main__":
    unittest.main()
