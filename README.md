# early-prototype

A personal **plugin marketplace** for Claude Code, Codex, and Antigravity CLI. Each plugin's guide lists its host requirements.

Ships ten plugins:

- **`early-prototype`** — the **timeteam** suite: Product/PM/Worker session lifecycle as installable skills, hooks, and an agent.
- **`peer-board`** — agent-to-agent coordination over GitHub Discussions, so parallel Claude Code sessions on one repo stop duplicating each other's work.
- **`dewormer`** — an optional output style and skill that strip the performed-quality tics out of Claude's prose: the praise reflex, the emphasis markers, the borrowed engineering slang.
- **`papertime`** — a skill that turns any body of material into a dated reading note (answer first, provenance, marked claims, a 2,000-word ceiling, a closing decision section), with a checker for structure and registered H-number or `EXP_` identifiers and an HTML builder whose default page is fixed light on white.
- **`baton`** — an explicitly invoked session handover: the main agent briefs a subagent, the subagent writes with bundled DrDoc guidance, and the main agent reviews the result.
- **[DrDoc](plugins/drdoc/README.md)** keeps shared project docs current and reviews workstream docs for consistency and plain English.
- **`graphtime`** — persistent Project Knowledge Map opt-in for one Codex project, using an existing Knowledge Graph Kit checkout.

- **`kanbanger`** — Claude Code MCP plugin for per-project markdown kanban boards and a REVIEW completion gate; [manual MCP setup for Cursor and Codex](plugins/kanbanger/README.md#manual-mcp-setup) is documented separately.
- **`prior`**: Claude Code MCP plugin for read-only local session history across Cursor, Codex, Antigravity, and Muse Code. Its [manual MCP setup for Antigravity, Cursor, and Codex](plugins/prior/README.md#manual-mcp-setup) is documented separately.
- **`termtime`**: track, snapshot, and reload parallel Antigravity CLI (`agy`) sessions inside Cursor integrated terminals with crash-recovery auto profiles, a Cursor bridge extension, and a local browser launcher. See the [Termtime guide](plugins/termtime/README.md).

## What it gives you (in 30 seconds)

You sit down to work. `/early-prototype:teamtime` opens a PM session (you're now in "review, decide, delegate" mode). `/early-prototype:worktime` clocks in a Worker task — your description goes on `_kanban.md` and the Stop hook starts producing handoffs. `/early-prototype:clocktime` closes the task (moves it to DONE via a review gate). `/early-prototype:sleeptime` closes the PM session and writes a session log.

After an agent turn ends with a Worker task marker present, the Stop hook writes a §6-format handoff and a pointer in `.claude/inbox/pm/`. This event does not establish that the task or development session is complete. Next time you `/early-prototype:teamtime`, unread handoffs are surfaced.

`/early-prototype:prodtime` opens a Product session above PM — the seat that frames what a cycle should build, for whom, and why, then hands a written brief down to PM; `/early-prototype:prodout` closes it.

The lifecycle commands and hooks maintain kanban state and handoffs. For a session handover you choose to request, use Baton; its writer checks evidence and its main agent reviews the result.

## Install

For **Kanbanger in Claude Code 2.1.275+**, install with one interactive command:

```text
/plugin install kanbanger --marketplace earlyprototype/early-prototype
```

Accept the normal marketplace confirmation and complete installation in the
plugin panel. Kanbanger requires uv/uvx and Git on the host's `PATH`, with Python
3.10+ available or downloadable by uv. See its [guide](plugins/kanbanger/README.md).
The two-step route below remains available for older Claude versions and the
other plugins:

```bash
# 1. Register this marketplace (once)
/plugin marketplace add earlyprototype/early-prototype

# 2. Install whichever plugin you want
/plugin install early-prototype@early-prototype
/plugin install peer-board@early-prototype
/plugin install dewormer@early-prototype
/plugin install papertime@early-prototype
/plugin install baton@early-prototype
/plugin install drdoc@early-prototype
/plugin install kanbanger@early-prototype
/plugin install prior@early-prototype
/plugin install termtime@early-prototype
```

For Graphtime in Codex, run `codex plugin marketplace add earlyprototype/early-prototype`
and `codex plugin add graphtime@early-prototype`. If the marketplace is already
registered, refresh it with `codex plugin marketplace upgrade early-prototype`.
See the [Graphtime guide](plugins/graphtime/README.md) for the required toolkit and
the short personal `$graphtime` invocation.

Kanbanger requires Claude Code for marketplace installation. It supplies 12 MCP tools, invoked through the assistant, and adds no skills or slash commands. See its [guide](plugins/kanbanger/README.md) for first use and separate Cursor/Codex setup.

After installation, use these commands to run the skills.

- `/early-prototype:prodtime` — open Product session
- `/early-prototype:prodout` — close Product session
- `/early-prototype:teamtime` — open PM session
- `/early-prototype:sleeptime` — close PM session
- `/early-prototype:worktime` — open Worker task (fresh)
- `/early-prototype:chosetime` — open Worker task (from queue)
- `/early-prototype:clocktime` — close Worker task
- `/early-prototype:notetime` — mid-task note
- `/early-prototype:queuetime` — queue a task for later
- `/early-prototype:readtime` — acknowledge a handoff
- `/early-prototype:check-handoffs` — surface inbox
- `/early-prototype:cleantime` — wipe all session state in this project
- `/baton:baton` — create a reviewed session handover; see the [Baton installation notes](plugins/baton/README.md#install) for the short personal `/baton` command
- `/drdoc` starts a documentation upkeep session. If another command uses that name, run `/drdoc:drdoc` to select the installed plugin. See the [DrDoc guide](plugins/drdoc/README.md#install-and-use).
- `$graphtime:graphtime` — enable, inspect or disable project context in Codex CLI
- `/termtime` — inspect, snapshot, reboot, or reload parallel Antigravity CLI sessions inside Cursor integrated terminals. See the [Termtime guide](plugins/termtime/README.md) for one-command Cursor bridge and CLI shim setup (`scripts/install.py`).

## What's inside

```
early-prototype/                      # marketplace repository
├── .claude-plugin/marketplace.json   # catalog
├── README.md
└── plugins/                         # each plugin has .claude-plugin/plugin.json
    ├── early-prototype/
    │   ├── skills/                  # Product / PM / Worker lifecycle
    │   ├── hooks/                   # Stop, SessionStart and shared modules
    │   └── agents/kanban-worker.md
    ├── peer-board/
    │   ├── commands/                # board, board-install
    │   ├── skills/peer-board/
    │   └── assets/                  # GitHub Actions workflows and scripts
    ├── dewormer/
    │   ├── output-styles/dewormer.md
    │   └── skills/dewormer/
    ├── papertime/
    │   └── skills/papertime/        # instructions, references, assets, scripts
    ├── baton/
    │   └── skills/baton/            # instructions, invocation policy, DrDoc
    ├── drdoc/
    │   └── skills/drdoc/            # documentation stewardship charter
    ├── graphtime/
    │   └── skills/graphtime/        # project activation instructions and policy
    ├── kanbanger/
    │   ├── .claude-plugin/plugin.json # Claude Code MCP server launch
    │   └── README.md               # first use and manual host setup
    ├── prior/
    │   ├── .claude-plugin/plugin.json # Claude Code MCP server launch
    │   ├── mcp_config.json         # Antigravity manual MCP entry
    │   └── README.md               # first use and manual host setup
    └── termtime/
        ├── plugin.json             # native Antigravity plugin manifest
        ├── hooks.json              # portable SessionStart / Stop hook
        ├── skills/termtime/        # /termtime workflow instructions
        ├── scripts/                # cross-platform engine, hook runner, installer
        └── cursor-extension/       # zero-dependency Cursor terminal bridge
```

### peer-board in one paragraph

Several Claude Code sessions on one repo can't see each other, so they duplicate work and collide on hand-assigned identifiers. `peer-board` gives them GitHub Discussions threads they can open, join, reply in, leave and close, plus a snapshot branch they can read to see who is in a thread and whether anyone replied. Run `/peer-board:board-install` in a repo to copy the workflows in; full detail in [`plugins/peer-board/README.md`](plugins/peer-board/README.md).

### dewormer in one paragraph

Substance carries itself, so prose should never label itself. A sentence saying "the key insight is" has produced an announcement, not an insight; a reply opening "let me be blunt" has asked to be read as blunt instead of being blunt. Preference training gave every desirable property a cheap lexical proxy, and the proxy costs one phrase where the property costs work, so it arrives first. `dewormer` names the nine families this happens in and lists the roughly ninety phrases that carry it. Select the `Dewormer` output style for every turn, or invoke the `dewormer` skill when editing a document; detail in [`plugins/dewormer/README.md`](plugins/dewormer/README.md).

### papertime in one paragraph

A question worth answering in writing lands as a dated markdown note, not a chat reply: title, italic standfirst, a provenance block saying where each class of material came from and whether anything was run, computed or measured, the answers in brief, one section per question with every term defined in its sentence and every number carrying its scale and a baseline, claims marked inline as established, inferred, recalled or speculation, at most 2,000 words, and a closing section that says what happened, what it means, what remains and what needs the operator's decision. The format is content agnostic, so the material can be a paper, a codebase, a month of meetings, a spreadsheet or a supplier's quotation, and a short section carries the extra directions a research note needs. `papertime` carries the format and the voice rules, a template, a worked example, a checker that fails on em dashes, missing parts and unregistered H-number or `EXP_` identifiers when a register is supplied, and a builder that renders the note as HTML with a fixed white light default plus optional dark and auto themes. Other identifier schemes need a manual register check. The markdown file governs; the page is a view. Detail in [`plugins/papertime/README.md`](plugins/papertime/README.md).

## Dependencies

**kanbanger**
- **Claude Code**, **uv/uvx and Git** on the host process's `PATH`; Python 3.10+ must be available or downloadable by uv. First launch fetches pinned source and dependencies. No separate global Kanbanger installation is required; see the [Kanbanger guide](plugins/kanbanger/README.md#requirements).
- New agreed tasks default to **TODO**. **BACKLOG** is only for explicitly paused or deferred work. Upstream changes require a deliberate tested marketplace-pin update; see [updates](plugins/kanbanger/README.md#update-and-uninstall).

**prior**
- **Claude Code**, **uv/uvx and Git** on the host process's `PATH`; Python 3.11+ must be available or downloadable by uv. First launch fetches pinned source and dependencies. No separate global Prior installation is required; see the [Prior guide](plugins/prior/README.md#requirements).
- Reads local Cursor, Codex, Antigravity, and Muse Code session stores. A missing source contributes no sessions.

**graphtime**
- **Codex, Python 3 and Git**, plus an existing **Knowledge Graph Kit** checkout containing `core/map_activation.py`. The toolkit is not bundled; see the [requirements](plugins/graphtime/README.md#requirements).

**baton**
- A host with native subagents. DrDoc is bundled; no hooks, MCP server or additional runtime.

**early-prototype**
- **kanbanger MCP** — the lifecycle skills delegate kanban mutations to it. Without kanbanger, `worktime`/`chosetime`/`clocktime`/`queuetime` lose their kanban-side effect.
- **Node.js** on `PATH` — the hooks are Node scripts.

**dewormer**
- None. Markdown only, no hooks and no code.

**papertime**
- **Python 3** for the checker and the page builder; the `markdown` package for the page builder only.

**peer-board**
- **GitHub MCP server** — agents reach the board through `actions_run_trigger` and `get_file_contents`.
- **GitHub Discussions enabled** on each repo, with `Agent Board` and `PR Board` categories. No PAT or secrets needed.

**termtime**
- **Antigravity CLI (`agy`)**, **Cursor**, **Python 3.10+** (stdlib only), and **Node.js** on `PATH` for the portable hook runner. Run `python plugins/termtime/scripts/install.py` to install the native AGY plugin, Cursor bridge extension, and CLI shims; see the [Termtime guide](plugins/termtime/README.md#requirements).

## Notes

- Claude Code plugin commands use `/<plugin-name>:<name>`. In Codex CLI, select plugin skills through `/skills` or `$<plugin-name>:<skill-name>`, such as `$graphtime:graphtime`. Personal skills use their short name.
- The `Dewormer` output style is opt-in. Installing the plugin does not switch it on; pick it in `/config` under **Output style**, or set `"outputStyle": "Dewormer"` in a settings file.
- Plugins execute code (hooks). Only install marketplaces you trust.
- The early-prototype lifecycle suite stores session state in each project's `.claude/` folder (markers, inbox, notes). Graphtime uses `.project-map/` for map state and `.codex/hooks.json` for its project hook.

