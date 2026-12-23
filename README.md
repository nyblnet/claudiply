# claudiply

**Multiply your Claude Code CLI and Claude Desktop profiles — and move, clone, sync, import, resume, relocate, or repair sessions across accounts and interfaces.**

`claudiply` lets you run multiple Claude accounts side by side on one machine (separate work seats, work + personal, or backup accounts when you hit a usage limit) while sharing `CLAUDE.md`, `settings.json`, skills, plugins, prompt history, and project memory. It moves and clones sessions seamlessly across **Desktop ↔ Desktop**, **CLI → Desktop**, **Desktop → CLI**, and **CLI ↔ CLI** (even across isolated accounts), changes session working directories cleanly, and inspects, rewrites, repairs, or reattaches Remote Control (`claude remote-control`) server sessions right from your shell.

- **Zero runtime dependencies** — pure Python 3.9+ standard library (`src/claudiply/cli.py` even runs standalone as a single file).
- **Interactive TUI + scriptable CLI** — run `claudiply` for guided menus, or script every action with `--dry-run`, `--yes`, and `--json`.
- **Cross-platform** — native support for **macOS**, **Linux**, and **Windows**.

---

## Why `claudiply`?

Running more than one Claude account—or switching between Claude Code CLI, Claude Desktop, and Remote Control—sounds simple until you hit Claude's undocumented traps:

1. **No duplicated skills, plugins, or project history.** Map a secondary profile (`work2`) onto an existing one (`work`) so `CLAUDE.md`, `settings.json`, `skills/`, `plugins/`, `projects/`, and `history.jsonl` stay unified while OAuth credentials and usage limits stay completely separate—or create a `--standalone` profile for full isolation.
2. **Dodges Claude Desktop's `CLAUDE_CONFIG_DIR` symlink refusal.** Claude Desktop refuses to launch child sessions if `$CLAUDE_CONFIG_DIR/projects` is a symlink. `claudiply` automatically points Desktop launchers at the real, non-symlinked base config directory while giving each CLI launcher its own isolated `CLAUDE_CONFIG_DIR`—and `claudiply doctor` catches misconfigured launchers for you.
3. **Dodges Claude Desktop's `ENOTDIR` save failure.** Symlinking `claude-code-sessions/` breaks Claude Desktop on save (`O_DIRECTORY | O_NOFOLLOW`). Instead, `claudiply sync` keeps real session directories in two-way sync (with optional `--watch` live mirroring, deletion tombstones, and automatic migration of legacy symlinks).
4. **Universal session movement (Desktop ↔ CLI, same or cross-account).** Move or clone sessions between Desktop profiles, promote bare CLI `.jsonl` sessions into Claude Desktop (`import-cli`), jump straight from any Desktop session into Claude Code CLI (`resume`), or relocate a session to a new working directory (`relocate`)—automatically stripping account-bound connector and `bridge-session` records when crossing accounts.
5. **Restore & reattach broken `claude remote-control` server sessions.** Recover corrupted or deleted `bridge-pointer.json` files from `.bak-*` backups, clear stale crashed PIDs, backfill missing worktree `dir` fields, refresh stale `>4h` `--continue` pointers, reset expired server pointers while rescuing local transcripts into CLI or Desktop, and batch-reattach dead bridges via `--exec` or `tmux`.

---

## Install

```sh
# With uv (recommended — installs a standalone `claudiply` command on macOS, Linux, and Windows)
uv tool install git+https://github.com/nyblnet/claudiply

# Or with pipx
pipx install git+https://github.com/nyblnet/claudiply

# Or download the single zero-dependency script directly
curl -fsSL https://raw.githubusercontent.com/nyblnet/claudiply/main/src/claudiply/cli.py -o claudiply
chmod +x claudiply
```

To install from a local clone:

```sh
git clone https://github.com/nyblnet/claudiply.git
cd claudiply
uv tool install .
```

---

## Quickstart

### Interactive TUI

Run `claudiply` with no arguments to see all discovered profiles and open the guided menu:

```text
Claude Profiles

  Profile    Type           Account                      Sessions          Shared Projects
  ------------------------------------------------------------------------------------------
  default    CLI + Desktop  alex@example.com             14 active (+3)    work2
  work2      CLI + Desktop  alex-2@example.com           14 active         default
  personal   CLI + Desktop  home@example.com             5 active          isolated
  sandbox    CLI only       sandbox@example.com          -                 isolated

What would you like to do?
  1. Move session(s) across profiles or CLI <-> Desktop
  2. Copy (clone) session(s) across profiles or CLI <-> Desktop
  3. Import a Claude Code CLI session into Claude Desktop (CLI -> Desktop)
  4. Resume a Desktop or CLI session in Claude Code CLI (Desktop/CLI -> CLI)
  5. Change a session's working directory (relocate CWD)
  6. Sync Desktop Code sessions between two profiles
  7. Create a new Claude profile (CLI + Desktop)
  8. Remove a profile
  9. Manage / repair Remote Control server sessions (list / rewrite / repair / reattach)
  10. Browse / search sessions (Desktop & CLI)
  11. Run health check (doctor)
  q. Quit
```

### 60-second CLI walkthrough

1. **Create a second profile** sharing config and project memory with your existing `default` (or `work`) profile:

   ```sh
   claudiply new-profile work2 default
   ```

   This creates:
   - `~/.claude-work2/` mapped directly onto `~/.claude/`'s shared items (unrolling multi-hop symlinks) with isolated credentials
   - A `claude-work2` CLI launcher (`CLAUDE_CONFIG_DIR=~/.claude-work2`)
   - A `claude-desk-work2` Desktop launcher (isolated `--user-data-dir` + real base `CLAUDE_CONFIG_DIR`)

2. **Sign into the new account once:**

   Quit other Claude Desktop windows briefly during the initial OAuth callback, launch `claude-desk-work2`, and sign in. Afterwards, you can run both Desktop apps side by side.

3. **Sync existing Desktop Code sessions over** (or keep them live-synced):

   ```sh
   claudiply sync default work2
   claudiply sync default work2 --watch
   ```

4. **Check your setup:**

   ```sh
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

### Profiles

| Command | What it does |
| --- | --- |
| `claudiply new-profile [name] [base]` | Create a CLI + Desktop profile mapped onto `base` (or `--standalone`, `--cli-only`, `--desk`, `--desk-base <profile>`, `--no-desk-config`, `--bin-dir <dir>`). Aliases: `new`, `create-profile`. |
| `claudiply remove-profile [name]` | Safely remove a secondary profile and its launchers. Always unlinks symlinks and Windows junctions *before* deleting profile-local directories so shared base data is never touched. Refuses to delete `default`. Supports `--keep-data`, `--cli-only`, `--desk-only`. Aliases: `rm-profile`, `delete-profile`. |
| `claudiply profiles [--json]` | Show all discovered `CLI + Desktop`, `Desktop only`, and `CLI only` profiles, active accounts, session counts, and shared project families. Alias: `p`. |

### Sessions (Desktop ↔ Desktop, CLI ↔ Desktop, CLI ↔ CLI, & Relocate)

| Command | What it does |
| --- | --- |
| `claudiply list [profile]` | List Desktop Code and/or CLI sessions (`--cli`, `--source desktop\|cli\|all`, `--unlinked`, `-s/--search`, `--repo`, `-a/--all`, `-l/--limit`, `--json`). Automatically lists CLI sessions when given a CLI-only profile. Alias: `ls`. |
| `claudiply show <session>` | Inspect a Desktop or CLI session (`--from`, `--cli`, `--json`): IDs, repo/CWD, transcript size, subagents, side-session notes, worktree leases, Desktop links, live PIDs, and copy-paste CLI resume command. Alias: `info`. |
| `claudiply move [session] [to-profile]` | Universally move session(s) across **Desktop ↔ Desktop**, **CLI → Desktop**, **Desktop → CLI**, or **CLI ↔ CLI** (`--from`, `--cli`, `--to-cli`, `-n/--dry-run`, `-y/--yes`, `-f/--force`). Transfers transcripts, subagents, `side-session-notes/`, and `git-worktrees.json` leases, strips account-bound fields and `.jsonl` `bridge-session` records across accounts, and refuses to move active PIDs without `--force`. Alias: `mv`. |
| `claudiply copy [session] [to-profile]` | Clone session(s) independently across any Desktop or CLI profile (`--from`, `--cli`, `--to-cli`) with fresh Desktop & CLI UUIDs, rewriting `sessionId` inside the cloned `.jsonl` transcript and subagent files and stripping `bridge-session` records. Alias: `cp`. |
| `claudiply import-cli [session] [to-profile]` | Promote Claude Code CLI session(s) (`.jsonl`) into a Claude Desktop Code sidebar—linking in place if sharing `projects/`, copying/moving across isolated profiles, or cloning with `--copy` (`--move`, `--title`, `--unlinked`, `--from`). Aliases: `promote`, `to-desktop`. |
| `claudiply resume [session]` | Continue any Desktop Code or CLI session directly in Claude Code CLI (`--from`, `--as <profile>`, `--cli`, `--transfer copy\|move` for isolated profiles, `--exec`, `--tmux [SESSION]`). Aliases: `to-cli`, `open-cli`. |
| `claudiply relocate [session] [new-dir]` | Change a Desktop or CLI session's working directory: moves `<uuid>.jsonl` (+ subagents) into `projects/<new-slug>/`, appends Claude Code's native `{"type": "relocated", ...}` record (plus optional `--rewrite-cwd`), updates `cwd`, `originCwd`, `folderPlace`, and `cwdMoves` across linked Desktop entries, and clears stale `gitAnchors` / worktree metadata (`--single-profile`, `--cli`). Aliases: `mv-cwd`, `rehome`. |
| `claudiply sync [profile-a] [profile-b]` | Two-way sync Desktop Code session metadata (`local_*.json`) and `side-session-notes/` between two profiles sharing `projects/`, preserving per-account connector/bridge fields and deletion tombstones. Pass `-w/--watch` (`--interval`) for live syncing. Auto-converts legacy symlinked session dirs to real dirs. Alias: `share`. |
| `claudiply unshare [profile]` | Convert a symlinked Desktop Code session folder back into an independent real directory (`--copy-sessions`). |

#### What moves cleanly across interfaces & accounts?

| Direction / Artifact | Supported? | How `claudiply` handles it |
| --- | --- | --- |
| **Desktop Code ↔ Desktop Code** *(same or cross-account)* | **Yes** | `move`, `copy`, `sync --watch` — transfers metadata, `.jsonl` + subagents, `side-session-notes/`, and worktree leases; strips account-bound fields and `bridge-session` records. |
| **Claude Code CLI → Desktop Code** *(same or cross-account)* | **Yes** | `import-cli` (or `move`/`copy --cli`) — links in place when sharing `projects/` or transfers/clones `.jsonl` + subagents and synthesizes a native `recordKind: "ccd"` `local_*.json`. |
| **Desktop Code → Claude Code CLI** *(same or isolated profile)* | **Yes** | `resume` (`--as`, `--transfer`, `--exec`, `--tmux`) or `move`/`copy --to-cli`. |
| **Claude Code CLI ↔ Claude Code CLI** *(isolated or same profile)* | **Yes** | `move`/`copy --cli --to-cli` (or `resume --as`) — moves or forks `.jsonl` + subagents cleanly. |
| **Change session working directory (CWD)** | **Yes** | `relocate` — moves `.jsonl` to the new encoded project slug, appends native `relocated` record, and updates linked Desktop `cwd`/`originCwd`/`folderPlace`/`cwdMoves`. |
| **Remote Control (`claude remote-control`) server sessions** | **Same account + local rescue** | `bridge list / rewrite / repair / reattach` — restores corrupt/missing pointers, clears stale PIDs, fixes `>4h` cutoff, or `--reset --rescue-to-desktop` when server IDs expire. |
| **Desktop Chat tab (claude.ai cloud chats)** | **No** | Stored server-side on Anthropic's servers, not as local `.jsonl` transcripts. |

### Remote Control Bridges (`claude remote-control`)

Manage and repair local `bridge-pointer.json` server sessions from either the interactive menu (`claudiply bridge` / `claudiply rc`) or subcommands:

| Command | What it does |
| --- | --- |
| `claudiply bridge list [profile]` | Discover `bridge-pointer.json` files across all CLI profiles (deduplicating shared `projects/`), reconstruct sibling `bridge-cse_*` worktree directories, and report live PIDs, stale (`>4h`) pointers for `--continue`, backups, and account mismatches (`-r/--repo`, `--live`, `--dead`, `--json`). |
| `claudiply bridge repair [target]` | Diagnose and restore broken `claude remote-control` server sessions: recovers corrupt or deleted `bridge-pointer.json` from `.bak-*` backups, clears dead `pid`/`procStart`, backfills missing worktree `dir` paths, syncs account/machine IDs (`--update-account`), refreshes stale `>4h` mtimes so `--continue` works, or `--reset` archives expired server pointers while rescuing local `.jsonl` transcripts (`--rescue-to-desktop <profile>`). Supports `--all`, `--reattach`, `--exec`, `--tmux`, `--json`. Aliases: `restore`, `heal`, `fix`. |
| `claudiply bridge rewrite [target]` | Safely rewrite `bridge-pointer.json` with a timestamped `.bak-*` backup and atomic write (`-p/--profile`, `--session-id`, `--env-id`, `--dir`, `--update-account`, `--clear-pid`). Refuses to overwrite a live process without `--force`. |
| `claudiply bridge reattach [target]` | Reattach local Remote Control session(s) from the shell via `claude remote-control --session-id <id>` (or `--mode continue`). Prints exact commands by default, replaces the current shell with `--exec`, or batch-launches dead bridges into named `tmux` windows with `--tmux [SESSION]` (`--all-dead`, `--include-worktrees`). |

Examples:

```sh
# Open the interactive Remote Control menu
claudiply bridge

# Diagnose and auto-repair all broken/stale Remote Control pointers
claudiply bridge repair --all --update-account

# Archive an expired server pointer and rescue its local transcripts into Desktop
claudiply bridge repair myrepo --reset --rescue-to-desktop work

# Batch-reattach every dead Remote Control session into a tmux session
claudiply bridge reattach --all-dead --tmux claude-rc
```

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
