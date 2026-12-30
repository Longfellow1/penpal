<picture>
  <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/Longfellow1/penpal/main/assets/brand/penpal-lockup-dark.svg">
  <img src="https://raw.githubusercontent.com/Longfellow1/penpal/main/assets/brand/penpal-lockup-light.svg" alt="Penpal" width="400">
</picture>

<!-- mcp-name: io.github.Longfellow1/penpal -->

**Local memory for AI Agents**  
*Write. Remember. Again.*

Penpal MCP is a local-first memory layer and stdio MCP server for AI agents on macOS. It connects to Claude Code, Codex and Cursor, recording activity from sources you enable—such as app and window switches, clipboard content and filtered keyboard text—and importing supported local histories, sessions, Git and Markdown sources. Penpal's service and database run entirely on your Mac, with no built-in LLM; returned context enters the host's conversation and may be sent to its cloud model service.

[中文](https://github.com/Longfellow1/penpal/blob/main/README.md) · [Quick start](#quick-start) · [What it records](#what-it-records-and-what-it-doesnt) · [Where it stands](#where-it-stands)

[![Python](https://img.shields.io/badge/Python-3.11+-blue.svg)](https://www.python.org/downloads/)
[![macOS](https://img.shields.io/badge/macOS-12+-lightgrey.svg)](https://www.apple.com/macos/)
[![Tests](https://img.shields.io/badge/tests-1443%20collected-blue.svg)](https://github.com/Longfellow1/penpal/tree/main/tests/)
[![License: Apache 2.0](https://img.shields.io/badge/license-Apache%202.0-blue.svg)](https://github.com/Longfellow1/penpal/blob/main/LICENSE)
[![Glama MCP score](https://glama.ai/mcp/servers/Longfellow1/penpal/badges/score.svg)](https://glama.ai/mcp/servers/Longfellow1/penpal)
[![Indexed on TensorBlock MCP Index](https://mcp-index.tensorblock.co/v1/servers/github-longfellow1-penpal-5dd678ca/badge.svg)](https://www.tensorblock.co/mcp/servers/github-longfellow1-penpal-5dd678ca)


---

## What it solves

You ask Claude Code: "Last week I read a page about MCP auth. Where was it?" It can't answer. It has never seen your browser. Even if you let it run bash, browser history expires after 90 days, and the clipboard, the windows you switched through, and what you typed into web forms were never written to disk in the first place.

With Penpal, the same question makes the AI call `search_context`. It gets back that page, which app you were in, and what you were doing before and after. Then `get_evidence` returns the stored evidence and reports whether the original is still available, rather than pretending to have read an unavailable original.

Penpal is not a chat interface and has no built-in model. You keep asking questions in the AI you already use. Penpal's job is to remember, and to hand over the right thing.

## Why not just let the AI use bash

An AI can already read local files, so indexing files that already exist is not worth a separate tool. Penpal exists for three reasons only. Every feature must serve one of them and beat "AI + bash" in a side-by-side eval:

| | AI + bash | Penpal |
|---|---|---|
| **Information that never hits disk**: window switches, clipboard, text typed into web pages | Gone | Recorded at capture time |
| **Records past the source's retention**: Claude Code sessions ~30 days, Chrome history ~90 days | Gone once expired | Kept after import until you delete it |
| **Controlled access** | Giving an AI bash means opening the whole disk; Claude Desktop and sandboxed Codex have no bash at all | Per-AI grants, scoped by category, redacted before storage, revocable, every query logged |

## Two install tiers

| | CLI (required minimum) | Desktop app (optional) |
|---|---|---|
| For | Developers who live in the terminal | People who want to see capture status and manage it visually |
| Includes | Background capture + MCP server + all control commands | Menu-bar HUD: status, source toggles, AI grants, privacy and deletion |
| Install | See Quick start below | Install the CLI first, then `penpal app install` (add `--login` to start at login) |
| Core capability | Everything works in your AI once installed | Same core, different interface |

Anything the app can do, the CLI can do. Penpal compiles a native launcher inside `~/Applications/Penpal.app` that runs the background service and HUD under a distinct application identity, so system permissions and the menu bar display **Penpal**. If clang or libpython is unavailable, it falls back to a script launcher and warns that the permission list and menu bar may appear as **Python**. After installing, open `~/Applications/Penpal.app` from Finder and confirm it is allowed and visible in Menu Bar settings. The CLI can still check HUD health through doctor and status.

## Quick start

```bash
# 1. Install the CLI, initialize the runtime, register the background service at login
curl -fsSL https://raw.githubusercontent.com/Longfellow1/penpal/main/install.sh | bash
# or manually: brew install longfellow1/penpal/penpal && penpal install init

# 2. Check system permissions: doctor lists what's missing, which program to grant, and which Settings pane
penpal doctor

# 3. Grant an AI access and add the printed config (it prints Claude Code / Codex / Cursor config)
penpal mcp grant claude --buckets Work,Personal
```

Then ask Claude Code as usual, for example "What was I researching yesterday afternoon?"

Want the menu-bar interface (optional)?

```bash
penpal app install          # compiles the native launcher and builds Penpal.app in ~/Applications; add --login to start at login
penpal app uninstall        # removes the app and its login item; the daemon and your data are untouched
```

Open Penpal.app from Finder after installation. On macOS 26, enable Penpal under System Settings → Menu Bar → Allow in the Menu Bar. If the icon is missing, check `penpal doctor` and `penpal hud status`. Public macOS APIs cannot always detect when System Settings suppresses a status item, so confirm the icon in the menu bar itself.

### Upgrading from KeyPulse

After upgrading, run `penpal doctor`. Its **Legacy files** section reports old KeyPulse.app bundles, old PID/log files, old launchd plists, and a `~/.keypulse` directory left after migration. These are warnings with suggested commands. Doctor never moves or deletes an app; after confirming the old app, run the shown `mv … ~/.Trash/` command yourself or move it to Trash in Finder.

Run `penpal maintenance clean-legacy` to remove only regular `keypulse*.pid` and `keypulse*.log` files inside `~/.penpal`. It does not touch apps, launchd plists, or `~/.keypulse`. Run `penpal doctor` again afterward; items that need manual review remain listed. An old `keypulse.log` is renamed once only when `penpal.log` does not exist. If both files exist, the old file is preserved and reported by doctor.

The daemon alone writes the rotating `penpal.log` (5 MiB with up to 3 backups). Launchd daemon/healthcheck stdout and stderr files are capped at 1 MiB and truncated in place when they exceed the cap.

### Verified hosts

| Host | Version | Notes |
|---|---|---|
| Claude Code | 2.1.303 (`claude --version`) | Printed config checked by MCP protocol-level tests (simulated client) |
| Codex CLI | codex-cli 0.162.1 (`codex --version`) | Same as above |
| Cursor | no `cursor` command detected | Config format checked against official docs; not verified on a real machine |

## Tools the AI can use

| Tool | What it does |
|---|---|
| `search_context` | Search by keyword, time and source; reports which scopes were searched and whether each keyword matched |
| `get_timeline` | Browse what you did over a period of time |
| `get_evidence` | Read stored evidence and distinguish whether its original is still available |
| `rate_result` | Rate a result to improve ranking |

Read-only by default: automatic connections do not grant memory-write access. Only an explicit user-approved write grant (e.g. `penpal connect --auto --allow-write`) permits `commit_memory` and `update_memory`. `rate_result` stores a rating locally. Penpal keeps its database on the Mac; authorized returned content enters the AI host's conversation and may be sent to that host's cloud model provider. Grants are scoped by category (Work / Personal / Private / Financial). `penpal mcp audit` reports the client, query time and result count, not the query content.

**0.6.0 experimental capabilities:** `get_anchored_trace_rollup` / `list_anchored_trace_records`, `get_event_evidence_preview`, and `create_judgment_asset` / `list_judgment_assets` are off by default. Opt in with `--experimental-trace-rollup`, `--experimental-event-preview`, and `--experimental-judgment-assets`, respectively. The inventory also needs a local owner-prepared time-projection manifest; assets require read and write grants and exact visible anchors, remain unreviewed, and are not automatically compiled or verified. Database migration to v45 is global even with these tools off; the v46 graph remains isolated fixture research, not registered production capture or reads. See [release scope and rollback](https://github.com/Longfellow1/penpal/blob/main/docs/releases/v0.6.0.md).

Note: Work includes every conversation in Claude Code and Codex, including private projects. Run `penpal rules projects` to see imported projects and their current buckets. To move a project to Personal, use its project folder name with `penpal rules add --scope project --value <project-folder> --bucket Personal`, then run `penpal rules rebucket` to update stored events.

## What it records and what it doesn't

**Recorded** (each source can be turned off individually):

- Live capture: foreground window switches, clipboard, keyboard text snippets
- Current web page URL: on in the standard install; the background service needs browser automation permission. To stop it, set `browser_url = false` under `[watchers]` in `~/.penpal/config.toml`
- Imports: Chrome / Safari history, Claude Code and Codex sessions, shell history, Git commits, Spotlight

**Not recorded, or excluded by default:**

- Apps on the default exclusion list, such as password managers, are not recorded. Private browsing windows record only the app and time, not content. Screen-text capture pauses while the camera is on.
- Content from banking and payment apps and sites (a built-in list) goes into the Financial category automatically; an AI without a Financial grant can't see it.
- Chat apps (WeChat, Slack, Feishu, etc.) are not captured by default. Once enabled individually they go into the Private category, visible only to AIs granted Private.
- Keyboard: individual keystrokes are not stored, only filtered text snippets. On by default; like other sources they are searchable by an AI within the categories it is granted. One command turns it off (`penpal source disable keyboard_chunk`).
- Tokens, keys and other credentials are masked before storage. Live-captured content also has the part of emails before @, phone numbers, ID numbers and card numbers masked. Results returned to an AI always mask the part of emails before @.

Data stays on your machine in `~/.penpal/`. No cloud, no telemetry. Nothing is deleted automatically; deletion is your call, and it removes the original text, index, source and related query records together.

A checkable, line-by-line privacy boundary with code and test references: [docs/privacy.en.md](https://github.com/Longfellow1/penpal/blob/main/docs/privacy.en.md)

## Day-to-day control

| Task | Command |
|---|---|
| Status and health | `penpal status`, `penpal health`, `penpal doctor` |
| Pause, resume (pause survives restarts) | `penpal pause`, `penpal resume` |
| Toggle a source | `penpal source list`, `penpal source disable keyboard_chunk` |
| Allow a chat app | `penpal privacy chat-apps allow Slack` |
| Block, unblock or list websites | `penpal privacy block-site example.com`, `penpal privacy unblock-site example.com`, `penpal privacy blocked-sites` |
| Manage AI grants | `penpal mcp list`, `penpal mcp revoke <client>`, `penpal mcp rotate <client>` |
| Delete data (preview the count first) | `penpal purge --source chrome_history --dry-run` |

Full reference: `penpal --help`.

Website blocking covers the host and its subdomains. After a change, run `penpal restart`; new events use the updated list after the daemon reloads its config.

## Where it stands

- **Recall evaluation**: real-data evaluations are used for version regression; historical private-dataset scores are not a recall guarantee for this release.
- **Works today**: capture, import, first-use onboarding, redaction, per-category grants, exclusion list, search, sources, deletion, pause and source toggles, failure alerts without a UI; plus an optional menu-bar app (`penpal app install`).
- **Not there yet**:
  - Keyboard snippets are reliable only for English; capturing committed text from Chinese input methods is still experimental.
  - macOS only.
  - Read-only by default; writing long-term memory requires an explicit user-approved grant and does not automatically confirm the AI-written content.
  - The desktop app is the menu-bar HUD only for now, and is ad-hoc signed (no developer certificate). The former daily/weekly report, Obsidian export and LLM report pipeline were removed from the current product code and are not current features.

## License

Apache 2.0, see [LICENSE](https://github.com/Longfellow1/penpal/blob/main/LICENSE). Please read [CLA.md](https://github.com/Longfellow1/penpal/blob/main/CLA.md) before contributing.

**Trademarks**: "Penpal" and the Penpal logo are trademarks of Harland. The Apache License 2.0 does not grant permission to use them (see section 6 of the LICENSE). You may use, modify and distribute the code under the license; if you distribute a modified version, please use your own name and logo and do not imply that it comes from or is endorsed by this project. Stating factually that your work is "based on Penpal" is fine.

## Author

**Harland**, AI-native product manager. Email: harland5588@gmail.com
