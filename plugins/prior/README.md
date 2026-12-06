# prior

A read-only MCP reader for local agent session history. It exposes 3 tools:
`list_sessions` finds sessions by recency, `get_session` reads their turns or
summarizes their arcs, and `search_sessions` finds messages. Every query reads
the configured session stores on demand and returns text with credentials
masked. The server never writes to your session stores.

This marketplace wrapper supports **Claude Code**. Antigravity, Cursor, and
Codex use the [manual MCP routes](#manual-mcp-setup) below; their plugin
loaders are not claimed to support this Claude-specific manifest.

## Requirements

- [uv/uvx](https://docs.astral.sh/uv/getting-started/installation/) and Git on the
  MCP host process's `PATH`. On Windows the official uv installation command is:

  ```powershell
  powershell -ExecutionPolicy ByPass -c "irm https://astral.sh/uv/install.ps1 | iex"
  ```

- Python **3.11 or newer**, available locally or downloadable by uv. The pinned
  upstream release declares `requires-python >= 3.11`, so the 3.10 floor used by
  some other plugins in this marketplace does not apply here. A separate prior
  installation is unnecessary: uvx builds an isolated environment.
- First launch needs network access for source, dependencies, and possibly
  Python. Later launches use caches where available; offline startup is not
  guaranteed.
- Read access to the private `earlyprototype/prior-mcp` repository through
  ambient git authentication (a credential helper, cached login, or an
  `insteadOf` URL rewrite holding a token). Without access, source
  resolution fails before the server starts.
- At least one supported session store on the machine. A missing source simply
  contributes no sessions.

Restart the host after changing `PATH`. If a Windows GUI cannot find `uvx`, use
its full `uvx.exe` path in a manual MCP configuration.

## Install in Claude Code

With the [requirements](#requirements) installed, use one command in an
interactive Claude Code **2.1.275+** session:

```text
/plugin install prior --marketplace earlyprototype/early-prototype
```

Accept the normal marketplace confirmation and complete installation in the
plugin panel. For older Claude versions, use the two-step fallback:

```text
/plugin marketplace add earlyprototype/early-prototype
/plugin install prior@early-prototype
```

Complete installation in the plugin panel. Prior supplies MCP tools, with no
skills or slash commands. Ask the assistant to call the tools by name.

## Supported session sources

| Source | Store location | Session prefix |
| --- | --- | --- |
| Cursor | `Cursor/User/globalStorage/state.vscdb` under the platform application configuration directory | `cursor:` |
| Codex | `sessions` and `archived_sessions` under `$CODEX_HOME` (default `~/.codex`) | `codex:` |
| Antigravity | `transcript.jsonl` files under `~/.gemini/antigravity-cli/brain`, one directory per conversation | `antigravity:` |
| Muse Code | `session.jsonl` files under `~/.local/share/muse/sessions`, in year, month, and day directories | `muse:` |

The pinned reader also sees Claude Code transcripts under `~/.claude/projects`
and `~/.claude/sessions` when that directory exists. Copy the full `session_id`
from a list or search result, including its prefix, when calling `get_session`.

List and default search return the newest results first. List, search, and
timeline pages accept `offset`; pass the returned `next_offset` to the same
call until it is `null`. The default page sizes are 20 sessions, 10 hits, and
100 turns. The maximum is 200 for each tool.

## Privacy and redaction

Prior masks credentials before matching search text or returning records.
Covered formats include common API keys, cloud access keys, Slack tokens,
bearer tokens, and credential assignments such as `SERVICE_API_KEY=...`.
Masked values appear as `[REDACTED]`. The `raw` record format applies the same
credential rules as the timeline.

Redaction covers credentials, not confidentiality. Returned records can still
contain private conversation text, file paths, and attachments. Treat tool
results as private material and do not paste them into public places.

The reader opens the Cursor database read-only and never modifies a source.
You can add local regular expressions for other secret formats with
`redaction_patterns` in `prior.toml` (see below), and you can disable a source
with an empty roots array or `cursor_db = ""`.

## First use

1. Confirm the Prior MCP server is connected. Ask for `list_sessions` to see
   recent sessions across all present sources.
2. Copy one full `session_id`, prefix included, and ask for
   `get_session(composer_id="<session_id>")` to read its turns in order.
3. Ask for `search_sessions(query="<term>")` to find messages. Add
   `ranking="hybrid"` to include stemmed matches alongside literal matches.

## Manual MCP setup

These routes configure the server directly, independently of marketplace plugin
installation. Session sources live in home directories rather than in one
project, so prefer a user-level configuration over a project-level one where
the host supports it. Merge each example into existing configuration,
preserving other servers.

Set `PRIOR_ANTIGRAVITY_DIR` or `PRIOR_MUSE_DIR` in the server environment only
to point at non-default Antigravity or Muse roots. The defaults in the table
above apply otherwise.

### Antigravity

In Antigravity, open MCP settings and add a stdio server with these values.
The same entry ships as `mcp_config.json` beside this guide:

```json
{
  "mcpServers": {
    "prior": {
      "command": "uvx",
      "args": [
        "--from",
        "git+https://github.com/earlyprototype/prior-mcp.git@e527e83199f18be234b0ac407d2eaa81d5961cbe",
        "prior-mcp"
      ]
    }
  }
}
```

### Cursor

Add the server to your Cursor MCP configuration (user level
`~/.cursor/mcp.json`, or a project `.cursor/mcp.json`):

```json
{
  "mcpServers": {
    "prior": {
      "type": "stdio",
      "command": "uvx",
      "args": [
        "--from",
        "git+https://github.com/earlyprototype/prior-mcp.git@e527e83199f18be234b0ac407d2eaa81d5961cbe",
        "prior-mcp"
      ]
    }
  }
}
```

Enable or restart the server in Cursor, then call `list_sessions` to confirm
it sees your stores. Claude's marketplace installation alone does not
configure Cursor.

### Codex

Merge into your user `~/.codex/config.toml`:

```toml
[mcp_servers.prior]
command = "uvx"
args = ["--from", "git+https://github.com/earlyprototype/prior-mcp.git@e527e83199f18be234b0ac407d2eaa81d5961cbe", "prior-mcp"]
```

See [Codex MCP configuration](https://learn.chatgpt.com/docs/extend/mcp?surface=cli).
Use `codex mcp list` and `/mcp` to inspect the server, then restart the session
and follow the first-use steps above. Project configuration must be trusted
according to the host's normal controls.

### Optional prior.toml

Run `prior-mcp --config path/to/prior.toml` to select a file, or place
`prior/prior.toml` under `%APPDATA%` on Windows,
`~/Library/Application Support` on macOS, or `$XDG_CONFIG_HOME` on Linux
(default `~/.config`). The file is optional. Source paths can start with `~`
or be relative to the configuration file:

```toml
cursor_db = "history/state.vscdb"
claude_roots = ["history/claude"]
codex_roots = ["history/codex"]
antigravity_roots = ["history/antigravity"]
muse_roots = ["history/muse-sessions"]
default_workspace_uri = "file:///work/demo"
max_response_bytes = 131072
redaction_patterns = ['internal-token-[A-Za-z0-9]+']
```

## Update and uninstall

Updating the upstream prior-mcp repository does **not** automatically update
this marketplace wrapper. It pins a tested source commit. The marketplace
workflow validates that pin; it does not advance it. Maintainers update and
test the pin and matching wrapper/catalog versions in a separate marketplace
change. Installed copies then need a marketplace/plugin update, or a manual MCP
source-pin update for Antigravity, Cursor, or Codex.

Run these in a terminal, then start a new Claude Code session:

```sh
claude plugin marketplace update early-prototype
claude plugin update prior@early-prototype
```

To uninstall, run `claude plugin uninstall prior@early-prototype`, adding
`--scope project` or `--scope local` if that is where you installed it. Your
session stores are untouched; the reader never writes to them. For manual
routes, remove only that host's Prior MCP registration.
See the [official Claude plugin commands](https://code.claude.com/docs/en/plugins/cli-reference).

## How it launches and is verified

Wrapper version **0.1.0** pins upstream source version **0.2.0** at
`e527e83199f18be234b0ac407d2eaa81d5961cbe`:

```sh
uvx --from git+https://github.com/earlyprototype/prior-mcp.git@e527e83199f18be234b0ac407d2eaa81d5961cbe prior-mcp
```

The manifest carries no environment variables and no credentials. Prior reads
the default session locations above; `prior.toml` or the documented
environment overrides relocate them.

The smoke workflow runs an offline gate on Ubuntu and Windows on every
change: manifest parity plus native Claude CLI steps that validate the local
marketplace and plugin, install directly from GitHub with one
`claude plugin install prior --marketplace <source>` command (CLI
**2.1.292+**), and inspect the enabled installed-plugin version. PR checks
select that PR's exact source revision; post-merge main pushes check the
canonical default-branch marketplace route. Those steps make no model calls
and supply no API keys or authentication bypass. A separate live job launches
the actual pinned command through native MCP on Ubuntu and Windows against
isolated temporary Cursor, Codex, Antigravity, and Muse fixture directories,
with environment overrides keeping real home directories untouched. It lists
sessions from all four sources, reads turns, searches messages, verifies
planted credentials are masked, and verifies fixture bytes are unchanged.
This test does not establish installed-IDE startup on a particular laptop.
Check the workflow result for runtime evidence; the presence of test code is
not a pass.

`earlyprototype/prior-mcp` is private, so the live check needs read access
to it. Local runs use ambient git authentication as listed under
[requirements](#requirements). In CI the live job runs only when maintainers
configure a `PRIOR_MCP_READ_TOKEN` repository secret holding a token with
read access to that repository; without the secret the job reports skipped
while the offline gate still runs. The smoke test fails clearly when the
upstream is unreadable rather than silently testing nothing.

Maintainers must update the source pin deliberately after testing, and bump the
wrapper's matching manifest/catalog versions when changing its launch. Wrapper
version and upstream source version are independent; no upstream release is
implied. The source pin does not lock transitive dependencies.
