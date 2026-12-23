# Termtime

Track, snapshot, and reload parallel Antigravity CLI (`agy`) sessions inside Cursor integrated terminals. Knows what was open per Cursor window run and per saved set, detects resumed tabs even while idle at the prompt, maintains crash-recovery auto profiles (`auto-latest`, daily `auto-YYYY-MM-DD`, and per-workspace `auto-ws-<name>`), and restores your desk from chat (`/termtime`), the Cursor status bar or Command Palette, the standalone CLI (`termtime` / `agy-sessions`), or a local browser launcher.

## Requirements

- **Antigravity CLI (`agy`)** and **Cursor** (Windows, macOS, or Linux)
- **Python 3.10+** (stdlib only, zero third-party packages)
- **Node.js** on `PATH` (for the portable lifecycle hook runner)

## Install

### One-command setup (recommended for AGY + Cursor)

Clone or download this plugin directory, then run:

```bash
python plugins/termtime/scripts/install.py
```

On macOS or Linux, use `python3` if `python` is not aliased. The installer:

1. Copies the native AGY plugin into `~/.gemini/config/plugins/termtime` (`plugin.json`, `hooks.json`, `skills/termtime/SKILL.md`, and `scripts/`).
2. Builds the zero-dependency Cursor extension VSIX (`earlyprototype.agy-session-bridge`) in a temporary directory and installs it via `cursor --install-extension`.
3. Writes portable `termtime` and `agy-sessions` CLI shims on your user bin path.

After installation, run **Developer: Reload Window** once in Cursor so the **AGY Sessions** status bar item and bridge activate.

Options for `install.py`:

- `--dry-run`: preview actions without modifying files.
- `--skip-plugin` / `--skip-cursor` / `--skip-shim`: run a subset of steps.
- `--plugin-dir <path>` / `--bin-dir <path>`: override target paths.

### Marketplace install

To register the plugin through the marketplace catalog:

```bash
/plugin marketplace add earlyprototype/early-prototype
/plugin install termtime@early-prototype
```

Then run `scripts/install.py --skip-plugin` (or build `cursor-extension/build_vsix.py` and install the VSIX in Cursor) to enable the Cursor terminal bridge and CLI shims.

## Use

### In any AGY chat

Invoke `/termtime` to inspect live tabs, previous Cursor sessions, and saved sets, then reply with `all`, `reboot`, a saved set name, numbers or title substrings, or `ui`.

### In Cursor

Click **AGY Sessions** in the bottom-right status bar, or open the Command Palette and search `AGY Sessions:` for:

- `Reload Previous Session (All)`
- `Reload Last Known Good (auto-latest)`
- `Show Crash Brief`
- `Pick Sessions to Reload...`
- `Load Saved Set...`
- `Snapshot Current Open Sessions`
- `Save Open Sessions as Named Set...`
- `Open Browser Launcher`

### From a terminal

| Command | Effect |
|---|---|
| `termtime status` | Sync live state and list live tabs, Cursor sessions, and saved sets |
| `termtime reboot [--dry-run]` | Reopen the last-known-good desk (`auto-latest`, newest daily, or prior session) |
| `termtime brief [target]` | Show tabs, workspaces, summaries, and subagent manifests in a recovery profile |
| `termtime reload [target] [--pick ...] [--match ...]` | Reload a previous session or saved set (all at once or selectively) |
| `termtime open <title-or-id...>` | Open specific older conversations into Cursor terminals |
| `termtime snapshot [--name <set>]` | Capture live tabs (and optionally save a named set) |
| `termtime sets list \| save <name> \| delete <name>` | Manage named reusable sets |
| `termtime children <title-or-id>` | Inspect subagent/child conversations nested under one top-level tab |
| `termtime ui` | Open the interactive click-to-load browser launcher |
| `termtime doctor` | Check Python, `agy`, hooks, plugin, and Cursor bridge health |

`agy-sessions` works identically as an alias for `termtime`.

## How state and crash recovery work

- Runtime state lives in `~/.gemini/agy-sessions/` (override with `AGY_SESSIONS_STATE_DIR`). Every save rotates `state.prev.json` plus 7 daily backups (`state.YYYYMMDD.json`) and automatically recovers if `state.json` is corrupt.
- Fast sync reads `conversation_summaries.db`, inspects live `agy --resume <id>` process command lines (Win32 PEB on Windows, `/proc` or `ps` on Linux/macOS), and checks OS-held `presence/*.lock` files so idle resumed tabs stay tracked before you send a message.
- Subagents/children stay in a separate `children` manifest and are never launched as top-level terminals.
- The Cursor extension is event-driven (no periodic polling): terminal open/close events schedule a 120-second stability checkpoint (`sync --promote`) that updates `auto-latest` (only for desks with 2+ live terminal-backed tabs), daily `auto-YYYY-MM-DD` (newest 14 kept), and per-workspace `auto-ws-<name>`.

MIT, as the marketplace.
