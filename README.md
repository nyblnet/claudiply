# claudiply

**Multiply your Claude Code CLI and Claude Desktop profiles — without duplicating your setup or losing your sessions.**

`claudiply` lets you run multiple Claude accounts side by side on one machine (separate work seats, work + personal, or backup accounts when you hit a usage limit) while sharing `CLAUDE.md`, `settings.json`, skills, plugins, prompt history, and project memory. It also inspects, moves, clones, and two-way syncs Claude Code Desktop sessions between profiles, and lets you inspect, rewrite, or reattach Remote Control `bridge-pointer.json` sessions right from your shell.

- **Zero runtime dependencies** — pure Python 3.9+ standard library (`src/claudiply/cli.py` even runs standalone as a single file).
- **Interactive TUI + scriptable CLI** — run `claudiply` for guided menus, or script every action with `--dry-run`, `--yes`, and `--json`.
- **Cross-platform** — native support for **macOS**, **Linux**, and **Windows**.

---

## Why `claudiply`?

Running more than one Claude account on the same machine sounds simple until you hit Claude Desktop's undocumented traps:

1. **No duplicated skills, plugins, or project history.** Map a secondary profile (`work2`) onto an existing one (`work`) so `CLAUDE.md`, `settings.json`, `skills/`, `plugins/`, `projects/`, and `history.jsonl` stay unified while OAuth credentials and usage limits stay completely separate—or create a `--standalone` profile for full isolation.
2. **Dodges Claude Desktop's `CLAUDE_CONFIG_DIR` symlink refusal.** Claude Desktop refuses to launch child sessions if `$CLAUDE_CONFIG_DIR/projects` is a symlink. `claudiply` automatically points Desktop launchers at the real, non-symlinked base config directory while giving each CLI launcher its own isolated `CLAUDE_CONFIG_DIR`—and `claudiply doctor` catches misconfigured launchers for you.
3. **Dodges Claude Desktop's `ENOTDIR` save failure.** Symlinking `claude-code-sessions/` breaks Claude Desktop on save (`O_DIRECTORY | O_NOFOLLOW`). Instead, `claudiply sync` keeps real session directories in two-way sync (with optional `--watch` live mirroring, deletion tombstones, and automatic migration of legacy symlinks).
4. **Move or clone sessions across accounts cleanly.** Transfer Desktop Code sessions, CLI `.jsonl` transcripts, subagent logs, `side-session-notes/`, and `git-worktrees.json` leases across profiles—automatically stripping account-bound connector and bridge fields so nothing breaks in the target account.
5. **Shell recovery for Remote Control bridges.** Discover every `bridge-pointer.json` across profiles (including sibling `bridge-cse_*` worktrees), safely rewrite pointers with timestamped `.bak-*` backups, and batch-reattach dead sessions via `--exec` or `tmux`.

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

What would you like to do?
  1. Move session(s) to another profile/account
  2. Copy (clone) session(s) to another profile/account
  3. Sync Desktop Code sessions between two profiles
  4. Create a new Claude profile (CLI + Desktop)
  5. Remove a profile
  6. Manage Remote Control bridge pointers (list / rewrite / reattach)
  7. Browse / search sessions
  8. Run health check (doctor)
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

### Desktop Code Sessions

| Command | What it does |
| --- | --- |
| `claudiply list [profile]` | List Desktop Code sessions (`-s/--search`, `--repo`, `-a/--all` including archived, `-l/--limit`, `--json`). Alias: `ls`. |
| `claudiply show <session>` | Inspect session IDs, repo path, transcript size, side-session notes, worktree leases, and live running PIDs (`--from`, `--json`). Alias: `info`. |
| `claudiply move [session] [to-profile]` | Move session(s) between profiles/accounts, same-family or cross-family (`--from`, `-n/--dry-run`, `-y/--yes`, `-f/--force`). Refuses to move a live running session unless `--force` is given. Alias: `mv`. |
| `claudiply copy [session] [to-profile]` | Independently clone session(s) with fresh Desktop & CLI UUIDs, rewriting `sessionId` inside the cloned `.jsonl` transcript and subagent files so copies never collide. Alias: `cp`. |
| `claudiply sync [profile-a] [profile-b]` | Two-way sync Desktop Code session metadata (`local_*.json`) and `side-session-notes/` between two profiles sharing `projects/`, preserving per-account connector/bridge fields and deletion tombstones. Pass `-w/--watch` (`--interval`) for live syncing. Auto-converts legacy symlinked session dirs to real dirs. Alias: `share`. |
| `claudiply unshare [profile]` | Convert a symlinked Desktop Code session folder back into an independent real directory (`--copy-sessions`). |

#### What moves cleanly across accounts?

| Artifact | Cross-account behavior |
| --- | --- |
| Local CLI transcripts (`~/.claude*/projects/<repo>/<uuid>.jsonl`) & subagent logs | **Moves & clones cleanly** (`copy` mints fresh UUIDs and rewrites `sessionId`). |
| Desktop Code sidebar entries (`local_*.json`) & `side-session-notes/` | **Moves, clones & syncs cleanly** (`claudiply` writes atomically and updates `git-worktrees.json` leases). |
| Account-bound metadata (`bridgeSessionIds`, `remoteMcpServersConfig`, `connectorKeyHolders`, cross-org `startedFromEnvironmentId`) | **Stripped automatically** on transfer so the target account starts clean. |
| Server-side Remote Control IDs (`session_*`, `env_*`) & cloud Chats | **Bound to the owning Anthropic account/org** — cannot transfer server-side; start or reattach a fresh Remote Control session under the target account instead. |

### Remote Control Bridges

Manage local `bridge-pointer.json` files from either the interactive wizard (`claudiply bridge` or `claudiply rc` in a terminal) or subcommands:

| Command | What it does |
| --- | --- |
| `claudiply bridge list [profile]` | Discover `bridge-pointer.json` files across all CLI profiles (deduplicating shared `projects/`), reconstruct sibling `bridge-cse_*` worktree directories, and report live PIDs, stale (`>4h`) pointers for `--continue`, backups, and account mismatches (`-r/--repo`, `--live`, `--dead`, `--json`). |
| `claudiply bridge rewrite [target]` | Safely rewrite `bridge-pointer.json` with a timestamped `.bak-*` backup and atomic write. Supports `-p/--profile`, `--session-id`, `--env-id`, `--dir`, `--update-account` (refreshes `machineId`/`accountUuid`/`organizationUuid` from the profile's `.claude.json`), and `--clear-pid`. Refuses to overwrite an active `remote-control` process without `--force`. |
| `claudiply bridge reattach [target]` | Reattach local Remote Control session(s) from the shell via `claude remote-control --session-id <id>` (or `--mode continue`). Prints exact commands by default, replaces the current shell with `--exec`, or batch-launches dead bridges into named `tmux` windows with `--tmux [SESSION]` (`--all-dead`, `--include-worktrees`). |

Examples:

```sh
# Open the interactive Remote Control menu
claudiply bridge

# Inspect all pointers across profiles
claudiply bridge list

# Update a pointer safely (creates bridge-pointer.json.bak-... first)
claudiply bridge rewrite myrepo --session-id session_01ABC --env-id env_01XYZ --update-account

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
