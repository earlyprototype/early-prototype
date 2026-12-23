#!/usr/bin/env python3
"""
AGY Sessions: track, snapshot, and reload parallel AGY CLI sessions in Cursor terminals.

Zero third-party dependencies (Python 3.11+ stdlib only).
State lives in ~/.gemini/agy-sessions/.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import secrets
import shlex
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import webbrowser
from datetime import datetime, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

if os.name == "nt":
    import ctypes
    import ctypes.wintypes as wt
else:
    try:
        import fcntl
    except ImportError:
        fcntl = None  # type: ignore[assignment]

# Ensure UTF-8 stdout/stderr on Windows
if hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

HOME = Path.home()
STATE_DIR = Path(
    os.environ.get("AGY_SESSIONS_STATE_DIR")
    or str(HOME / ".gemini" / "agy-sessions")
)
STATE_FILE = STATE_DIR / "state.json"
PREV_STATE_FILE = STATE_DIR / "state.prev.json"
LOCK_FILE = STATE_DIR / "state.lock"
BRIDGE_DIR = STATE_DIR / "bridge"
WINDOWS_DIR = BRIDGE_DIR / "windows"
REQUESTS_DIR = BRIDGE_DIR / "requests"
RESPONSES_DIR = BRIDGE_DIR / "responses"
UI_STATE_FILE = STATE_DIR / "ui_server.json"
UI_LOG_FILE = STATE_DIR / "ui_server.log"
DAILY_BACKUP_KEEP = 7
AUTO_DAILY_KEEP = 14

def resolve_agy_exe() -> Path:
    env_exe = os.environ.get("ANTIGRAVITY_AGENTAPI_EXE", "").strip()
    if env_exe:
        return Path(env_exe)
    on_path = shutil.which("agy")
    if on_path:
        return Path(on_path)
    if os.name == "nt":
        return HOME / "AppData" / "Local" / "agy" / "bin" / "agy.exe"
    for cand in (HOME / ".local" / "bin" / "agy", Path("/usr/local/bin/agy")):
        if cand.exists():
            return cand
    return Path("agy")


AGY_DATA_DIR = Path(
    os.environ.get("ANTIGRAVITY_APP_DATA_DIR")
    or str(HOME / ".gemini" / "antigravity-cli")
)
AGY_EXE = resolve_agy_exe()
SUMMARIES_DB = AGY_DATA_DIR / "conversation_summaries.db"
PRESENCE_DIR = AGY_DATA_DIR / "presence"

AGY_PROC_NAMES = {"agy.exe", "agy"}
CURSOR_PROC_NAMES = {"cursor.exe", "cursor"}
SHELL_PROC_NAMES = {
    "pwsh.exe", "powershell.exe", "cmd.exe", "bash.exe",
    "nu.exe", "fish.exe", "pwsh", "zsh", "bash", "sh", "fish", "nu",
}

MAX_CURSOR_SESSIONS = 30
SHRINK_GRACE_SECONDS = 180
WINDOW_STALE_SECONDS = 150

UUID_EXACT_RE = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$",
    re.IGNORECASE,
)
RESUME_ARG_RE = re.compile(
    r"""(?:^|\s)(?:--resume|-r)(?:=|\s+)["']?([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})["']?(?=$|\s)""",
    re.IGNORECASE,
)

UUID_LINE_RE = re.compile(
    r"^([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})\s+"
    r"(\S+\s+\S+)\s+"
    r"(\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2})\s+"
    r"(active|idle)\s*(.*)$",
    re.IGNORECASE,
)


def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso(ts: str | None) -> float:
    if not ts:
        return 0.0
    try:
        cleaned = ts.strip().replace("Z", "+00:00")
        # Truncate fractional seconds > 6 digits if present
        cleaned = re.sub(r"(\.\d{6})\d+", r"\1", cleaned)
        return datetime.fromisoformat(cleaned).timestamp()
    except Exception:
        return 0.0


def ensure_dirs() -> None:
    for d in (STATE_DIR, BRIDGE_DIR, WINDOWS_DIR, REQUESTS_DIR, RESPONSES_DIR):
        d.mkdir(parents=True, exist_ok=True)


def normalize_path(p: str | None) -> str:
    if not p:
        return ""
    s = p.strip()
    if s.lower().startswith("file://"):
        parsed = urllib.parse.urlparse(s)
        decoded = urllib.parse.unquote(parsed.path or "")
        if os.name == "nt" and len(decoded) >= 3 and decoded[0] == "/" and decoded[2] == ":":
            decoded = decoded[1:]
        s = decoded
    try:
        norm = os.path.normpath(s)
    except Exception:
        norm = s
    if os.name == "nt" and len(norm) >= 2 and norm[1] == ":" and norm[0].isalpha():
        norm = norm[0].upper() + norm[1:]
    return norm


def dedupe_paths(paths: list[str]) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for p in paths:
        norm = normalize_path(p)
        if not norm:
            continue
        k = norm_key(norm)
        if k not in seen:
            seen.add(k)
            out.append(norm)
    return out


def workspace_short_name(path_str: str | None) -> str:
    norm = normalize_path(path_str)
    if not norm:
        return "General"
    name = os.path.basename(norm.rstrip("\\/"))
    return name or norm


def norm_key(path_str: str | None) -> str:
    norm = normalize_path(path_str)
    return norm.lower() if os.name == "nt" else norm


# ---------------------------------------------------------------------------
# Fast Win32 Process Tree & Start-Time Helpers (<2ms, no WMI/PowerShell)
# ---------------------------------------------------------------------------

if os.name == "nt":
    TH32CS_SNAPPROCESS = 0x00000002
    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    PROCESS_QUERY_INFORMATION = 0x0400
    PROCESS_VM_READ = 0x0010
    GENERIC_READ = 0x80000000
    OPEN_EXISTING = 3
    FILE_ATTRIBUTE_NORMAL = 0x80
    ERROR_SHARING_VIOLATION = 32
    INVALID_HANDLE_VALUE = wt.HANDLE(-1).value

    class PROCESSENTRY32W(ctypes.Structure):
        _fields_ = [
            ("dwSize", wt.DWORD),
            ("cntUsage", wt.DWORD),
            ("th32ProcessID", wt.DWORD),
            ("th32DefaultHeapID", ctypes.POINTER(ctypes.c_ulong)),
            ("th32ModuleID", wt.DWORD),
            ("cntThreads", wt.DWORD),
            ("th32ParentProcessID", wt.DWORD),
            ("pcPriClassBase", wt.LONG),
            ("dwFlags", wt.DWORD),
            ("szExeFile", wt.WCHAR * 260),
        ]

    class FILETIME(ctypes.Structure):
        _fields_ = [("dwLowDateTime", wt.DWORD), ("dwHighDateTime", wt.DWORD)]

    class PROCESS_BASIC_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("Reserved1", ctypes.c_void_p),
            ("PebBaseAddress", ctypes.c_void_p),
            ("Reserved2", ctypes.c_void_p * 2),
            ("UniqueProcessId", ctypes.c_void_p),
            ("Reserved3", ctypes.c_void_p),
        ]

    class UNICODE_STRING(ctypes.Structure):
        _fields_ = [
            ("Length", wt.USHORT),
            ("MaximumLength", wt.USHORT),
            ("Buffer", ctypes.c_void_p),
        ]

    _K32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _K32.OpenProcess.argtypes = [wt.DWORD, wt.BOOL, wt.DWORD]
    _K32.OpenProcess.restype = wt.HANDLE
    _K32.CloseHandle.argtypes = [wt.HANDLE]
    _K32.CloseHandle.restype = wt.BOOL
    _K32.ReadProcessMemory.argtypes = [
        wt.HANDLE,
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_size_t,
        ctypes.POINTER(ctypes.c_size_t),
    ]
    _K32.ReadProcessMemory.restype = wt.BOOL
    _K32.CreateFileW.argtypes = [
        wt.LPCWSTR,
        wt.DWORD,
        wt.DWORD,
        ctypes.c_void_p,
        wt.DWORD,
        wt.DWORD,
        wt.HANDLE,
    ]
    _K32.CreateFileW.restype = wt.HANDLE

    _NTDLL = ctypes.WinDLL("ntdll")
    _NTDLL.NtQueryInformationProcess.argtypes = [
        wt.HANDLE,
        wt.ULONG,
        ctypes.c_void_p,
        wt.ULONG,
        ctypes.POINTER(wt.ULONG),
    ]
    _NTDLL.NtQueryInformationProcess.restype = ctypes.c_long


def parse_ps_procs_output(text: str) -> dict[int, tuple[int, str]]:
    """Parse `ps -eo pid=,ppid=,comm=` output into {pid: (ppid, basename)}."""
    procs: dict[int, tuple[int, str]] = {}
    for line in (text or "").splitlines():
        parts = line.strip().split(None, 2)
        if len(parts) < 3:
            continue
        try:
            pid = int(parts[0])
            ppid = int(parts[1])
        except ValueError:
            continue
        raw_comm = parts[2].strip()
        if not raw_comm:
            continue
        base = os.path.basename(raw_comm.rstrip("/"))
        # Login shells often appear as `-zsh` or `-bash`
        if base.startswith("-") and len(base) > 1:
            base = base[1:]
        procs[pid] = (ppid, base)
    return procs


def parse_ps_lstart(text: str) -> int:
    """Parse POSIX `ps -o lstart=` output (C locale) to Unix epoch seconds, or 0."""
    cleaned = " ".join((text or "").strip().split())
    if not cleaned:
        return 0
    for fmt in ("%a %b %d %H:%M:%S %Y", "%a %d %b %H:%M:%S %Y"):
        try:
            dt = datetime.strptime(cleaned, fmt)
            return max(0, int(dt.timestamp()))
        except ValueError:
            continue
    return 0


def snapshot_procs() -> dict[int, tuple[int, str]]:
    """Return {pid: (ppid, exe_name)} via Win32 Toolhelp (Windows) or `ps` (POSIX)."""
    if os.name != "nt":
        try:
            proc = subprocess.run(
                ["ps", "-eo", "pid=,ppid=,comm="],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=3,
            )
            if proc.returncode == 0:
                return parse_ps_procs_output(proc.stdout)
        except Exception:
            pass
        return {}
    k32 = ctypes.windll.kernel32
    snap = k32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
    if snap == -1:
        return {}
    procs: dict[int, tuple[int, str]] = {}
    try:
        pe = PROCESSENTRY32W()
        pe.dwSize = ctypes.sizeof(PROCESSENTRY32W)
        if k32.Process32FirstW(snap, ctypes.byref(pe)):
            while True:
                procs[int(pe.th32ProcessID)] = (int(pe.th32ParentProcessID), str(pe.szExeFile))
                if not k32.Process32NextW(snap, ctypes.byref(pe)):
                    break
    finally:
        k32.CloseHandle(snap)
    return procs


def get_process_start_epoch(pid: int) -> int:
    """Return Unix epoch seconds when a process started, or 0."""
    if not pid:
        return 0
    if os.name != "nt":
        try:
            env = os.environ.copy()
            env["LC_ALL"] = "C"
            proc = subprocess.run(
                ["ps", "-o", "lstart=", "-p", str(int(pid))],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=3,
                env=env,
            )
            if proc.returncode == 0:
                return parse_ps_lstart(proc.stdout)
        except Exception:
            pass
        return 0
    k32 = ctypes.windll.kernel32
    handle = k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
    if not handle:
        return 0
    try:
        ct, et, kt, ut = FILETIME(), FILETIME(), FILETIME(), FILETIME()
        if not k32.GetProcessTimes(
            handle, ctypes.byref(ct), ctypes.byref(et), ctypes.byref(kt), ctypes.byref(ut)
        ):
            return 0
        ft = (ct.dwHighDateTime << 32) | ct.dwLowDateTime
        # Windows FILETIME epoch is 1601-01-01; Unix epoch delta is 11644473600 seconds
        return max(0, int(ft // 10_000_000 - 11_644_473_600))
    finally:
        k32.CloseHandle(handle)


def is_pid_alive(pid: int, procs: dict[int, tuple[int, str]] | None = None) -> bool:
    if not pid or pid <= 0:
        return False
    if procs is not None:
        return pid in procs
    if os.name == "nt":
        return pid in snapshot_procs()
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def walk_ancestry(procs: dict[int, tuple[int, str]], start_pid: int) -> list[tuple[int, str]]:
    chain: list[tuple[int, str]] = []
    seen: set[int] = set()
    cur = start_pid
    while cur and cur not in seen and cur in procs:
        seen.add(cur)
        ppid, name = procs[cur]
        chain.append((cur, name))
        cur = ppid
    return chain


def read_process_cmdline(pid: int) -> str:
    """Read command line of a live process (<1ms via PEB on 64-bit Windows, fail-open)."""
    if not pid or pid <= 0:
        return ""
    if os.name == "nt":
        if ctypes.sizeof(ctypes.c_void_p) != 8:
            return ""
        handle = _K32.OpenProcess(
            PROCESS_QUERY_INFORMATION | PROCESS_VM_READ, False, int(pid)
        )
        if not handle:
            return ""
        try:
            pbi = PROCESS_BASIC_INFORMATION()
            ret_len = wt.ULONG()
            status = _NTDLL.NtQueryInformationProcess(
                handle, 0, ctypes.byref(pbi), ctypes.sizeof(pbi), ctypes.byref(ret_len)
            )
            if status != 0 or not pbi.PebBaseAddress:
                return ""
            proc_params = ctypes.c_void_p()
            read = ctypes.c_size_t()
            # 64-bit PEB: ProcessParameters pointer at offset 0x20
            if not _K32.ReadProcessMemory(
                handle,
                pbi.PebBaseAddress + 0x20,
                ctypes.byref(proc_params),
                ctypes.sizeof(proc_params),
                ctypes.byref(read),
            ) or not proc_params.value:
                return ""
            # RTL_USER_PROCESS_PARAMETERS: CommandLine UNICODE_STRING at offset 0x70
            us = UNICODE_STRING()
            if not _K32.ReadProcessMemory(
                handle,
                proc_params.value + 0x70,
                ctypes.byref(us),
                ctypes.sizeof(us),
                ctypes.byref(read),
            ):
                return ""
            if not us.Length or us.Length > 65536 or not us.Buffer:
                return ""
            buf = (ctypes.c_wchar * (us.Length // 2))()
            if not _K32.ReadProcessMemory(
                handle, us.Buffer, buf, us.Length, ctypes.byref(read)
            ):
                return ""
            return buf.value
        except Exception:
            return ""
        finally:
            _K32.CloseHandle(handle)
    try:
        proc_cmdline = Path(f"/proc/{int(pid)}/cmdline")
        if proc_cmdline.exists():
            raw = proc_cmdline.read_bytes()
            return raw.replace(b"\x00", b" ").decode("utf-8", errors="replace").strip()
    except Exception:
        pass
    try:
        proc = subprocess.run(
            ["ps", "-o", "args=", "-p", str(int(pid))],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=2,
        )
        if proc.returncode == 0:
            return proc.stdout.strip()
    except Exception:
        pass
    return ""


def extract_resume_conversation_id(cmdline: str) -> str:
    """Return lowercase UUID passed to `agy --resume/-r <uuid>`, or empty string."""
    if not cmdline:
        return ""
    m = RESUME_ARG_RE.search(cmdline)
    return m.group(1).lower() if m else ""


def discover_resumed_agy_procs(
    procs: dict[int, tuple[int, str]] | None,
) -> dict[str, dict[str, int]]:
    """Map live `agy --resume <uuid>` processes to {cid: {agyPid, shellPid, cursorMainPid}}."""
    if not procs:
        return {}
    found: dict[str, dict[str, int]] = {}
    for pid, (ppid, name) in procs.items():
        if name.lower() not in AGY_PROC_NAMES:
            continue
        cid = extract_resume_conversation_id(read_process_cmdline(pid))
        if not cid:
            continue
        chain = walk_ancestry(procs, pid)
        shell_pid = 0
        cursor_main_pid = 0
        for cp, cname in chain[1:]:
            low = cname.lower()
            if not shell_pid and low in SHELL_PROC_NAMES:
                shell_pid = cp
            if low in CURSOR_PROC_NAMES:
                cursor_main_pid = cp
        if not shell_pid and ppid and ppid in procs:
            shell_pid = ppid
        prev = found.get(cid)
        if not prev or (cursor_main_pid and not prev.get("cursorMainPid")) or pid > prev.get("agyPid", 0):
            found[cid] = {
                "agyPid": pid,
                "shellPid": shell_pid,
                "cursorMainPid": cursor_main_pid,
            }
    return found


def is_file_exclusively_locked(path: Path) -> bool:
    """True when another live process currently holds a handle/lock on `path`."""
    if os.name == "nt":
        try:
            handle = _K32.CreateFileW(
                str(path),
                GENERIC_READ,
                0,
                None,
                OPEN_EXISTING,
                FILE_ATTRIBUTE_NORMAL,
                None,
            )
            if handle == INVALID_HANDLE_VALUE:
                return ctypes.get_last_error() == ERROR_SHARING_VIOLATION
            _K32.CloseHandle(handle)
            return False
        except Exception:
            return False
    if fcntl is not None:
        fd = None
        try:
            fd = os.open(str(path), os.O_RDONLY)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except (BlockingIOError, OSError):
                return True
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
            return False
        except Exception:
            return False
        finally:
            if fd is not None:
                try:
                    os.close(fd)
                except OSError:
                    pass
    return False


def discover_presence_locked_ids(
    procs: dict[int, tuple[int, str]] | None = None,
    presence_dir: Path | None = None,
) -> set[str]:
    """Return conversation UUIDs whose presence/*.lock is held by a live agy process."""
    if procs is not None:
        has_live_agy = any(
            name.lower() in AGY_PROC_NAMES for _, name in procs.values()
        )
        if not has_live_agy:
            return set()
    pdir = presence_dir or PRESENCE_DIR
    if not pdir.exists():
        return set()
    locked: set[str] = set()
    try:
        for lock_file in pdir.glob("*.lock"):
            stem = lock_file.stem
            if not UUID_EXACT_RE.match(stem):
                continue
            if is_file_exclusively_locked(lock_file):
                locked.add(stem.lower())
    except Exception:
        pass
    return locked


def detect_process_context(start_pid: int | None = None, procs: dict[int, tuple[int, str]] | None = None) -> dict[str, Any]:
    """Identify agyPid, shellPid, cursorMainPid, cursorStartEpoch, and cursorSessionId."""
    if procs is None:
        procs = snapshot_procs()
    pid = start_pid or os.getpid()
    chain = walk_ancestry(procs, pid)

    agy_pid = 0
    shell_pid = 0
    cursor_main_pid = 0

    for idx, (p, name) in enumerate(chain):
        low = name.lower()
        if low in AGY_PROC_NAMES and not agy_pid:
            agy_pid = p
            if idx + 1 < len(chain) and chain[idx + 1][1].lower() in SHELL_PROC_NAMES:
                shell_pid = chain[idx + 1][0]
        if low in CURSOR_PROC_NAMES:
            # Highest Cursor process in ancestry is Cursor's main root process
            cursor_main_pid = p

    # If not launched from inside Cursor, locate any running Cursor root process
    if not cursor_main_pid:
        cursor_roots: list[tuple[int, int]] = []
        for p, (ppid, name) in procs.items():
            if name.lower() in CURSOR_PROC_NAMES:
                parent_name = procs.get(ppid, (0, ""))[1].lower()
                if parent_name not in CURSOR_PROC_NAMES:
                    cursor_roots.append((get_process_start_epoch(p), p))
        if cursor_roots:
            cursor_roots.sort(reverse=True)
            cursor_main_pid = cursor_roots[0][1]

    start_epoch = get_process_start_epoch(cursor_main_pid) if cursor_main_pid else 0
    if cursor_main_pid and start_epoch:
        cursor_session_id = f"cursor-{cursor_main_pid}-{start_epoch}"
        started_at = datetime.fromtimestamp(start_epoch, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    elif cursor_main_pid:
        cursor_session_id = f"cursor-{cursor_main_pid}"
        started_at = now_iso()
    else:
        cursor_session_id = "host-default"
        started_at = now_iso()

    # Collect all live agy processes and their parent shells
    live_agy_procs: list[dict[str, int]] = []
    for p, (ppid, name) in procs.items():
        if name.lower() in AGY_PROC_NAMES:
            p_chain = walk_ancestry(procs, p)
            c_root = 0
            for cp, cname in p_chain:
                if cname.lower() in CURSOR_PROC_NAMES:
                    c_root = cp
            live_agy_procs.append(
                {
                    "agyPid": p,
                    "shellPid": ppid,
                    "cursorMainPid": c_root,
                }
            )

    return {
        "agyPid": agy_pid,
        "shellPid": shell_pid,
        "cursorMainPid": cursor_main_pid,
        "cursorStartEpoch": start_epoch,
        "cursorStartedAt": started_at,
        "cursorSessionId": cursor_session_id,
        "liveAgyProcs": live_agy_procs,
    }


# ---------------------------------------------------------------------------
# Lock-safe State Persistence
# ---------------------------------------------------------------------------

def default_state() -> dict[str, Any]:
    return {
        "version": 1,
        "updatedAt": now_iso(),
        "conversations": {},
        "cursorSessions": {},
        "savedSets": {},
    }


class FileLock:
    def __init__(self, lock_path: Path, timeout: float = 3.0) -> None:
        self.lock_path = lock_path
        self.timeout = timeout
        self.fd: int | None = None

    def __enter__(self) -> "FileLock":
        ensure_dirs()
        deadline = time.monotonic() + self.timeout
        while True:
            try:
                self.fd = os.open(
                    str(self.lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY
                )
                try:
                    os.write(self.fd, f"{os.getpid()}:{time.time()}\n".encode("ascii"))
                except OSError:
                    try:
                        os.close(self.fd)
                    except OSError:
                        pass
                    self.fd = None
                    try:
                        self.lock_path.unlink(missing_ok=True)
                    except OSError:
                        pass
                    raise
                return self
            except FileExistsError:
                # Clear stale lock older than 12s
                try:
                    age = time.time() - self.lock_path.stat().st_mtime
                    if age > 12.0:
                        self.lock_path.unlink(missing_ok=True)
                        continue
                except OSError:
                    pass
                if time.monotonic() >= deadline:
                    raise TimeoutError(
                        f"Timed out acquiring state lock {self.lock_path} after {self.timeout}s"
                    )
                time.sleep(0.03)
            except OSError:
                raise

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        if self.fd is not None:
            try:
                os.close(self.fd)
            except OSError:
                pass
            try:
                self.lock_path.unlink(missing_ok=True)
            except OSError:
                pass


def _prev_state_file() -> Path:
    return STATE_DIR / "state.prev.json"


def _read_valid_state(path: Path) -> dict[str, Any] | None:
    try:
        raw = path.read_text(encoding="utf-8")
        data = json.loads(raw)
    except Exception:
        return None
    if not isinstance(data, dict):
        return None
    data.setdefault("version", 1)
    data.setdefault("conversations", {})
    data.setdefault("cursorSessions", {})
    data.setdefault("savedSets", {})
    return data


def _daily_backups_newest_first() -> list[Path]:
    try:
        cands = sorted(STATE_DIR.glob("state.????????.json"), reverse=True)
    except OSError:
        return []
    out = []
    for p in cands:
        stem = p.name[len("state."): -len(".json")]
        if len(stem) == 8 and stem.isdigit():
            out.append(p)
    return out


def _prune_daily_backups() -> None:
    for old in _daily_backups_newest_first()[DAILY_BACKUP_KEEP:]:
        try:
            old.unlink(missing_ok=True)
        except OSError:
            pass


def _rotate_backups() -> None:
    """Copy the current valid state.json to prev + daily backups (crash-safe)."""
    current = _read_valid_state(STATE_FILE) if STATE_FILE.exists() else None
    if current is None:
        _prune_daily_backups()
        return
    raw = json.dumps(current, indent=2, ensure_ascii=False)
    try:
        _prev_state_file().write_text(raw, encoding="utf-8")
        day_tag = datetime.now().strftime("%Y%m%d")
        (STATE_DIR / f"state.{day_tag}.json").write_text(raw, encoding="utf-8")
    except OSError:
        pass
    _prune_daily_backups()


def load_state() -> dict[str, Any]:
    ensure_dirs()
    if STATE_FILE.exists():
        for _ in range(5):
            data = _read_valid_state(STATE_FILE)
            if data is not None:
                break
            time.sleep(0.04)
        else:
            data = None
        if data is not None:
            try:
                purge_ghost_entries(data)
            except Exception:
                pass
            return data
        # state.json is corrupt: fall back to backups, never to silent empty.
        prev = _read_valid_state(_prev_state_file())
        if prev is not None:
            try:
                print("agy-sessions: state.json corrupt, recovered from state.prev.json",
                      file=sys.stderr)
            except Exception:
                pass
            try:
                purge_ghost_entries(prev)
            except Exception:
                pass
            return prev
        for cand in _daily_backups_newest_first():
            daily = _read_valid_state(cand)
            if daily is not None:
                try:
                    print(f"agy-sessions: state.json corrupt, recovered from {cand.name}",
                          file=sys.stderr)
                except Exception:
                    pass
                try:
                    purge_ghost_entries(daily)
                except Exception:
                    pass
                return daily
        return default_state()
    # No state.json yet: a previous install may still have backups.
    prev = _read_valid_state(_prev_state_file())
    if prev is not None:
        return prev
    for cand in _daily_backups_newest_first():
        daily = _read_valid_state(cand)
        if daily is not None:
            return daily
    return default_state()


def save_state_unlocked(state: dict[str, Any]) -> None:
    ensure_dirs()
    _rotate_backups()
    state["updatedAt"] = now_iso()
    payload = json.dumps(state, indent=2, ensure_ascii=False)
    tmp_path = STATE_DIR / f"state.tmp.{os.getpid()}.{uuid.uuid4().hex[:8]}"
    tmp_path.write_text(payload, encoding="utf-8")
    last_err: OSError | None = None
    for attempt in range(8):
        try:
            os.replace(tmp_path, STATE_FILE)
            return
        except PermissionError as exc:
            last_err = exc
            time.sleep(0.04 * (attempt + 1))
        except OSError as exc:
            last_err = exc
            time.sleep(0.04)
    try:
        tmp_path.unlink(missing_ok=True)
    except OSError:
        pass
    raise last_err or OSError(f"Failed to replace {STATE_FILE}")


def mutate_state(fn) -> dict[str, Any]:
    with FileLock(LOCK_FILE):
        state = load_state()
        fn(state)
        save_state_unlocked(state)
        return state


# ---------------------------------------------------------------------------
# Conversation Discovery (agy CLI + read-only summaries DB + ConversationService)
# ---------------------------------------------------------------------------

def query_agy_cli_conversations() -> dict[str, dict[str, Any]]:
    """Run official `agy conversations list --limit 0 --sort age`."""
    result: dict[str, dict[str, Any]] = {}
    exe = str(AGY_EXE) if AGY_EXE.exists() else "agy"
    env = os.environ.copy()
    env["PYTHONUTF8"] = "1"
    try:
        proc = subprocess.run(
            [exe, "conversations", "list", "--limit", "0", "--sort", "age"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
            env=env,
        )
    except Exception:
        return result

    for line in (proc.stdout or "").splitlines():
        m = UUID_LINE_RE.match(line.strip())
        if not m:
            continue
        cid, size_str, mod_str, status, title = m.groups()
        title = title.strip()
        if title == "(untitled)":
            title = ""
        result[cid] = {
            "id": cid,
            "size": size_str.strip(),
            "modifiedLocal": mod_str.strip(),
            "status": status.lower(),
            "cliTitle": title,
        }
    return result


def query_summaries_db() -> dict[str, dict[str, Any]]:
    """Read workspace URIs, titles, step counts, and parent IDs (strictly read-only)."""
    rows_map: dict[str, dict[str, Any]] = {}
    if not SUMMARIES_DB.exists():
        return rows_map
    try:
        uri = f"{SUMMARIES_DB.resolve().as_uri()}?mode=ro"
        con = sqlite3.connect(uri, uri=True, timeout=2.0)
        try:
            cur = con.execute(
                """
                SELECT conversation_id, title, preview, step_count,
                       last_modified_time, workspace_uris, parent_conversation_id,
                       last_user_input_time, status, agent_name, nesting_depth,
                       not_fully_idle, killed
                FROM conversation_summaries
                """
            )
            for row in cur.fetchall():
                (cid, title, preview, steps, mod_time, ws_json, parent_id,
                 last_user, status, agent, depth, not_idle, killed) = row
                ws_paths: list[str] = []
                if ws_json:
                    try:
                        parsed = json.loads(ws_json)
                        if isinstance(parsed, list):
                            ws_paths = [normalize_path(u) for u in parsed if u]
                    except Exception:
                        pass
                rows_map[cid] = {
                    "id": cid,
                    "dbTitle": (title or "").strip(),
                    "preview": (preview or "").strip()[:240],
                    "stepCount": int(steps or 0),
                    "lastModifiedTime": str(mod_time or ""),
                    "workspacePaths": ws_paths,
                    "parentConversationId": (parent_id or "").strip(),
                    "lastUserInputTime": str(last_user or ""),
                    "dbStatus": (status or "").strip(),
                    "agentName": (agent or "").strip(),
                    "nestingDepth": int(depth or 0),
                    "notFullyIdle": bool(not_idle),
                    "killed": bool(killed),
                }
        finally:
            con.close()
    except Exception:
        pass
    return rows_map


def query_conversation_service(limit: int = 100) -> dict[str, dict[str, Any]]:
    """Optional enrichment via documented ConversationService when running inside AGY."""
    addr = os.environ.get("ANTIGRAVITY_LS_ADDRESS", "").strip()
    token = os.environ.get("ANTIGRAVITY_CSRF_TOKEN", "").strip()
    if not addr or not token:
        return {}
    url = f"http://{addr}/product.v1.ConversationService/ListConversations"
    body = json.dumps({"pageSize": min(100, limit), "includeArchived": True}).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body,
        method="POST",
        headers={
            "Content-Type": "application/json",
            "Connect-Protocol-Version": "1",
            "x-antigravity-csrf-token": token,
        },
    )
    out: dict[str, dict[str, Any]] = {}
    try:
        with urllib.request.urlopen(req, timeout=2.0) as resp:
            payload = json.loads(resp.read().decode("utf-8", errors="replace"))
        for conv in payload.get("conversations", []):
            cid = conv.get("id")
            if not cid:
                continue
            ann = conv.get("annotations") or {}
            st = conv.get("state") or {}
            meta = conv.get("metadata") or {}
            summary = (st.get("summary") or "").replace("\x00", "").strip()
            out[cid] = {
                "apiTitle": (ann.get("title") or "").strip(),
                "summary": summary[:240],
                "archived": bool(ann.get("archived", False)),
                "pinned": bool(ann.get("pinned", False)),
                "starred": bool(ann.get("starred", False)),
                "tags": list(ann.get("tags") or []),
                "runState": st.get("runState") or "",
                "updateTime": st.get("updateTime") or "",
                "parentConversationId": (meta.get("parentConversationId") or "").strip(),
            }
    except Exception:
        pass
    return out


def read_bridge_windows(procs: dict[int, tuple[int, str]] | None = None) -> list[dict[str, Any]]:
    """Return active Cursor windows registered by the Cursor bridge extension."""
    ensure_dirs()
    now_ts = time.time()
    windows: list[dict[str, Any]] = []
    for f in WINDOWS_DIR.glob("*.json"):
        try:
            data = json.loads(f.read_text(encoding="utf-8"))
        except Exception:
            continue
        updated_ts = parse_iso(data.get("updatedAt"))
        pid = int(data.get("pid") or 0)
        alive = is_pid_alive(pid, procs) if pid else False
        if (now_ts - updated_ts) > WINDOW_STALE_SECONDS or (pid and not alive):
            try:
                f.unlink(missing_ok=True)
            except OSError:
                pass
            continue
        ws_list = [normalize_path(w) for w in (data.get("workspaceFolders") or []) if w]
        data["workspaceFolders"] = ws_list
        windows.append(data)
    windows.sort(key=lambda w: (not bool(w.get("focused")), -parse_iso(w.get("updatedAt"))))
    return windows


def choose_title(rec: dict[str, Any]) -> str:
    for key in ("apiTitle", "cliTitle", "dbTitle", "title"):
        val = (rec.get(key) or "").replace("\x00", "").strip()
        if val and val != "(untitled)":
            return val
    summary = (rec.get("summary") or rec.get("preview") or "").replace("\x00", "").strip()
    if summary:
        first_line = summary.splitlines()[0].strip()
        return first_line[:60] + ("..." if len(first_line) > 60 else "")
    return f"Session {rec.get('id', '')[:8]}"


def make_tab_name(title: str) -> str:
    clean = re.sub(r"[\r\n\t]+", " ", title or "").strip()
    if not clean:
        return "AGY"
    if len(clean) > 36:
        clean = clean[:33].rstrip() + "..."
    return clean


def is_temp_untitled(rec: dict[str, Any]) -> bool:
    title = (rec.get("title") or "").strip()
    cwd = (rec.get("cwd") or "").lower()
    if not title or title.startswith("Session "):
        if "\\temp\\" in cwd or "/temp/" in cwd:
            return True
    return False


GHOST_TITLE_RE = re.compile(r"^Session [0-9a-f]{8}$", re.IGNORECASE)


def is_db_running(db_status: str | None) -> bool:
    return (db_status or "").strip().upper().endswith("RUNNING")


def find_root_id(cid: str, db_map: dict[str, dict[str, Any]]) -> str:
    """Walk parent links to the top-level ancestor (cycle-safe)."""
    seen = {cid}
    cur = cid
    while True:
        parent = (db_map.get(cur) or {}).get("parentConversationId") or ""
        if not parent or parent in seen:
            return cur
        seen.add(parent)
        if parent not in db_map:
            return parent
        cur = parent


def build_children_manifest(
    db_map: dict[str, dict[str, Any]],
) -> dict[str, list[dict[str, Any]]]:
    """Map each top-level conversation id to its descendants (any depth)."""
    manifest: dict[str, list[dict[str, Any]]] = {}
    for cid, info in db_map.items():
        parent = (info.get("parentConversationId") or "").strip()
        if not parent:
            continue
        root = find_root_id(cid, db_map)
        raw_status = (info.get("dbStatus") or "").strip()
        entry = {
            "id": cid,
            "shortId": cid[:8],
            "agentName": (info.get("agentName") or "").strip(),
            "nestingDepth": int(info.get("nestingDepth") or 1),
            "parentId": parent,
            "stepCount": int(info.get("stepCount") or 0),
            "lastModifiedTime": str(info.get("lastModifiedTime") or ""),
            "status": raw_status,
            "killed": bool(info.get("killed", False)),
            "notFullyIdle": bool(info.get("notFullyIdle", False)),
            "wasRunningAtSnapshot": is_db_running(raw_status),
        }
        manifest.setdefault(root, []).append(entry)
    for kids in manifest.values():
        kids.sort(key=lambda c: (c["nestingDepth"], c["lastModifiedTime"], c["id"]))
    return manifest


def collect_child_ids(state: dict[str, Any]) -> set[str]:
    out: set[str] = set()
    for kids in (state.get("children") or {}).values():
        for k in kids or []:
            if k.get("id"):
                out.add(k["id"])
    return out


def purge_ghost_entries(
    state: dict[str, Any], db_map: dict[str, dict[str, Any]] | None = None
) -> int:
    """One-time migration: drop ghost 'Session xxxxxxxx' top-level entries that
    have a parent in the summaries DB. They survive only as children-manifest
    data (rebuilt on the next sync). Returns the number purged."""
    if db_map is None:
        try:
            db_map = query_summaries_db()
        except Exception:
            return 0
    if not db_map:
        return 0
    convs = state.get("conversations") or {}
    ghosts = [
        cid for cid, rec in convs.items()
        if GHOST_TITLE_RE.match((rec.get("title") or "").strip())
        and ((db_map.get(cid) or {}).get("parentConversationId") or "")
    ]
    if not ghosts:
        return 0
    ghost_set = set(ghosts)
    for cid in ghosts:
        convs.pop(cid, None)
    for sess in (state.get("cursorSessions") or {}).values():
        for key in ("liveOpenIds", "savedOpenIds", "peakOpenIds", "allSeenIds",
                    "shrinkCandidateIds"):
            arr = sess.get(key)
            if arr:
                sess[key] = [c for c in arr if c not in ghost_set]
    return len(ghosts)


def strip_children_from_sessions(
    state: dict[str, Any], child_ids: set[str]
) -> None:
    """Remove child conversation ids from every live/session id list."""
    if not child_ids:
        return
    for sess in (state.get("cursorSessions") or {}).values():
        for key in ("liveOpenIds", "savedOpenIds", "peakOpenIds",
                    "shrinkCandidateIds"):
            arr = sess.get(key)
            if arr:
                sess[key] = [c for c in arr if c not in child_ids]


def is_terminal_backed(
    rec: dict[str, Any],
    shell_to_terminal: dict[int, dict[str, Any]],
    procs: dict[int, tuple[int, str]] | None,
) -> bool:
    """True when the record has live terminal/process evidence behind it."""
    try:
        spid = int(rec.get("shellPid") or 0)
    except (TypeError, ValueError):
        spid = 0
    try:
        apid = int(rec.get("agyPid") or 0)
    except (TypeError, ValueError):
        apid = 0
    if procs and apid:
        return apid in procs
    if spid and spid in (shell_to_terminal or {}):
        return True
    if procs:
        if spid and spid in procs:
            return True
    return False


def sync_state(
    force_snapshot: bool = False,
    exclude_ids: set[str] | None = None,
    full: bool = False,
    promote: bool = False,
) -> dict[str, Any]:
    """Discover live AGY sessions, enrich metadata, and update per-Cursor-session history.

    Fast path (default): discovery + liveness from the summaries SQLite DB
    (~4ms) plus the process snapshot. The slow `agy conversations list`
    (~330ms) runs only when the DB file is missing or `full` is passed; the
    ConversationService RPC (~2s) runs only when `full` is passed.
    With `promote`, stable-desk auto profiles (auto-latest / auto-YYYY-MM-DD /
    auto-ws-*) are upserted as well.
    """
    procs = snapshot_procs()
    ctx = detect_process_context(procs=procs)
    db_map = query_summaries_db()
    resumed_map = discover_resumed_agy_procs(procs)
    presence_locked_ids = discover_presence_locked_ids(procs=procs)
    db_missing = not SUMMARIES_DB.exists()
    use_cli = bool(full or db_missing)
    cli_map = query_agy_cli_conversations() if use_cli else {}
    api_map = query_conversation_service() if full else {}
    windows = read_bridge_windows(procs)
    children_manifest = build_children_manifest(db_map)
    child_ids = {c["id"] for kids in children_manifest.values() for c in kids}

    # Map shellPid -> Cursor terminal name & windowId if Cursor extension is live
    shell_to_terminal: dict[int, dict[str, Any]] = {}
    for w in windows:
        for t in w.get("terminals") or []:
            tpid = int(t.get("processId") or 0)
            if tpid:
                shell_to_terminal[tpid] = {
                    "terminalName": t.get("name") or "",
                    "windowId": w.get("windowId") or "",
                    "workspaceFolders": w.get("workspaceFolders") or [],
                }

    exclude_ids = exclude_ids or set()
    now_str = now_iso()
    now_ts = time.time()

    def _apply(state: dict[str, Any]) -> None:
        convs: dict[str, dict[str, Any]] = state["conversations"]
        # Fast-path discovery: DB top-level rows + CLI/API results + tracked recs.
        db_top_ids = {cid for cid, info in db_map.items()
                      if not (info.get("parentConversationId") or "").strip()}
        all_ids = (
            set(cli_map.keys())
            | set(api_map.keys())
            | set(convs.keys())
            | db_top_ids
            | set(resumed_map.keys())
            | presence_locked_ids
        )

        # Persist the children manifest and evict any tracked child records:
        # children are never live top-level tabs.
        state["children"] = children_manifest
        for tracked_cid in list(convs.keys()):
            tracked_parent = (
                (db_map.get(tracked_cid) or {}).get("parentConversationId")
                or (api_map.get(tracked_cid) or {}).get("parentConversationId")
                or (convs.get(tracked_cid) or {}).get("parentConversationId")
                or ""
            )
            tracked_sub = bool((convs.get(tracked_cid) or {}).get("isSubagent"))
            if tracked_cid in child_ids or tracked_parent or tracked_sub:
                convs.pop(tracked_cid, None)
                all_ids.discard(tracked_cid)
        strip_children_from_sessions(state, child_ids)
        try:
            purge_ghost_entries(state, db_map)
        except Exception:
            pass

        active_top_ids: list[str] = []

        for cid in all_ids:
            existing = dict(convs.get(cid) or {"id": cid})
            cli_info = cli_map.get(cid) or {}
            db_info = db_map.get(cid) or {}
            api_info = api_map.get(cid) or {}

            parent_id = (
                api_info.get("parentConversationId")
                or db_info.get("parentConversationId")
                or existing.get("parentConversationId")
                or ""
            )
            if parent_id:
                # Belatedly discovered child: never a top-level tab.
                convs.pop(cid, None)
                continue

            existing_ws = list(existing.get("workspacePaths") or [])
            merged = {**existing}
            for src in (db_info, cli_info, api_info):
                for k, v in src.items():
                    if k == "workspacePaths":
                        continue
                    if v not in (None, "", []):
                        merged[k] = v

            # Workspace paths: preserve hook-captured workspacePaths and merge DB workspace_uris
            ws_paths = dedupe_paths(existing_ws + list(db_info.get("workspacePaths") or []))
            cwd = normalize_path(merged.get("cwd") or (ws_paths[0] if ws_paths else ""))
            if cwd:
                ws_paths = dedupe_paths([cwd] + ws_paths)

            merged["id"] = cid
            merged["cwd"] = cwd
            merged["workspacePaths"] = ws_paths
            merged["title"] = choose_title(merged)
            merged["isSubagent"] = False

            if cid in resumed_map:
                rinfo = resumed_map[cid]
                if rinfo.get("agyPid"):
                    merged["agyPid"] = rinfo["agyPid"]
                if rinfo.get("shellPid"):
                    merged["shellPid"] = rinfo["shellPid"]
                if (rinfo.get("cursorMainPid")
                        and rinfo["cursorMainPid"] == ctx.get("cursorMainPid")):
                    merged["cursorSessionId"] = ctx["cursorSessionId"]

            # Liveness: live resumed process / presence lock first, then CLI
            # status when the slow path ran, DB RUNNING flag, or terminal PID.
            if cid in resumed_map or cid in presence_locked_ids:
                merged["status"] = "active"
            elif cli_info.get("status"):
                merged["status"] = cli_info["status"]
            elif is_db_running(db_info.get("dbStatus")):
                merged["status"] = "active"
            else:
                try:
                    spid_raw = int(merged.get("shellPid") or 0)
                except (TypeError, ValueError):
                    spid_raw = 0
                try:
                    apid_raw = int(merged.get("agyPid") or 0)
                except (TypeError, ValueError):
                    apid_raw = 0
                agy_exited = bool(apid_raw and procs and apid_raw not in procs)
                if agy_exited:
                    merged["status"] = "idle"
                else:
                    terminal_live = bool(spid_raw and spid_raw in shell_to_terminal)
                    if terminal_live:
                        merged["status"] = "active"
                    elif (existing.get("status") == "active"
                          and is_terminal_backed(merged, shell_to_terminal, procs)):
                        merged["status"] = "active"
                    else:
                        merged["status"] = "idle"

            # Attach live Cursor terminal name if shellPid matches
            try:
                spid = int(merged.get("shellPid") or 0)
            except (TypeError, ValueError):
                spid = 0
            if spid and spid in shell_to_terminal:
                term_info = shell_to_terminal[spid]
                merged["terminalName"] = term_info["terminalName"]
                merged["windowId"] = term_info["windowId"]
                if not merged["cwd"] and term_info["workspaceFolders"]:
                    merged["cwd"] = term_info["workspaceFolders"][0]
                    merged["workspacePaths"] = list(term_info["workspaceFolders"])

            if merged["status"] == "active":
                merged["lastActiveAt"] = now_str
                if cid not in exclude_ids:
                    active_top_ids.append(cid)

            convs[cid] = merged

        # Sort active_top_ids deterministically by title/lastSeen so display order is stable
        active_top_ids.sort(
            key=lambda c: (
                convs.get(c, {}).get("modifiedLocal", ""),
                convs.get(c, {}).get("title", "").lower(),
            )
        )

        # Update current Cursor session record
        cs_id = ctx["cursorSessionId"]
        sessions: dict[str, dict[str, Any]] = state["cursorSessions"]

        if active_top_ids or force_snapshot:
            cur = dict(sessions.get(cs_id) or {})
            cur.setdefault("id", cs_id)
            cur["cursorMainPid"] = ctx["cursorMainPid"]
            cur.setdefault("startedAt", ctx["cursorStartedAt"])
            cur["lastSeenAt"] = now_str

            # Collect workspaces represented in this Cursor session
            ws_raw: list[str] = list(cur.get("workspaces") or [])
            for w in windows:
                ws_raw.extend(w.get("workspaceFolders") or [])
            for cid in active_top_ids:
                c_cwd = convs.get(cid, {}).get("cwd") or ""
                if c_cwd:
                    ws_raw.append(c_cwd)
            ws_seen = dedupe_paths(ws_raw)
            cur["workspaces"] = ws_seen

            # Preserve ordering of previously saved IDs and append newly active ones
            prev_saved: list[str] = list(cur.get("savedOpenIds") or [])
            ordered_active = [c for c in prev_saved if c in active_top_ids] + [
                c for c in active_top_ids if c not in prev_saved
            ]
            cur["liveOpenIds"] = ordered_active

            all_seen: list[str] = list(cur.get("allSeenIds") or [])
            for c in ordered_active:
                if c not in all_seen:
                    all_seen.append(c)
            cur["allSeenIds"] = all_seen

            peak: list[str] = list(cur.get("peakOpenIds") or [])
            if len(ordered_active) >= len(peak):
                cur["peakOpenIds"] = list(ordered_active)

            # Shrink-protected savedOpenIds:
            # Never wipe to empty; require steady reduction for SHRINK_GRACE_SECONDS unless forced
            if force_snapshot:
                cur["savedOpenIds"] = list(ordered_active)
                cur.pop("shrinkCandidateIds", None)
                cur.pop("shrinkSince", None)
            elif not prev_saved or len(ordered_active) >= len(prev_saved):
                if ordered_active:
                    cur["savedOpenIds"] = list(ordered_active)
                cur.pop("shrinkCandidateIds", None)
                cur.pop("shrinkSince", None)
            elif ordered_active:
                prev_cand = list(cur.get("shrinkCandidateIds") or [])
                shrink_since = parse_iso(cur.get("shrinkSince"))
                if set(prev_cand) == set(ordered_active) and shrink_since:
                    if (now_ts - shrink_since) >= SHRINK_GRACE_SECONDS:
                        cur["savedOpenIds"] = list(ordered_active)
                        cur.pop("shrinkCandidateIds", None)
                        cur.pop("shrinkSince", None)
                else:
                    cur["shrinkCandidateIds"] = list(ordered_active)
                    cur["shrinkSince"] = now_str

            # Friendly label
            ws_label = ", ".join(workspace_short_name(w) for w in ws_seen[:2]) if ws_seen else "Cursor"
            if len(ws_seen) > 2:
                ws_label += f" +{len(ws_seen) - 2}"
            cur["label"] = ws_label
            sessions[cs_id] = cur
        elif cs_id in sessions:
            # Empty observation breaks any continuous shrink-grace window
            cur = dict(sessions[cs_id])
            cur["liveOpenIds"] = []
            cur.pop("shrinkCandidateIds", None)
            cur.pop("shrinkSince", None)
            sessions[cs_id] = cur

        if promote:
            desk_ids = list((sessions.get(cs_id) or {}).get("liveOpenIds") or [])
            if not desk_ids:
                desk_ids = list(active_top_ids)
            promote_auto_profiles(state, desk_ids, children_manifest,
                                  shell_to_terminal, procs,
                                  presence_locked_ids=presence_locked_ids)

        # Trim old Cursor sessions beyond MAX_CURSOR_SESSIONS
        if len(sessions) > MAX_CURSOR_SESSIONS:
            ordered_keys = sorted(
                sessions.keys(),
                key=lambda k: parse_iso(sessions[k].get("lastSeenAt")),
                reverse=True,
            )
            for old_k in ordered_keys[MAX_CURSOR_SESSIONS:]:
                sessions.pop(old_k, None)

        state["lastSyncContext"] = {
            "cursorSessionId": cs_id,
            "cursorMainPid": ctx["cursorMainPid"],
            "activeCount": len(active_top_ids),
            "bridgeWindowsCount": len(windows),
            "syncedAt": now_str,
        }

    state = mutate_state(_apply)
    return build_view(state, ctx, windows)


AUTO_LATEST_NAME = "auto-latest"
AUTO_DAILY_RE = re.compile(r"^auto-(\d{4}-\d{2}-\d{2})$")
AUTO_WS_PREFIX = "auto-ws-"


def _snapshot_children_for(
    ids: list[str], manifest: dict[str, list[dict[str, Any]]]
) -> dict[str, list[dict[str, Any]]]:
    return {cid: [dict(c) for c in manifest.get(cid, [])]
            for cid in ids if manifest.get(cid)}


def upsert_auto_set(
    state: dict[str, Any], name: str, ids: list[str],
    manifest: dict[str, list[dict[str, Any]]],
) -> None:
    sets = state.setdefault("savedSets", {})
    existing = sets.get(name) or {}
    ordered: list[str] = []
    for cid in ids:
        if cid and cid not in ordered:
            ordered.append(cid)
    sets[name] = {
        "name": name,
        "auto": True,
        "description": existing.get("description") or "Automatic checkpoint",
        "conversationIds": ordered,
        "children": _snapshot_children_for(ordered, manifest),
        "createdAt": existing.get("createdAt") or now_iso(),
        "updatedAt": now_iso(),
    }


def promote_auto_profiles(
    state: dict[str, Any],
    desk_ids: list[str],
    manifest: dict[str, list[dict[str, Any]]],
    shell_to_terminal: dict[int, dict[str, Any]] | None = None,
    procs: dict[int, tuple[int, str]] | None = None,
    presence_locked_ids: set[str] | None = None,
) -> list[str]:
    """Upsert crash-recovery auto profiles for a stable desk. Returns names written."""
    convs = state.get("conversations") or {}
    known_kids = collect_child_ids(state) | {
        c["id"] for kids in manifest.values() for c in kids
    }
    tops = [c for c in desk_ids
            if c and c not in known_kids
            and not (convs.get(c) or {}).get("isSubagent")]
    backed = [
        c for c in tops
        if is_terminal_backed(convs.get(c) or {}, shell_to_terminal or {}, procs)
        or (presence_locked_ids and c in presence_locked_ids)
    ]
    written: list[str] = []
    # (a) auto-latest only for a non-trivial desk: never overwritten by a
    # post-crash 0/1-tab recovery window.
    if len(backed) >= 2:
        upsert_auto_set(state, AUTO_LATEST_NAME, tops, manifest)
        written.append(AUTO_LATEST_NAME)
    # (b) daily checkpoint when the stable desk differs from today's snapshot.
    if tops:
        today = datetime.now().strftime("auto-%Y-%m-%d")
        existing = (state.get("savedSets") or {}).get(today)
        if not existing or list(existing.get("conversationIds") or []) != tops:
            upsert_auto_set(state, today, tops, manifest)
            written.append(today)
    # Prune dated auto sets (newest AUTO_DAILY_KEEP); manual sets untouched.
    sets = state.get("savedSets") or {}
    dated = sorted([n for n in sets if AUTO_DAILY_RE.match(n)], reverse=True)
    for old in dated[AUTO_DAILY_KEEP:]:
        sets.pop(old, None)
    # (c) per-workspace last-known-good.
    if tops:
        by_ws: dict[str, list[str]] = {}
        for c in tops:
            ws_short = workspace_short_name((convs.get(c) or {}).get("cwd"))
            slug = re.sub(r"[^a-z0-9]+", "-", ws_short.lower()).strip("-")
            by_ws.setdefault(slug or "general", []).append(c)
        for slug, ids in by_ws.items():
            name = f"{AUTO_WS_PREFIX}{slug}"
            upsert_auto_set(state, name, ids, manifest)
            written.append(name)
    return written


def build_view(
    state: dict[str, Any],
    ctx: dict[str, Any] | None = None,
    windows: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Produce a clean UI/CLI view model from persisted state + live context."""
    procs = snapshot_procs()
    if ctx is None:
        ctx = detect_process_context(procs=procs)
    if windows is None:
        windows = read_bridge_windows(procs)

    convs: dict[str, dict[str, Any]] = state.get("conversations") or {}
    children_manifest: dict[str, list[dict[str, Any]]] = state.get("children") or {}
    known_child_ids = {c.get("id") for kids in children_manifest.values()
                       for c in (kids or []) if c.get("id")}
    calling_id = os.environ.get("ANTIGRAVITY_CONVERSATION_ID", "").strip()

    generic_terms = {"", "agy", "pwsh", "powershell", "cmd", "cursor", "bash", "terminal", "node", "python"}

    def hydrate(
        cid: str, frozen_children: dict[str, list[dict[str, Any]]] | None = None
    ) -> dict[str, Any]:
        c = convs.get(cid) or {"id": cid, "title": f"Session {cid[:8]}", "status": "idle"}
        tname = (c.get("terminalName") or "").strip()
        preferred_tab = make_tab_name(tname) if tname.lower() not in generic_terms else make_tab_name(c.get("title") or f"Session {cid[:8]}")
        live_kids = children_manifest.get(cid) or []
        kids_src = live_kids if live_kids else ((frozen_children or {}).get(cid) or [])
        item = {
            "id": cid,
            "shortId": cid[:8],
            "title": c.get("title") or f"Session {cid[:8]}",
            "tabName": preferred_tab,
            "cwd": c.get("cwd") or "",
            "workspaceName": workspace_short_name(c.get("cwd")),
            "workspacePaths": list(c.get("workspacePaths") or []),
            "status": c.get("status") or "idle",
            "isLive": (c.get("status") == "active"),
            "isSelf": bool(calling_id and cid == calling_id),
            "isChild": bool(cid in known_child_ids or c.get("isSubagent")),
            "modifiedLocal": c.get("modifiedLocal") or "",
            "lastModifiedTime": c.get("updateTime") or c.get("lastModifiedTime") or "",
            "size": c.get("size") or "",
            "summary": c.get("summary") or c.get("preview") or "",
            "pinned": bool(c.get("pinned", False)),
            "starred": bool(c.get("starred", False)),
            "archived": bool(c.get("archived", False)),
            "tags": list(c.get("tags") or []),
            "modelName": c.get("modelName") or "",
            "terminalName": c.get("terminalName") or "",
            "children": [dict(k) for k in kids_src],
        }
        item["command"] = build_resume_command(item)
        return item

    live_list = [
        hydrate(cid)
        for cid, c in convs.items()
        if c.get("status") == "active" and not c.get("isSubagent")
        and cid not in known_child_ids
    ]
    live_list.sort(key=lambda x: (x["isSelf"], x["title"].lower()))
    live_ids = {x["id"] for x in live_list}

    cur_cs_id = ctx["cursorSessionId"]
    sessions_out: list[dict[str, Any]] = []
    raw_sessions = list((state.get("cursorSessions") or {}).values())
    raw_sessions.sort(key=lambda s: parse_iso(s.get("lastSeenAt")), reverse=True)

    for idx, s in enumerate(raw_sessions, start=1):
        saved_ids = list(s.get("savedOpenIds") or s.get("peakOpenIds") or [])
        items = [hydrate(cid) for cid in saved_ids]
        unloaded = [it for it in items if not it["isLive"] and not it["isSelf"]]
        peak_only = [
            hydrate(cid)
            for cid in (s.get("peakOpenIds") or [])
            if cid not in saved_ids
        ]
        sessions_out.append(
            {
                "index": idx,
                "id": s.get("id"),
                "isCurrentCursor": (s.get("id") == cur_cs_id),
                "label": s.get("label") or "Cursor",
                "workspaces": list(s.get("workspaces") or []),
                "startedAt": s.get("startedAt") or "",
                "lastSeenAt": s.get("lastSeenAt") or "",
                "items": items,
                "totalCount": len(items),
                "liveCount": sum(1 for it in items if it["isLive"]),
                "reloadableCount": len(unloaded),
                "extraPeakItems": peak_only,
            }
        )

    sets_out: list[dict[str, Any]] = []
    for name, sdata in sorted((state.get("savedSets") or {}).items(), key=lambda kv: kv[0].lower()):
        cids = list(sdata.get("conversationIds") or [])
        frozen_kids = sdata.get("children") if isinstance(sdata.get("children"), dict) else None
        items = [hydrate(cid, frozen_children=frozen_kids) for cid in cids]
        unloaded = [it for it in items if not it["isLive"] and not it["isSelf"]]
        sets_out.append(
            {
                "name": name,
                "description": sdata.get("description") or "",
                "auto": bool(sdata.get("auto", False)),
                "createdAt": sdata.get("createdAt") or "",
                "updatedAt": sdata.get("updatedAt") or "",
                "items": items,
                "totalCount": len(items),
                "liveCount": sum(1 for it in items if it["isLive"]),
                "reloadableCount": len(unloaded),
            }
        )

    recent_all = [
        hydrate(cid)
        for cid, c in convs.items()
        if not c.get("isSubagent") and not c.get("archived") and not is_temp_untitled(c)
        and cid not in known_child_ids
    ]
    recent_all.sort(
        key=lambda x: (
            parse_iso(x["lastModifiedTime"]),
            x["modifiedLocal"],
        ),
        reverse=True,
    )

    return {
        "generatedAt": now_iso(),
        "currentCursorSessionId": cur_cs_id,
        "callingConversationId": calling_id,
        "bridgeConnected": len(windows) > 0,
        "bridgeWindows": windows,
        "live": live_list,
        "liveCount": len(live_list),
        "cursorSessions": sessions_out,
        "savedSets": sets_out,
        "recent": recent_all[:80],
        "childIds": sorted(known_child_ids),
    }


# ---------------------------------------------------------------------------
# Cursor Bridge Dispatch (atomic file-drop IPC)
# ---------------------------------------------------------------------------

def _quote_shell_arg(val: str) -> str:
    if os.name != "nt":
        return shlex.quote(val)
    # On Windows PowerShell/cmd, avoid variable/backtick expansion when special
    # characters appear by using single-quoted strings with doubled apostrophes.
    if any(ch in val for ch in ("$", "`", '"')):
        return "'" + val.replace("'", "''") + "'"
    return f'"{val}"'


def build_resume_command(item: dict[str, Any]) -> str:
    cid = str(item["id"]).strip()
    parts = ["agy", "--resume", _quote_shell_arg(cid)]
    cwd = normalize_path(item.get("cwd"))
    for extra in item.get("workspacePaths") or []:
        norm_extra = normalize_path(extra)
        if not norm_extra or "\n" in norm_extra or "\r" in norm_extra:
            continue
        if norm_key(norm_extra) != norm_key(cwd) and os.path.isdir(norm_extra):
            parts.extend(["--add-dir", _quote_shell_arg(norm_extra)])
    return " ".join(parts)


def select_target_window(
    windows: list[dict[str, Any]],
    preferred_window_id: str | None = None,
    preferred_workspace: str | None = None,
) -> dict[str, Any] | None:
    if not windows:
        return None
    if preferred_window_id:
        for w in windows:
            if w.get("windowId") == preferred_window_id:
                return w
    if preferred_workspace:
        want = norm_key(preferred_workspace)
        for w in windows:
            wfs = [norm_key(p) for p in (w.get("workspaceFolders") or [])]
            if want in wfs:
                return w
    return windows[0]


def dispatch_to_cursor(
    items: list[dict[str, Any]],
    windows: list[dict[str, Any]],
    force: bool = False,
    dry_run: bool = False,
    stagger_ms: int = 350,
    target_window_id: str | None = None,
    target_workspace: str | None = None,
    preserve_focus: bool = False,
) -> dict[str, Any]:
    """Send open-terminal requests to the active Cursor bridge extension."""
    calling_id = os.environ.get("ANTIGRAVITY_CONVERSATION_ID", "").strip()
    to_open: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []

    seen_ids: set[str] = set()
    for it in items:
        cid = it["id"]
        if cid in seen_ids:
            continue
        seen_ids.add(cid)
        if it.get("isChild"):
            skipped.append({"id": cid, "title": it.get("title") or cid,
                            "reason": "child session (opens with its parent)"})
            continue
        if not force and it.get("isLive"):
            skipped.append({"id": cid, "title": it["title"], "reason": "already live"})
            continue
        if not force and calling_id and cid == calling_id:
            skipped.append({"id": cid, "title": it["title"], "reason": "current session"})
            continue
        cwd = normalize_path(it.get("cwd"))
        if cwd and not os.path.isdir(cwd):
            cwd = ""
        to_open.append(
            {
                "conversationId": cid,
                "title": it["title"],
                "tabName": it.get("tabName") or make_tab_name(it["title"]),
                "cwd": cwd,
                "command": build_resume_command(it),
            }
        )

    if not to_open:
        return {
            "ok": True,
            "bridgeConnected": len(windows) > 0,
            "dryRun": dry_run,
            "opened": [],
            "skipped": skipped,
            "errors": [],
            "message": "All requested sessions are already live.",
        }

    if dry_run:
        return {
            "ok": True,
            "bridgeConnected": len(windows) > 0,
            "dryRun": True,
            "planned": to_open,
            "opened": [],
            "skipped": skipped,
            "errors": [],
        }

    primary_ws = target_workspace or (to_open[0].get("cwd") if to_open else "")
    win = select_target_window(windows, target_window_id, primary_ws)

    if not win:
        return {
            "ok": False,
            "bridgeConnected": False,
            "opened": [],
            "skipped": skipped,
            "errors": [
                "Cursor bridge extension is not connected yet. Run 'Developer: Reload Window' once in Cursor to activate it."
            ],
            "fallbackCommands": [
                {"title": s["title"], "cwd": s["cwd"], "command": s["command"]} for s in to_open
            ],
        }

    ensure_dirs()
    req_id = f"req-{int(time.time() * 1000)}-{uuid.uuid4().hex[:8]}"
    req_payload = {
        "requestId": req_id,
        "createdAt": now_iso(),
        "targetWindowId": win.get("windowId"),
        "targetWorkspace": primary_ws,
        "staggerMs": max(100, int(stagger_ms)),
        "preserveFocus": bool(preserve_focus),
        "sessions": to_open,
    }
    req_tmp = REQUESTS_DIR / f"{req_id}.tmp"
    req_final = REQUESTS_DIR / f"{req_id}.json"
    resp_path = RESPONSES_DIR / f"{req_id}.json"

    req_tmp.write_text(json.dumps(req_payload, indent=2, ensure_ascii=False), encoding="utf-8")
    os.replace(req_tmp, req_final)

    timeout_sec = max(12.0, 5.0 + len(to_open) * (max(stagger_ms, 350) / 1000.0 + 1.5))
    deadline = time.monotonic() + timeout_sec
    while time.monotonic() < deadline:
        if resp_path.exists():
            try:
                resp_data = json.loads(resp_path.read_text(encoding="utf-8"))
                try:
                    resp_path.unlink(missing_ok=True)
                except OSError:
                    pass
                resp_data.setdefault("skipped", [])
                resp_data["skipped"] = skipped + list(resp_data["skipped"])
                resp_data["bridgeConnected"] = True
                resp_data["ok"] = len(resp_data.get("errors") or []) == 0
                return resp_data
            except Exception:
                pass
        time.sleep(0.12)

    # Clean up unclaimed request
    try:
        req_final.unlink(missing_ok=True)
    except OSError:
        pass
    return {
        "ok": False,
        "bridgeConnected": True,
        "opened": [],
        "skipped": skipped,
        "errors": [
            f"Timed out waiting for Cursor window {win.get('windowId')} to confirm terminal launch."
        ],
        "fallbackCommands": [
            {"title": s["title"], "cwd": s["cwd"], "command": s["command"]} for s in to_open
        ],
    }


# ---------------------------------------------------------------------------
# Target / Selection Resolution
# ---------------------------------------------------------------------------

def pick_default_session(view: dict[str, Any], workspace_filter: str | None = None) -> dict[str, Any] | None:
    sessions = view.get("cursorSessions") or []
    if not sessions:
        return None
    ws_key = norm_key(workspace_filter) if workspace_filter else ""

    def matches_ws(s: dict[str, Any]) -> bool:
        if not ws_key:
            return True
        return any(norm_key(w) == ws_key for w in (s.get("workspaces") or []))

    candidates = [s for s in sessions if matches_ws(s)] or sessions

    # Prefer the most recent PREVIOUS Cursor session that has reloadable items
    for s in candidates:
        if not s.get("isCurrentCursor") and s.get("reloadableCount", 0) > 0:
            return s
    # Otherwise, any session (including current) that has reloadable items
    for s in candidates:
        if s.get("reloadableCount", 0) > 0:
            return s
    # Otherwise, the most recent session
    return candidates[0]


def resolve_conversation_tokens(view: dict[str, Any], tokens: list[str]) -> list[dict[str, Any]]:
    """Match tokens against conversation IDs, short prefixes, or case-insensitive title substrings."""
    pool: dict[str, dict[str, Any]] = {}
    for bucket in (view.get("live") or [], view.get("recent") or []):
        for it in bucket:
            pool[it["id"]] = it
    for s in view.get("cursorSessions") or []:
        for it in s.get("items") or []:
            pool[it["id"]] = it
    for st in view.get("savedSets") or []:
        for it in st.get("items") or []:
            pool[it["id"]] = it

    child_ids = set(view.get("childIds") or [])
    # Include older conversations beyond the 80-entry `recent` slice in view
    try:
        persisted = load_state()
        for cid, c in (persisted.get("conversations") or {}).items():
            if cid in pool or cid in child_ids or c.get("isSubagent"):
                continue
            title = c.get("title") or f"Session {cid[:8]}"
            item = {
                "id": cid,
                "shortId": cid[:8],
                "title": title,
                "tabName": make_tab_name(title),
                "cwd": c.get("cwd") or "",
                "workspaceName": workspace_short_name(c.get("cwd")),
                "workspacePaths": list(c.get("workspacePaths") or []),
                "status": c.get("status") or "idle",
                "isLive": (c.get("status") == "active"),
                "isSelf": False,
                "isChild": False,
                "children": [],
            }
            item["command"] = build_resume_command(item)
            pool[cid] = item
    except Exception:
        pass

    items = list(pool.values())
    matched: list[dict[str, Any]] = []
    seen: set[str] = set()

    for raw_tok in tokens:
        tok = raw_tok.strip()
        if not tok:
            continue
        low = tok.lower()
        found: list[dict[str, Any]] = []
        # 1. Exact ID or ID prefix
        for it in items:
            if it["id"].lower() == low or it["id"].lower().startswith(low):
                found.append(it)
        # 2. Exact title match
        if not found:
            for it in items:
                if it["title"].lower() == low:
                    found.append(it)
        # 3. Title substring match
        if not found:
            for it in items:
                if low in it["title"].lower():
                    found.append(it)
        for it in found:
            # Children/subagents are never openable top-level tabs.
            if it.get("isChild") or it["id"] in child_ids:
                continue
            if it["id"] not in seen:
                seen.add(it["id"])
                matched.append(it)
    return matched


def resolve_reload_items(
    view: dict[str, Any],
    target: str | None = None,
    pick: str | None = None,
    match: str | None = None,
    workspace_filter: str | None = None,
) -> tuple[str, list[dict[str, Any]]]:
    source_label = ""
    items: list[dict[str, Any]] = []

    if target and target.lower() not in ("last", "auto", "prev", "previous"):
        # Check saved sets first (exact case-insensitive)
        for st in view.get("savedSets") or []:
            if st["name"].lower() == target.lower():
                source_label = f"Saved set '{st['name']}'"
                items = list(st["items"])
                break
        # Check session index (1, s1, #1, 2, s2, #2) or session ID
        if not items:
            idx_str = target.lstrip("#")
            if idx_str.lower().startswith("s") and idx_str[1:].isdigit():
                idx_str = idx_str[1:]
            for s in view.get("cursorSessions") or []:
                if (idx_str.isdigit() and s["index"] == int(idx_str)) or s["id"] == target:
                    source_label = f"Session #{s['index']} ({s['label']})"
                    items = list(s["items"])
                    break
        # Fallback: treat target as comma-separated conversation titles/IDs
        if not items:
            toks = [t.strip() for t in target.split(",") if t.strip()]
            items = resolve_conversation_tokens(view, toks)
            source_label = f"Matched '{target}'"
    else:
        sess = pick_default_session(view, workspace_filter=workspace_filter)
        if sess:
            source_label = f"Session #{sess['index']} ({sess['label']})"
            items = list(sess["items"])

    # Apply --pick (1-based indices within the selected session/set)
    if pick and items:
        chosen: list[dict[str, Any]] = []
        seen: set[str] = set()
        for part in re.split(r"[,\s]+", pick.strip()):
            if not part:
                continue
            if "-" in part:
                a_s, b_s = part.split("-", 1)
                if a_s.isdigit() and b_s.isdigit():
                    for n in range(int(a_s), int(b_s) + 1):
                        if 1 <= n <= len(items) and items[n - 1]["id"] not in seen:
                            seen.add(items[n - 1]["id"])
                            chosen.append(items[n - 1])
            elif part.isdigit():
                n = int(part)
                if 1 <= n <= len(items) and items[n - 1]["id"] not in seen:
                    seen.add(items[n - 1]["id"])
                    chosen.append(items[n - 1])
        items = chosen

    # Apply --match (comma-separated substrings or ID prefixes)
    if match and items:
        needles = [m.strip().lower() for m in match.split(",") if m.strip()]
        items = [
            it
            for it in items
            if any(n in it["title"].lower() or it["id"].lower().startswith(n) for n in needles)
        ]

    return source_label, items


# ---------------------------------------------------------------------------
# Saved Sets Management
# ---------------------------------------------------------------------------

def save_named_set(name: str, conversation_ids: list[str], description: str = "",
                   auto: bool = False) -> dict[str, Any]:
    clean_name = name.strip()
    if not clean_name:
        raise ValueError("Set name cannot be empty.")
    try:
        fresh_manifest = build_children_manifest(query_summaries_db())
    except Exception:
        fresh_manifest = {}

    def _apply(state: dict[str, Any]) -> None:
        sets = state.setdefault("savedSets", {})
        existing = sets.get(clean_name) or {}
        deduped: list[str] = []
        for cid in conversation_ids:
            if cid and cid not in deduped:
                deduped.append(cid)
        snap = _snapshot_children_for(deduped, fresh_manifest)
        if not snap and existing.get("children"):
            snap = {k: v for k, v in (existing["children"] or {}).items()
                    if k in deduped}
        sets[clean_name] = {
            "name": clean_name,
            "description": description or existing.get("description") or "",
            "auto": bool(auto or existing.get("auto", False)),
            "conversationIds": deduped,
            "children": snap,
            "createdAt": existing.get("createdAt") or now_iso(),
            "updatedAt": now_iso(),
        }

    state = mutate_state(_apply)
    return build_view(state)


def delete_named_set(name: str) -> dict[str, Any]:
    def _apply(state: dict[str, Any]) -> None:
        sets = state.setdefault("savedSets", {})
        for k in list(sets.keys()):
            if k.lower() == name.strip().lower():
                sets.pop(k, None)

    state = mutate_state(_apply)
    return build_view(state)


def delete_cursor_session(session_id: str) -> dict[str, Any]:
    def _apply(state: dict[str, Any]) -> None:
        state.setdefault("cursorSessions", {}).pop(session_id, None)

    state = mutate_state(_apply)
    return build_view(state)


# ---------------------------------------------------------------------------
# Crash Recovery (reboot / brief / children)
# ---------------------------------------------------------------------------

def select_reboot_profile(view: dict[str, Any]) -> dict[str, Any] | None:
    """Pick the best crash-recovery profile from a `build_view` result.

    Preference order: `auto-latest`, then the newest daily `auto-YYYY-MM-DD`
    set, then the most recent previous non-trivial Cursor session (2+ tabs;
    the current session is only a last resort). Returns a dict with
    `profileName`, `profileKind` (`auto-set` / `saved-set` / `cursor-session`),
    `sourceLabel`, and hydrated `items`, or None when nothing qualifies.
    """
    sets = {s["name"]: s for s in (view.get("savedSets") or [])}

    def _set_profile(name: str) -> dict[str, Any] | None:
        s = sets.get(name)
        if not s or not list(s.get("items") or []):
            return None
        return {
            "profileName": name,
            "profileKind": "auto-set" if s.get("auto") else "saved-set",
            "sourceLabel": f"Saved set '{name}'",
            "items": list(s["items"]),
        }

    prof = _set_profile(AUTO_LATEST_NAME)
    if prof:
        return prof
    for daily in sorted([n for n in sets if AUTO_DAILY_RE.match(n)], reverse=True):
        prof = _set_profile(daily)
        if prof:
            return prof

    sessions = sorted(view.get("cursorSessions") or [],
                      key=lambda s: parse_iso(s.get("lastSeenAt")), reverse=True)
    ordered = [s for s in sessions if not s.get("isCurrentCursor")]
    ordered += [s for s in sessions if s.get("isCurrentCursor")]
    pick = next((s for s in ordered if len(s.get("items") or []) >= 2), None)
    if pick is None:
        pick = next((s for s in ordered if s.get("items")), None)
    if pick is None:
        return None
    return {
        "profileName": pick.get("id") or f"session-{pick.get('index')}",
        "profileKind": "cursor-session",
        "sourceLabel": f"Session #{pick.get('index')} ({pick.get('label')})",
        "items": list(pick["items"]),
    }


def resolve_brief_profile(
    view: dict[str, Any], target: str | None
) -> dict[str, Any] | None:
    """Resolve a `brief` target (saved set name or session #index/id).

    With no target, falls back to `select_reboot_profile` so bare `brief`
    always answers "what was I working on before the crash".
    """
    if not target:
        return select_reboot_profile(view)
    low = target.strip().lower()
    for st in view.get("savedSets") or []:
        if st["name"].lower() == low:
            return {
                "profileName": st["name"],
                "profileKind": "auto-set" if st.get("auto") else "saved-set",
                "sourceLabel": f"Saved set '{st['name']}'",
                "items": list(st.get("items") or []),
            }
    idx_str = target.strip().lstrip("#")
    if idx_str.lower().startswith("s") and idx_str[1:].isdigit():
        idx_str = idx_str[1:]
    for s in view.get("cursorSessions") or []:
        if (idx_str.isdigit() and s.get("index") == int(idx_str)) or s.get("id") == target.strip():
            return {
                "profileName": s.get("id") or f"session-{s.get('index')}",
                "profileKind": "cursor-session",
                "sourceLabel": f"Session #{s.get('index')} ({s.get('label')})",
                "items": list(s.get("items") or []),
            }
    return None


def build_brief_tabs(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Build the per-tab crash-brief payload (tabs + frozen child manifests)."""
    tabs: list[dict[str, Any]] = []
    for it in items:
        ws_paths = list(it.get("workspacePaths") or [])
        tabs.append({
            "id": it["id"],
            "shortId": it.get("shortId") or it["id"][:8],
            "title": it.get("title") or f"Session {it['id'][:8]}",
            "workspace": it.get("cwd") or (ws_paths[0] if ws_paths else ""),
            "workspaceName": it.get("workspaceName") or "",
            "lastModified": it.get("lastModifiedTime") or it.get("modifiedLocal") or "",
            "summary": it.get("summary") or "",
            "status": it.get("status") or "idle",
            "isLive": bool(it.get("isLive")),
            "children": [dict(c) for c in (it.get("children") or [])],
        })
    return tabs


def print_brief_text(payload: dict[str, Any]) -> None:
    tabs = payload.get("tabs") or []
    print(f"Crash brief: {payload.get('source')} "
          f"[{payload.get('profileKind')}] ({len(tabs)} tabs)")
    for i, t in enumerate(tabs, start=1):
        st = "LIVE" if t.get("isLive") else "READY"
        print(f"  {i}. [{st}] {t['title']} ({t.get('workspaceName') or t.get('workspace')}, {t.get('shortId')})")
        if t.get("workspace"):
            print(f"     workspace: {t['workspace']}")
        if t.get("lastModified"):
            print(f"     modified: {t['lastModified']}")
        if t.get("summary"):
            print(f"     summary: {t['summary']}")
        kids = t.get("children") or []
        if kids:
            agents = ", ".join(
                f"{c.get('agentName') or 'subagent'} ({c.get('shortId') or c.get('id', '')[:8]})"
                for c in kids
            )
            print(f"     children ({len(kids)}): {agents}")
            for c in kids:
                flag = "RUNNING" if c.get("wasRunningAtSnapshot") else str(c.get("status") or "idle")
                print(f"       - [{c.get('agentName') or 'subagent'}] "
                      f"{c.get('shortId') or c.get('id', '')[:8]} "
                      f"depth={c.get('nestingDepth', 1)} steps={c.get('stepCount', 0)} {flag}")
    if not tabs:
        print("  (no tabs in this profile)")


def print_children_text(parent: dict[str, Any], kids: list[dict[str, Any]]) -> None:
    title = parent.get("title") or parent.get("id", "")
    short = parent.get("shortId") or parent.get("id", "")[:8]
    print(f"{title} ({short}) - {len(kids)} child session(s):")
    if not kids:
        print("  (none)")
    for i, c in enumerate(kids, start=1):
        flag = "RUNNING" if c.get("wasRunningAtSnapshot") else str(c.get("status") or "idle")
        print(f"  {i}. [{c.get('agentName') or 'subagent'}] "
              f"{c.get('shortId') or c.get('id', '')[:8]} "
              f"depth={c.get('nestingDepth', 1)} steps={c.get('stepCount', 0)} {flag} "
              f"modified={c.get('lastModifiedTime') or ''}")


# ---------------------------------------------------------------------------
# Local Interactive Web Dashboard (Clean Neutral Light Theme)
# ---------------------------------------------------------------------------

DASHBOARD_HTML = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>AGY Session Launcher for Cursor</title>
<style>
  :root {
    --bg: #FCFCFA;
    --card: #FFFFFF;
    --border: #E2E8F0;
    --border-strong: #CBD5E1;
    --ink: #0F172A;
    --muted: #64748B;
    --accent: #4F46E5;
    --accent-hover: #4338CA;
    --accent-soft: #EEF2FF;
    --emerald: #059669;
    --emerald-soft: #ECFDF5;
    --amber: #D97706;
    --amber-soft: #FFFBEB;
    --rose: #DC2626;
    --rose-soft: #FEF2F2;
    --radius: 12px;
  }
  * { box-sizing: border-box; }
  body {
    margin: 0;
    background: var(--bg);
    color: var(--ink);
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Inter, Roboto, sans-serif;
    line-height: 1.45;
  }
  .wrap {
    max-width: 1080px;
    margin: 0 auto;
    padding: 24px 20px 64px;
  }
  header {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    justify-content: space-between;
    gap: 14px;
    margin-bottom: 20px;
    padding-bottom: 16px;
    border-bottom: 1px solid var(--border);
  }
  .brand h1 {
    margin: 0;
    font-size: 20px;
    font-weight: 700;
    letter-spacing: -0.02em;
  }
  .brand p {
    margin: 3px 0 0;
    font-size: 13px;
    color: var(--muted);
  }
  .status-bar {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 10px;
  }
  .pill {
    display: inline-flex;
    align-items: center;
    gap: 7px;
    padding: 6px 12px;
    border-radius: 999px;
    font-size: 12.5px;
    font-weight: 600;
    border: 1px solid var(--border);
    background: var(--card);
  }
  .pill.ok { background: var(--emerald-soft); border-color: #A7F3D0; color: #065F46; }
  .pill.warn { background: var(--amber-soft); border-color: #FDE68A; color: #92400E; }
  .dot {
    width: 8px;
    height: 8px;
    border-radius: 50%;
    background: currentColor;
  }
  .btn {
    appearance: none;
    border: 1px solid var(--border-strong);
    background: var(--card);
    color: var(--ink);
    padding: 7px 13px;
    border-radius: 8px;
    font-size: 13px;
    font-weight: 600;
    cursor: pointer;
    transition: background 0.12s, border-color 0.12s, transform 0.05s;
  }
  .btn:hover:not(:disabled) { background: #F8FAFC; border-color: #94A3B8; }
  .btn:active:not(:disabled) { transform: translateY(1px); }
  .btn:disabled { opacity: 0.45; cursor: not-allowed; }
  .btn.primary {
    background: var(--accent);
    border-color: var(--accent);
    color: #FFFFFF;
  }
  .btn.primary:hover:not(:disabled) { background: var(--accent-hover); border-color: var(--accent-hover); }
  .btn.emerald {
    background: var(--emerald);
    border-color: var(--emerald);
    color: #FFFFFF;
  }
  .btn.emerald:hover:not(:disabled) { background: #047857; }
  .btn.danger {
    color: var(--rose);
    border-color: #FECACA;
    background: var(--rose-soft);
  }
  .btn.sm { padding: 5px 10px; font-size: 12px; }
  .banner {
    margin-bottom: 18px;
    padding: 12px 15px;
    border-radius: var(--radius);
    font-size: 13px;
    display: none;
  }
  .banner.show { display: block; }
  .banner.warn { background: var(--amber-soft); border: 1px solid #FDE68A; color: #78350F; }
  .banner.info { background: var(--accent-soft); border: 1px solid #C7D2FE; color: #312E81; }
  .banner.ok { background: var(--emerald-soft); border: 1px solid #A7F3D0; color: #065F46; }
  .banner.err { background: var(--rose-soft); border: 1px solid #FECACA; color: #991B1B; }

  .tabs {
    display: flex;
    gap: 6px;
    margin-bottom: 18px;
    border-bottom: 1px solid var(--border);
    padding-bottom: 10px;
    flex-wrap: wrap;
  }
  .tab {
    border: 1px solid transparent;
    background: transparent;
    color: var(--muted);
    padding: 7px 14px;
    border-radius: 8px;
    font-size: 13.5px;
    font-weight: 600;
    cursor: pointer;
  }
  .tab:hover { color: var(--ink); background: #F1F5F9; }
  .tab.active {
    color: var(--accent);
    background: var(--accent-soft);
    border-color: #C7D2FE;
  }
  .count-chip {
    display: inline-block;
    margin-left: 5px;
    padding: 1px 6px;
    border-radius: 999px;
    font-size: 11px;
    background: #E2E8F0;
    color: #334155;
  }
  .tab.active .count-chip { background: #C7D2FE; color: #312E81; }

  .card {
    background: var(--card);
    border: 1px solid var(--border);
    border-radius: var(--radius);
    margin-bottom: 16px;
    box-shadow: 0 1px 2px rgba(15, 23, 42, 0.03);
    overflow: hidden;
  }
  .card-head {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    justify-content: space-between;
    gap: 12px;
    padding: 14px 16px;
    border-bottom: 1px solid var(--border);
    background: #FAFBFD;
  }
  .card-title-row {
    display: flex;
    align-items: center;
    gap: 8px;
    flex-wrap: wrap;
  }
  .card-title {
    font-weight: 700;
    font-size: 15px;
  }
  .badge {
    display: inline-flex;
    align-items: center;
    padding: 2px 8px;
    border-radius: 999px;
    font-size: 11px;
    font-weight: 600;
  }
  .badge.live { background: var(--emerald-soft); color: #065F46; border: 1px solid #A7F3D0; }
  .badge.ready { background: var(--accent-soft); color: #3730A3; border: 1px solid #C7D2FE; }
  .badge.muted { background: #F1F5F9; color: #475569; border: 1px solid #E2E8F0; }
  .meta-line {
    font-size: 12px;
    color: var(--muted);
    margin-top: 2px;
  }
  .card-actions {
    display: flex;
    align-items: center;
    gap: 8px;
    flex-wrap: wrap;
  }
  .row {
    display: grid;
    grid-template-columns: 28px 1fr auto;
    align-items: center;
    gap: 10px;
    padding: 11px 16px;
    border-bottom: 1px solid #F1F5F9;
  }
  .row:last-child { border-bottom: none; }
  .row:hover { background: #FAFBFD; }
  .row input[type="checkbox"] {
    width: 16px;
    height: 16px;
    accent-color: var(--accent);
    cursor: pointer;
  }
  .row-main { min-width: 0; }
  .row-title {
    font-weight: 600;
    font-size: 14px;
    display: flex;
    align-items: center;
    gap: 8px;
    flex-wrap: wrap;
  }
  .row-sub {
    font-size: 12px;
    color: var(--muted);
    margin-top: 2px;
    display: flex;
    gap: 10px;
    flex-wrap: wrap;
  }
  .row-actions { display: flex; gap: 6px; align-items: center; }

  .toolbar {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    justify-content: space-between;
    gap: 10px;
    margin-bottom: 14px;
  }
  .search-input, .text-input {
    border: 1px solid var(--border-strong);
    border-radius: 8px;
    padding: 7px 11px;
    font-size: 13px;
    background: var(--card);
    color: var(--ink);
    min-width: 240px;
  }
  .search-input:focus, .text-input:focus {
    outline: 2px solid #C7D2FE;
    border-color: var(--accent);
  }
  .empty {
    padding: 28px 18px;
    text-align: center;
    color: var(--muted);
    font-size: 13.5px;
  }
  .save-bar {
    display: flex;
    gap: 8px;
    align-items: center;
    flex-wrap: wrap;
  }
</style>
</head>
<body>
<div class="wrap">
  <header>
    <div class="brand">
      <h1>AGY Session Launcher</h1>
      <p>Reload parallel AGY sessions directly into Cursor terminals, all at once or one by one.</p>
    </div>
    <div class="status-bar">
      <span id="bridgePill" class="pill warn"><span class="dot"></span>Checking Cursor bridge...</span>
      <select id="windowSelect" class="btn sm" style="display:none;" title="Target Cursor window"></select>
      <button class="btn sm" onclick="takeSnapshot()">Snapshot Live</button>
      <button class="btn sm" onclick="refreshState()">Refresh</button>
    </div>
  </header>

  <div id="bridgeWarn" class="banner warn">
    <strong>Cursor bridge not active yet.</strong> Run <code>Developer: Reload Window</code> once in Cursor so this launcher can open integrated terminals directly inside Cursor.
  </div>
  <div id="toast" class="banner"></div>

  <div class="tabs">
    <button class="tab active" data-tab="sessions" onclick="switchTab('sessions')">
      Cursor Sessions <span id="cntSessions" class="count-chip">0</span>
    </button>
    <button class="tab" data-tab="sets" onclick="switchTab('sets')">
      Saved Sets <span id="cntSets" class="count-chip">0</span>
    </button>
    <button class="tab" data-tab="live" onclick="switchTab('live')">
      Live Now <span id="cntLive" class="count-chip">0</span>
    </button>
    <button class="tab" data-tab="recent" onclick="switchTab('recent')">
      All Recent <span id="cntRecent" class="count-chip">0</span>
    </button>
  </div>

  <div id="content"></div>
</div>

<script>
let STATE = null;
let ACTIVE_TAB = 'sessions';
let SEARCH_QUERY = '';
const CHECKED = new Map(); // groupKey -> Set(conversationId)

function esc(s) {
  return String(s || '')
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;');
}

function showToast(msg, kind = 'info') {
  const el = document.getElementById('toast');
  el.className = `banner show ${kind}`;
  el.textContent = msg;
  clearTimeout(window._toastTimer);
  window._toastTimer = setTimeout(() => { el.className = 'banner'; }, 6000);
}

function selectedWindowId() {
  const sel = document.getElementById('windowSelect');
  return sel && sel.style.display !== 'none' ? sel.value : '';
}

function getChecked(groupKey, items) {
  if (!CHECKED.has(groupKey)) {
    const s = new Set();
    for (const it of items) {
      if (!it.isLive && !it.isSelf) s.add(it.id);
    }
    CHECKED.set(groupKey, s);
  }
  return CHECKED.get(groupKey);
}

function toggleCheck(groupKey, cid, checked) {
  if (!CHECKED.has(groupKey)) CHECKED.set(groupKey, new Set());
  const s = CHECKED.get(groupKey);
  if (checked) s.add(cid); else s.delete(cid);
  render();
}

function selectGroupAll(groupKey, items, onlyReady) {
  const s = new Set();
  for (const it of items) {
    if (!onlyReady || (!it.isLive && !it.isSelf)) s.add(it.id);
  }
  CHECKED.set(groupKey, s);
  render();
}

function selectGroupNone(groupKey) {
  CHECKED.set(groupKey, new Set());
  render();
}

const CSRF_TOKEN = '__TERMTIME_CSRF_TOKEN__';

async function api(path, body) {
  const opts = body !== undefined
    ? {
        method: 'POST',
        headers: {
          'Content-Type': 'application/json',
          'X-Termtime-Token': CSRF_TOKEN,
        },
        body: JSON.stringify(body),
      }
    : { method: 'GET' };
  const res = await fetch(path, opts);
  const data = await res.json().catch(() => ({}));
  if (!res.ok || data.ok === false) {
    const msg = (data.errors && data.errors.join(' | ')) || data.error || `HTTP ${res.status}`;
    throw new Error(msg);
  }
  return data;
}

async function refreshState(silent = false) {
  try {
    STATE = await api('/api/state');
    updateHeader();
    render();
  } catch (err) {
    if (!silent) showToast('Failed to refresh state: ' + err.message, 'err');
  }
}

function updateHeader() {
  if (!STATE) return;
  const pill = document.getElementById('bridgePill');
  const warn = document.getElementById('bridgeWarn');
  const sel = document.getElementById('windowSelect');
  const wins = STATE.bridgeWindows || [];

  if (wins.length > 0) {
    const firstWs = (wins[0].workspaceFolders && wins[0].workspaceFolders[0])
      ? wins[0].workspaceFolders[0].split(/[\\/]/).pop()
      : 'Cursor';
    pill.className = 'pill ok';
    pill.innerHTML = `<span class="dot"></span>Cursor connected (${wins.length === 1 ? esc(firstWs) : wins.length + ' windows'})`;
    warn.className = 'banner warn';
    if (wins.length > 1) {
      const prev = sel.value;
      sel.innerHTML = wins.map(w => {
        const label = (w.workspaceFolders && w.workspaceFolders[0])
          ? w.workspaceFolders[0].split(/[\\/]/).pop()
          : w.windowId;
        return `<option value="${esc(w.windowId)}">${esc(label)}${w.focused ? ' (focused)' : ''}</option>`;
      }).join('');
      if (prev) sel.value = prev;
      sel.style.display = 'inline-block';
    } else {
      sel.style.display = 'none';
    }
  } else {
    pill.className = 'pill warn';
    pill.innerHTML = `<span class="dot"></span>Cursor bridge waiting`;
    warn.className = 'banner warn show';
    sel.style.display = 'none';
  }

  document.getElementById('cntSessions').textContent = (STATE.cursorSessions || []).length;
  document.getElementById('cntSets').textContent = (STATE.savedSets || []).length;
  document.getElementById('cntLive').textContent = (STATE.live || []).length;
  document.getElementById('cntRecent').textContent = (STATE.recent || []).length;
}

async function openConversations(cids, force = false) {
  if (!cids || cids.length === 0) {
    showToast('No sessions selected to open.', 'warn');
    return;
  }
  showToast(`Opening ${cids.length} session(s) in Cursor...`, 'info');
  try {
    const res = await api('/api/open', {
      conversationIds: cids,
      force,
      targetWindowId: selectedWindowId() || null
    });
    const opened = (res.opened || []).length;
    const skipped = (res.skipped || []).length;
    const errs = res.errors || [];
    if (errs.length > 0) {
      showToast(errs.join(' | '), 'err');
    } else if (opened > 0) {
      showToast(`Opened ${opened} terminal tab(s) in Cursor` + (skipped ? ` (${skipped} already live)` : '') + '.', 'ok');
    } else {
      showToast(res.message || `Skipped ${skipped} already-live session(s).`, 'info');
    }
    setTimeout(() => refreshState(true), 1200);
  } catch (err) {
    showToast('Launch failed: ' + err.message, 'err');
  }
}

async function takeSnapshot() {
  try {
    const res = await api('/api/snapshot', {});
    STATE = res.state || STATE;
    updateHeader();
    render();
    showToast('Captured current live AGY sessions into this Cursor session.', 'ok');
  } catch (err) {
    showToast('Snapshot failed: ' + err.message, 'err');
  }
}

async function saveSetFromIds(cids, defaultName = '') {
  const name = prompt('Save these sessions as a named set:', defaultName);
  if (!name || !name.trim()) return;
  try {
    const res = await api('/api/sets/save', { name: name.trim(), conversationIds: cids });
    STATE = res.state || STATE;
    updateHeader();
    render();
    showToast(`Saved set "${name.trim()}" (${cids.length} sessions).`, 'ok');
  } catch (err) {
    showToast('Save failed: ' + err.message, 'err');
  }
}

async function deleteSet(name) {
  if (!confirm(`Delete saved set "${name}"?`)) return;
  try {
    const res = await api('/api/sets/delete', { name });
    STATE = res.state || STATE;
    updateHeader();
    render();
    showToast(`Deleted set "${name}".`, 'info');
  } catch (err) {
    showToast('Delete failed: ' + err.message, 'err');
  }
}

async function deleteSession(sessionId) {
  if (!confirm('Remove this recorded Cursor session from history?')) return;
  try {
    const res = await api('/api/sessions/delete', { sessionId });
    STATE = res.state || STATE;
    updateHeader();
    render();
  } catch (err) {
    showToast('Delete failed: ' + err.message, 'err');
  }
}

function fmtWhen(iso) {
  if (!iso) return '';
  try {
    const d = new Date(iso);
    return d.toLocaleString([], { month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit' });
  } catch { return iso; }
}

function renderRow(groupKey, it, checkedSet) {
  const isChecked = checkedSet.has(it.id);
  const badge = it.isSelf
    ? '<span class="badge live">LIVE (this session)</span>'
    : it.isLive
      ? '<span class="badge live">LIVE</span>'
      : '<span class="badge ready">READY</span>';
  const openBtn = it.isLive
    ? `<button class="btn sm" data-action="open-one" data-cid="${esc(it.id)}" data-force="1" title="Open another terminal even though active">Reopen</button>`
    : `<button class="btn sm primary" data-action="open-one" data-cid="${esc(it.id)}" data-force="0">Open</button>`;

  return `
    <div class="row">
      <input type="checkbox" data-role="row-check" data-group="${esc(groupKey)}" data-cid="${esc(it.id)}" ${isChecked ? 'checked' : ''} />
      <div class="row-main">
        <div class="row-title">
          <span>${esc(it.title)}</span>
          ${badge}
        </div>
        <div class="row-sub">
          <span>Workspace: ${esc(it.workspaceName)}</span>
          <span>ID: ${esc(it.shortId)}</span>
          ${it.modifiedLocal ? `<span>Modified: ${esc(it.modifiedLocal)}</span>` : ''}
          ${it.size ? `<span>${esc(it.size)}</span>` : ''}
        </div>
      </div>
      <div class="row-actions">${openBtn}</div>
    </div>
  `;
}

function renderRecentResultsOnly() {
  const recent = (STATE && STATE.recent) || [];
  const q = SEARCH_QUERY.trim().toLowerCase();
  const filtered = q
    ? recent.filter(it =>
        it.title.toLowerCase().includes(q) ||
        it.workspaceName.toLowerCase().includes(q) ||
        it.id.toLowerCase().includes(q))
    : recent;
  const gKey = 'recent';
  if (!CHECKED.has(gKey)) CHECKED.set(gKey, new Set());
  const checked = CHECKED.get(gKey);
  const checkedArr = filtered.filter(it => checked.has(it.id)).map(it => it.id);
  const actionsEl = document.getElementById('recentActions');
  const listEl = document.getElementById('recentList');
  if (actionsEl) {
    actionsEl.innerHTML = `
      <button class="btn sm primary" ${checkedArr.length ? '' : 'disabled'} data-action="open-many" data-cids="${esc(JSON.stringify(checkedArr))}">
        Open Selected (${checkedArr.length})
      </button>
      <button class="btn sm" ${checkedArr.length ? '' : 'disabled'} data-action="save-set" data-cids="${esc(JSON.stringify(checkedArr))}" data-default-name="custom">
        Save Selected as Set
      </button>
      <button class="btn sm" data-action="clear-group" data-group="recent">Clear</button>
    `;
  }
  if (listEl) {
    listEl.innerHTML = filtered.length
      ? filtered.map(it => renderRow(gKey, it, checked)).join('')
      : '<div class="empty">No matching conversations.</div>';
  }
}

document.getElementById('content').addEventListener('change', (ev) => {
  const el = ev.target;
  if (el && el.dataset && el.dataset.role === 'row-check') {
    toggleCheck(el.dataset.group, el.dataset.cid, el.checked);
  }
});

document.getElementById('content').addEventListener('click', (ev) => {
  const btn = ev.target && ev.target.closest ? ev.target.closest('button[data-action]') : null;
  if (!btn || btn.disabled) return;
  const action = btn.dataset.action;
  if (action === 'open-one') {
    openConversations([btn.dataset.cid], btn.dataset.force === '1');
  } else if (action === 'open-many') {
    openConversations(JSON.parse(btn.dataset.cids || '[]'), false);
  } else if (action === 'save-set') {
    saveSetFromIds(JSON.parse(btn.dataset.cids || '[]'), btn.dataset.defaultName || '');
  } else if (action === 'delete-set') {
    deleteSet(btn.dataset.setName || '');
  } else if (action === 'delete-session') {
    deleteSession(btn.dataset.sessionId || '');
  } else if (action === 'select-live-all') {
    selectGroupAll('live', (STATE && STATE.live) || [], false);
  } else if (action === 'clear-group') {
    selectGroupNone(btn.dataset.group || 'recent');
  }
});

function switchTab(tab) {
  ACTIVE_TAB = tab;
  document.querySelectorAll('.tab').forEach(b => b.classList.toggle('active', b.dataset.tab === tab));
  render();
}

function render() {
  const root = document.getElementById('content');
  if (!STATE) {
    root.innerHTML = '<div class="card"><div class="empty">Loading sessions...</div></div>';
    return;
  }

  if (ACTIVE_TAB === 'sessions') {
    const sessions = STATE.cursorSessions || [];
    if (!sessions.length) {
      root.innerHTML = '<div class="card"><div class="empty">No Cursor sessions recorded yet. Click "Snapshot Live" to capture currently open AGY tabs.</div></div>';
      return;
    }
    root.innerHTML = sessions.map(s => {
      const gKey = 'sess:' + s.id;
      const checked = getChecked(gKey, s.items || []);
      const readyIds = (s.items || []).filter(it => !it.isLive && !it.isSelf).map(it => it.id);
      const checkedArr = (s.items || []).filter(it => checked.has(it.id)).map(it => it.id);
      const allIds = (s.items || []).map(i => i.id);
      const defaultSlug = (s.label || 'session').toLowerCase().replace(/[^a-z0-9]+/g, '-');
      return `
        <div class="card">
          <div class="card-head">
            <div>
              <div class="card-title-row">
                <span class="card-title">Session #${s.index}: ${esc(s.label)}</span>
                ${s.isCurrentCursor ? '<span class="badge live">Current Cursor</span>' : '<span class="badge muted">Previous Cursor</span>'}
                <span class="badge muted">${s.totalCount} total, ${s.liveCount} live</span>
              </div>
              <div class="meta-line">Last active ${esc(fmtWhen(s.lastSeenAt))} &middot; Started ${esc(fmtWhen(s.startedAt))}</div>
            </div>
            <div class="card-actions">
              <button class="btn sm emerald" ${readyIds.length ? '' : 'disabled'} data-action="open-many" data-cids="${esc(JSON.stringify(readyIds))}">
                Reload All (${readyIds.length})
              </button>
              <button class="btn sm primary" ${checkedArr.length ? '' : 'disabled'} data-action="open-many" data-cids="${esc(JSON.stringify(checkedArr))}">
                Load Selected (${checkedArr.length})
              </button>
              <button class="btn sm" data-action="save-set" data-cids="${esc(JSON.stringify(allIds))}" data-default-name="${esc(defaultSlug)}">
                Save as Set
              </button>
              ${!s.isCurrentCursor ? `<button class="btn sm danger" data-action="delete-session" data-session-id="${esc(s.id)}">Remove</button>` : ''}
            </div>
          </div>
          ${(s.items || []).length
            ? (s.items || []).map(it => renderRow(gKey, it, checked)).join('')
            : '<div class="empty">No AGY tabs recorded in this session.</div>'}
        </div>
      `;
    }).join('');
    return;
  }

  if (ACTIVE_TAB === 'sets') {
    const sets = STATE.savedSets || [];
    const liveIds = (STATE.live || []).map(it => it.id);
    const topBar = `
      <div class="toolbar">
        <div class="meta-line">Named sets stay pinned across restarts so you can reload a project group in one click.</div>
        <button class="btn sm primary" ${liveIds.length ? '' : 'disabled'} data-action="save-set" data-cids="${esc(JSON.stringify(liveIds))}" data-default-name="daily">
          + Save Current Live (${liveIds.length}) as Set
        </button>
      </div>
    `;
    if (!sets.length) {
      root.innerHTML = topBar + '<div class="card"><div class="empty">No saved sets yet. Save your current open tabs as a named set (for example, "daily" or "lccl").</div></div>';
      return;
    }
    root.innerHTML = topBar + sets.map(st => {
      const gKey = 'set:' + st.name;
      const checked = getChecked(gKey, st.items || []);
      const readyIds = (st.items || []).filter(it => !it.isLive && !it.isSelf).map(it => it.id);
      const checkedArr = (st.items || []).filter(it => checked.has(it.id)).map(it => it.id);
      return `
        <div class="card">
          <div class="card-head">
            <div>
              <div class="card-title-row">
                <span class="card-title">${esc(st.name)}</span>
                <span class="badge muted">${st.totalCount} total, ${st.liveCount} live</span>
              </div>
              <div class="meta-line">Updated ${esc(fmtWhen(st.updatedAt))}</div>
            </div>
            <div class="card-actions">
              <button class="btn sm emerald" ${readyIds.length ? '' : 'disabled'} data-action="open-many" data-cids="${esc(JSON.stringify(readyIds))}">
                Load All (${readyIds.length})
              </button>
              <button class="btn sm primary" ${checkedArr.length ? '' : 'disabled'} data-action="open-many" data-cids="${esc(JSON.stringify(checkedArr))}">
                Load Selected (${checkedArr.length})
              </button>
              <button class="btn sm danger" data-action="delete-set" data-set-name="${esc(st.name)}">Delete</button>
            </div>
          </div>
          ${(st.items || []).map(it => renderRow(gKey, it, checked)).join('')}
        </div>
      `;
    }).join('');
    return;
  }

  if (ACTIVE_TAB === 'live') {
    const live = STATE.live || [];
    const gKey = 'live';
    const checked = getChecked(gKey, live);
    const checkedArr = live.filter(it => checked.has(it.id)).map(it => it.id);
    const saveIds = checkedArr.length ? checkedArr : live.map(i => i.id);
    root.innerHTML = `
      <div class="card">
        <div class="card-head">
          <div>
            <div class="card-title-row">
              <span class="card-title">Currently Running AGY Sessions</span>
              <span class="badge live">${live.length} active</span>
            </div>
            <div class="meta-line">Captured automatically. Save any subset as a named set for quick one-click reloads later.</div>
          </div>
          <div class="card-actions">
            <button class="btn sm" data-action="select-live-all">Select All</button>
            <button class="btn sm primary" ${live.length ? '' : 'disabled'} data-action="save-set" data-cids="${esc(JSON.stringify(saveIds))}" data-default-name="daily">
              Save ${checkedArr.length ? "Selected (" + checkedArr.length + ")" : "All"} as Set
            </button>
          </div>
        </div>
        ${live.length ? live.map(it => renderRow(gKey, it, checked)).join('') : '<div class="empty">No active AGY sessions detected right now.</div>'}
      </div>
    `;
    return;
  }

  if (ACTIVE_TAB === 'recent') {
    if (!document.getElementById('recentSearch')) {
      root.innerHTML = `
        <div class="toolbar">
          <input id="recentSearch" class="search-input" type="search" placeholder="Filter by title, workspace, or ID..." value="${esc(SEARCH_QUERY)}" />
          <div id="recentActions" class="save-bar"></div>
        </div>
        <div id="recentList" class="card"></div>
      `;
      const inputEl = document.getElementById('recentSearch');
      inputEl.addEventListener('input', () => {
        SEARCH_QUERY = inputEl.value;
        renderRecentResultsOnly();
      });
    }
    renderRecentResultsOnly();
  }
}

refreshState();
setInterval(() => refreshState(true), 5000);
</script>
</body>
</html>
"""


def find_free_port(preferred: int = 0) -> int:
    if preferred:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            try:
                s.bind(("127.0.0.1", preferred))
                return preferred
            except OSError:
                pass
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def check_existing_ui_server() -> str | None:
    if not UI_STATE_FILE.exists():
        return None
    try:
        info = json.loads(UI_STATE_FILE.read_text(encoding="utf-8"))
        port = int(info.get("port") or 0)
        if not port:
            return None
        url = f"http://127.0.0.1:{port}/api/health"
        with urllib.request.urlopen(url, timeout=1.0) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            if data.get("ok"):
                return f"http://127.0.0.1:{port}/"
    except Exception:
        pass
    return None


def is_authorized_ui_post(
    headers: dict[str, Any] | Any,
    expected_token: str,
    port: int,
) -> bool:
    """Reject cross-origin or unauthenticated POST mutations to the local launcher."""
    if not expected_token:
        return False
    lower = {str(k).lower(): str(v).strip() for k, v in headers.items()}
    got_token = lower.get("x-termtime-token", "")
    if not got_token or not secrets.compare_digest(got_token, expected_token):
        return False
    ctype = lower.get("content-type", "").split(";", 1)[0].strip().lower()
    if ctype != "application/json":
        return False
    origin = lower.get("origin", "")
    if origin:
        allowed = {f"http://127.0.0.1:{port}", f"http://localhost:{port}"}
        if origin.rstrip("/") not in allowed:
            return False
    return True


def serve_ui_blocking(port: int = 0, idle_timeout_min: int = 45) -> None:
    ensure_dirs()
    bind_port = find_free_port(port)
    csrf_token = secrets.token_hex(16)
    rendered_html = DASHBOARD_HTML.replace("__TERMTIME_CSRF_TOKEN__", csrf_token)
    last_hit = [time.monotonic()]

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args: Any) -> None:
            return

        def _send_json(self, obj: Any, status: int = 200) -> None:
            raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(raw)

        def _read_body(self) -> dict[str, Any]:
            length = int(self.headers.get("Content-Length") or "0")
            if length <= 0:
                return {}
            raw = self.rfile.read(length).decode("utf-8", errors="replace")
            return json.loads(raw) if raw.strip() else {}

        def do_GET(self) -> None:
            last_hit[0] = time.monotonic()
            path = urllib.parse.urlparse(self.path).path
            if path in ("/", "/index.html"):
                raw = rendered_html.encode("utf-8")
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(raw)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(raw)
                return
            if path == "/api/health":
                self._send_json({"ok": True, "pid": os.getpid(), "port": bind_port})
                return
            if path == "/api/state":
                self._send_json(sync_state())
                return
            self._send_json({"error": "not found"}, status=404)

        def do_POST(self) -> None:
            last_hit[0] = time.monotonic()
            if not is_authorized_ui_post(self.headers, csrf_token, bind_port):
                self._send_json({"ok": False, "error": "forbidden"}, status=403)
                return
            path = urllib.parse.urlparse(self.path).path
            try:
                body = self._read_body()
                if path == "/api/open":
                    view = sync_state()
                    cids = list(body.get("conversationIds") or [])
                    items = resolve_conversation_tokens(view, cids)
                    res = dispatch_to_cursor(
                        items=items,
                        windows=view.get("bridgeWindows") or [],
                        force=bool(body.get("force", False)),
                        target_window_id=body.get("targetWindowId"),
                        stagger_ms=int(body.get("staggerMs") or 350),
                    )
                    self._send_json(res)
                    return
                if path == "/api/snapshot":
                    view = sync_state(force_snapshot=True)
                    set_name = (body.get("name") or "").strip()
                    if set_name:
                        cids = [it["id"] for it in view.get("live") or []]
                        view = save_named_set(set_name, cids)
                    self._send_json({"ok": True, "state": view})
                    return
                if path == "/api/sets/save":
                    view = save_named_set(
                        str(body.get("name") or ""),
                        list(body.get("conversationIds") or []),
                        str(body.get("description") or ""),
                    )
                    self._send_json({"ok": True, "state": view})
                    return
                if path == "/api/sets/delete":
                    view = delete_named_set(str(body.get("name") or ""))
                    self._send_json({"ok": True, "state": view})
                    return
                if path == "/api/sessions/delete":
                    view = delete_cursor_session(str(body.get("sessionId") or ""))
                    self._send_json({"ok": True, "state": view})
                    return
                self._send_json({"error": "not found"}, status=404)
            except Exception as exc:
                self._send_json({"ok": False, "errors": [str(exc)]}, status=500)

    server = ThreadingHTTPServer(("127.0.0.1", bind_port), Handler)
    UI_STATE_FILE.write_text(
        json.dumps({"pid": os.getpid(), "port": bind_port, "startedAt": now_iso()}),
        encoding="utf-8",
    )

    def _watchdog() -> None:
        while True:
            time.sleep(30)
            if (time.monotonic() - last_hit[0]) > (idle_timeout_min * 60):
                server.shutdown()
                return

    if idle_timeout_min > 0:
        t = threading.Thread(target=_watchdog, daemon=True)
        t.start()

    try:
        server.serve_forever()
    finally:
        server.server_close()


def request_cursor_start_ui(port: int = 0) -> dict[str, Any] | None:
    """Ask the running Cursor extension to host the UI server so it outlives agent tool commands."""
    windows = read_bridge_windows()
    if not windows:
        return None
    win = windows[0]
    ensure_dirs()
    req_id = f"req-{int(time.time() * 1000)}-{uuid.uuid4().hex[:8]}"
    req_payload = {
        "requestId": req_id,
        "action": "startUi",
        "port": int(port or 0),
        "createdAt": now_iso(),
        "targetWindowId": win.get("windowId"),
    }
    req_tmp = REQUESTS_DIR / f"{req_id}.tmp"
    req_final = REQUESTS_DIR / f"{req_id}.json"
    resp_path = RESPONSES_DIR / f"{req_id}.json"

    req_tmp.write_text(json.dumps(req_payload, indent=2), encoding="utf-8")
    os.replace(req_tmp, req_final)

    deadline = time.monotonic() + 8.0
    while time.monotonic() < deadline:
        if resp_path.exists():
            try:
                data = json.loads(resp_path.read_text(encoding="utf-8"))
                try:
                    resp_path.unlink(missing_ok=True)
                except OSError:
                    pass
                if data.get("ok") and data.get("url"):
                    return {
                        "ok": True,
                        "url": data["url"],
                        "reused": bool(data.get("reused")),
                        "hostedBy": "cursor",
                    }
                return None
            except Exception:
                pass
        time.sleep(0.12)
    try:
        req_final.unlink(missing_ok=True)
    except OSError:
        pass
    return None


def _open_url(url: str) -> None:
    try:
        if os.name == "nt":
            os.startfile(url)
        else:
            webbrowser.open(url)
    except Exception:
        pass


def launch_ui_detached(port: int = 0, open_browser: bool = True) -> dict[str, Any]:
    existing_url = check_existing_ui_server()
    if existing_url:
        if open_browser:
            _open_url(existing_url)
        return {"ok": True, "url": existing_url, "reused": True}

    # Prefer hosting via Cursor bridge extension so the server survives AGY tool job teardown
    via_cursor = request_cursor_start_ui(port=port)
    if via_cursor and via_cursor.get("ok") and via_cursor.get("url"):
        if open_browser:
            _open_url(via_cursor["url"])
        return via_cursor

    ensure_dirs()
    cmd = [sys.executable, str(Path(__file__).resolve()), "ui-serve"]
    if port:
        cmd.extend(["--port", str(port)])

    env = os.environ.copy()
    env["PYTHONUTF8"] = "1"
    popen_kwargs: dict[str, Any] = {
        "stdin": subprocess.DEVNULL,
        "env": env,
        "close_fds": True,
    }
    if os.name == "nt":
        popen_kwargs["creationflags"] = (
            subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
        )
    else:
        popen_kwargs["start_new_session"] = True

    with open(UI_LOG_FILE, "ab") as log_f:
        subprocess.Popen(cmd, stdout=log_f, stderr=log_f, **popen_kwargs)

    deadline = time.monotonic() + 6.0
    url = None
    while time.monotonic() < deadline:
        url = check_existing_ui_server()
        if url:
            break
        time.sleep(0.15)

    if not url:
        return {"ok": False, "error": "UI server did not start in time."}

    if open_browser:
        _open_url(url)
    return {"ok": True, "url": url, "reused": False, "hostedBy": "local"}


# ---------------------------------------------------------------------------
# CLI Presentation Helpers
# ---------------------------------------------------------------------------

def print_status(view: dict[str, Any]) -> None:
    wins = view.get("bridgeWindows") or []
    if wins:
        win_desc = ", ".join(
            workspace_short_name((w.get("workspaceFolders") or [""])[0]) for w in wins
        )
        print(f"Cursor bridge: CONNECTED ({len(wins)} window(s): {win_desc})")
    else:
        print("Cursor bridge: NOT CONNECTED (run 'Developer: Reload Window' once in Cursor)")

    live = view.get("live") or []
    print(f"\nLive AGY sessions ({len(live)}):")
    if not live:
        print("  (none)")
    for i, it in enumerate(live, start=1):
        tag = " [THIS]" if it["isSelf"] else ""
        print(f"  {i}. {it['title']}  ({it['workspaceName']}, {it['shortId']}){tag}")

    sessions = view.get("cursorSessions") or []
    print(f"\nRecorded Cursor sessions ({len(sessions)}):")
    if not sessions:
        print("  (none yet)")
    for s in sessions[:6]:
        cur_tag = " [CURRENT CURSOR]" if s["isCurrentCursor"] else " [PREVIOUS]"
        print(
            f"  Session #{s['index']} - {s['label']}{cur_tag} "
            f"({s['totalCount']} tabs: {s['liveCount']} live, {s['reloadableCount']} ready)"
        )
        for j, it in enumerate(s["items"], start=1):
            st = "LIVE" if it["isLive"] else "READY"
            print(f"    {j}. [{st}] {it['title']} ({it['workspaceName']}, {it['shortId']})")

    sets = view.get("savedSets") or []
    if sets:
        print(f"\nSaved sets ({len(sets)}):")
        for st in sets:
            print(
                f"  - {st['name']}: {st['totalCount']} tabs "
                f"({st['liveCount']} live, {st['reloadableCount']} ready)"
            )


def cmd_doctor(args: argparse.Namespace) -> int:
    view = sync_state()
    ext_dir = HOME / ".cursor" / "extensions"
    ext_installed = (
        any(ext_dir.glob("*.agy-session-bridge*"))
        if ext_dir.exists()
        else False
    )
    plugin_candidates = [
        HOME / ".gemini" / "config" / "plugins" / "termtime",
        HOME / ".gemini" / "config" / "plugins" / "agy-sessions",
        Path(__file__).resolve().parent.parent,
    ]
    plugin_dir = next(
        (p for p in plugin_candidates if (p / "plugin.json").exists()),
        plugin_candidates[0],
    )
    report = {
        "python": sys.executable,
        "agyExe": str(AGY_EXE),
        "agyExeExists": AGY_EXE.exists() or bool(shutil.which("agy")),
        "summariesDbExists": SUMMARIES_DB.exists(),
        "pluginDir": str(plugin_dir),
        "pluginInstalled": (plugin_dir / "plugin.json").exists(),
        "hooksInstalled": (plugin_dir / "hooks.json").exists(),
        "skillInstalled": (plugin_dir / "skills" / "termtime" / "SKILL.md").exists(),
        "cursorExtensionInstalled": ext_installed,
        "bridgeConnected": view["bridgeConnected"],
        "bridgeWindows": len(view["bridgeWindows"]),
        "liveAgySessions": view["liveCount"],
        "recordedCursorSessions": len(view["cursorSessions"]),
        "savedSets": len(view["savedSets"]),
    }
    if args.json:
        print(json.dumps(report, indent=2))
    else:
        for k, v in report.items():
            print(f"{k}: {v}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="agy-sessions",
        description="Track and reload parallel AGY sessions inside Cursor integrated terminals.",
    )
    sub = p.add_subparsers(dest="cmd")

    p_sync = sub.add_parser("sync", help="Scan active AGY sessions and update per-Cursor-session history")
    p_sync.add_argument("--quiet", action="store_true")
    p_sync.add_argument("--json", action="store_true")
    p_sync.add_argument("--full", action="store_true",
                        help="Also query the slow agy CLI list and ConversationService RPC")
    p_sync.add_argument("--promote", action="store_true",
                        help="Upsert crash-recovery auto profiles (auto-latest / daily / per-workspace)")

    p_status = sub.add_parser("status", help="Show live sessions, Cursor session history, and saved sets")
    p_status.add_argument("--json", action="store_true")

    p_snap = sub.add_parser("snapshot", help="Capture current live sessions into this Cursor session (and optional named set)")
    p_snap.add_argument("--name", help="Also save as a named reusable set")
    p_snap.add_argument("--exclude-self", action="store_true", help="Exclude the calling AGY conversation")
    p_snap.add_argument("--json", action="store_true")

    p_reload = sub.add_parser("reload", help="Reload sessions into Cursor terminals (all at once or selectively)")
    p_reload.add_argument("target", nargs="?", default="last", help="Session #index, 'last', saved set name, or title/ID")
    p_reload.add_argument("--pick", help="1-based indices within target (e.g. 1,2,4 or 1-3)")
    p_reload.add_argument("--match", help="Comma-separated title substrings or ID prefixes")
    p_reload.add_argument("--workspace", help="Prefer sessions matching this workspace path")
    p_reload.add_argument("--window", help="Target specific Cursor windowId")
    p_reload.add_argument("--stagger", type=int, default=350, help="Delay in ms between terminal launches")
    p_reload.add_argument("--force", action="store_true", help="Reopen even if conversation is already active")
    p_reload.add_argument("--dry-run", action="store_true", help="Show what would be launched without opening terminals")
    p_reload.add_argument("--json", action="store_true")

    p_open = sub.add_parser("open", help="Open one or more specific AGY conversations by title or ID")
    p_open.add_argument("targets", nargs="+", help="Conversation IDs, short prefixes, or title substrings")
    p_open.add_argument("--window", help="Target specific Cursor windowId")
    p_open.add_argument("--stagger", type=int, default=350)
    p_open.add_argument("--force", action="store_true")
    p_open.add_argument("--dry-run", action="store_true")
    p_open.add_argument("--json", action="store_true")

    p_sets = sub.add_parser("sets", help="Manage named reusable session sets")
    sets_sub = p_sets.add_subparsers(dest="sets_cmd")
    p_sets_list = sets_sub.add_parser("list")
    p_sets_list.add_argument("--json", action="store_true")
    p_sets_save = sets_sub.add_parser("save")
    p_sets_save.add_argument("name")
    p_sets_save.add_argument("targets", nargs="*", help="Conversation IDs/titles (defaults to all currently live)")
    p_sets_save.add_argument("--exclude-self", action="store_true")
    p_sets_save.add_argument("--json", action="store_true")
    p_sets_del = sets_sub.add_parser("delete")
    p_sets_del.add_argument("name")
    p_sets_del.add_argument("--json", action="store_true")

    p_reboot = sub.add_parser("reboot", help="Reopen the last-known-good desk after a crash (auto-latest, daily, previous session)")
    p_reboot.add_argument("--dry-run", action="store_true", help="Show what would be launched without opening terminals")
    p_reboot.add_argument("--json", action="store_true")

    p_brief = sub.add_parser("brief", help="Show what a crash-recovery profile contains (tabs, workspaces, children)")
    p_brief.add_argument("target", nargs="?", default=None, help="Saved set name or session #index (default: best reboot profile)")
    p_brief.add_argument("--json", action="store_true")

    p_children = sub.add_parser("children", help="List subagent/child sessions under a top-level conversation")
    p_children.add_argument("target", help="Conversation title, ID, or ID prefix")
    p_children.add_argument("--json", action="store_true")

    p_recent = sub.add_parser("recent", help="List recent top-level AGY conversations")
    p_recent.add_argument("--limit", type=int, default=20)
    p_recent.add_argument("--search", default="")
    p_recent.add_argument("--json", action="store_true")

    p_ui = sub.add_parser("ui", help="Launch the interactive browser session launcher")
    p_ui.add_argument("--port", type=int, default=0)
    p_ui.add_argument("--no-browser", action="store_true")
    p_ui.add_argument("--json", action="store_true")

    p_uiserve = sub.add_parser("ui-serve", help=argparse.SUPPRESS)
    p_uiserve.add_argument("--port", type=int, default=0)

    p_doc = sub.add_parser("doctor", help="Check installation and Cursor bridge health")
    p_doc.add_argument("--json", action="store_true")

    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    cmd = args.cmd or "status"

    if cmd == "sync":
        view = sync_state(full=args.full, promote=args.promote)
        if args.json:
            print(json.dumps(view, indent=2, ensure_ascii=False))
        elif not args.quiet:
            print(
                f"Synced: {view['liveCount']} live, {len(view['cursorSessions'])} session(s), "
                f"bridge={'connected' if view['bridgeConnected'] else 'waiting'}"
            )
        return 0

    if cmd == "status":
        view = sync_state()
        if getattr(args, "json", False):
            print(json.dumps(view, indent=2, ensure_ascii=False))
        else:
            print_status(view)
        return 0

    if cmd == "snapshot":
        exclude = set()
        if args.exclude_self:
            cid = os.environ.get("ANTIGRAVITY_CONVERSATION_ID", "").strip()
            if cid:
                exclude.add(cid)
        view = sync_state(force_snapshot=True, exclude_ids=exclude)
        if args.name:
            live_ids = [it["id"] for it in view["live"] if it["id"] not in exclude]
            view = save_named_set(args.name, live_ids)
        if args.json:
            print(json.dumps(view, indent=2, ensure_ascii=False))
        else:
            msg = f"Snapshotted {view['liveCount']} live session(s) for current Cursor session."
            if args.name:
                msg += f" Saved set '{args.name}'."
            print(msg)
        return 0

    if cmd == "reload":
        view = sync_state()
        label, items = resolve_reload_items(
            view,
            target=args.target,
            pick=args.pick,
            match=args.match,
            workspace_filter=args.workspace,
        )
        if not items:
            out = {"ok": False, "errors": [f"No sessions matched target '{args.target}'."]}
            print(json.dumps(out, indent=2) if args.json else out["errors"][0])
            return 1
        res = dispatch_to_cursor(
            items=items,
            windows=view.get("bridgeWindows") or [],
            force=args.force,
            dry_run=args.dry_run,
            stagger_ms=args.stagger,
            target_window_id=args.window,
            target_workspace=args.workspace,
        )
        res["source"] = label
        if args.json:
            print(json.dumps(res, indent=2, ensure_ascii=False))
        else:
            print(f"Source: {label}")
            if args.dry_run:
                for p_it in res.get("planned") or []:
                    print(f"  [WOULD OPEN] {p_it['tabName']} -> {p_it['command']} (cwd: {p_it['cwd']})")
            else:
                for o_it in res.get("opened") or []:
                    print(f"  [OPENED] {o_it.get('tabName') or o_it.get('title')}")
            for s_it in res.get("skipped") or []:
                print(f"  [SKIPPED] {s_it.get('title')} ({s_it.get('reason')})")
            for err in res.get("errors") or []:
                print(f"  [ERROR] {err}")
            if res.get("fallbackCommands"):
                print("\nFallback commands (run in separate Cursor terminals):")
                for fb in res["fallbackCommands"]:
                    print(f"  # {fb['title']} ({fb['cwd']})")
                    print(f"  {fb['command']}")
        return 0 if res.get("ok") else 1

    if cmd == "open":
        view = sync_state()
        items = resolve_conversation_tokens(view, args.targets)
        if not items:
            out = {"ok": False, "errors": [f"No conversations matched: {', '.join(args.targets)}"]}
            print(json.dumps(out, indent=2) if args.json else out["errors"][0])
            return 1
        res = dispatch_to_cursor(
            items=items,
            windows=view.get("bridgeWindows") or [],
            force=args.force,
            dry_run=args.dry_run,
            stagger_ms=args.stagger,
            target_window_id=args.window,
        )
        if args.json:
            print(json.dumps(res, indent=2, ensure_ascii=False))
        else:
            if args.dry_run:
                for p_it in res.get("planned") or []:
                    print(f"  [WOULD OPEN] {p_it['tabName']} -> {p_it['command']}")
            else:
                for o_it in res.get("opened") or []:
                    print(f"  [OPENED] {o_it.get('tabName') or o_it.get('title')}")
            for s_it in res.get("skipped") or []:
                print(f"  [SKIPPED] {s_it.get('title')} ({s_it.get('reason')})")
            for err in res.get("errors") or []:
                print(f"  [ERROR] {err}")
        return 0 if res.get("ok") else 1

    if cmd == "sets":
        sc = args.sets_cmd or "list"
        view = sync_state()
        if sc == "list":
            if getattr(args, "json", False):
                print(json.dumps(view["savedSets"], indent=2, ensure_ascii=False))
            else:
                if not view["savedSets"]:
                    print("No saved sets.")
                for st in view["savedSets"]:
                    auto_tag = " [AUTO]" if st.get("auto") else ""
                    print(f"{st['name']}{auto_tag} ({st['totalCount']} tabs: {st['liveCount']} live, {st['reloadableCount']} ready)")
                    for i, it in enumerate(st["items"], start=1):
                        print(f"  {i}. [{'LIVE' if it['isLive'] else 'READY'}] {it['title']} ({it['shortId']})")
            return 0
        if sc == "save":
            if args.targets:
                matched = resolve_conversation_tokens(view, args.targets)
                cids = [m["id"] for m in matched]
            else:
                calling = os.environ.get("ANTIGRAVITY_CONVERSATION_ID", "").strip() if args.exclude_self else ""
                cids = [it["id"] for it in view["live"] if it["id"] != calling]
            if not cids:
                print("No conversations to save.")
                return 1
            new_view = save_named_set(args.name, cids)
            if args.json:
                print(json.dumps(new_view["savedSets"], indent=2, ensure_ascii=False))
            else:
                print(f"Saved set '{args.name}' with {len(cids)} session(s).")
            return 0
        if sc == "delete":
            new_view = delete_named_set(args.name)
            if args.json:
                print(json.dumps(new_view["savedSets"], indent=2, ensure_ascii=False))
            else:
                print(f"Deleted set '{args.name}'.")
            return 0
        return 0

    if cmd == "reboot":
        view = sync_state()
        prof = select_reboot_profile(view)
        if prof is None or not prof.get("items"):
            out = {"ok": False, "profileName": "", "profileKind": "none",
                   "errors": ["No crash-recovery profile found (no auto sets or recorded sessions)."]}
            print(json.dumps(out, indent=2) if args.json else out["errors"][0])
            return 1
        # Never force: live tabs stay untouched, only missing ones reopen.
        res = dispatch_to_cursor(
            items=prof["items"],
            windows=view.get("bridgeWindows") or [],
            force=False,
            dry_run=args.dry_run,
        )
        res["profileName"] = prof["profileName"]
        res["profileKind"] = prof["profileKind"]
        res["source"] = prof["sourceLabel"]
        if args.json:
            print(json.dumps(res, indent=2, ensure_ascii=False))
        else:
            print(f"Reboot profile: {prof['sourceLabel']} [{prof['profileKind']}]")
            if args.dry_run:
                for p_it in res.get("planned") or []:
                    print(f"  [WOULD OPEN] {p_it['tabName']} -> {p_it['command']} (cwd: {p_it['cwd']})")
            else:
                for o_it in res.get("opened") or []:
                    print(f"  [OPENED] {o_it.get('tabName') or o_it.get('title')}")
            for s_it in res.get("skipped") or []:
                print(f"  [SKIPPED] {s_it.get('title')} ({s_it.get('reason')})")
            for err in res.get("errors") or []:
                print(f"  [ERROR] {err}")
            if res.get("fallbackCommands"):
                print("\nFallback commands (run in separate Cursor terminals):")
                for fb in res["fallbackCommands"]:
                    print(f"  # {fb['title']} ({fb['cwd']})")
                    print(f"  {fb['command']}")
        return 0 if res.get("ok") else 1

    if cmd == "brief":
        view = sync_state()
        prof = resolve_brief_profile(view, args.target)
        if prof is None or not prof.get("items"):
            if args.target:
                msg = f"No crash-recovery profile matched '{args.target}'."
            else:
                msg = "No crash-recovery profile found (no auto sets or recorded sessions)."
            out = {"ok": False, "errors": [msg]}
            print(json.dumps(out, indent=2) if args.json else msg)
            return 1
        tabs = build_brief_tabs(prof["items"])
        payload = {
            "ok": True,
            "profileName": prof["profileName"],
            "profileKind": prof["profileKind"],
            "source": prof["sourceLabel"],
            "tabCount": len(tabs),
            "tabs": tabs,
        }
        if args.json:
            print(json.dumps(payload, indent=2, ensure_ascii=False))
        else:
            print_brief_text(payload)
        return 0

    if cmd == "children":
        view = sync_state()
        matched = resolve_conversation_tokens(view, [args.target])
        if not matched:
            msg = f"No conversation matched '{args.target}'."
            out = {"ok": False, "errors": [msg]}
            print(json.dumps(out, indent=2) if args.json else msg)
            return 1
        top = matched[0]
        kids = [dict(c) for c in (top.get("children") or [])]
        payload = {
            "ok": True,
            "id": top["id"],
            "shortId": top.get("shortId") or top["id"][:8],
            "title": top.get("title") or "",
            "childCount": len(kids),
            "children": kids,
        }
        if args.json:
            print(json.dumps(payload, indent=2, ensure_ascii=False))
        else:
            print_children_text(top, kids)
        return 0

    if cmd == "recent":
        view = sync_state()
        items = view["recent"]
        q = (args.search or "").strip().lower()
        if q:
            items = [
                it
                for it in items
                if q in it["title"].lower() or q in it["workspaceName"].lower() or it["id"].lower().startswith(q)
            ]
        items = items[: max(1, args.limit)]
        if args.json:
            print(json.dumps(items, indent=2, ensure_ascii=False))
        else:
            for i, it in enumerate(items, start=1):
                st = "LIVE" if it["isLive"] else "IDLE"
                print(f"  {i}. [{st}] {it['title']} ({it['workspaceName']}, {it['shortId']}, {it['modifiedLocal']})")
        return 0

    if cmd == "ui":
        res = launch_ui_detached(port=args.port, open_browser=not args.no_browser)
        if args.json:
            print(json.dumps(res, indent=2))
        else:
            if res.get("ok"):
                print(f"AGY Session Launcher running at {res['url']}")
            else:
                print(f"Error: {res.get('error')}")
        return 0 if res.get("ok") else 1

    if cmd == "ui-serve":
        serve_ui_blocking(port=args.port)
        return 0

    if cmd == "doctor":
        return cmd_doctor(args)

    parser.print_help()
    return 0


if __name__ == "__main__":
    sys.exit(main())
