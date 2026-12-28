# claudiply

**Multiply your Claude Code CLI and Claude Desktop profiles — visualize parent–child session trees graphically, and move, clone, sync, import, resume, relocate, reparent, or repair sessions across accounts and interfaces.**

`claudiply` lets you run multiple Claude accounts side by side on one machine (separate work seats, work + personal, or backup accounts when you hit a usage limit) while sharing `CLAUDE.md`, `settings.json`, skills, plugins, prompt history, and project memory. Work however you like:

- **Graphical Web Workbench (`claudiply ui`)** — zero-dependency localhost UI (Dark & Light themes + `⌘K` Command Palette) with **Profiles** (color-badged OS App Icons + one-click Launch), **Board + collapsible Parent–Child Trees**, **Interactive SVG Graph**, **Remote Control Fleet Assembly**, and **Codex CLI / Antigravity (`agy`) Import & Export**. Try it risk-free anytime with **`claudiply ui --demo`**.
- **Full-Screen Split-Pane TUI (`claudiply tui`)** — keyboard-driven terminal tree navigator + live session inspector with subtree multi-select and dry-run confirmation modals.
- **Scriptable CLI** — every action supports `--dry-run`, `--yes`, `--json`, and `--with-children` / `--tree`.
- **Zero runtime dependencies** — pure Python 3.9+ standard library. Works on **macOS**, **Linux**, and **Windows**.

---

## Why `claudiply`?

Running more than one Claude account—or moving work between Claude Code CLI, Claude Desktop, and Remote Control—sounds simple until you hit Claude's undocumented traps:

1. **No duplicated skills, plugins, or project history.** Map a secondary profile (`work2`) onto an existing one (`work`) so `CLAUDE.md`, `settings.json`, `skills/`, `plugins/`, `projects/`, and `history.jsonl` stay unified while OAuth credentials and usage limits stay completely separate—or create a `--standalone` profile for full isolation.
2. **Dodges Claude Desktop's `CLAUDE_CONFIG_DIR` symlink refusal.** Claude Desktop refuses to launch child sessions if `$CLAUDE_CONFIG_DIR/projects` is a symlink. `claudiply` automatically points Desktop launchers at the real, non-symlinked base config directory while giving each CLI launcher its own isolated `CLAUDE_CONFIG_DIR`—and `claudiply doctor` catches misconfigured launchers for you.
3. **Dodges Claude Desktop's `ENOTDIR` save failure.** Symlinking `claude-code-sessions/` breaks Claude Desktop on save (`O_DIRECTORY | O_NOFOLLOW`). Instead, `claudiply sync` keeps real session directories in two-way sync (with optional `--watch` live mirroring, deletion tombstones, and automatic migration of legacy symlinks).
4. **Universal session & subtree movement (Desktop ↔ CLI, cross-account, & CWD relocation).** Move or clone sessions—and entire **`spawnedFrom` / `forkedFromSessionId` / `startChain` parent–child subtrees**—across Desktop profiles, promote bare CLI `.jsonl` sessions into Claude Desktop (`import-cli`), jump straight into Claude Code CLI (`resume`), relocate sessions to a new repo directory (`relocate`), or fix orphaned parent–child links (`reparent`). Subtree cloning automatically remaps internal parent–child and `peerReceipts` IDs and strips account-bound fields and `.jsonl` `bridge-session` records.
5. **Restore, reattach & assemble `claude remote-control` server fleets.** Recover corrupted or deleted `bridge-pointer.json` files from backups or `.jsonl` metadata, clear stale crashed PIDs, refresh stale `>4h` `--continue` pointers, reset expired pointers while rescuing local transcripts, and reassemble Desktop/CLI sessions or subtrees into live Remote Control CLI servers (`claudiply bridge assemble`).
6. **Zero-friction Day-1 UX & Cross-Harness Portability.** Every new Desktop profile automatically gets a native color-badged OS App Icon (macOS `.app`, Linux `.desktop`, Windows `.lnk`), one-click launch (`claudiply open <profile>` / Web UI **Launch**), and no-PATH CLI runner (`claudiply run <profile>`). Need to move a conversation across tools? Export and import sessions natively between **Claude**, **OpenAI Codex CLI**, **Antigravity (`agy`)**, and **Markdown**.

---

## Install

### macOS, Linux & Windows (`uv` or `pipx` — recommended)

```sh
# With uv (works on macOS, Linux, and Windows — creates a standalone `claudiply` command)
uv tool install git+https://github.com/nyblnet/claudiply

# Or try a fully seeded disposable demo sandbox without touching ~/.claude
uvx --from git+https://github.com/nyblnet/claudiply claudiply ui --demo

# Or launch directly against your local Claude profiles without installing
uvx --from git+https://github.com/nyblnet/claudiply claudiply ui

# Or with pipx (avoids Linux PEP 668 system-Python blocks)
pipx install git+https://github.com/nyblnet/claudiply
```

### Linux / macOS with Nix

```sh
# Run directly without installing
nix run github:nyblnet/claudiply -- ui

# Or install into your profile
nix profile install github:nyblnet/claudiply
```

### Single-file zipapp (`claudiply.pyz`)

Every GitHub Release attaches a zero-dependency `claudiply.pyz` executable that runs on any macOS, Linux, or Windows machine with Python 3.9+:

```sh
python3 claudiply.pyz ui
```

### Windows notes

- **Web Workbench (`claudiply ui`)** and all CLI workflows work natively on Windows with zero dependencies (using NTFS directory junctions for shared folders, hardlink fallback if Developer Mode is off, and dual `.cmd` + Git Bash launchers).
- **Full-screen TUI (`claudiply tui`)** uses Python's `curses` module, which is built in on macOS, Linux, and WSL2; on native Windows, install the optional `tui-win` extra (`uv tool install "git+https://github.com/nyblnet/claudiply[tui-win]"`) or use `claudiply ui` / the interactive wizard.

### From a local clone

```sh
git clone https://github.com/nyblnet/claudiply.git
cd claudiply
uv tool install .
```

---

## Three Ways to Work

### 1. Graphical Web Workbench (`claudiply ui`)

```sh
claudiply ui
```

Starts a localhost-only (`127.0.0.1`) stdlib HTTP server protected by a random per-session token and opens the workbench in your browser:

- **Profiles View *(default)*:** dedicated **Profiles** tab showing visual **Shared Config Families** vs **Standalone** profiles, a per-profile link matrix (`CLAUDE.md`, `settings.json`, `skills`, `plugins`, `projects`, `history.jsonl`), color-badged **OS App Icon** status, one-click **Launch** buttons, copyable launcher pills, and **`+ New Profile`** (with **Shared Setup** / **Isolated Sandbox** presets and a 6-color badge picker), **`Link / Unlink`**, **`Sync`**, **`Unshare`**, and **`Remove`** actions.
- **Board + Collapsible Trees:** side-by-side lanes for every **Desktop profile**, **CLI-only profile**, and **Claude Code CLI**, grouped by **Repo / CWD** with collapsible parent → child → grandchild trees, plus **`Import Codex / AGY`** and **`Export Codex/AGY…`** modals.
  - **Drag & drop** a session (or entire subtree with **Include children** enabled) across lanes to Move, Copy (hold `Alt` or toggle **Drag: Copy**), Import CLI → Desktop, or send Desktop → CLI.
  - **Drop onto any Repo pill** (top strip or repo header) to **Relocate CWD**.
  - **Drop onto another session card** in the same profile to **Reparent** it as a child.
- **Interactive Graph View:** pan/zoom SVG canvas visualizing `spawnedFrom` (solid), `forkedFromSessionId` / `startChain` (dashed), and optional `peerReceipts` (dotted) links. Click any node to highlight its lineage and select its full subtree.
- **Remote Control View:** inspect live, dead, stale, or broken `bridge-pointer.json` server sessions with one-click **Repair / Restore** and **Reset & Rescue to Desktop**.
- **Dry-run Plan Modal:** every drop or action previews exact changes and warnings before touching disk.

### 2. Full-Screen Split-Pane TUI (`claudiply tui`)

```sh
claudiply tui
```

A zero-dependency `curses` split-pane interface right in your terminal:
- **Top tabs** start on the **Profiles** view (jump back anytime with `P`) showing shared config families, symlink status, and launchers, and switch across Desktop profiles, **CLI**, and **Remote Control (`RC`)**.
- **Left pane** renders repo groups + collapsible parent–child trees (`←`/`→` fold, `/` filter keeping ancestors/descendants, `Space` multi-select, `S` select full subtree or repo).
- **Right pane** shows live metadata, parent/children/peer linkages, transcript/worktree details, and the CLI resume command (or shared config matrix & profile actions on the **Profiles** tab).
- **Context-aware keybinds** with dry-run plan confirmation modals: `m` Move · `c` Copy · `l` Relocate CWD · `i` Import CLI → Desktop · `g` Resume CLI · `p` Reparent/Detach · `P` Profiles tab (`n` New Profile · `e` Link/Unlink Base · `y` Sync · `u` Unshare · `x` Remove) · `f` Repair/Reset RC · `d` Doctor · `w` Open Web Workbench · `?` Help.

### 3. Guided Wizard & Scriptable CLI (`claudiply`)

Run `claudiply` with no arguments for the numbered wizard, or drive every workflow directly from the shell:

```sh
# Try everything in an isolated disposable sandbox (never touches ~/.claude)
claudiply ui --demo

# Create a secondary profile sharing config & projects with 'default' (with a blue OS App Icon)
claudiply new-profile work2 default --color blue

# Launch Claude Desktop or Claude Code CLI for a profile without touching $PATH
claudiply open work2
claudiply run work2 -- --resume <session-id>

# Export a Claude session to Codex CLI or Antigravity, or import one back into Claude
claudiply export local_a1b2c3d4 --to codex
claudiply import --from codex --list
claudiply import --from agy <id-prefix> work2

# Two-way sync Desktop Code sessions (or watch live)
claudiply sync default work2 --watch

# Inspect parent-child trees in the terminal
claudiply tree work --peers

# Move or clone an entire parent + children subtree to another account
claudiply copy local_a1b2c3d4 work2 --from work --with-children

# Relocate a session and all of its child sessions to a moved repo directory
claudiply relocate local_a1b2c3d4 ~/dev/new-location --with-children

# Check everything is healthy
claudiply doctor
```

---

## How Profile Mapping Works

When you run `claudiply new-profile work2 work`, `claudiply` resolves the canonical target of every shared item (preventing chained symlink hops) and separates shared workspace knowledge from per-account state:

| Shared with base profile | Isolated per profile / account |
| --- | --- |
| `CLAUDE.md` | `.claude.json` (OAuth account, org, machine identity) |
| `settings.json` | Keychain / credential state & usage limits |
| `skills/` | Desktop `--user-data-dir` (`Claude-<Name>/`) |
| `plugins/` | `claude-code-sessions/<account>/<org>/` (real dir, synced via `sync`) |
| `projects/` (CLI transcripts & memories) | Account-bound MCP connectors & Remote Control bridges |
| `history.jsonl` | |

Want zero sharing (for example, a separate personal or sandbox account)? Pass `--standalone`:

```sh
claudiply new-profile personal --standalone
```

---

## Command Reference

Global flags work before or after subcommands: `-n` / `--dry-run` (preview without writing), `--desk-root <path>`, `--account PROFILE=UUID`, and `-V` / `--version`.

### Visual Interfaces

| Command | What it does |
| --- | --- |
| `claudiply ui [--demo]` | Launch the local zero-dependency Web Workbench (`--demo` disposable sandbox, `--host`, `--port`, `--no-open`). Aliases: `web`, `gui`. |
| `claudiply tui [--demo]` | Launch the full-screen split-pane terminal TUI (`--demo` disposable sandbox; `curses` on macOS/Linux; clean fallback on Windows without `windows-curses`). |
| `claudiply tree [profile]` | Render parent–child session trees (`spawnedFrom` / `fork` / `startChain`) in the terminal (`--repo`, `-s/--search`, `-a/--all`, `--peers`, `--json`). Alias: `graph`. |

### Profiles

| Command | What it does |
| --- | --- |
| `claudiply new-profile [name] [base]` | Create a CLI + Desktop profile mapped onto `base` with a color-badged OS App Icon (`--color`, `--no-app-icon`, `--app-dir`, `--standalone`, `--cli-only`, `--desk`, `--desk-base <profile>`, `--no-desk-config`, `--bin-dir <dir>`). Aliases: `new`, `create-profile`. |
| `claudiply open <profile>` | Launch Claude Desktop for a profile directly (no `$PATH` setup required). Alias: `launch`. |
| `claudiply run <profile> [-- args...]` | Run `claude` CLI under a profile's `CLAUDE_CONFIG_DIR` directly (no `$PATH` setup required). |
| `claudiply install-icon <profile>` | Generate or recolor a native color-badged OS App Icon (macOS `.app` in `~/Applications`, Linux `.desktop` + PNG/SVG, Windows `.lnk` + `.ico`) (`--color`, `--app-dir`, `--remove`). Aliases: `app-icon`, `shortcut`. |
| `claudiply link-profile [profile] [base]` | Link an existing secondary profile's shared config & `projects/` onto `base` (safely backing up non-empty local files to `.pre-link-*` with `--force` and updating its Desktop launcher), or `--unlink` (`--copy-data`) to make it standalone. Aliases: `map-profile`, `link-profiles`. |
| `claudiply remove-profile [name]` | Safely remove a secondary profile and its launchers. Always unlinks symlinks and Windows junctions *before* deleting profile-local directories so shared base data is never touched. Refuses to delete `default`. Supports `--keep-data`, `--cli-only`, `--desk-only`. Aliases: `rm-profile`, `delete-profile`. |
| `claudiply profiles [--json]` | Show all discovered `CLI + Desktop`, `Desktop only`, and `CLI only` profiles, active accounts, session counts, and shared project families. Alias: `p`. |

### Sessions (Desktop ↔ Desktop, CLI ↔ Desktop, CLI ↔ CLI, Trees & Relocate)

| Command | What it does |
| --- | --- |
| `claudiply list [profile]` | List Desktop Code and/or CLI sessions (`--cli`, `--source desktop\|cli\|all`, `--unlinked`, `-s/--search`, `--repo`, `-a/--all`, `-l/--limit`, `--json`). Automatically lists CLI sessions when given a CLI-only profile. Alias: `ls`. |
| `claudiply show <session>` | Inspect a Desktop or CLI session (`--from`, `--cli`, `--json`): IDs, repo/CWD, transcript size, subagents, side-session notes, worktree leases, Desktop links, live PIDs, and copy-paste CLI resume command. Alias: `info`. |
| `claudiply move [session] [to-profile]` | Universally move session(s) across **Desktop ↔ Desktop**, **CLI → Desktop**, **Desktop → CLI**, or **CLI ↔ CLI** (`--from`, `--cli`, `--to-cli`, `--with-children`/`--tree`, `-n/--dry-run`, `-y/--yes`, `-f/--force`). Strips account-bound fields and `.jsonl` `bridge-session` records across accounts, and refuses to move active PIDs without `--force`. Alias: `mv`. |
| `claudiply copy [session] [to-profile]` | Clone session(s) independently across any Desktop or CLI profile (`--from`, `--cli`, `--to-cli`, `--with-children`/`--tree`) with fresh UUIDs, rewriting `sessionId` inside cloned `.jsonl` + subagents, stripping `bridge-session` records, and **remapping internal `spawnedFrom`, `forkedFromSessionId`, `startChain`, and `peerReceipts` IDs** when cloning a subtree. Alias: `cp`. |
| `claudiply import-cli [session] [to-profile]` | Promote Claude Code CLI session(s) (`.jsonl`) into a Claude Desktop Code sidebar—linking in place if sharing `projects/`, copying/moving across isolated profiles, or cloning with `--copy` (`--move`, `--title`, `--unlinked`, `--from`). Aliases: `promote`, `to-desktop`. |
| `claudiply resume [session]` | Continue any Desktop Code or CLI session directly in Claude Code CLI (`--from`, `--as <profile>`, `--cli`, `--transfer copy\|move` for isolated profiles, `--exec`, `--tmux [SESSION]`). Aliases: `to-cli`, `open-cli`. |
| `claudiply relocate [session] [new-dir]` | Change a Desktop or CLI session's working directory (or entire subtree with `--with-children`/`--tree`): moves `<uuid>.jsonl` (+ subagents) into `projects/<new-slug>/`, appends Claude Code's native `{"type": "relocated", ...}` record (plus optional `--rewrite-cwd`), updates `cwd`, `originCwd`, `folderPlace`, and `cwdMoves` across linked Desktop entries, and clears stale `gitAnchors` / worktree metadata (`--single-profile`, `--cli`). Aliases: `mv-cwd`, `rehome`. |
| `claudiply reparent <child> [new-parent]` | Re-link a Desktop session under a new parent (`--kind spawned\|fork`, with cycle detection) or detach it into a standalone root (`--detach`). Alias: `link`. |
| `claudiply export <session> --to <target>` | Export a Claude Desktop or CLI session to **OpenAI Codex CLI** (`codex` rollout `.jsonl` + `codex resume` command), **Antigravity** (`agy` YAML-frontmatter Markdown + optional `--live` push), or **Markdown** (`md`) (`--from`, `--cli`, `--out`, `--codex-home`, `--max-turns`, `--no-tools`, `--dry-run`, `--json`). Alias: `handoff`. |
| `claudiply import --from <source> [session] [profile]` | Discover (`--list`) or import **OpenAI Codex CLI** (`codex`) rollouts and **Antigravity** (`agy`) transcripts into any Claude Desktop + CLI (or `--to-cli`) profile (`--cwd`, `--title`, `--codex-home`, `--agy-dir`, `--max-turns`, `--no-tools`, `--dry-run`, `--json`). Alias: `import-external`. |
| `claudiply sync [profile-a] [profile-b]` | Two-way sync Desktop Code session metadata (`local_*.json`) and `side-session-notes/` between two profiles sharing `projects/`, preserving per-account connector/bridge fields and deletion tombstones. Pass `-w/--watch` (`--interval`) for live syncing. Auto-converts legacy symlinked session dirs to real dirs. Alias: `share`. |
| `claudiply unshare [profile]` | Convert a symlinked Desktop Code session folder back into an independent real directory (`--copy-sessions`). |

#### What moves cleanly across interfaces & accounts?

| Direction / Artifact | Supported? | How `claudiply` handles it |
| --- | --- | --- |
| **Desktop Code ↔ Desktop Code** *(single or subtree, cross-account)* | **Yes** | `move`, `copy`, `sync --watch`, `ui`, `tui` — transfers metadata, `.jsonl` + subagents, `side-session-notes/`, and worktree leases; `--with-children` keeps parent–child & peer graphs intact and remaps cloned IDs. |
| **Claude Code CLI → Desktop Code** *(same or cross-account)* | **Yes** | `import-cli` (or drag CLI → Desktop in `ui` / `i` in `tui`) — links in place when sharing `projects/` or transfers/clones `.jsonl` + subagents and synthesizes a native `recordKind: "ccd"` `local_*.json`. |
| **Desktop Code → Claude Code CLI** *(same or isolated profile)* | **Yes** | `resume` (`--as`, `--transfer`, `--exec`, `--tmux`) or `move`/`copy --to-cli` (or drag Desktop → CLI in `ui`). |
| **Claude Code CLI ↔ Claude Code CLI** *(isolated or same profile)* | **Yes** | `move`/`copy --cli --to-cli` (or `resume --as`) — moves or forks `.jsonl` + subagents cleanly. |
| **Change session working directory (CWD)** *(single or subtree)* | **Yes** | `relocate` (or drag onto a Repo pill in `ui` / `l` in `tui`) — moves `.jsonl` to the new encoded project slug, appends native `relocated` record, and updates linked Desktop `cwd`/`originCwd`/`folderPlace`/`cwdMoves`. |
| **Parent–child linkages** | **Yes** | `tree`, `reparent` (`--detach`), drag-onto-card reparenting in `ui`, `p` in `tui`, and automatic subtree cloning with ID remapping. |
| **Remote Control (`claude remote-control`) server sessions** | **Same account + local rescue** | `bridge list / rewrite / repair / reattach` — restores corrupt/missing pointers, clears stale PIDs, fixes `>4h` cutoff, or `--reset --rescue-to-desktop` when server IDs expire. |
| **Cross-harness (`Codex CLI` ↔ `Claude` ↔ `Antigravity (agy)`)** | **Yes** | `export` / `import` (and Web UI **Import Codex / AGY** / **Export Codex/AGY…**) convert turns and tool call summaries cleanly across native session formats plus portable Markdown. |
| **Desktop Chat tab (claude.ai cloud chats)** | **No** | Stored server-side on Anthropic's servers, not as local `.jsonl` transcripts. |

### Remote Control Bridges (`claude remote-control`)

Manage and repair local `bridge-pointer.json` server sessions from the Web Workbench (`claudiply ui`), TUI (`claudiply tui`), interactive menu (`claudiply bridge` / `claudiply rc`), or subcommands:

| Command | What it does |
| --- | --- |
| `claudiply bridge list [profile]` | Discover `bridge-pointer.json` files across all CLI profiles (deduplicating shared `projects/`), reconstruct sibling `bridge-cse_*` worktree directories, and report live PIDs, stale (`>4h`) pointers for `--continue`, backups, and account mismatches (`-r/--repo`, `--live`, `--dead`, `--json`). |
| `claudiply bridge repair [target]` | Diagnose and restore broken `claude remote-control` server sessions: recovers corrupt or deleted `bridge-pointer.json` from `.bak-*` backups, clears dead `pid`/`procStart`, backfills missing worktree `dir` paths, syncs account/machine IDs (`--update-account`), refreshes stale `>4h` mtimes so `--continue` works, or `--reset` archives expired server pointers while rescuing local `.jsonl` transcripts (`--rescue-to-desktop <profile>`). Supports `--all`, `--reattach`, `--exec`, `--tmux`, `--json`. Aliases: `restore`, `heal`, `fix`. |
| `claudiply bridge rewrite [target]` | Safely rewrite `bridge-pointer.json` with a timestamped `.bak-*` backup and atomic write (`-p/--profile`, `--session-id`, `--env-id`, `--dir`, `--update-account`, `--clear-pid`). Refuses to overwrite a live process without `--force`. |
| `claudiply bridge assemble [session...]` | Reassemble Desktop or CLI sessions (and `--with-children` subtrees) into live `claude remote-control` CLI servers (`--as <profile>`, `--bg`, `--reconstruct`, `--listener`, `--spawn worktree\|same-dir\|session`, `--exec`, `--tmux [SESSION]`, `--dry-run`, `--json`). Aliases: `serve`, `fleet`. |
| `claudiply bridge reattach [target]` | Reattach local Remote Control session(s) from the shell via `claude remote-control --session-id <id>` (or `--mode continue`). Prints exact commands by default, replaces the current shell with `--exec`, or batch-launches dead bridges into named `tmux` windows with `--tmux [SESSION]` (`--all-dead`, `--include-worktrees`). |

### Diagnostics

```sh
claudiply doctor           # Human-readable health report
claudiply doctor --strict  # Exit non-zero on warnings too (CI / shell checks)
claudiply doctor --json    # Machine-readable diagnostics
```

`doctor` checks:
- `claude` CLI and your launcher bin directory on `PATH`
- Symlinked Desktop session folders (`ENOTDIR` save trap)
- `claude-desk-*` launchers missing `CLAUDE_CONFIG_DIR` or pointing at a directory whose `projects/` is a symlink
- Broken CLI config symlinks or junctions

---

## Cross-Platform Notes

| Platform | Launcher directory | Launcher scripts | Desktop profiles root | Sharing mechanism |
| --- | --- | --- | --- | --- |
| **macOS** | `~/bin` | `zsh` (`open -n -a "Claude" --env CLAUDE_CONFIG_DIR=... --args --user-data-dir=...`) | `~/Library/Application Support/Claude-*` | Symlinks |
| **Linux** | `~/.local/bin` (or `~/bin` if already used) | POSIX `sh` (headless servers without `DISPLAY`/`WAYLAND_DISPLAY` default to `--cli-only` unless `--desk` is passed) | `${XDG_CONFIG_HOME:-~/.config}/Claude-*` | Symlinks |
| **Windows** | `~/.local/bin` | Both POSIX scripts (Git Bash / MSYS2) and `.cmd` launchers (PowerShell / CMD) | `%APPDATA%\Claude-*` *(requires direct `.exe` installer; Store MSIX virtualizes `AppData`)* | NTFS directory junctions (`mklink /J`, no admin needed) + file symlinks (with Developer Mode) or hardlinks |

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
