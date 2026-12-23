#!/usr/bin/env python3
"""Cross-platform one-command installer for Termtime (AGY Sessions for Cursor).

Installs:
  1. AGY global plugin (~/.gemini/config/plugins/termtime)
  2. Local Cursor bridge extension (earlyprototype.agy-session-bridge via VSIX)
  3. Portable CLI shims (`termtime` and `agy-sessions`)

Zero third-party dependencies (Python 3.10+ stdlib only).
"""

from __future__ import annotations

import argparse
import os
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
from pathlib import Path

PLUGIN_SOURCE = Path(__file__).resolve().parent.parent
HOME = Path.home()

INSTALL_FILES = [
    "plugin.json",
    "hooks.json",
    "LICENSE",
    "README.md",
]
INSTALL_DIRS = [
    ".claude-plugin",
    "skills",
    "scripts",
    "cursor-extension",
]
IGNORE_PATTERNS = shutil.ignore_patterns("__pycache__", "*.pyc", "*.vsix")


def default_plugin_dir() -> Path:
    return HOME / ".gemini" / "config" / "plugins" / "termtime"


def default_state_dir() -> Path:
    return Path(
        os.environ.get("AGY_SESSIONS_STATE_DIR")
        or str(HOME / ".gemini" / "agy-sessions")
    )


def default_bin_dir() -> Path:
    if os.name == "nt":
        agy_bin = HOME / "AppData" / "Local" / "agy" / "bin"
        if agy_bin.is_dir():
            return agy_bin
        return HOME / ".local" / "bin"
    return HOME / ".local" / "bin"


def find_cursor_cli() -> str | None:
    for name in ("cursor.cmd", "cursor") if os.name == "nt" else ("cursor",):
        found = shutil.which(name)
        if found:
            return found
    if sys.platform == "darwin":
        mac_bin = Path("/Applications/Cursor.app/Contents/Resources/app/bin/cursor")
        if mac_bin.is_file():
            return str(mac_bin)
    if os.name == "nt":
        for cand in (
            Path(os.environ.get("ProgramFiles", r"C:\Program Files"))
            / "cursor" / "resources" / "app" / "bin" / "cursor.cmd",
            HOME / "AppData" / "Local" / "Programs" / "cursor" / "resources" / "app" / "bin" / "cursor.cmd",
        ):
            if cand.is_file():
                return str(cand)
    return None


def resolve_effective_plugin_dir(
    requested_plugin_dir: Path | None, skip_plugin: bool
) -> Path:
    if requested_plugin_dir is not None:
        return requested_plugin_dir.expanduser().resolve()
    default_dir = default_plugin_dir().resolve()
    if skip_plugin and not (default_dir / "scripts" / "agy_sessions.py").is_file():
        return PLUGIN_SOURCE.resolve()
    return default_dir


def record_plugin_pointer(plugin_dir: Path, dry_run: bool) -> bool:
    script_path = (plugin_dir / "scripts" / "agy_sessions.py").resolve()
    pointer_file = default_state_dir() / "plugin_path.txt"
    if dry_run:
        print(f"[dry-run] Would write script pointer {pointer_file} -> {script_path}")
        return True
    try:
        pointer_file.parent.mkdir(parents=True, exist_ok=True)
        pointer_file.write_text(str(script_path) + "\n", encoding="utf-8")
        return True
    except OSError as exc:
        print(f"[pointer] Failed to write {pointer_file}: {exc}", file=sys.stderr)
        return False


def install_plugin_files(target_dir: Path, dry_run: bool) -> None:
    target_dir = target_dir.resolve()
    if PLUGIN_SOURCE.resolve() == target_dir:
        print(f"[plugin] Already running from {target_dir}; skipping copy.")
        return
    if dry_run:
        print(f"[dry-run] Would install AGY plugin into {target_dir}")
        return
    target_dir.mkdir(parents=True, exist_ok=True)
    for rel in INSTALL_FILES:
        src = PLUGIN_SOURCE / rel
        if src.is_file():
            shutil.copy2(src, target_dir / rel)
    for rel in INSTALL_DIRS:
        src_dir = PLUGIN_SOURCE / rel
        dst_dir = target_dir / rel
        if not src_dir.is_dir():
            continue
        if dst_dir.exists():
            shutil.rmtree(dst_dir)
        shutil.copytree(src_dir, dst_dir, ignore=IGNORE_PATTERNS)
    print(f"[plugin] Installed AGY plugin to {target_dir}")


def install_cursor_extension(plugin_dir: Path, dry_run: bool) -> bool:
    ext_src = (
        plugin_dir / "cursor-extension"
        if (plugin_dir / "cursor-extension" / "build_vsix.py").is_file()
        else PLUGIN_SOURCE / "cursor-extension"
    )
    cursor_cli = find_cursor_cli()
    if dry_run:
        print(f"[dry-run] Would build VSIX from {ext_src} and install with {cursor_cli or 'cursor'}")
        return True
    if not cursor_cli:
        print(
            "[cursor] Cursor CLI not found on PATH. Build manually with "
            f"`python {ext_src / 'build_vsix.py'}` and install via Cursor's "
            "'Extensions: Install from VSIX...'."
        )
        return False
    with tempfile.TemporaryDirectory() as tmp:
        vsix_path = Path(tmp) / "earlyprototype.agy-session-bridge.vsix"
        build = subprocess.run(
            [sys.executable, str(ext_src / "build_vsix.py"), "--out", str(vsix_path)],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=30,
        )
        if build.returncode != 0 or not vsix_path.is_file():
            print(f"[cursor] VSIX build failed: {build.stderr or build.stdout}", file=sys.stderr)
            return False
        inst = subprocess.run(
            [cursor_cli, "--install-extension", str(vsix_path), "--force"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=60,
        )
        if inst.returncode != 0:
            print(f"[cursor] Extension install failed: {inst.stderr or inst.stdout}", file=sys.stderr)
            return False
    print("[cursor] Installed earlyprototype.agy-session-bridge. Run 'Developer: Reload Window' once in Cursor.")
    return True


def install_shims(plugin_dir: Path, bin_dir: Path, dry_run: bool) -> None:
    script_path = (plugin_dir / "scripts" / "agy_sessions.py").resolve()
    bin_dir = bin_dir.expanduser().resolve()
    names = ("termtime", "agy-sessions")
    if dry_run:
        suffix = ".cmd" if os.name == "nt" else ""
        targets = ", ".join(str(bin_dir / f"{n}{suffix}") for n in names)
        print(f"[dry-run] Would write CLI shims: {targets} -> {script_path}")
        return
    bin_dir.mkdir(parents=True, exist_ok=True)
    if os.name == "nt":
        # Avoid parenthesized blocks around %ERRORLEVEL% so cmd.exe evaluates
        # Python's real exit status after execution.
        body = (
            "@echo off\r\n"
            "setlocal\r\n"
            "set PYTHONUTF8=1\r\n"
            f'set "TERMTIME_SCRIPT={script_path}"\r\n'
            'if defined TERMTIME_PYTHON goto run_env\r\n'
            "where python >nul 2>nul\r\n"
            "if not errorlevel 1 goto run_python\r\n"
            'py -3 "%TERMTIME_SCRIPT%" %*\r\n'
            "exit /b %ERRORLEVEL%\r\n"
            ":run_env\r\n"
            '"%TERMTIME_PYTHON%" "%TERMTIME_SCRIPT%" %*\r\n'
            "exit /b %ERRORLEVEL%\r\n"
            ":run_python\r\n"
            'python "%TERMTIME_SCRIPT%" %*\r\n'
            "exit /b %ERRORLEVEL%\r\n"
        )
        for name in names:
            (bin_dir / f"{name}.cmd").write_text(body, encoding="utf-8")
    else:
        body = (
            "#!/usr/bin/env sh\n"
            "set -eu\n"
            "export PYTHONUTF8=1\n"
            f"SCRIPT={shlex.quote(str(script_path))}\n"
            'if [ -n "${TERMTIME_PYTHON:-}" ]; then\n'
            '  exec "$TERMTIME_PYTHON" "$SCRIPT" "$@"\n'
            "elif command -v python3 >/dev/null 2>&1; then\n"
            '  exec python3 "$SCRIPT" "$@"\n'
            "else\n"
            '  exec python "$SCRIPT" "$@"\n'
            "fi\n"
        )
        for name in names:
            target = bin_dir / name
            target.write_text(body, encoding="utf-8")
            target.chmod(target.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    print(f"[shim] Installed {', '.join(names)} in {bin_dir}")
    path_entries = [os.path.normcase(os.path.normpath(p)) for p in os.environ.get("PATH", "").split(os.pathsep) if p]
    if os.path.normcase(os.path.normpath(str(bin_dir))) not in path_entries:
        print(f"[shim] Add {bin_dir} to your PATH to invoke `termtime` from any shell.")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="termtime-install",
        description="Install the Termtime AGY plugin, Cursor bridge extension, and CLI shims.",
    )
    parser.add_argument("--plugin-dir", type=Path, default=None)
    parser.add_argument("--bin-dir", type=Path, default=default_bin_dir())
    parser.add_argument("--skip-plugin", action="store_true")
    parser.add_argument("--skip-cursor", action="store_true")
    parser.add_argument("--skip-shim", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)

    plugin_dir = resolve_effective_plugin_dir(args.plugin_dir, args.skip_plugin)
    ok = True
    if not args.skip_plugin:
        install_plugin_files(plugin_dir, dry_run=args.dry_run)
    ok = record_plugin_pointer(plugin_dir, dry_run=args.dry_run) and ok
    if not args.skip_cursor:
        ok = install_cursor_extension(plugin_dir, dry_run=args.dry_run) and ok
    if not args.skip_shim:
        install_shims(plugin_dir, args.bin_dir, dry_run=args.dry_run)
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
