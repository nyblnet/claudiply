<div align="center">

<img src="docs/assets/logo.svg" width="76" height="76" alt="claudiply" />

# claudiply

**Multiply your Claude Code CLI & Claude Desktop profiles — without duplicating your setup or losing your sessions.**

Run multiple Claude accounts side by side with native color-badged OS app icons, visualize & drag-and-drop parent–child session trees, repair or assemble `claude remote-control` servers, and move sessions freely between **Claude**, **OpenAI Codex CLI**, and **Antigravity (`agy`)**.

<p>
  <a href="https://github.com/nyblnet/claudiply/actions/workflows/ci.yml"><img src="https://img.shields.io/github/actions/workflow/status/nyblnet/claudiply/ci.yml?branch=main&style=flat-square&label=CI" alt="CI" /></a>
  <img src="https://img.shields.io/badge/python-3.9%2B-3776AB?style=flat-square&logo=python&logoColor=white" alt="Python 3.9+" />
  <img src="https://img.shields.io/badge/dependencies-zero-147d50?style=flat-square" alt="Zero Dependencies" />
  <img src="https://img.shields.io/badge/platform-macOS%20%7C%20Linux%20%7C%20Windows-555555?style=flat-square" alt="macOS | Linux | Windows" />
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-c8531d?style=flat-square" alt="MIT License" /></a>
</p>

<p>
  <a href="#try-it-in-10-seconds"><strong>Try Demo</strong></a> ·
  <a href="#why-claudiply">Why claudiply</a> ·
  <a href="#install">Install</a> ·
  <a href="#30-second-quickstart">Quickstart</a> ·
  <a href="#visual-tour">Visual Tour</a> ·
  <a href="#command-reference">Commands</a>
</p>

<br />

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/profiles-dark.png" />
  <source media="(prefers-color-scheme: light)" srcset="docs/assets/profiles-light.png" />
  <img src="docs/assets/profiles-dark.png" alt="claudiply Web Workbench — Profiles & Shared Config Families" width="100%" />
</picture>

<sub><i>claudiply Web Workbench — Obsidian Atelier (Dark) &amp; Warm Alabaster (Light), 100% offline with zero external dependencies.</i></sub>

</div>

---

## Try It in 10 Seconds

Preview the full Web Workbench in an **isolated disposable sandbox** with 6 seeded profiles, parent–child session trees, Remote Control bridges, and sample Codex / Antigravity sessions — **never touching your real `~/.claude` or Claude Desktop data**:

```sh
uvx --from git+https://github.com/nyblnet/claudiply claudiply ui --demo
```

Everything created inside `--demo` is automatically cleaned up when you exit.

---

## Why `claudiply`?

Running more than one Claude account—or moving work between Claude Code CLI, Claude Desktop, Remote Control, and other coding agents—hits undocumented filesystem traps fast. `claudiply` solves all of them cleanly out of the box:

| The Pain | How `claudiply` Solves It |
| --- | --- |
| **Hit a usage limit mid-task on account #1?** | Spin up a second profile (`work2`) mapped onto your base profile so `CLAUDE.md`, `settings.json`, `skills/`, `plugins/`, `projects/`, and `history.jsonl` stay unified while OAuth & usage limits stay separate—then move or clone your active session (+ child subagents) right over. |
| **Manual symlinks broke Claude Desktop?** | Claude Desktop refuses child sessions when `$CLAUDE_CONFIG_DIR/projects` is a symlink and crashes with `ENOTDIR` when `claude-code-sessions/` is symlinked (`O_DIRECTORY \| O_NOFOLLOW`). `claudiply` points Desktop launchers at the real base config dir, mirrors Desktop sidebars with safe two-way `sync --watch`, and verifies everything via `claudiply doctor`. |
| **Hard to tell accounts apart or wire `$PATH`?** | Every Desktop profile gets a **native color-badged OS App Icon** (macOS `.app`, Linux `.desktop`, Windows `.lnk`), one-click launch (`claudiply open <profile>` / Web UI **Launch**), and a zero-PATH CLI wrapper (`claudiply run <profile>`). |
| **Sessions trapped in the wrong interface or moved repo?** | Move or clone sessions across **Desktop ↔ Desktop**, **CLI ↔ Desktop**, and **CLI ↔ CLI**; preserve and remap entire `spawnedFrom` / `fork` / `startChain` subtrees; relocate working directories cleanly (`relocate`); or fix orphaned links (`reparent`). |
| **Dead or corrupted `claude remote-control` servers?** | Recover broken `bridge-pointer.json` files from `.bak-*` or `.jsonl`, clear stale PIDs and `>4h` `--continue` cutoffs, rescue expired sessions to Desktop, or reassemble any Desktop/CLI subtree into live Remote Control servers (`bridge assemble`). |
| **Switching between Claude, Codex CLI & Antigravity?** | Export and import conversations natively between **Claude**, **OpenAI Codex CLI** (`codex resume`), **Antigravity (`agy`)**, and portable **Markdown** — from the CLI or Web UI. |

### How Shared Config Families Work

When you map a secondary profile (`claudiply new-profile work2 default`), `claudiply` resolves canonical targets (preventing chained symlink hops) so your knowledge stays shared while credentials, usage limits, and Desktop app state remain isolated:

```mermaid
flowchart LR
  subgraph shared["Shared Workspace Knowledge (Canonical Base)"]
    base["default (Base Owner)<br/>CLAUDE.md · settings.json<br/>skills/ · plugins/ · projects/ · history.jsonl"]
  end
  base -->|"links + real Desktop dir"| w1["work<br/>Own OAuth · Own Limits<br/>Claude-Work/ · Blue App Icon"]
  base -->|"links + real Desktop dir"| w2["work2<br/>Own OAuth · Own Limits<br/>Claude-Work2/ · Purple App Icon"]
  w1 <-->|"claudiply sync --watch<br/>(no symlinks · no ENOTDIR)"| w2
  iso["personal (--standalone)<br/>100% Isolated Config &amp; OAuth"]
```

| Shared with base profile | Isolated per profile / account |
| --- | --- |
| `CLAUDE.md` & `settings.json` | `.claude.json` (OAuth account, org, machine ID) |
| `skills/` & `plugins/` | OS Keychain / credentials & usage limits |
| `projects/` (CLI transcripts & memory) | Desktop `--user-data-dir` (`Claude-<Name>/`) & OS App Icon |
| `history.jsonl` | `claude-code-sessions/` (real dir, synced via `sync`) & Remote Control bridges |

Want full isolation (e.g., personal vs. client work)? Pass `--standalone` or choose **Isolated Sandbox** in the Web UI.

---

## Install

**Zero runtime dependencies** — pure Python 3.9+ standard library across **macOS**, **Linux**, and **Windows**.

### `uv` *(recommended — macOS, Linux & Windows)*

```sh
uv tool install git+https://github.com/nyblnet/claudiply
```

### `pipx` *(avoids Linux PEP 668 system-Python blocks)*

```sh
pipx install git+https://github.com/nyblnet/claudiply
```

### Nix *(Linux & macOS)*

```sh
nix run github:nyblnet/claudiply -- ui          # run without installing
nix profile install github:nyblnet/claudiply    # install into your profile
```

### Single-file executable (`claudiply.pyz`) or local clone

```sh
# Download claudiply.pyz from GitHub Releases (runs anywhere with Python 3.9+)
python3 claudiply.pyz ui

# Or install from a local clone
git clone https://github.com/nyblnet/claudiply.git && cd claudiply && uv tool install .
```

> **Windows notes:** `claudiply ui` and all CLI commands work natively with zero dependencies (using NTFS directory junctions for shared folders, hardlink fallback if Developer Mode is off, and `.cmd` + Git Bash launchers). For the full-screen terminal TUI on native Windows, install the optional extra: `uv tool install "git+https://github.com/nyblnet/claudiply[tui-win]"`.

---

## 30-Second Quickstart

### 1. Create & launch a second Claude profile (with a badged OS App Icon)

```sh
# Share CLAUDE.md, skills, plugins & projects with 'default' — own OAuth & blue App Icon
claudiply new-profile work2 default --color blue

# Launch Claude Desktop for work2 and sign in once (no $PATH setup needed)
claudiply open work2

# Run Claude Code CLI under work2 from any directory
claudiply run work2 -- --resume <session-id>

# Open the visual Web Workbench (Cmd+K palette, drag & drop, live Inspector)
claudiply ui
```

### 2. Move, clone, sync & relocate sessions (including child subtrees)

```sh
# Visualize parent-child session trees right in your terminal
claudiply tree work --peers

# Clone an entire parent + children subtree to another account (auto-remaps IDs)
claudiply copy local_a1b2c3d4 work2 --from work --with-children

# Relocate a session tree after moving a repository directory
claudiply relocate local_a1b2c3d4 ~/dev/new-location --with-children

# Keep two shared profiles' Desktop sidebars synced live
claudiply sync default work2 --watch
```

### 3. Port sessions with OpenAI Codex CLI & Antigravity (`agy`)

```sh
# Export a Claude session into Codex CLI (prints `codex resume <id>`), Antigravity, or Markdown
claudiply export local_a1b2c3d4 --to codex
claudiply export local_a1b2c3d4 --to agy --out handoff.md

# Discover & import Codex CLI or Antigravity sessions into any Claude profile
claudiply import --from codex --list
claudiply import --from codex <id-prefix> work2
claudiply import --from agy <id-prefix> work2
```

### 4. Repair or assemble `claude remote-control` fleets

```sh
# Diagnose & heal broken/corrupt/stale Remote Control bridge pointers
claudiply bridge repair --all

# Reassemble Desktop or CLI sessions (+ subtrees) into live Remote Control CLI servers
claudiply bridge assemble local_a1b2c3d4 --with-children --bg

# Verify your whole setup is healthy
claudiply doctor
```

---

## Visual Tour

Three native interfaces backed by one zero-dependency engine — every destructive action shows a **dry-run plan preview** before touching disk.

### Board + Collapsible Session Trees & Live Inspector (`claudiply ui`)

Side-by-side lanes for every Desktop profile, CLI-only profile, and bare Claude Code CLI transcript — grouped by Repo / CWD with collapsible parent → child → grandchild trees, **`⌘K` Command Palette**, **`Import Codex / AGY`**, and **`Export Codex/AGY…`**:

- **Drag onto a profile lane** → Move, Copy (hold `Alt` or toggle **Drag: Copy**), Import CLI → Desktop, or send Desktop → CLI (with **Include children** subtree toggle).
- **Drag onto any Repo pill** → Atomically **Relocate CWD**.
- **Drag onto another session card** → **Reparent** it as a child.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/board-dark.png" />
  <source media="(prefers-color-scheme: light)" srcset="docs/assets/board-light.png" />
  <img src="docs/assets/board-dark.png" alt="claudiply Board + Trees with Live Inspector" width="100%" />
</picture>

### Interactive SVG Lineage Graph

Pan/zoom blueprint canvas visualizing `spawnedFrom` (solid), `fork` / `startChain` (dashed), and `peerReceipts` (dotted) links. Click any node to illuminate its lineage and select the full subtree in one click:

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/graph-dark.png" />
  <source media="(prefers-color-scheme: light)" srcset="docs/assets/graph-light.png" />
  <img src="docs/assets/graph-dark.png" alt="claudiply Interactive Lineage Graph" width="100%" />
</picture>

### Remote Control Repair & Server Fleet Assembly

Inspect live, dead, stale, corrupt, and `.jsonl`-recoverable `bridge-pointer.json` server sessions — with one-click **Repair**, **Reset & Rescue to Desktop**, and **Assemble Fleet**:

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/remote-control-dark.png" />
  <source media="(prefers-color-scheme: light)" srcset="docs/assets/remote-control-light.png" />
  <img src="docs/assets/remote-control-dark.png" alt="claudiply Remote Control & Fleet Assembly" width="100%" />
</picture>

### Full-Screen Split-Pane TUI (`claudiply tui`)

Prefer staying in the terminal? `claudiply tui` delivers a zero-dependency `curses` split-pane workbench with repo groups, collapsible trees (`←`/`→`), live search (`/`), multi-select (`Space` / `S` full subtree), and dry-run plan modals:

`P` Profiles (`n` New · `e` Link/Unlink · `y` Sync · `u` Unshare · `x` Remove) · `m` Move · `c` Copy · `l` Relocate · `i` Import CLI · `g` Resume · `p` Reparent · `b` Assemble RC · `f` Repair RC · `d` Doctor · `w` Open Web UI · `?` Help

---

## Compatibility Matrix

| Direction / Workflow | Supported? | How `claudiply` Handles It |
| --- | :---: | --- |
| **Desktop Code ↔ Desktop Code** *(single or subtree, cross-account)* | ✅ | Transfers metadata, `.jsonl` + subagents, `side-session-notes/`, and worktree leases; `--with-children` remaps internal parent/child & `peerReceipts` IDs and strips account-bound fields. |
| **Claude Code CLI → Desktop Code** *(same or cross-account)* | ✅ | `import-cli` (or drag CLI → Desktop) links in place when sharing `projects/`, or transfers/clones `.jsonl` + subagents and synthesizes native `recordKind: "ccd"` metadata. |
| **Desktop Code → Claude Code CLI** *(same or isolated profile)* | ✅ | `resume` (`--as`, `--transfer`, `--exec`, `--tmux`) or `move`/`copy --to-cli` (or drag Desktop → CLI). |
| **Claude Code CLI ↔ Claude Code CLI** | ✅ | `move`/`copy --cli --to-cli` or `resume --as` — moves or forks `.jsonl` + subagents cleanly. |
| **Relocate Working Directory (CWD)** *(single or subtree)* | ✅ | `relocate` (or drag onto a Repo pill) moves `.jsonl` to the new encoded project slug, appends Claude Code's native `relocated` record, and updates Desktop `cwd`/`originCwd`/`folderPlace`/`cwdMoves`. |
| **Cross-Harness (`Codex CLI` ↔ `Claude` ↔ `Antigravity (agy)`)** | ✅ | `export` / `import` (and Web UI **Import Codex / AGY** / **Export Codex/AGY…**) convert turns and tool call summaries across native formats plus portable Markdown. |
| **Remote Control (`claude remote-control`) Servers** | ✅ | `bridge list / repair / rewrite / reattach / assemble` — heals pointers, rescues transcripts, and launches live Remote Control servers. |
| **Desktop Chat tab (`claude.ai` cloud chats)** | ❌ | Stored server-side on Anthropic's servers, not as local `.jsonl` transcripts. |

---

## Command Reference

Global flags work before or after subcommands: `-n` / `--dry-run` (preview without writing), `--demo` (disposable sandbox), `--desk-root <path>`, `--account PROFILE=UUID`, and `-V` / `--version`. Every command also supports `--json` for scripting.

<details open>
<summary><strong>Visual Interfaces &amp; Profiles</strong></summary>

| Command | Description |
| --- | --- |
| `claudiply ui [--demo]` | Launch the localhost Web Workbench (`--demo`, `--host`, `--port`, `--no-open`). Aliases: `web`, `gui`. |
| `claudiply tui [--demo]` | Launch the full-screen split-pane terminal TUI (`--demo`). |
| `claudiply tree [profile]` | Render parent–child session trees in the terminal (`--repo`, `-s/--search`, `-a/--all`, `--peers`, `--json`). Alias: `graph`. |
| `claudiply new-profile [name] [base]` | Create a CLI + Desktop profile mapped onto `base` with a color-badged OS App Icon (`--color`, `--no-app-icon`, `--app-dir`, `--standalone`, `--cli-only`, `--desk`, `--desk-base`, `--no-desk-config`, `--bin-dir`). Aliases: `new`, `create-profile`. |
| `claudiply open <profile>` | Launch Claude Desktop for a profile directly (no `$PATH` setup required). Alias: `launch`. |
| `claudiply run <profile> [-- args...]` | Run `claude` CLI under a profile's `CLAUDE_CONFIG_DIR` directly (no `$PATH` setup required). |
| `claudiply install-icon <profile>` | Generate, recolor, or remove a native color-badged OS App Icon (`--color`, `--app-dir`, `--remove`). Aliases: `app-icon`, `shortcut`. |
| `claudiply link-profile [profile] [base]` | Link an existing profile's shared config & `projects/` onto `base` (backing up non-empty local files to `.pre-link-*` with `--force`), or `--unlink` (`--copy-data`) to make it standalone. Aliases: `map-profile`, `link-profiles`. |
| `claudiply remove-profile [name]` | Safely remove a secondary profile, its OS App Icon, and launchers. Always unlinks symlinks/junctions *before* deleting local dirs so shared base data is never touched. Refuses to remove `default`. Supports `--keep-data`, `--cli-only`, `--desk-only`. Aliases: `rm-profile`, `delete-profile`. |
| `claudiply profiles [--json]` | List all `CLI + Desktop`, `Desktop only`, and `CLI only` profiles, accounts, session counts, and shared families. Alias: `p`. |

</details>

<details>
<summary><strong>Sessions, Subtrees, Relocation &amp; Sidebar Sync</strong></summary>

| Command | Description |
| --- | --- |
| `claudiply list [profile]` | List Desktop and/or CLI sessions (`--cli`, `--source desktop\|cli\|all`, `--unlinked`, `-s/--search`, `--repo`, `-a/--all`, `-l/--limit`, `--json`). Alias: `ls`. |
| `claudiply show <session>` | Inspect IDs, CWD, transcript size, subagents, side-session notes, worktree leases, Desktop links, live PIDs, and CLI resume command (`--from`, `--cli`, `--json`). Alias: `info`. |
| `claudiply move [session] [to-profile]` | Move session(s) across Desktop ↔ Desktop, CLI → Desktop, Desktop → CLI, or CLI ↔ CLI (`--from`, `--cli`, `--to-cli`, `--with-children`/`--tree`, `-n/--dry-run`, `-y/--yes`, `-f/--force`). Refuses to move live PIDs without `--force`. Alias: `mv`. |
| `claudiply copy [session] [to-profile]` | Independently clone session(s) or full subtrees (`--with-children`/`--tree`) with fresh UUIDs, rewritten `.jsonl` `sessionId`s, stripped `bridge-session` records, and remapped internal `spawnedFrom` / `forkedFromSessionId` / `startChain` / `peerReceipts` links. Alias: `cp`. |
| `claudiply import-cli [session] [to-profile]` | Promote bare Claude Code CLI `.jsonl` session(s) into a Claude Desktop sidebar (`--copy`, `--move`, `--title`, `--unlinked`, `--from`). Aliases: `promote`, `to-desktop`. |
| `claudiply resume [session]` | Resume any Desktop or CLI session directly in Claude Code CLI (`--from`, `--as <profile>`, `--cli`, `--transfer copy\|move`, `--exec`, `--tmux [SESSION]`). Aliases: `to-cli`, `open-cli`. |
| `claudiply relocate [session] [new-dir]` | Relocate a session or subtree (`--with-children`) to a new working directory (`--rewrite-cwd`, `--single-profile`, `--cli`). Aliases: `mv-cwd`, `rehome`. |
| `claudiply reparent <child> [new-parent]` | Re-link a Desktop session under a new parent (`--kind spawned\|fork`, cycle-checked) or detach into a root (`--detach`). Alias: `link`. |
| `claudiply sync [profile-a] [profile-b]` | Two-way sync Desktop `local_*.json` and `side-session-notes/` between profiles sharing `projects/`, preserving per-account fields and deletion tombstones (`-w/--watch`, `--interval`). Auto-migrates legacy symlinks to real dirs. Alias: `share`. |
| `claudiply unshare [profile]` | Convert a symlinked Desktop session directory back into an independent real directory (`--copy-sessions`). |

</details>

<details>
<summary><strong>Cross-Harness Export &amp; Import (Codex CLI / Antigravity / Markdown)</strong></summary>

| Command | Description |
| --- | --- |
| `claudiply export <session> --to <target>` | Export a Claude Desktop or CLI session to **Codex CLI** (`codex` native rollout `.jsonl` + `codex resume` command), **Antigravity** (`agy` YAML-frontmatter Markdown + optional `--live` conversation push), or **Markdown** (`md`) (`--from`, `--cli`, `--out`, `--codex-home`, `--max-turns`, `--no-tools`, `--dry-run`, `--json`). Alias: `handoff`. |
| `claudiply import --from <source> [session] [profile]` | Discover (`--list`) or import **Codex CLI** (`codex`) rollouts and **Antigravity** (`agy`) transcripts into any Claude Desktop + CLI (or `--to-cli`) profile (`--cwd`, `--title`, `--codex-home`, `--agy-dir`, `--max-turns`, `--no-tools`, `--dry-run`, `--json`). Alias: `import-external`. |

</details>

<details>
<summary><strong>Remote Control Bridges &amp; Fleet Assembly (<code>claude remote-control</code>)</strong></summary>

| Command | Description |
| --- | --- |
| `claudiply bridge list [profile]` | Discover `bridge-pointer.json` files across profiles, reconstruct sibling `bridge-cse_*` worktrees, and report live PIDs, stale `>4h` pointers, backups, and account mismatches (`-r/--repo`, `--live`, `--dead`, `--json`). |
| `claudiply bridge repair [target]` | Recover corrupt/deleted pointers from `.bak-*`, clear dead PIDs, backfill missing worktree dirs, sync account/machine IDs (`--update-account`), refresh stale `>4h` mtimes, or `--reset --rescue-to-desktop <profile>` (`--all`, `--reattach`, `--exec`, `--tmux`, `--json`). Aliases: `restore`, `heal`, `fix`. |
| `claudiply bridge assemble [session...]` | Reassemble Desktop or CLI sessions (and `--with-children` subtrees) into live `claude remote-control` CLI servers, reconstruct lost pointers from `.jsonl` / Desktop metadata (`--reconstruct`), or launch a persistent listener (`--listener --spawn worktree\|same-dir\|session`) (`--as`, `--bg`, `--exec`, `--tmux [SESSION]`, `--dry-run`, `--json`). Aliases: `serve`, `fleet`. |
| `claudiply bridge rewrite [target]` | Atomically rewrite `bridge-pointer.json` with a timestamped `.bak-*` backup (`-p/--profile`, `--session-id`, `--env-id`, `--dir`, `--update-account`, `--clear-pid`, `--force`). |
| `claudiply bridge reattach [target]` | Print, `--exec`, or batch-launch into `tmux` (`--tmux [SESSION]`, `--all-dead`, `--include-worktrees`) reattach commands for local Remote Control sessions. |

</details>

<details>
<summary><strong>Diagnostics &amp; Cross-Platform Internals</strong></summary>

```sh
claudiply doctor           # Human-readable health report
claudiply doctor --strict  # Exit non-zero on warnings too (CI / shell checks)
claudiply doctor --json    # Machine-readable diagnostics
```

`doctor` checks `claude` CLI & launcher `$PATH`, symlinked Desktop session dirs (`ENOTDIR` trap), `claude-desk-*` launchers missing `CLAUDE_CONFIG_DIR` or pointing at symlinked `projects/`, and broken CLI symlinks/junctions.

| Platform | Launcher Dir | OS App Icons | Desktop Profiles Root | Sharing Mechanism |
| --- | --- | --- | --- | --- |
| **macOS** | `~/bin` | Color-badged `.app` in `~/Applications` | `~/Library/Application Support/Claude-*` | Symlinks |
| **Linux** | `~/.local/bin` (or `~/bin`) | `.desktop` + PNG/SVG icon | `${XDG_CONFIG_HOME:-~/.config}/Claude-*` | Symlinks *(headless defaults to `--cli-only`)* |
| **Windows** | `~/.local/bin` | `.lnk` + `.ico` shortcut | `%APPDATA%\Claude-*` *(direct `.exe` installer)* | NTFS junctions (`mklink /J`) + symlinks or hardlinks |

</details>

---

## More Projects

If you enjoy `claudiply`, check out two other projects I build:

### 🍱 [Bento](https://bento.page/) — the office suite that fits in a file
**[Try the live demo](https://bento.page/slides) · [GitHub (`nyblnet/bento`)](https://github.com/nyblnet/bento)**

Office documents used to be things you *owned*; now they're things you rent in someone's cloud. **Bento Slides** is a PowerPoint alternative packaged inside a single ~560 KB self-contained `.bento.html` file that carries its own viewer, morph presenter, live chart engine, and editor. Open it in any browser, edit, save (it rewrites itself), and email it—no account, no installer, no lock-in.

- **Built for AI workflows (including Claude Code):** your deck lives in a clean plaintext JSON block at the top of the file, so any coding agent can read and edit slides directly—and Claude Code users can install the `bento-slides` skill straight from `/plugin marketplace add nyblnet/bento`.
- **End-to-end encrypted live collaboration:** AES-GCM keys live only in the file, syncing over a blind relay with an in-house character-level CRDT—or toggle Offline mode so nothing ever leaves your machine.

### 🏮 [Maido](https://maido.place/) — walk around a town at dusk and talk to anyone
**[Play free in your browser at maido.place](https://maido.place/)**

When you're ready for a break from terminals and usage limits, step off the train at golden hour. **Maido** (毎度 — what a shopkeeper calls to a regular they recognise) is a family of 3D language-learning walking games: **11 towns at dusk across 9 languages** (Japanese, French, Spanish, English, Cantonese, Mandarin, Korean, German, and Portuguese).

- Walk anywhere—shopping streets, bakeries, train stations, back lanes—and **speak out loud or type** with the locals, who reply to what you actually said at your level.
- Run real errands that call for real sentences, with readings and meanings there when you want them and gone when you don't. **Free in your browser, no login required.**

---

## License

MIT — see [LICENSE](LICENSE).
