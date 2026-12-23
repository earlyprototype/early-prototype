---
name: termtime
description: >-
  Track and reload parallel AGY CLI sessions directly in Cursor integrated
  terminals. Knows what was open per Cursor session and per saved set, and can
  reload everything in one go or open individual sessions on demand (via chat
  commands or the interactive browser launcher). Use when the user invokes
  /termtime or asks to reload sessions, check what AGY sessions were open,
  snapshot open tabs, save a session set, or open the session launcher.
---

# Termtime (AGY Sessions for Cursor)

Manage and reload parallel AGY CLI sessions inside Cursor integrated terminals
from any single AGY instance.

## Quick Commands (`termtime` / `agy-sessions`)

All commands run cross-platform via `termtime` (or its `agy-sessions` alias,
installed by `scripts/install.py`):

- `termtime status --json`: syncs live state (including idle `agy --resume`
  tabs and presence-locked conversations) and returns Cursor bridge status,
  currently live tabs, recorded Cursor sessions (newest first), saved sets, and
  recent conversations.
- `termtime reload`: reloads all not-yet-live tabs from the most recent
  previous Cursor session (or current session if tabs closed).
- `termtime reload <target>`: reloads a specific Cursor session (`1`, `s1`,
  `2`), saved set name (e.g. `daily`), or comma-separated titles/IDs.
  - `--pick 1,3,5` or `--pick 1-3`: reload only those 1-based items from the
    target session/set.
  - `--match "POTTER,CHAMP"`: reload items matching title substrings or ID
    prefixes.
  - `--dry-run`: preview what would open without spawning terminals.
  - `--force`: reopen even if already active.
- `termtime open <title-or-id...>`: open one or more specific AGY conversations
  (including older idle ones) straight into Cursor terminals.
- `termtime snapshot [--name <set>]`: capture currently live AGY tabs into the
  active Cursor session (and optionally save as a named set).
- `termtime sets list` / `sets save <name> [targets...]` / `sets delete <name>`:
  manage named reusable session groups.
- `termtime ui`: start/reuse the local interactive browser launcher and open it
  automatically in the default browser for checkbox selection and one-click
  loading. (If `termtime ui --json` reports `"hostedBy": "local"`, run
  `termtime ui-serve` as a daemon and then `termtime ui` so the server stays
  alive after the tool command returns.)
- `termtime doctor`: check plugin, hooks, and Cursor bridge status.
- `termtime sync [--full] [--promote]`: rescan live state. Sync is event-driven
  (hooks + Cursor terminal events); there is no periodic poll. `--full` also
  runs the slow `agy conversations list` and ConversationService RPC
  enrichment. `--promote` checkpoints the current stable desk into the auto
  profiles below (the Cursor extension does this automatically 120s after the
  last terminal open/close).
- `termtime reboot [--dry-run]`: reopen the last-known-good desk after a crash
  or restart. Prefers `auto-latest`, then the newest daily `auto-YYYY-MM-DD`
  set, then the most recent previous Cursor session. Never force-duplicates
  already-live tabs.
- `termtime brief [target]`: show what a crash-recovery profile holds (per-tab
  title, workspace, last-modified, summary, and frozen subagent/child
  manifests). Bare `brief` uses the same best-profile selection as `reboot`.
  Append `--json` for the machine-readable payload.
- `termtime children <title-or-id>`: list subagent/child sessions nested under
  one top-level conversation (agent name, depth, step count, status).

## Crash Recovery & Auto Profiles

After a crash or reboot, the desk self-describes without guesswork:

- `auto-latest`: last stable desk with 2+ terminal-backed tabs. Never
  overwritten by a post-crash 0/1-tab window.
- `auto-YYYY-MM-DD`: daily checkpoint of the stable desk (newest 14 kept,
  manual sets untouched).
- `auto-ws-<name>`: per-workspace last-known-good tab groups.
- `sets list` marks these with `[AUTO]`; `sets list --json` exposes the `auto`
  flag. Each auto set also freezes a `children` snapshot so `brief` can report
  subagents that were running at checkpoint time.
- `state.json` is crash-safe: every save rotates `state.prev.json` plus a
  `state.YYYYMMDD.json` daily backup (newest 7 kept), and a corrupt `state.json`
  falls back to `state.prev.json`, then the newest daily.
- Children/subagents are never top-level tabs: they live only in the `children`
  manifest, are purged from `conversations` and session id lists on sync, and
  `reload`/`open`/`reboot` never launch them as terminals.

Listen for crash-recovery phrasing and map it directly:

- "reboot my sessions" / "restore my desk" / "reload last known good": run
  `termtime reboot` (or `--dry-run` first to preview).
- "what was I working on before the crash" / "show me the crash brief": run
  `termtime brief`.
- "what subagents were running under X": run `termtime children X`.

## Operator Workflow

1. **Inspect first**: Unless the user already gave an explicit action like
   "open the UI" or "reload all", run `termtime status --json` (falling back to
   `agy-sessions status --json` if only the legacy alias is on PATH).
2. **Present concisely**:
   - State whether the Cursor bridge is connected. If not connected, tell the
     user to run `Developer: Reload Window` once in Cursor.
   - Show the relevant Cursor session(s) and any saved sets as a clean numbered
     list with `[LIVE]` vs `[READY]` status and workspace short names (avoid
     dumping full paths or full UUIDs unless asked).
   - Offer the next step briefly: reply with `all`, `reboot`, pick
     numbers/titles (e.g. `1, 3` or `POTTER`), save a named set, or say `ui`
     for the click-to-load browser launcher.
3. **Act directly when intent is clear**:
   - "reload all" / `/termtime all`: run `termtime reload`
   - "load POTTER and CHAMP" / "load 1, 2, 4": run `termtime reload --match ...`
     or `--pick ...` or `termtime open ...`
   - "open launcher" / "ui" / "dashboard": run `termtime ui`
   - "save as daily": run `termtime sets save daily`
   - "reboot my sessions" / "restore my desk": run `termtime reboot`
     (`--dry-run` first if the user wants a preview)
   - "what was I working on before the crash": run `termtime brief`
4. **Never duplicate live tabs** unless the user explicitly asks to force-reopen
   an active conversation.
