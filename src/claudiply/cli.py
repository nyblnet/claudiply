#!/usr/bin/env python3
"""claudiply — Multiply your Claude Code CLI & Desktop profiles and inspect,
move, copy, sync, import, or resume sessions across profiles and accounts
(macOS, Linux, Windows).

Run with no arguments for an interactive wizard, or use subcommands:
  claudiply new-profile [name] [base-profile] [--cli-only | --desk] [--standalone]
  claudiply remove-profile [name] [--cli-only | --desk-only] [--keep-data]
  claudiply profiles
  claudiply list [profile] [--cli | --source desktop|cli|all] [--search TEXT]
  claudiply show <session>
  claudiply move [session] [to-profile] [--from PROFILE] [--cli] [--to-cli] [--dry-run]
  claudiply copy [session] [to-profile] [--from PROFILE] [--cli] [--to-cli] [--dry-run]
  claudiply import-cli [session] [to-profile] [--from PROFILE] [--copy | --move]
  claudiply resume [session] [--as PROFILE] [--exec | --tmux]
  claudiply sync [profile-a] [profile-b] [--watch] [--dry-run]
  claudiply bridge [list | rewrite | reattach]
  claudiply doctor [--strict]
"""

from __future__ import annotations

import argparse
import glob
import json
import os
import platform
import re
import shlex
import shutil
import stat
import struct
import subprocess
import sys
import tempfile
import time
import uuid
import zlib
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

UUID_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)
__version__ = "0.4.2"
ACCOUNT_STRIP_KEYS_SAME_ORG = (
    "bridgeSessionIds",
    "remoteMcpServersConfig",
    "connectorKeyHolders",
)
ACCOUNT_STRIP_KEYS_DIFF_ORG = ACCOUNT_STRIP_KEYS_SAME_ORG + (
    "startedFromEnvironmentId",
)


# ---------------------------------------------------------------------------
# Terminal styling & formatting helpers
# ---------------------------------------------------------------------------

def exec_replace(exe: str, argv: Sequence[str], env: Dict[str, str], cwd: str) -> int:
    """Launch an interactive child command, replacing the process on POSIX and running cleanly on Windows."""
    if sys.platform == "win32":
        res = subprocess.run([exe, *argv[1:]], cwd=cwd, env=env)
        return int(res.returncode)
    os.chdir(cwd)
    os.execvpe(exe, [exe, *argv[1:]], env)
    return 0  # unreachable on POSIX


def _init_console_utf8_and_ansi() -> bool:
    """Configure UTF-8 output and detect ANSI color support across macOS, Linux, and Windows."""
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass
    if not sys.stdout.isatty() or os.environ.get("NO_COLOR"):
        return False
    if platform.system().lower() != "windows":
        return True
    if os.environ.get("WT_SESSION") or os.environ.get("ANSICON") or os.environ.get("TERM"):
        return True
    try:
        import ctypes
        kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
        handle = kernel32.GetStdHandle(-11)  # STD_OUTPUT_HANDLE
        mode = ctypes.c_uint32()
        if kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
            if kernel32.SetConsoleMode(handle, mode.value | 0x0004):  # ENABLE_VIRTUAL_TERMINAL_PROCESSING
                return True
    except Exception:
        pass
    return False


class Style:
    def __init__(self, enabled: Optional[bool] = None) -> None:
        if enabled is None:
            enabled = _init_console_utf8_and_ansi()
        self.on = enabled

    def _wrap(self, code: str, text: str) -> str:
        return f"\033[{code}m{text}\033[0m" if self.on else text

    def bold(self, s: str) -> str:
        return self._wrap("1", s)

    def dim(self, s: str) -> str:
        return self._wrap("2", s)

    def cyan(self, s: str) -> str:
        return self._wrap("36", s)

    def green(self, s: str) -> str:
        return self._wrap("32", s)

    def yellow(self, s: str) -> str:
        return self._wrap("33", s)

    def red(self, s: str) -> str:
        return self._wrap("31", s)

    def magenta(self, s: str) -> str:
        return self._wrap("35", s)


ST = Style()


def term_width() -> int:
    try:
        return max(60, shutil.get_terminal_size((100, 24)).columns)
    except Exception:
        return 100


def trunc(text: str, width: int) -> str:
    text = text.replace("\n", " ").strip()
    if width <= 1:
        return text[:width]
    if len(text) <= width:
        return text
    return text[: width - 1] + "…"


def short_path(path: str) -> str:
    home = str(Path.home())
    if path == home:
        return "~"
    if path.startswith(home + os.sep):
        return "~" + path[len(home):]
    return path


def human_age(ts_ms: Optional[float]) -> str:
    if not ts_ms:
        return "unknown"
    delta = max(0.0, time.time() - (ts_ms / 1000.0))
    if delta < 60:
        return "just now"
    if delta < 3600:
        return f"{int(delta // 60)}m ago"
    if delta < 86400:
        return f"{int(delta // 3600)}h ago"
    if delta < 86400 * 30:
        return f"{int(delta // 86400)}d ago"
    if delta < 86400 * 365:
        return f"{int(delta // (86400 * 30))}mo ago"
    return f"{int(delta // (86400 * 365))}y ago"


def human_bytes(n: int) -> str:
    size = float(n)
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024 or unit == "GB":
            return f"{int(size)} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024.0
    return f"{n} B"


def atomic_write_json(path: Path, data: Any, indent: Any = 2, mode: int = 0o600) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".tmp-", suffix=".json", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=indent, ensure_ascii=False)
            f.write("\n")
        try:
            os.chmod(tmp_name, mode)
        except OSError:
            pass
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def load_json_safe(path: Path) -> Optional[Dict[str, Any]]:
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else None
    except Exception:
        return None


# ---------------------------------------------------------------------------
# OS paths & profile discovery
# ---------------------------------------------------------------------------

def detect_os_name() -> str:
    sys_name = platform.system().lower()
    if sys_name == "darwin":
        return "macos"
    if sys_name == "windows":
        return "windows"
    return "linux"


def default_desk_root() -> Path:
    os_name = detect_os_name()
    if os_name == "macos":
        return Path.home() / "Library" / "Application Support"
    if os_name == "windows":
        appdata = os.environ.get("APPDATA")
        return Path(appdata) if appdata else Path.home() / "AppData" / "Roaming"
    xdg = os.environ.get("XDG_CONFIG_HOME")
    return Path(xdg) if xdg else Path.home() / ".config"


def discover_cli_accounts() -> Tuple[Dict[str, Dict[str, str]], Dict[str, Path]]:
    """Scan ~/.claude.json and ~/.claude-*/.claude.json for accountUuid -> info."""
    home = Path.home()
    by_account: Dict[str, Dict[str, str]] = {}
    cli_dirs: Dict[str, Path] = {}

    if (home / ".claude").is_dir():
        cli_dirs["default"] = home / ".claude"
    for p in sorted(home.glob(".claude-*")):
        if p.is_dir():
            suffix = p.name[len(".claude-"):].lower()
            cli_dirs[suffix] = p

    json_candidates: List[Tuple[str, Path]] = []
    if (home / ".claude.json").is_file():
        json_candidates.append(("default", home / ".claude.json"))
    for suffix, cdir in cli_dirs.items():
        cj = cdir / ".claude.json"
        if cj.is_file():
            json_candidates.append((suffix, cj))

    for suffix, path in json_candidates:
        data = load_json_safe(path)
        if not data:
            continue
        oa = data.get("oauthAccount")
        if not isinstance(oa, dict):
            continue
        acc = oa.get("accountUuid")
        org = oa.get("organizationUuid")
        email = oa.get("emailAddress") or ""
        if acc:
            info = by_account.setdefault(acc, {})
            if email and not info.get("email"):
                info["email"] = email
            if org and not info.get("org"):
                info["org"] = org
            info.setdefault("cli_profile", suffix)

    return by_account, cli_dirs


def detect_cli_dir_from_launcher(profile_name: str) -> Tuple[Optional[Path], Optional[str]]:
    """Inspect ~/bin/claude-desk-<name> or ~/.local/bin/claude-desk-<name> for CLAUDE_CONFIG_DIR."""
    wrapper = "claude-desk" if profile_name == "default" else f"claude-desk-{profile_name}"
    home = Path.home()
    candidates = [
        home / "bin" / wrapper,
        home / ".local" / "bin" / wrapper,
        home / "bin" / f"{wrapper}.cmd",
        home / ".local" / "bin" / f"{wrapper}.cmd",
    ]
    found_launcher: Optional[str] = None
    for cand in candidates:
        if cand.is_file():
            found_launcher = wrapper
            try:
                text = cand.read_text(encoding="utf-8", errors="ignore")
            except Exception:
                continue
            m = re.search(
                r'CLAUDE_CONFIG_DIR\s*=\s*(?:"([^"]+)"|\'([^\']+)\'|([^\s"]+))',
                text,
            )
            if m:
                raw = next(g for g in m.groups() if g is not None)
                raw = raw.replace("$HOME", str(home)).replace("%USERPROFILE%", str(home))
                raw = os.path.expanduser(raw)
                return Path(raw), found_launcher
    return None, found_launcher


@dataclass
class DeskProfile:
    name: str
    desk_dir: Path
    account_uuid: Optional[str]
    org_uuid: Optional[str]
    email: str
    cli_dir: Path
    launcher: Optional[str]
    all_accounts: List[Tuple[str, str, int]] = field(default_factory=list)

    @property
    def sessions_dir(self) -> Optional[Path]:
        if not self.account_uuid or not self.org_uuid:
            return None
        return self.desk_dir / "claude-code-sessions" / self.account_uuid / self.org_uuid

    @property
    def projects_dir(self) -> Path:
        return self.cli_dir / "projects"

    @property
    def side_notes_dir(self) -> Path:
        return self.desk_dir / "side-session-notes"

    @property
    def worktrees_file(self) -> Path:
        return self.desk_dir / "git-worktrees.json"

    def label(self) -> str:
        if self.email:
            return f"{self.name} ({self.email})"
        if self.account_uuid:
            return f"{self.name} ({self.account_uuid[:8]}…)"
        return f"{self.name} (not signed in)"


@dataclass
class CliOnlyProfile:
    name: str
    cli_dir: Path
    account_uuid: Optional[str]
    org_uuid: Optional[str]
    email: str
    launcher: Optional[str]

    @property
    def projects_dir(self) -> Path:
        return self.cli_dir / "projects"

    def label(self) -> str:
        if self.email:
            return f"{self.name} ({self.email})"
        if self.account_uuid:
            return f"{self.name} ({self.account_uuid[:8]}…)"
        return self.name


def _detect_cli_launcher(profile_name: str) -> Optional[str]:
    wrapper = "claude" if profile_name == "default" else f"claude-{profile_name}"
    home = Path.home()
    for base in (home / "bin", home / ".local" / "bin"):
        if (base / wrapper).is_file() or (base / f"{wrapper}.cmd").is_file():
            return wrapper
    return None


def discover_cli_only_profiles(desk_profiles: Sequence[DeskProfile]) -> List[CliOnlyProfile]:
    """Return CLI profiles (~/.claude, ~/.claude-*) that do not have a Desktop profile."""
    desk_names = {p.name for p in desk_profiles}
    _, cli_dirs = discover_cli_accounts()
    home = Path.home()
    out: List[CliOnlyProfile] = []
    for name, cli_dir in sorted(cli_dirs.items()):
        if name in desk_names:
            continue
        cj = (home / ".claude.json") if name == "default" else (cli_dir / ".claude.json")
        cdata = load_json_safe(cj) or {}
        oa = cdata.get("oauthAccount") or {}
        out.append(
            CliOnlyProfile(
                name=name,
                cli_dir=cli_dir,
                account_uuid=oa.get("accountUuid"),
                org_uuid=oa.get("organizationUuid"),
                email=oa.get("emailAddress") or "",
                launcher=_detect_cli_launcher(name),
            )
        )
    return out


def _scan_account_org_dirs(desk_dir: Path) -> List[Tuple[str, str, int]]:
    root = desk_dir / "claude-code-sessions"
    pairs: List[Tuple[str, str, int]] = []
    if not root.is_dir():
        return pairs
    for acc_dir in sorted(root.iterdir()):
        if not UUID_RE.match(acc_dir.name) or not acc_dir.is_dir():
            continue
        for org_dir in sorted(acc_dir.iterdir()):
            if not UUID_RE.match(org_dir.name) or not org_dir.is_dir():
                continue
            count = sum(1 for f in org_dir.glob("local_*.json"))
            pairs.append((acc_dir.name, org_dir.name, count))
    return pairs


def discover_profiles(
    desk_root: Optional[Path] = None,
    account_overrides: Optional[Dict[str, str]] = None,
) -> List[DeskProfile]:
    root = desk_root or default_desk_root()
    by_account, cli_dirs = discover_cli_accounts()
    profiles: List[DeskProfile] = []

    if not root.is_dir():
        return profiles

    candidates: List[Path] = []
    if (root / "Claude").is_dir():
        candidates.append(root / "Claude")
    for p in sorted(root.glob("Claude-*")):
        if p.is_dir():
            candidates.append(p)

    for d in candidates:
        name = "default" if d.name == "Claude" else d.name[len("Claude-"):].lower()
        cfg = load_json_safe(d / "config.json") or {}
        last_acc = cfg.get("lastKnownAccountUuid")
        pairs = _scan_account_org_dirs(d)

        # CLI directory resolution
        launcher_cli, launcher = detect_cli_dir_from_launcher(name)
        if launcher_cli is not None:
            cli_dir = launcher_cli
        elif name in cli_dirs:
            cli_dir = cli_dirs[name]
        else:
            cli_dir = Path.home() / ".claude"

        # Resolve active (accountUuid, orgUuid)
        acc_uuid: Optional[str] = None
        org_uuid: Optional[str] = None

        override = (account_overrides or {}).get(name)
        if override:
            matched = [p for p in pairs if p[0].lower().startswith(override.lower())]
            if matched:
                acc_uuid, org_uuid, _ = matched[0]
        if not acc_uuid and last_acc:
            matched = [p for p in pairs if p[0] == last_acc]
            if matched:
                # Prefer the org dir with most recent activity if multiple
                matched.sort(
                    key=lambda t: (d / "claude-code-sessions" / t[0] / t[1]).stat().st_mtime,
                    reverse=True,
                )
                acc_uuid, org_uuid, _ = matched[0]
            else:
                acc_uuid = last_acc
                org_uuid = (by_account.get(last_acc) or {}).get("org")
        if not acc_uuid and len(pairs) == 1:
            acc_uuid, org_uuid, _ = pairs[0]
        if not acc_uuid:
            # Fallback to matching CLI .claude.json (prefer profile-specific ~/.claude-<name>
            # so a Desktop launcher pointing CLAUDE_CONFIG_DIR at a shared base dir does not mask it)
            if name == "default":
                cj = Path.home() / ".claude.json"
            else:
                profile_cli_cj = Path.home() / f".claude-{name}" / ".claude.json"
                cj = profile_cli_cj if profile_cli_cj.is_file() else (cli_dir / ".claude.json")
            cdata = load_json_safe(cj) or {}
            oa = cdata.get("oauthAccount") or {}
            acc_uuid = oa.get("accountUuid")
            org_uuid = oa.get("organizationUuid")

        email = ""
        if acc_uuid and acc_uuid in by_account:
            email = by_account[acc_uuid].get("email", "")

        profiles.append(
            DeskProfile(
                name=name,
                desk_dir=d,
                account_uuid=acc_uuid,
                org_uuid=org_uuid,
                email=email,
                cli_dir=cli_dir,
                launcher=launcher,
                all_accounts=pairs,
            )
        )

    return profiles


def resolve_profile(query: str, profiles: Sequence[DeskProfile]) -> DeskProfile:
    q = query.strip().lower()
    # Normalize common user inputs: ~/.claude-work, .claude-work, claude-desk-work, Claude-Work, work
    q_norm = q
    for prefix in ("~/.claude-", ".claude-", "claude-desk-", "claude-"):
        if q_norm.startswith(prefix):
            q_norm = q_norm[len(prefix):]
            break
    if q_norm in ("~/.claude", ".claude", "claude", "claude-desk"):
        q_norm = "default"

    # Exact name match
    for p in profiles:
        if p.name == q_norm or p.desk_dir.name.lower() == q:
            return p

    # Prefix / email / UUID match
    matches = [
        p
        for p in profiles
        if p.name.startswith(q_norm)
        or (p.email and q in p.email.lower())
        or (p.account_uuid and p.account_uuid.lower().startswith(q))
    ]
    if len(matches) == 1:
        return matches[0]
    if len(matches) > 1:
        names = ", ".join(p.name for p in matches)
        raise SystemExit(f"error: profile '{query}' is ambiguous (matches: {names})")

    avail = ", ".join(p.name for p in profiles) or "(none found)"
    raise SystemExit(f"error: unknown profile '{query}'. Available profiles: {avail}")


@dataclass
class ProfileHandle:
    """Unified handle for either a Desktop (+CLI) profile or a CLI-only profile."""
    name: str
    cli_dir: Path
    projects_dir: Path
    account_uuid: Optional[str]
    org_uuid: Optional[str]
    email: str
    cli_launcher: Optional[str]
    desk: Optional[DeskProfile] = None

    @property
    def has_desktop(self) -> bool:
        return self.desk is not None and bool(self.desk.account_uuid)

    @property
    def is_cli_only(self) -> bool:
        return self.desk is None

    def label(self) -> str:
        base = self.desk.label() if self.desk else (
            f"{self.name} ({self.email})" if self.email
            else (f"{self.name} ({self.account_uuid[:8]}…)" if self.account_uuid else self.name)
        )
        return f"{base} [CLI only]" if self.is_cli_only else base


def discover_all_profiles(desk_profiles: Sequence[DeskProfile]) -> List[ProfileHandle]:
    """Return unified handles for all Desktop and CLI-only profiles."""
    _, cli_dirs = discover_cli_accounts()
    handles: List[ProfileHandle] = []

    for dp in desk_profiles:
        # Prefer the profile's own CLI dir (~/.claude or ~/.claude-<name>) for CLI auth,
        # falling back to dp.cli_dir when Desktop-only.
        own_cli_dir = cli_dirs.get(dp.name) or dp.cli_dir
        proj_dir = (own_cli_dir / "projects") if (own_cli_dir / "projects").exists() else dp.projects_dir
        handles.append(
            ProfileHandle(
                name=dp.name,
                cli_dir=own_cli_dir,
                projects_dir=proj_dir,
                account_uuid=dp.account_uuid,
                org_uuid=dp.org_uuid,
                email=dp.email,
                cli_launcher=_detect_cli_launcher(dp.name),
                desk=dp,
            )
        )

    for cp in discover_cli_only_profiles(desk_profiles):
        handles.append(
            ProfileHandle(
                name=cp.name,
                cli_dir=cp.cli_dir,
                projects_dir=cp.projects_dir,
                account_uuid=cp.account_uuid,
                org_uuid=cp.org_uuid,
                email=cp.email,
                cli_launcher=cp.launcher,
                desk=None,
            )
        )

    return handles


def resolve_any_profile(
    query: str,
    desk_profiles: Sequence[DeskProfile],
    all_profiles: Optional[Sequence[ProfileHandle]] = None,
) -> ProfileHandle:
    handles = list(all_profiles) if all_profiles is not None else discover_all_profiles(desk_profiles)
    q = query.strip().lower()
    q_norm = q
    for prefix in ("~/.claude-", ".claude-", "claude-desk-", "claude-"):
        if q_norm.startswith(prefix):
            q_norm = q_norm[len(prefix):]
            break
    if q_norm in ("~/.claude", ".claude", "claude", "claude-desk"):
        q_norm = "default"

    for h in handles:
        if h.name == q_norm or (h.desk and h.desk.desk_dir.name.lower() == q):
            return h

    matches = [
        h
        for h in handles
        if h.name.startswith(q_norm)
        or (h.email and q in h.email.lower())
        or (h.account_uuid and h.account_uuid.lower().startswith(q))
    ]
    if len(matches) == 1:
        return matches[0]
    if len(matches) > 1:
        names = ", ".join(h.name for h in matches)
        raise SystemExit(f"error: profile '{query}' is ambiguous (matches: {names})")

    avail = ", ".join(h.name for h in handles) or "(none found)"
    raise SystemExit(f"error: unknown profile '{query}'. Available profiles: {avail}")


# ---------------------------------------------------------------------------
# Session model & discovery
# ---------------------------------------------------------------------------

@dataclass
class DeskSession:
    profile: DeskProfile
    json_path: Path
    session_id: str
    cli_session_id: str
    title: str
    cwd: str
    created_at: float
    last_activity_at: float
    is_archived: bool
    model: str
    completed_turns: int
    raw: Dict[str, Any]

    @property
    def repo_name(self) -> str:
        origin = str(self.raw.get("originCwd") or "")
        path = self.cwd or origin
        if not path:
            return "-"
        wt_marker = f"{os.sep}.claude{os.sep}worktrees{os.sep}"
        if wt_marker in path:
            base = path.split(wt_marker, 1)[0]
            return f"{Path(base).name} (wt)"
        if origin and origin != path and "worktree" in path.lower():
            return f"{Path(origin).name} (wt)"
        return Path(path).name or path

    @property
    def has_side_notes(self) -> bool:
        d = self.profile.side_notes_dir / self.session_id
        return d.is_dir() and any(d.iterdir())


_DESK_JSON_CACHE: Dict[str, Tuple[int, int, int, Dict[str, Any]]] = {}


def load_sessions(profile: DeskProfile, include_archived: bool = True) -> List[DeskSession]:
    sdir = profile.sessions_dir
    if not sdir or not sdir.is_dir():
        return []
    sessions: List[DeskSession] = []
    for path in sdir.glob("local_*.json"):
        try:
            st = path.stat()
        except OSError:
            continue
        ckey = str(path)
        cached = _DESK_JSON_CACHE.get(ckey)
        if cached and cached[0] == st.st_ino and cached[1] == st.st_mtime_ns and cached[2] == st.st_size:
            data = cached[3]
        else:
            data = load_json_safe(path)
            if not data:
                continue
            _DESK_JSON_CACHE[ckey] = (st.st_ino, st.st_mtime_ns, st.st_size, data)
        is_arch = bool(data.get("isArchived", False))
        if not include_archived and is_arch:
            continue
        sid = data.get("sessionId") or path.stem
        cli_sid = data.get("cliSessionId") or ""
        title = (data.get("title") or "").strip() or "(untitled)"
        cwd = data.get("cwd") or data.get("originCwd") or ""
        created = float(data.get("createdAt") or 0)
        last_act = float(data.get("lastActivityAt") or created or st.st_mtime * 1000)
        model = str(data.get("model") or "")
        turns = int(data.get("completedTurns") or 0)
        sessions.append(
            DeskSession(
                profile=profile,
                json_path=path,
                session_id=sid,
                cli_session_id=cli_sid,
                title=title,
                cwd=cwd,
                created_at=created,
                last_activity_at=last_act,
                is_archived=is_arch,
                model=model,
                completed_turns=turns,
                raw=data,
            )
        )
    sessions.sort(key=lambda s: s.last_activity_at, reverse=True)
    return sessions


def find_cli_transcript(projects_dir: Path, cli_session_id: str) -> Optional[Tuple[str, Path, Optional[Path]]]:
    """Locate (project_slug, jsonl_path, optional_subagent_dir) for cli_session_id."""
    if not cli_session_id or not projects_dir.is_dir():
        return None
    matches = list(projects_dir.glob(f"*/{cli_session_id}.jsonl"))
    if not matches:
        return None
    jsonl_path = matches[0]
    slug = jsonl_path.parent.name
    sub_dir = jsonl_path.parent / cli_session_id
    return slug, jsonl_path, (sub_dir if sub_dir.is_dir() else None)


def find_worktree_leases(profile: DeskProfile, session_id: str) -> Dict[str, Any]:
    data = load_json_safe(profile.worktrees_file)
    if not data:
        return {}
    wts = data.get("worktrees")
    if not isinstance(wts, dict):
        return {}
    return {
        k: v for k, v in wts.items()
        if isinstance(v, dict) and v.get("leasedBy") == session_id
    }


def _list_claude_processes() -> List[Tuple[int, str]]:
    """Best-effort list of (pid, command_line) for running Claude processes on macOS, Linux, and Windows."""
    my_pid = os.getpid()
    if detect_os_name() == "windows":
        try:
            ps_cmd = (
                "Get-CimInstance Win32_Process -Filter \"Name like '%claude%'\" "
                "| Select-Object ProcessId,CommandLine | ConvertTo-Json -Compress"
            )
            out = subprocess.check_output(
                ["powershell", "-NoProfile", "-Command", ps_cmd],
                text=True,
                stderr=subprocess.DEVNULL,
                timeout=3,
            ).strip()
            if not out:
                return []
            rows = json.loads(out)
            if isinstance(rows, dict):
                rows = [rows]
            result: List[Tuple[int, str]] = []
            for row in rows:
                pid = int(row.get("ProcessId") or 0)
                cmd = str(row.get("CommandLine") or "")
                if pid and pid != my_pid and cmd:
                    result.append((pid, cmd))
            return result
        except Exception:
            return []

    try:
        out = subprocess.check_output(
            ["ps", "-axo", "pid=,command="],
            text=True,
            stderr=subprocess.DEVNULL,
        )
    except Exception:
        return []
    result = []
    for line in out.splitlines():
        line = line.strip()
        if not line:
            continue
        parts = line.split(None, 1)
        if len(parts) < 2:
            continue
        try:
            pid = int(parts[0])
        except ValueError:
            continue
        if pid == my_pid:
            continue
        cmd = parts[1]
        if "claude" in cmd.lower():
            result.append((pid, cmd))
    return result


def find_running_pids(session: DeskSession) -> List[int]:
    """Best-effort check for a live claude subprocess currently holding this session."""
    needles = [n for n in (session.cli_session_id, session.session_id) if n]
    if not needles:
        return []
    return [
        pid
        for pid, cmd in _list_claude_processes()
        if any(n in cmd for n in needles)
    ]


def match_sessions(sessions: Sequence[DeskSession], query: str) -> List[DeskSession]:
    q = query.strip().lower()
    # Exact ID match first
    exact = [
        s for s in sessions
        if s.session_id.lower() == q
        or s.cli_session_id.lower() == q
        or s.session_id.lower().removeprefix("local_") == q
    ]
    if exact:
        return exact
    # ID prefix match
    prefix = [
        s for s in sessions
        if s.session_id.lower().startswith(q)
        or s.session_id.lower().removeprefix("local_").startswith(q)
        or (s.cli_session_id and s.cli_session_id.lower().startswith(q))
    ]
    if prefix:
        return prefix
    # Title or repo substring match
    return [
        s for s in sessions
        if q in s.title.lower() or q in s.repo_name.lower() or q in s.cwd.lower()
    ]


# ---------------------------------------------------------------------------
# Parent-child & peer session graph (spawnedFrom, fork, startChain, peers)
# ---------------------------------------------------------------------------

@dataclass
class SessionLinkInfo:
    session_id: str
    parent_id: Optional[str]       # Primary parent (spawnedFrom > forkedFromSessionId > startChain.firstSessionId)
    parent_kind: str               # "", "side", "btw", "user-fork", "spawned", "fork", "chain"
    spawned_from_id: Optional[str]
    forked_from_id: Optional[str]
    chain_root_id: Optional[str]
    chain_depth: int
    peer_ids: List[str]
    is_worktree: bool


@dataclass
class SessionGraph:
    by_id: Dict[str, DeskSession]
    links: Dict[str, SessionLinkInfo]
    children_by_id: Dict[str, List[str]]
    roots: List[str]
    orphans: Dict[str, str]        # session_id -> missing parent_id


def extract_session_links(session: DeskSession) -> SessionLinkInfo:
    raw = session.raw
    sid = session.session_id

    spawned_id: Optional[str] = None
    spawned_kind = ""
    sf = raw.get("spawnedFrom")
    if isinstance(sf, dict):
        sp = sf.get("sessionId")
        if isinstance(sp, str) and sp and sp != sid:
            spawned_id = sp
            if sf.get("btw"):
                spawned_kind = "btw"
            elif sf.get("userFork"):
                spawned_kind = "user-fork"
            elif sf.get("sideSession"):
                spawned_kind = "side"
            else:
                spawned_kind = "spawned"

    forked_id: Optional[str] = None
    ff = raw.get("forkedFromSessionId")
    if isinstance(ff, str) and ff and ff != sid:
        forked_id = ff

    chain_root: Optional[str] = None
    chain_depth = 0
    sc = raw.get("startChain")
    if isinstance(sc, dict):
        fr = sc.get("firstSessionId")
        if isinstance(fr, str) and fr and fr != sid:
            chain_root = fr
        try:
            chain_depth = int(sc.get("depth") or 0)
        except (TypeError, ValueError):
            chain_depth = 0

    parent_id: Optional[str] = None
    parent_kind = ""
    if spawned_id:
        parent_id, parent_kind = spawned_id, spawned_kind
    elif forked_id:
        parent_id, parent_kind = forked_id, "fork"
    elif chain_root:
        parent_id, parent_kind = chain_root, "chain"

    peer_ids: List[str] = []
    seen_peers: set = set()
    prs = raw.get("peerReceipts")
    if isinstance(prs, list):
        for pr in prs:
            if isinstance(pr, dict):
                tid = pr.get("targetSessionId")
                if isinstance(tid, str) and tid and tid != sid and tid not in seen_peers:
                    seen_peers.add(tid)
                    peer_ids.append(tid)

    is_wt = bool(raw.get("worktreePath") or raw.get("worktreeName"))
    return SessionLinkInfo(
        session_id=sid,
        parent_id=parent_id,
        parent_kind=parent_kind,
        spawned_from_id=spawned_id,
        forked_from_id=forked_id,
        chain_root_id=chain_root,
        chain_depth=chain_depth,
        peer_ids=peer_ids,
        is_worktree=is_wt,
    )


def build_session_graph(sessions: Sequence[DeskSession]) -> SessionGraph:
    by_id: Dict[str, DeskSession] = {s.session_id: s for s in sessions}
    links: Dict[str, SessionLinkInfo] = {s.session_id: extract_session_links(s) for s in sessions}
    children_by_id: Dict[str, List[str]] = {s.session_id: [] for s in sessions}
    orphans: Dict[str, str] = {}
    roots: List[str] = []

    for s in sessions:
        info = links[s.session_id]
        if info.parent_id and info.parent_id in by_id:
            children_by_id[info.parent_id].append(s.session_id)
        else:
            if info.parent_id and info.parent_id not in by_id:
                orphans[s.session_id] = info.parent_id
            roots.append(s.session_id)

    # Guard against cycles (if a cycle has no root, promote newest node in cycle to root)
    visited: set = set()
    def _mark(nid: str) -> None:
        stack = [nid]
        while stack:
            cur = stack.pop()
            if cur in visited:
                continue
            visited.add(cur)
            stack.extend(children_by_id.get(cur, []))

    for r in roots:
        _mark(r)
    for s in sessions:
        if s.session_id not in visited:
            roots.append(s.session_id)
            _mark(s.session_id)

    # Sort roots by most recent activity; children by creation/activity
    roots.sort(key=lambda sid: by_id[sid].last_activity_at, reverse=True)
    for pid, kids in children_by_id.items():
        kids.sort(key=lambda sid: by_id[sid].last_activity_at, reverse=True)

    return SessionGraph(
        by_id=by_id,
        links=links,
        children_by_id=children_by_id,
        roots=roots,
        orphans=orphans,
    )


def collect_subtree(sessions: Sequence[DeskSession], root_ids: Sequence[str]) -> List[DeskSession]:
    """Return root sessions and all their descendants in topological (parent-before-child) order."""
    graph = build_session_graph(sessions)
    out: List[DeskSession] = []
    seen: set = set()

    def _visit(sid: str) -> None:
        if sid in seen or sid not in graph.by_id:
            return
        seen.add(sid)
        out.append(graph.by_id[sid])
        for cid in graph.children_by_id.get(sid, []):
            _visit(cid)

    for rid in root_ids:
        _visit(rid)
    return out


def is_descendant(graph: SessionGraph, ancestor_id: str, candidate_id: str) -> bool:
    if ancestor_id == candidate_id:
        return True
    seen: set = set()
    stack = list(graph.children_by_id.get(ancestor_id, []))
    while stack:
        cur = stack.pop()
        if cur == candidate_id:
            return True
        if cur in seen:
            continue
        seen.add(cur)
        stack.extend(graph.children_by_id.get(cur, []))
    return False


def reparent_session_payload(
    raw: Dict[str, Any],
    new_parent_id: Optional[str],
    kind: str = "spawned",
) -> Dict[str, Any]:
    """Return an updated copy of Desktop session JSON reparented to new_parent_id (or detached if None)."""
    payload = json.loads(json.dumps(raw))
    if not new_parent_id:
        payload.pop("spawnedFrom", None)
        payload.pop("forkedFromSessionId", None)
        payload.pop("startChain", None)
        return payload

    if kind == "fork":
        payload.pop("spawnedFrom", None)
        payload["forkedFromSessionId"] = new_parent_id
    else:
        sf = payload.get("spawnedFrom")
        if not isinstance(sf, dict):
            sf = {"sideSession": True}
        sf["sessionId"] = new_parent_id
        payload["spawnedFrom"] = sf
    return payload


def execute_reparent(
    child: DeskSession,
    new_parent_id: Optional[str],
    kind: str = "spawned",
) -> Dict[str, Any]:
    updated = reparent_session_payload(child.raw, new_parent_id, kind=kind)
    atomic_write_json(child.json_path, updated, indent=None, mode=0o600)
    return updated


# ---------------------------------------------------------------------------
# Claude Code CLI session discovery (.jsonl transcripts)
# ---------------------------------------------------------------------------

@dataclass
class CliSession:
    profile_name: str
    cli_dir: Path
    cli_profiles: List[str]
    cli_session_id: str
    slug: str
    jsonl_path: Path
    subagent_dir: Optional[Path]
    title: str
    title_source: str
    cwd: str
    origin_cwd: str
    git_branch: str
    model: str
    effort: str
    permission_mode: str
    created_at: float
    last_activity_at: float
    completed_turns: int
    last_assistant_uuid: str
    size_bytes: int
    desktop_profiles: List[str] = field(default_factory=list)
    desktop_session_ids: Dict[str, str] = field(default_factory=dict)

    @property
    def repo_name(self) -> str:
        path = self.cwd or self.origin_cwd
        if not path:
            return self.slug or "-"
        wt_marker = f"{os.sep}.claude{os.sep}worktrees{os.sep}"
        if wt_marker in path:
            base = path.split(wt_marker, 1)[0]
            return f"{Path(base).name} (wt)"
        if self.origin_cwd and self.origin_cwd != path and "worktree" in path.lower():
            return f"{Path(self.origin_cwd).name} (wt)"
        return Path(path).name or path


def _parse_iso_to_ms(val: Any) -> float:
    if isinstance(val, (int, float)) and val > 0:
        return float(val) if val > 1e11 else float(val) * 1000.0
    if not isinstance(val, str) or not val:
        return 0.0
    s = val.strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        return datetime.fromisoformat(s).timestamp() * 1000.0
    except Exception:
        return 0.0


def _extract_user_text(rec: Dict[str, Any]) -> str:
    if rec.get("isMeta") or rec.get("isSidechain") or rec.get("isVisibleInTranscriptOnly") or rec.get("isCompactSummary"):
        return ""
    msg = rec.get("message")
    if not isinstance(msg, dict):
        return ""
    content = msg.get("content")
    text = ""
    if isinstance(content, str):
        text = content
    elif isinstance(content, list):
        for blk in content:
            if isinstance(blk, dict) and blk.get("type") == "text":
                t = blk.get("text")
                if isinstance(t, str) and t.strip():
                    text = t
                    break
    text = re.sub(r"\s+", " ", text).strip()
    if not text:
        return ""
    skip_prefixes = (
        "<command-message>",
        "<command-name>",
        "<local-command",
        "<system-reminder>",
        "<task-notification>",
        "[Request interrupted",
    )
    if any(text.startswith(p) for p in skip_prefixes):
        return ""
    return text[:80]


def _read_jsonl_sample_lines(path: Path, quick: bool = True) -> List[str]:
    """Read all lines for small files (or when quick=False), or head+tail 64KB chunks for large files."""
    try:
        size = path.stat().st_size
    except OSError:
        return []
    if not quick or size <= 131072:
        try:
            return path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            return []
    lines: List[str] = []
    try:
        with open(path, "rb") as fh:
            head = fh.read(65536).decode("utf-8", errors="replace").splitlines()
            if len(head) > 1:
                head = head[:-1]  # last line may be truncated at 64KB boundary
            lines.extend(head)
            fh.seek(max(0, size - 65536))
            tail = fh.read(65536).decode("utf-8", errors="replace").splitlines()
            if len(tail) > 1:
                tail = tail[1:]  # first line may be mid-line
            lines.extend(tail)
    except OSError:
        return []
    return lines


_CLI_META_CACHE: Dict[Tuple[str, bool], Tuple[int, int, int, CliSession]] = {}
_SKIP_JSONL_TYPES = (
    '"type":"api-request-blob"',
    '"type": "api-request-blob"',
    '"type":"api-request-shape"',
    '"type": "api-request-shape"',
    '"type":"api-request"',
    '"type": "api-request"',
    '"type":"file-history-snapshot"',
    '"type": "file-history-snapshot"',
    '"type":"attachment"',
    '"type": "attachment"',
)


def _parse_cli_session_meta(
    jsonl_path: Path,
    profile_name: str,
    cli_dir: Path,
    cli_profiles: List[str],
    quick: bool = True,
    dir_cwd_cache: Optional[Dict[Path, str]] = None,
) -> CliSession:
    sid = jsonl_path.stem
    slug = jsonl_path.parent.name
    sub_dir = jsonl_path.parent / sid
    ino = 0
    mtime_ns = 0
    try:
        st = jsonl_path.stat()
        ino = st.st_ino
        mtime_ns = st.st_mtime_ns
        size_bytes = st.st_size
        mtime_ms = st.st_mtime * 1000.0
        ctime_ms = getattr(st, "st_birthtime", st.st_ctime) * 1000.0
    except OSError:
        size_bytes = 0
        mtime_ms = 0.0
        ctime_ms = 0.0

    ckey = (str(jsonl_path), quick)
    cached = _CLI_META_CACHE.get(ckey)
    if cached and cached[0] == ino and cached[1] == mtime_ns and cached[2] == size_bytes:
        base = cached[3]
        return CliSession(
            profile_name=profile_name,
            cli_dir=cli_dir,
            cli_profiles=list(cli_profiles),
            cli_session_id=base.cli_session_id,
            slug=base.slug,
            jsonl_path=base.jsonl_path,
            subagent_dir=(sub_dir if sub_dir.is_dir() else None),
            title=base.title,
            title_source=base.title_source,
            cwd=base.cwd,
            origin_cwd=base.origin_cwd,
            git_branch=base.git_branch,
            model=base.model,
            effort=base.effort,
            permission_mode=base.permission_mode,
            created_at=base.created_at,
            last_activity_at=base.last_activity_at,
            completed_turns=base.completed_turns,
            last_assistant_uuid=base.last_assistant_uuid,
            size_bytes=base.size_bytes,
        )

    custom_title = ""
    ai_title = ""
    summary_title = ""
    first_user_prompt = ""
    last_prompt = ""
    origin_cwd = ""
    cwd = ""
    git_branch = ""
    model = ""
    effort = ""
    perm_mode = ""
    first_ts = 0.0
    last_ts = 0.0
    completed_turns = 0
    last_asst_uuid = ""

    for line in _read_jsonl_sample_lines(jsonl_path, quick=quick):
        s = line.strip()
        if not s or not s.startswith("{"):
            continue
        if any(tok in s[:160] for tok in _SKIP_JSONL_TYPES):
            continue
        try:
            rec = json.loads(s)
        except Exception:
            continue
        if not isinstance(rec, dict):
            continue

        rtype = rec.get("type") or ""
        ts_ms = _parse_iso_to_ms(rec.get("timestamp"))
        if ts_ms:
            if not first_ts or ts_ms < first_ts:
                first_ts = ts_ms
            if ts_ms > last_ts:
                last_ts = ts_ms

        rec_cwd = rec.get("cwd")
        if isinstance(rec_cwd, str) and rec_cwd:
            if not origin_cwd:
                origin_cwd = rec_cwd
            cwd = rec_cwd

        if rtype == "relocated":
            rc = rec.get("relocatedCwd")
            if isinstance(rc, str) and rc:
                cwd = rc
        elif rtype == "custom-title":
            ct = rec.get("customTitle")
            if isinstance(ct, str) and ct.strip():
                custom_title = ct.strip()
        elif rtype == "ai-title":
            at = rec.get("aiTitle")
            if isinstance(at, str) and at.strip():
                ai_title = at.strip()
        elif rtype == "summary":
            sm = rec.get("summary")
            if isinstance(sm, str) and sm.strip():
                summary_title = sm.strip()
        elif rtype == "last-prompt":
            lp = rec.get("lastPrompt")
            if isinstance(lp, str) and lp.strip():
                last_prompt = re.sub(r"\s+", " ", lp).strip()[:80]
        elif rtype == "permission-mode":
            pm = rec.get("permissionMode")
            if isinstance(pm, str) and pm:
                perm_mode = pm
        elif rtype == "user":
            if not first_user_prompt:
                u = _extract_user_text(rec)
                if u:
                    first_user_prompt = u
            pm = rec.get("permissionMode")
            if isinstance(pm, str) and pm:
                perm_mode = pm
        elif rtype == "assistant":
            if not rec.get("isSidechain"):
                completed_turns += 1
            au = rec.get("uuid")
            if isinstance(au, str) and au:
                last_asst_uuid = au
            eff = rec.get("effort")
            if isinstance(eff, str) and eff:
                effort = eff
            msg = rec.get("message")
            if isinstance(msg, dict):
                mm = msg.get("model")
                if isinstance(mm, str) and mm:
                    model = mm
            if not model:
                rm = rec.get("requestedModel")
                if isinstance(rm, str) and rm:
                    model = rm

        gb = rec.get("gitBranch")
        if isinstance(gb, str) and gb:
            git_branch = gb

    if not cwd:
        parent_dir = jsonl_path.parent
        cached = dir_cwd_cache.get(parent_dir) if dir_cwd_cache is not None else None
        if cached is None:
            bp_data = load_json_safe(parent_dir / "bridge-pointer.json") or {}
            cached = str(bp_data.get("dir") or "")
            if not cached:
                cached = _infer_cwd_from_jsonl(parent_dir)
            if dir_cwd_cache is not None:
                dir_cwd_cache[parent_dir] = cached
        if cached:
            cwd = cached
            if not origin_cwd:
                origin_cwd = cached

    if custom_title:
        title, title_source = custom_title, "user"
    elif ai_title:
        title, title_source = ai_title, "auto"
    elif summary_title:
        title, title_source = summary_title, "auto"
    elif first_user_prompt:
        title, title_source = first_user_prompt, "auto"
    elif last_prompt:
        title, title_source = last_prompt, "auto"
    elif cwd:
        title, title_source = Path(cwd).name or "(untitled)", "auto"
    else:
        title, title_source = "(untitled)", "auto"

    res_cs = CliSession(
        profile_name=profile_name,
        cli_dir=cli_dir,
        cli_profiles=list(cli_profiles),
        cli_session_id=sid,
        slug=slug,
        jsonl_path=jsonl_path,
        subagent_dir=(sub_dir if sub_dir.is_dir() else None),
        title=title,
        title_source=title_source,
        cwd=cwd,
        origin_cwd=origin_cwd or cwd,
        git_branch=git_branch,
        model=model,
        effort=effort,
        permission_mode=perm_mode,
        created_at=first_ts or ctime_ms or mtime_ms,
        last_activity_at=last_ts or mtime_ms,
        completed_turns=completed_turns,
        last_assistant_uuid=last_asst_uuid,
        size_bytes=size_bytes,
    )
    if ino:
        _CLI_META_CACHE[ckey] = (ino, mtime_ns, size_bytes, res_cs)
    return res_cs


def discover_cli_sessions(
    desk_profiles: Sequence[DeskProfile],
    profile_filter: Optional[ProfileHandle] = None,
    quick: bool = True,
) -> List[CliSession]:
    """Discover Claude Code CLI .jsonl sessions across all profiles (deduplicating shared projects/)."""
    all_profiles = discover_all_profiles(desk_profiles)

    # Cross-reference Desktop sessions by cliSessionId
    desk_by_cli_id: Dict[str, List[Tuple[str, str]]] = {}
    for dp in desk_profiles:
        if not dp.account_uuid:
            continue
        for ds in load_sessions(dp, include_archived=True):
            if ds.cli_session_id:
                desk_by_cli_id.setdefault(ds.cli_session_id, []).append((dp.name, ds.session_id))

    # Group handles sharing the same projects/ realpath
    groups: Dict[str, List[ProfileHandle]] = {}
    for h in all_profiles:
        if not h.projects_dir.is_dir():
            continue
        rp = os.path.realpath(h.projects_dir)
        groups.setdefault(rp, []).append(h)

    if profile_filter is not None:
        if not profile_filter.projects_dir.is_dir():
            return []
        target_rp = os.path.realpath(profile_filter.projects_dir)
        groups = {target_rp: groups.get(target_rp, [profile_filter])}

    sessions: List[CliSession] = []
    dir_cwd_cache: Dict[Path, str] = {}

    for rp, members in groups.items():
        member_names = sorted({m.name for m in members})
        if profile_filter is not None and profile_filter.name in member_names:
            primary = profile_filter
        else:
            # Prefer non-symlinked projects/ owner, else default, else alphabetical
            owners = [m for m in members if not is_dir_link(m.projects_dir)]
            pool = owners or members
            defaults = [m for m in pool if m.name == "default"]
            primary = defaults[0] if defaults else sorted(pool, key=lambda m: m.name)[0]

        proj_root = Path(rp)
        for jf in proj_root.glob("*/*.jsonl"):
            if not jf.is_file() or not UUID_RE.match(jf.stem):
                continue
            cs = _parse_cli_session_meta(
                jf,
                profile_name=primary.name,
                cli_dir=primary.cli_dir,
                cli_profiles=member_names,
                quick=quick,
                dir_cwd_cache=dir_cwd_cache,
            )
            linked = desk_by_cli_id.get(cs.cli_session_id, [])
            if linked:
                cs.desktop_profiles = sorted({pname for pname, _ in linked})
                cs.desktop_session_ids = {pname: dsid for pname, dsid in linked}
            sessions.append(cs)

    sessions.sort(key=lambda s: s.last_activity_at, reverse=True)
    return sessions


def match_cli_sessions(sessions: Sequence[CliSession], query: str) -> List[CliSession]:
    q = query.strip().lower()
    exact = [s for s in sessions if s.cli_session_id.lower() == q]
    if exact:
        return exact
    prefix = [s for s in sessions if s.cli_session_id.lower().startswith(q)]
    if prefix:
        return prefix
    return [
        s for s in sessions
        if q in s.title.lower() or q in s.repo_name.lower() or q in s.cwd.lower() or q in s.slug.lower()
    ]


def find_running_cli_pids(cli_session_id: str) -> List[int]:
    if not cli_session_id:
        return []
    return [pid for pid, cmd in _list_claude_processes() if cli_session_id in cmd]


# ---------------------------------------------------------------------------
# Transfer planning & execution (move / copy)
# ---------------------------------------------------------------------------

@dataclass
class TransferPlan:
    mode: str  # "move" or "copy"
    session: DeskSession
    src: DeskProfile
    dst: DeskProfile
    new_session_id: str
    new_cli_session_id: str
    shared_sessions_dir: bool
    shared_projects_dir: bool
    transcript: Optional[Tuple[str, Path, Optional[Path]]]
    has_side_notes: bool
    worktree_leases: Dict[str, Any]
    strip_keys: List[str]
    running_pids: List[int]
    dst_already_exists: bool


def build_plan(mode: str, session: DeskSession, dst: DeskProfile) -> TransferPlan:
    src = session.profile
    src_sdir = src.sessions_dir
    dst_sdir = dst.sessions_dir
    if not src_sdir or not dst_sdir:
        raise SystemExit(
            f"error: destination profile '{dst.name}' is not signed into Claude Desktop yet "
            f"(no accountUuid/orgUuid found). Launch it once and sign in, then try again."
        )

    shared_sdir = os.path.realpath(src_sdir) == os.path.realpath(dst_sdir)
    shared_pdir = (
        src.projects_dir.exists()
        and dst.projects_dir.exists()
        and os.path.realpath(src.projects_dir) == os.path.realpath(dst.projects_dir)
    )

    if mode == "copy":
        new_sid = f"local_{uuid.uuid4()}"
        new_cli_sid = str(uuid.uuid4())
    else:
        new_sid = session.session_id
        new_cli_sid = session.cli_session_id

    transcript = find_cli_transcript(src.projects_dir, session.cli_session_id)
    wt_leases = find_worktree_leases(src, session.session_id)
    pids = find_running_pids(session)

    strip_keys: List[str] = []
    if src.account_uuid != dst.account_uuid:
        keys = (
            ACCOUNT_STRIP_KEYS_DIFF_ORG
            if src.org_uuid != dst.org_uuid
            else ACCOUNT_STRIP_KEYS_SAME_ORG
        )
        strip_keys = [k for k in keys if k in session.raw and session.raw[k]]

    dst_json = dst_sdir / f"{new_sid}.json"
    return TransferPlan(
        mode=mode,
        session=session,
        src=src,
        dst=dst,
        new_session_id=new_sid,
        new_cli_session_id=new_cli_sid,
        shared_sessions_dir=shared_sdir,
        shared_projects_dir=shared_pdir,
        transcript=transcript,
        has_side_notes=session.has_side_notes,
        worktree_leases=wt_leases,
        strip_keys=strip_keys,
        running_pids=pids,
        dst_already_exists=dst_json.exists(),
    )


def _rewrite_path_strings(obj: Any, old_sub: str, new_sub: str) -> Any:
    if isinstance(obj, str):
        return obj.replace(old_sub, new_sub)
    if isinstance(obj, list):
        return [_rewrite_path_strings(x, old_sub, new_sub) for x in obj]
    if isinstance(obj, dict):
        return {k: _rewrite_path_strings(v, old_sub, new_sub) for k, v in obj.items()}
    return obj


def _copy_jsonl_rewriting_session_id(
    src_file: Path,
    dst_file: Path,
    old_id: str,
    new_id: str,
    strip_bridge_sessions: bool = False,
) -> None:
    dst_file.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".tmp-", suffix=".jsonl", dir=str(dst_file.parent))
    rewrite_id = bool(old_id and new_id and old_id != new_id)
    try:
        with open(src_file, encoding="utf-8", errors="replace") as fin, os.fdopen(
            fd, "w", encoding="utf-8"
        ) as fout:
            for line in fin:
                stripped = line.strip()
                if not stripped:
                    fout.write(line)
                    continue
                try:
                    rec = json.loads(stripped)
                    if isinstance(rec, dict):
                        if strip_bridge_sessions and rec.get("type") == "bridge-session":
                            continue
                        if rewrite_id and rec.get("sessionId") == old_id:
                            rec["sessionId"] = new_id
                            fout.write(json.dumps(rec, ensure_ascii=False) + "\n")
                            continue
                except Exception:
                    pass
                fout.write(line)
        try:
            os.chmod(tmp_name, 0o600)
        except OSError:
            pass
        os.replace(tmp_name, dst_file)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _copy_or_clean_jsonl(
    src_file: Path,
    dst_file: Path,
    strip_bridge_sessions: bool = False,
) -> None:
    dst_file.parent.mkdir(parents=True, exist_ok=True)
    if not strip_bridge_sessions:
        shutil.copy2(src_file, dst_file)
        return
    _copy_jsonl_rewriting_session_id(src_file, dst_file, "", "", strip_bridge_sessions=True)


def _copy_subagent_dir(
    src_dir: Path,
    dst_dir: Path,
    old_id: str,
    new_id: str,
    strip_bridge_sessions: bool = False,
) -> None:
    if dst_dir.exists():
        shutil.rmtree(dst_dir)
    dst_dir.mkdir(parents=True, exist_ok=True)
    for root, dirs, files in os.walk(src_dir):
        rel = Path(root).relative_to(src_dir)
        target_root = dst_dir / rel
        target_root.mkdir(parents=True, exist_ok=True)
        for fn in files:
            src_f = Path(root) / fn
            dst_f = target_root / fn
            if fn.endswith(".jsonl"):
                _copy_jsonl_rewriting_session_id(
                    src_f, dst_f, old_id, new_id, strip_bridge_sessions=strip_bridge_sessions
                )
            else:
                shutil.copy2(src_f, dst_f)


def print_plan(plans: Sequence[TransferPlan]) -> None:
    verb = "MOVE" if plans[0].mode == "move" else "COPY"
    plural = "session" if len(plans) == 1 else "sessions"
    print(f"\n{ST.bold(f'Plan: {verb} {len(plans)} {plural}')}")
    print(f"  From : {ST.cyan(plans[0].src.label())}")
    print(f"  To   : {ST.cyan(plans[0].dst.label())}")

    for i, plan in enumerate(plans, 1):
        s = plan.session
        prefix = f"\n  [{i}] " if len(plans) > 1 else "\n  "
        print(f"{prefix}{ST.bold(s.title)}  {ST.dim(s.session_id)}")
        if s.cwd:
            print(f"      Repo       : {short_path(s.cwd)}")

        if plan.mode == "move" and plan.shared_sessions_dir:
            print(f"      {ST.yellow('Note       : Source and destination already share the same Desktop session folder!')}")
            continue

        dst_sdir = plan.dst.sessions_dir
        assert dst_sdir is not None
        if plan.mode == "move":
            print(f"      Metadata   : move {s.session_id}.json -> {short_path(str(dst_sdir))}")
        else:
            print(f"      Metadata   : clone as {plan.new_session_id}.json -> {short_path(str(dst_sdir))}")

        if plan.transcript:
            slug, jsonl_path, sub_dir = plan.transcript
            size_str = human_bytes(jsonl_path.stat().st_size)
            if plan.mode == "move" and plan.shared_projects_dir:
                print(f"      Transcript : {ST.green('already shared')} ({slug}, {size_str})")
            elif plan.mode == "move":
                extra = " + subagents" if sub_dir else ""
                print(f"      Transcript : move {s.cli_session_id}.jsonl{extra} ({size_str}) -> {short_path(str(plan.dst.projects_dir / slug))}")
            else:
                extra = " + subagents" if sub_dir else ""
                print(f"      Transcript : clone as {plan.new_cli_session_id}.jsonl{extra} ({size_str})")
        else:
            print(f"      Transcript : {ST.yellow('not found locally')} (metadata only)")

        if plan.has_side_notes:
            action = "move" if plan.mode == "move" else "copy"
            print(f"      Side notes : {action} side-session-notes/{s.session_id}")

        if plan.worktree_leases:
            names = ", ".join(plan.worktree_leases.keys())
            if plan.mode == "move":
                print(f"      Worktree   : transfer lease ({names}) in git-worktrees.json")
            else:
                print(f"      Worktree   : {ST.yellow('lease kept on original')} ({names})")

        if plan.strip_keys:
            print(f"      Account    : strip account-bound fields ({', '.join(plan.strip_keys)})")

        if plan.dst_already_exists:
            print(f"      {ST.yellow('Conflict   : destination already has ' + plan.new_session_id + '.json (requires --force)')}")

        if plan.running_pids:
            pids_str = ", ".join(str(p) for p in plan.running_pids)
            if plan.mode == "move":
                print(f"      {ST.red(f'WARNING    : session appears active in running Claude PID(s) {pids_str}!')}")
            else:
                print(f"      {ST.yellow(f'Note       : session appears active in PID(s) {pids_str}; copy is a point-in-time snapshot')}")


def execute_plan(
    plan: TransferPlan,
    force: bool = False,
    id_map: Optional[Dict[str, str]] = None,
) -> None:
    s = plan.session
    dst_sdir = plan.dst.sessions_dir
    assert dst_sdir is not None

    if plan.mode == "move" and plan.shared_sessions_dir:
        return

    if plan.running_pids and plan.mode == "move" and not force:
        pids_str = ", ".join(str(p) for p in plan.running_pids)
        raise SystemExit(
            f"error: refusing to move active session '{s.title}' (running Claude PID {pids_str}).\n"
            f"Close or stop the session in Claude Desktop first, or pass --force."
        )

    dst_json_path = dst_sdir / f"{plan.new_session_id}.json"
    if dst_json_path.exists() and not force:
        raise SystemExit(
            f"error: destination already contains {dst_json_path.name} (pass --force to overwrite)."
        )

    # 1. Prepare updated metadata payload
    payload = json.loads(json.dumps(s.raw))
    payload["sessionId"] = plan.new_session_id
    if plan.new_cli_session_id:
        if payload.get("lastAssistantCliSessionId") == payload.get("cliSessionId"):
            payload["lastAssistantCliSessionId"] = plan.new_cli_session_id
        payload["cliSessionId"] = plan.new_cli_session_id
    if plan.mode == "copy":
        remapped_parent = False
        if id_map:
            sf = payload.get("spawnedFrom")
            if isinstance(sf, dict) and sf.get("sessionId") in id_map:
                sf["sessionId"] = id_map[sf["sessionId"]]
                remapped_parent = True
            ff = payload.get("forkedFromSessionId")
            if isinstance(ff, str) and ff in id_map:
                payload["forkedFromSessionId"] = id_map[ff]
                remapped_parent = True
            sc = payload.get("startChain")
            if isinstance(sc, dict) and sc.get("firstSessionId") in id_map:
                sc["firstSessionId"] = id_map[sc["firstSessionId"]]
            prs = payload.get("peerReceipts")
            if isinstance(prs, list):
                for pr in prs:
                    if isinstance(pr, dict) and pr.get("targetSessionId") in id_map:
                        pr["targetSessionId"] = id_map[pr["targetSessionId"]]
        if not remapped_parent:
            payload["forkedFromSessionId"] = s.session_id
        payload["isArchived"] = False

    for k in plan.strip_keys:
        payload.pop(k, None)

    # Rewrite side-session-notes paths inside session metadata if notes exist
    if plan.has_side_notes:
        old_notes = str(plan.src.side_notes_dir / s.session_id)
        new_notes = str(plan.dst.side_notes_dir / plan.new_session_id)
        if old_notes != new_notes:
            payload = _rewrite_path_strings(payload, old_notes, new_notes)

    # 2. Transfer CLI transcript if needed
    if plan.transcript:
        slug, src_jsonl, src_sub = plan.transcript
        dst_proj_slug = plan.dst.projects_dir / slug
        cross_account = bool(plan.src.account_uuid != plan.dst.account_uuid)
        if plan.mode == "copy":
            dst_jsonl = dst_proj_slug / f"{plan.new_cli_session_id}.jsonl"
            _copy_jsonl_rewriting_session_id(
                src_jsonl,
                dst_jsonl,
                s.cli_session_id,
                plan.new_cli_session_id,
                strip_bridge_sessions=True,
            )
            if src_sub:
                _copy_subagent_dir(
                    src_sub,
                    dst_proj_slug / plan.new_cli_session_id,
                    s.cli_session_id,
                    plan.new_cli_session_id,
                    strip_bridge_sessions=True,
                )
        elif not plan.shared_projects_dir:
            dst_proj_slug.mkdir(parents=True, exist_ok=True)
            dst_jsonl = dst_proj_slug / src_jsonl.name
            _copy_or_clean_jsonl(src_jsonl, dst_jsonl, strip_bridge_sessions=cross_account)
            if src_sub:
                dst_sub = dst_proj_slug / src_sub.name
                if dst_sub.exists():
                    shutil.rmtree(dst_sub)
                shutil.copytree(src_sub, dst_sub)

    # 3. Transfer side-session-notes if present
    if plan.has_side_notes:
        src_notes = plan.src.side_notes_dir / s.session_id
        dst_notes = plan.dst.side_notes_dir / plan.new_session_id
        if os.path.realpath(src_notes) != os.path.realpath(dst_notes):
            dst_notes.parent.mkdir(parents=True, exist_ok=True)
            if dst_notes.exists():
                shutil.rmtree(dst_notes)
            shutil.copytree(src_notes, dst_notes)

    # 4. Write destination metadata JSON (and clear any stale deleted_<uuid> tombstone)
    dst_sdir.mkdir(parents=True, exist_ok=True)
    tombstone = dst_sdir / f"deleted_{plan.new_session_id.removeprefix('local_')}"
    if tombstone.exists():
        try:
            tombstone.unlink()
        except OSError:
            pass
    atomic_write_json(dst_json_path, payload, indent=None, mode=0o600)

    # 5. Transfer worktree lease on move
    if plan.mode == "move" and plan.worktree_leases:
        src_wt_data = load_json_safe(plan.src.worktrees_file) or {}
        dst_wt_data = load_json_safe(plan.dst.worktrees_file) or {
            "schemaVersion": src_wt_data.get("schemaVersion", 2)
        }
        dst_wts = dst_wt_data.setdefault("worktrees", {})
        for wt_name, wt_entry in plan.worktree_leases.items():
            dst_wts[wt_name] = wt_entry
        atomic_write_json(plan.dst.worktrees_file, dst_wt_data, indent="\t", mode=0o600)

        src_wts = src_wt_data.get("worktrees")
        if isinstance(src_wts, dict):
            for wt_name in plan.worktree_leases:
                src_wts.pop(wt_name, None)
            atomic_write_json(plan.src.worktrees_file, src_wt_data, indent="\t", mode=0o600)

    # 6. Remove source copies ONLY after destination writes succeeded (move mode)
    if plan.mode == "move":
        if s.json_path.exists():
            s.json_path.unlink()
        if plan.has_side_notes:
            src_notes = plan.src.side_notes_dir / s.session_id
            dst_notes = plan.dst.side_notes_dir / plan.new_session_id
            if src_notes.exists() and os.path.realpath(src_notes) != os.path.realpath(dst_notes):
                shutil.rmtree(src_notes)
        if plan.transcript and not plan.shared_projects_dir:
            _, src_jsonl, src_sub = plan.transcript
            if src_jsonl.exists():
                src_jsonl.unlink()
            if src_sub and src_sub.exists():
                shutil.rmtree(src_sub)


# ---------------------------------------------------------------------------
# Universal CLI <-> Desktop and CLI <-> CLI transfer plans & resume helpers
# ---------------------------------------------------------------------------

def build_desktop_session_payload(
    cli_sess: CliSession,
    new_session_id: str,
    new_cli_session_id: str,
    title_override: Optional[str] = None,
) -> Dict[str, Any]:
    """Synthesize a Claude Desktop `local_*.json` record from a CLI .jsonl session."""
    now_ms = int(time.time() * 1000)
    created_ms = int(cli_sess.created_at) if cli_sess.created_at else now_ms
    last_act_ms = int(cli_sess.last_activity_at) if cli_sess.last_activity_at else created_ms
    cwd = cli_sess.cwd
    origin_cwd = cli_sess.origin_cwd or cwd
    title = (title_override or cli_sess.title or "(untitled)").strip()
    title_source = "user" if title_override else (cli_sess.title_source or "auto")
    perm = cli_sess.permission_mode if cli_sess.permission_mode in ("default", "acceptEdits", "auto") else "default"

    payload: Dict[str, Any] = {
        "recordKind": "ccd",
        "sessionId": new_session_id,
        "cliSessionId": new_cli_session_id,
        "cwd": cwd,
        "originCwd": origin_cwd,
        "createdAt": created_ms,
        "lastActivityAt": last_act_ms,
        "lastFocusedAt": last_act_ms,
        "model": cli_sess.model,
        "effort": cli_sess.effort or "medium",
        "isArchived": False,
        "title": title,
        "titleSource": title_source,
        "permissionMode": perm,
        "completedTurns": cli_sess.completed_turns,
        "enabledMcpTools": {},
        "remoteMcpServersConfig": [],
        "chromePermissionMode": "default",
        "usedBeforeMcpScan": False,
        "interruptedAwaitingPerson": None,
        "steeredByRemoteClient": None,
        "alwaysAllowedReasons": [],
        "sessionPermissionUpdates": [],
        "classifierSummaryEnabled": True,
        "spawnSeed": {},
    }
    if cli_sess.git_branch:
        payload["branch"] = cli_sess.git_branch
    if cli_sess.last_assistant_uuid:
        payload["lastAssistantUuid"] = cli_sess.last_assistant_uuid
        payload["lastAssistantCliSessionId"] = new_cli_session_id
    if cwd:
        real_cwd = os.path.realpath(cwd) if Path(cwd).exists() else cwd
        fp: Dict[str, str] = {"cwd": cwd, "realPath": real_cwd}
        if origin_cwd and origin_cwd != cwd:
            fp["origin"] = origin_cwd
        payload["folderPlace"] = fp
    return payload


def _format_cli_resume_command(
    cli_session_id: str,
    cwd: str,
    target: ProfileHandle,
    os_name: str,
) -> Tuple[str, List[str], Dict[str, str]]:
    """Return (display_command, argv, env_override) for resuming a session in Claude Code CLI."""
    argv = ["claude", "--resume", cli_session_id]
    env_override: Dict[str, str] = {"CLAUDE_CONFIG_DIR": str(target.cli_dir)}
    cwd_str = cwd or "<repo-dir>"

    if os_name == "windows":
        if target.cli_launcher and target.name != "default":
            cmd_str = f'cd /d "{cwd_str}" && {target.cli_launcher} --resume {cli_session_id}'
        elif target.name == "default" and os.path.realpath(target.cli_dir) == os.path.realpath(Path.home() / ".claude"):
            cmd_str = f'cd /d "{cwd_str}" && claude --resume {cli_session_id}'
        else:
            cmd_str = f'cd /d "{cwd_str}" && set "CLAUDE_CONFIG_DIR={target.cli_dir}" && claude --resume {cli_session_id}'
        return cmd_str, argv, env_override

    if target.cli_launcher and target.name != "default":
        cmd_str = f"cd {shlex.quote(cwd_str)} && {shlex.quote(target.cli_launcher)} --resume {shlex.quote(cli_session_id)}"
    elif target.name == "default" and os.path.realpath(target.cli_dir) == os.path.realpath(Path.home() / ".claude"):
        cmd_str = f"cd {shlex.quote(cwd_str)} && claude --resume {shlex.quote(cli_session_id)}"
    else:
        cli_expr = short_path(str(target.cli_dir))
        cli_q = shlex.quote(cli_expr) if " " in cli_expr else cli_expr
        cmd_str = f"cd {shlex.quote(cwd_str)} && CLAUDE_CONFIG_DIR={cli_q} claude --resume {shlex.quote(cli_session_id)}"
    return cmd_str, argv, env_override


@dataclass
class CliToDeskPlan:
    mode: str  # "link", "move", or "copy"
    session: CliSession
    src: ProfileHandle
    dst: DeskProfile
    new_session_id: str
    new_cli_session_id: str
    shared_projects_dir: bool
    cross_account: bool
    existing_desk_sid: Optional[str]
    dst_jsonl_exists: bool
    running_pids: List[int]
    title_override: Optional[str] = None


def build_cli_to_desk_plan(
    mode: str,
    session: CliSession,
    src: ProfileHandle,
    dst: DeskProfile,
    title_override: Optional[str] = None,
) -> CliToDeskPlan:
    if not dst.sessions_dir:
        raise SystemExit(
            f"error: destination profile '{dst.name}' is not signed into Claude Desktop yet "
            f"(no accountUuid/orgUuid found). Launch it once and sign in, then try again."
        )

    # Refresh full metadata for accurate turn count / title / cwd
    full_sess = _parse_cli_session_meta(
        session.jsonl_path,
        profile_name=session.profile_name,
        cli_dir=session.cli_dir,
        cli_profiles=session.cli_profiles,
        quick=False,
    )
    full_sess.desktop_profiles = list(session.desktop_profiles)
    full_sess.desktop_session_ids = dict(session.desktop_session_ids)

    shared_pdir = (
        src.projects_dir.exists()
        and dst.projects_dir.exists()
        and os.path.realpath(src.projects_dir) == os.path.realpath(dst.projects_dir)
    )
    cross_account = bool(src.account_uuid and dst.account_uuid and src.account_uuid != dst.account_uuid)

    new_sid = f"local_{uuid.uuid4()}"
    new_cli_sid = str(uuid.uuid4()) if mode == "copy" else full_sess.cli_session_id

    existing_desk_sid: Optional[str] = None
    if mode != "copy":
        for ds in load_sessions(dst, include_archived=True):
            if ds.cli_session_id == new_cli_sid:
                existing_desk_sid = ds.session_id
                break

    dst_jsonl = dst.projects_dir / full_sess.slug / f"{new_cli_sid}.jsonl"
    dst_jsonl_exists = (not shared_pdir) and dst_jsonl.exists()
    pids = find_running_cli_pids(full_sess.cli_session_id)

    return CliToDeskPlan(
        mode=mode,
        session=full_sess,
        src=src,
        dst=dst,
        new_session_id=new_sid,
        new_cli_session_id=new_cli_sid,
        shared_projects_dir=shared_pdir,
        cross_account=cross_account,
        existing_desk_sid=existing_desk_sid,
        dst_jsonl_exists=dst_jsonl_exists,
        running_pids=pids,
        title_override=title_override,
    )


def print_cli_to_desk_plan(plans: Sequence[CliToDeskPlan]) -> None:
    mode = plans[0].mode
    verb = {"link": "IMPORT CLI -> DESKTOP", "move": "MOVE CLI -> DESKTOP", "copy": "COPY CLI -> DESKTOP"}[mode]
    plural = "session" if len(plans) == 1 else "sessions"
    print(f"\n{ST.bold(f'Plan: {verb} ({len(plans)} {plural})')}")
    print(f"  From : {ST.cyan(plans[0].src.label())} (CLI)")
    print(f"  To   : {ST.cyan(plans[0].dst.label())} (Desktop)")

    for i, plan in enumerate(plans, 1):
        s = plan.session
        prefix = f"\n  [{i}] " if len(plans) > 1 else "\n  "
        title_disp = plan.title_override or s.title
        print(f"{prefix}{ST.bold(title_disp)}  {ST.dim(s.cli_session_id)}")
        if s.cwd:
            print(f"      Repo       : {short_path(s.cwd)}")
        dst_sdir = plan.dst.sessions_dir
        assert dst_sdir is not None
        print(f"      Desktop    : create {plan.new_session_id}.json -> {short_path(str(dst_sdir))}")

        size_str = human_bytes(s.size_bytes)
        extra = " + subagents" if s.subagent_dir else ""
        if plan.mode == "copy":
            print(
                f"      Transcript : clone as {plan.new_cli_session_id}.jsonl{extra} ({size_str}) "
                f"-> {short_path(str(plan.dst.projects_dir / s.slug))}"
            )
        elif plan.shared_projects_dir:
            print(f"      Transcript : {ST.green('link in place')} (shared projects/, {size_str})")
        elif plan.mode == "move":
            print(
                f"      Transcript : move {s.cli_session_id}.jsonl{extra} ({size_str}) "
                f"-> {short_path(str(plan.dst.projects_dir / s.slug))}"
            )
        else:
            print(
                f"      Transcript : copy {s.cli_session_id}.jsonl{extra} ({size_str}) "
                f"-> {short_path(str(plan.dst.projects_dir / s.slug))}"
            )

        if (plan.mode == "copy" or (plan.cross_account and not plan.shared_projects_dir)):
            print("      Cleanup    : strip account-bound bridge-session records from transferred transcript")

        if plan.existing_desk_sid:
            print(
                f"      {ST.yellow(f'Conflict   : destination Desktop already has {plan.existing_desk_sid} for this CLI session (use --copy or --force)')}"
            )
        if plan.dst_jsonl_exists:
            print(
                f"      {ST.yellow(f'Conflict   : destination projects/ already contains {plan.new_cli_session_id}.jsonl (use --copy or --force)')}"
            )
        if plan.mode == "move" and not plan.shared_projects_dir and s.desktop_profiles:
            print(
                f"      {ST.yellow('Note       : currently linked in Desktop profile(s): ' + ', '.join(s.desktop_profiles) + ' (moving transcript detaches them)')}"
            )
        if plan.running_pids:
            pids_str = ", ".join(str(p) for p in plan.running_pids)
            if plan.mode == "move" and not plan.shared_projects_dir:
                print(f"      {ST.red(f'WARNING    : session appears active in running Claude PID(s) {pids_str}!')}")
            else:
                print(f"      {ST.yellow(f'Note       : session appears active in PID(s) {pids_str}')}")


def execute_cli_to_desk_plan(plan: CliToDeskPlan, force: bool = False) -> Path:
    s = plan.session
    dst_sdir = plan.dst.sessions_dir
    assert dst_sdir is not None

    if plan.running_pids and plan.mode == "move" and not plan.shared_projects_dir and not force:
        pids_str = ", ".join(str(p) for p in plan.running_pids)
        raise SystemExit(
            f"error: refusing to move active CLI session '{s.title}' (running Claude PID {pids_str}).\n"
            f"Stop the session first, use --copy, or pass --force."
        )
    if plan.existing_desk_sid and not force:
        raise SystemExit(
            f"error: Desktop profile '{plan.dst.name}' already has session {plan.existing_desk_sid} "
            f"pointing to {s.cli_session_id} (pass --copy to clone independently, or --force to create another entry)."
        )
    if plan.dst_jsonl_exists and not force:
        raise SystemExit(
            f"error: destination already contains {plan.new_cli_session_id}.jsonl (pass --copy or --force)."
        )

    dst_proj_slug = plan.dst.projects_dir / s.slug
    if plan.mode == "copy":
        dst_jsonl = dst_proj_slug / f"{plan.new_cli_session_id}.jsonl"
        _copy_jsonl_rewriting_session_id(
            s.jsonl_path, dst_jsonl, s.cli_session_id, plan.new_cli_session_id, strip_bridge_sessions=True
        )
        if s.subagent_dir:
            _copy_subagent_dir(
                s.subagent_dir,
                dst_proj_slug / plan.new_cli_session_id,
                s.cli_session_id,
                plan.new_cli_session_id,
                strip_bridge_sessions=True,
            )
    elif not plan.shared_projects_dir:
        dst_proj_slug.mkdir(parents=True, exist_ok=True)
        dst_jsonl = dst_proj_slug / s.jsonl_path.name
        _copy_or_clean_jsonl(s.jsonl_path, dst_jsonl, strip_bridge_sessions=plan.cross_account)
        if s.subagent_dir:
            dst_sub = dst_proj_slug / s.subagent_dir.name
            if dst_sub.exists():
                shutil.rmtree(dst_sub)
            shutil.copytree(s.subagent_dir, dst_sub)

    payload = build_desktop_session_payload(
        s, plan.new_session_id, plan.new_cli_session_id, title_override=plan.title_override
    )
    dst_sdir.mkdir(parents=True, exist_ok=True)
    dst_json_path = dst_sdir / f"{plan.new_session_id}.json"
    tombstone = dst_sdir / f"deleted_{plan.new_session_id.removeprefix('local_')}"
    if tombstone.exists():
        try:
            tombstone.unlink()
        except OSError:
            pass
    atomic_write_json(dst_json_path, payload, indent=None, mode=0o600)

    if plan.mode == "move" and not plan.shared_projects_dir:
        if s.jsonl_path.exists():
            s.jsonl_path.unlink()
        if s.subagent_dir and s.subagent_dir.exists():
            shutil.rmtree(s.subagent_dir)

    return dst_json_path


@dataclass
class DeskToCliPlan:
    mode: str  # "move" or "copy"
    session: DeskSession
    src: DeskProfile
    dst: ProfileHandle
    new_cli_session_id: str
    shared_projects_dir: bool
    cross_account: bool
    transcript: Optional[Tuple[str, Path, Optional[Path]]]
    has_side_notes: bool
    worktree_leases: Dict[str, Any]
    dst_jsonl_exists: bool
    running_pids: List[int]


def build_desk_to_cli_plan(mode: str, session: DeskSession, dst: ProfileHandle) -> DeskToCliPlan:
    src = session.profile
    transcript = find_cli_transcript(src.projects_dir, session.cli_session_id)
    if not transcript:
        raise SystemExit(
            f"error: Desktop session '{session.title}' ({session.session_id}) has no local CLI transcript "
            f"(.jsonl) to transfer."
        )
    slug, _, _ = transcript
    shared_pdir = (
        src.projects_dir.exists()
        and dst.projects_dir.exists()
        and os.path.realpath(src.projects_dir) == os.path.realpath(dst.projects_dir)
    )
    cross_account = bool(src.account_uuid and dst.account_uuid and src.account_uuid != dst.account_uuid)
    new_cli_sid = str(uuid.uuid4()) if mode == "copy" else session.cli_session_id
    dst_jsonl = dst.projects_dir / slug / f"{new_cli_sid}.jsonl"
    dst_jsonl_exists = (not shared_pdir) and (mode == "move") and dst_jsonl.exists()

    return DeskToCliPlan(
        mode=mode,
        session=session,
        src=src,
        dst=dst,
        new_cli_session_id=new_cli_sid,
        shared_projects_dir=shared_pdir,
        cross_account=cross_account,
        transcript=transcript,
        has_side_notes=session.has_side_notes,
        worktree_leases=find_worktree_leases(src, session.session_id),
        dst_jsonl_exists=dst_jsonl_exists,
        running_pids=find_running_pids(session),
    )


def print_desk_to_cli_plan(plans: Sequence[DeskToCliPlan]) -> None:
    mode = plans[0].mode
    verb = "MOVE DESKTOP -> CLI" if mode == "move" else "COPY DESKTOP -> CLI"
    plural = "session" if len(plans) == 1 else "sessions"
    print(f"\n{ST.bold(f'Plan: {verb} ({len(plans)} {plural})')}")
    print(f"  From : {ST.cyan(plans[0].src.label())} (Desktop)")
    print(f"  To   : {ST.cyan(plans[0].dst.label())} (CLI)")

    for i, plan in enumerate(plans, 1):
        s = plan.session
        assert plan.transcript is not None
        slug, src_jsonl, src_sub = plan.transcript
        size_str = human_bytes(src_jsonl.stat().st_size)
        extra = " + subagents" if src_sub else ""
        prefix = f"\n  [{i}] " if len(plans) > 1 else "\n  "
        print(f"{prefix}{ST.bold(s.title)}  {ST.dim(s.session_id)}")
        if s.cwd:
            print(f"      Repo       : {short_path(s.cwd)}")

        if plan.mode == "copy":
            print(
                f"      Transcript : clone as {plan.new_cli_session_id}.jsonl{extra} ({size_str}) "
                f"-> {short_path(str(plan.dst.projects_dir / slug))}"
            )
            print("      Desktop    : keep original Desktop session untouched")
        else:
            if plan.shared_projects_dir:
                print(f"      Transcript : {ST.green('already shared')} ({slug}, {size_str})")
            else:
                print(
                    f"      Transcript : move {s.cli_session_id}.jsonl{extra} ({size_str}) "
                    f"-> {short_path(str(plan.dst.projects_dir / slug))}"
                )
            print(f"      Desktop    : remove {s.session_id}.json from {plan.src.name}")
            if plan.has_side_notes:
                print(f"      Side notes : remove side-session-notes/{s.session_id}")
            if plan.worktree_leases:
                print(f"      Worktree   : release lease ({', '.join(plan.worktree_leases.keys())})")

        if plan.mode == "copy" or (plan.cross_account and not plan.shared_projects_dir):
            print("      Cleanup    : strip account-bound bridge-session records")
        if plan.dst_jsonl_exists:
            print(
                f"      {ST.yellow(f'Conflict   : destination already has {plan.new_cli_session_id}.jsonl (requires --force)')}"
            )
        if plan.running_pids:
            pids_str = ", ".join(str(p) for p in plan.running_pids)
            if plan.mode == "move":
                print(f"      {ST.red(f'WARNING    : session appears active in running Claude PID(s) {pids_str}!')}")
            else:
                print(f"      {ST.yellow(f'Note       : session appears active in PID(s) {pids_str}; copy is a snapshot')}")


def execute_desk_to_cli_plan(plan: DeskToCliPlan, force: bool = False) -> None:
    s = plan.session
    assert plan.transcript is not None
    slug, src_jsonl, src_sub = plan.transcript

    if plan.running_pids and plan.mode == "move" and not force:
        pids_str = ", ".join(str(p) for p in plan.running_pids)
        raise SystemExit(
            f"error: refusing to move active session '{s.title}' (running Claude PID {pids_str}).\n"
            f"Close or stop the session first, or pass --force."
        )
    if plan.dst_jsonl_exists and not force:
        raise SystemExit(
            f"error: destination already contains {plan.new_cli_session_id}.jsonl (pass --force to overwrite)."
        )

    dst_proj_slug = plan.dst.projects_dir / slug
    if plan.mode == "copy":
        dst_jsonl = dst_proj_slug / f"{plan.new_cli_session_id}.jsonl"
        _copy_jsonl_rewriting_session_id(
            src_jsonl, dst_jsonl, s.cli_session_id, plan.new_cli_session_id, strip_bridge_sessions=True
        )
        if src_sub:
            _copy_subagent_dir(
                src_sub,
                dst_proj_slug / plan.new_cli_session_id,
                s.cli_session_id,
                plan.new_cli_session_id,
                strip_bridge_sessions=True,
            )
        return

    # move mode
    if not plan.shared_projects_dir:
        dst_proj_slug.mkdir(parents=True, exist_ok=True)
        dst_jsonl = dst_proj_slug / src_jsonl.name
        _copy_or_clean_jsonl(src_jsonl, dst_jsonl, strip_bridge_sessions=plan.cross_account)
        if src_sub:
            dst_sub = dst_proj_slug / src_sub.name
            if dst_sub.exists():
                shutil.rmtree(dst_sub)
            shutil.copytree(src_sub, dst_sub)

    if plan.worktree_leases:
        src_wt_data = load_json_safe(plan.src.worktrees_file) or {}
        src_wts = src_wt_data.get("worktrees")
        if isinstance(src_wts, dict):
            for wt_name in plan.worktree_leases:
                src_wts.pop(wt_name, None)
            atomic_write_json(plan.src.worktrees_file, src_wt_data, indent="\t", mode=0o600)

    if s.json_path.exists():
        s.json_path.unlink()
    if plan.has_side_notes:
        src_notes = plan.src.side_notes_dir / s.session_id
        if src_notes.exists():
            shutil.rmtree(src_notes)
    if not plan.shared_projects_dir:
        if src_jsonl.exists():
            src_jsonl.unlink()
        if src_sub and src_sub.exists():
            shutil.rmtree(src_sub)


@dataclass
class CliToCliPlan:
    mode: str  # "move" or "copy"
    session: CliSession
    src: ProfileHandle
    dst: ProfileHandle
    new_cli_session_id: str
    shared_projects_dir: bool
    cross_account: bool
    dst_jsonl_exists: bool
    running_pids: List[int]


def build_cli_to_cli_plan(
    mode: str, session: CliSession, src: ProfileHandle, dst: ProfileHandle
) -> CliToCliPlan:
    shared_pdir = (
        src.projects_dir.exists()
        and dst.projects_dir.exists()
        and os.path.realpath(src.projects_dir) == os.path.realpath(dst.projects_dir)
    )
    cross_account = bool(src.account_uuid and dst.account_uuid and src.account_uuid != dst.account_uuid)
    new_cli_sid = str(uuid.uuid4()) if mode == "copy" else session.cli_session_id
    dst_jsonl = dst.projects_dir / session.slug / f"{new_cli_sid}.jsonl"
    dst_jsonl_exists = (not shared_pdir) and (mode == "move") and dst_jsonl.exists()

    return CliToCliPlan(
        mode=mode,
        session=session,
        src=src,
        dst=dst,
        new_cli_session_id=new_cli_sid,
        shared_projects_dir=shared_pdir,
        cross_account=cross_account,
        dst_jsonl_exists=dst_jsonl_exists,
        running_pids=find_running_cli_pids(session.cli_session_id),
    )


def print_cli_to_cli_plan(plans: Sequence[CliToCliPlan]) -> None:
    mode = plans[0].mode
    verb = "MOVE CLI -> CLI" if mode == "move" else "COPY CLI -> CLI"
    plural = "session" if len(plans) == 1 else "sessions"
    print(f"\n{ST.bold(f'Plan: {verb} ({len(plans)} {plural})')}")
    print(f"  From : {ST.cyan(plans[0].src.label())} (CLI)")
    print(f"  To   : {ST.cyan(plans[0].dst.label())} (CLI)")

    for i, plan in enumerate(plans, 1):
        s = plan.session
        size_str = human_bytes(s.size_bytes)
        extra = " + subagents" if s.subagent_dir else ""
        prefix = f"\n  [{i}] " if len(plans) > 1 else "\n  "
        print(f"{prefix}{ST.bold(s.title)}  {ST.dim(s.cli_session_id)}")
        if s.cwd:
            print(f"      Repo       : {short_path(s.cwd)}")

        if plan.mode == "move" and plan.shared_projects_dir:
            print(
                f"      {ST.yellow('Note       : Source and destination already share projects/ — no move needed!')}"
            )
            print(
                f"      {ST.dim(f'             Resume directly via: claudiply resume {s.cli_session_id[:8]} --as {plan.dst.name} --exec')}"
            )
            continue

        if plan.mode == "copy":
            print(
                f"      Transcript : clone as {plan.new_cli_session_id}.jsonl{extra} ({size_str}) "
                f"-> {short_path(str(plan.dst.projects_dir / s.slug))}"
            )
        else:
            print(
                f"      Transcript : move {s.cli_session_id}.jsonl{extra} ({size_str}) "
                f"-> {short_path(str(plan.dst.projects_dir / s.slug))}"
            )

        if plan.mode == "copy" or plan.cross_account:
            print("      Cleanup    : strip account-bound bridge-session records")
        if plan.mode == "move" and s.desktop_profiles:
            print(
                f"      {ST.yellow('Note       : currently linked in Desktop profile(s): ' + ', '.join(s.desktop_profiles) + ' (moving transcript detaches them)')}"
            )
        if plan.dst_jsonl_exists:
            print(
                f"      {ST.yellow(f'Conflict   : destination already has {plan.new_cli_session_id}.jsonl (requires --force)')}"
            )
        if plan.running_pids:
            pids_str = ", ".join(str(p) for p in plan.running_pids)
            if plan.mode == "move":
                print(f"      {ST.red(f'WARNING    : session appears active in running Claude PID(s) {pids_str}!')}")
            else:
                print(f"      {ST.yellow(f'Note       : session appears active in PID(s) {pids_str}; copy is a snapshot')}")


def execute_cli_to_cli_plan(plan: CliToCliPlan, force: bool = False) -> None:
    s = plan.session
    if plan.mode == "move" and plan.shared_projects_dir:
        return
    if plan.running_pids and plan.mode == "move" and not force:
        pids_str = ", ".join(str(p) for p in plan.running_pids)
        raise SystemExit(
            f"error: refusing to move active CLI session '{s.title}' (running Claude PID {pids_str}).\n"
            f"Stop the session first, or pass --force."
        )
    if plan.dst_jsonl_exists and not force:
        raise SystemExit(
            f"error: destination already contains {plan.new_cli_session_id}.jsonl (pass --force to overwrite)."
        )

    dst_proj_slug = plan.dst.projects_dir / s.slug
    if plan.mode == "copy":
        dst_jsonl = dst_proj_slug / f"{plan.new_cli_session_id}.jsonl"
        _copy_jsonl_rewriting_session_id(
            s.jsonl_path, dst_jsonl, s.cli_session_id, plan.new_cli_session_id, strip_bridge_sessions=True
        )
        if s.subagent_dir:
            _copy_subagent_dir(
                s.subagent_dir,
                dst_proj_slug / plan.new_cli_session_id,
                s.cli_session_id,
                plan.new_cli_session_id,
                strip_bridge_sessions=True,
            )
        return

    dst_proj_slug.mkdir(parents=True, exist_ok=True)
    dst_jsonl = dst_proj_slug / s.jsonl_path.name
    _copy_or_clean_jsonl(s.jsonl_path, dst_jsonl, strip_bridge_sessions=plan.cross_account)
    if s.subagent_dir:
        dst_sub = dst_proj_slug / s.subagent_dir.name
        if dst_sub.exists():
            shutil.rmtree(dst_sub)
        shutil.copytree(s.subagent_dir, dst_sub)

    if s.jsonl_path.exists():
        s.jsonl_path.unlink()
    if s.subagent_dir and s.subagent_dir.exists():
        shutil.rmtree(s.subagent_dir)


# ---------------------------------------------------------------------------
# Rendering & interactive pickers
# ---------------------------------------------------------------------------

def render_profiles_table(profiles: Sequence[DeskProfile]) -> None:
    cli_only = discover_cli_only_profiles(profiles)
    if not profiles and not cli_only:
        print(ST.yellow("No Claude profiles found."))
        print(f"Looked for CLI profiles in {short_path(str(Path.home()))}/.claude* and Desktop profiles in {short_path(str(default_desk_root()))}.")
        print(ST.dim("Sign into Claude Code once, or run 'claudiply new-profile' to get started."))
        return

    # Group realpaths of projects_dir across BOTH Desktop and CLI-only profiles
    proj_groups: Dict[str, List[str]] = {}
    sess_groups: Dict[str, List[str]] = {}
    for p in profiles:
        if p.projects_dir.exists():
            proj_groups.setdefault(os.path.realpath(p.projects_dir), []).append(p.name)
        if p.sessions_dir and p.sessions_dir.exists():
            sess_groups.setdefault(os.path.realpath(p.sessions_dir), []).append(p.name)
    for cp in cli_only:
        if cp.projects_dir.exists():
            proj_groups.setdefault(os.path.realpath(cp.projects_dir), []).append(cp.name)

    print(ST.bold("Claude Profiles"))
    print()
    hdr = f"  {'Profile':<10} {'Type':<14} {'Account':<28} {'Sessions':<17} {'Shared Projects'}"
    print(ST.dim(hdr))
    print(ST.dim("  " + "-" * 90))
    for p in profiles:
        active = load_sessions(p, include_archived=False)
        all_s = load_sessions(p, include_archived=True)
        arch_n = len(all_s) - len(active)
        ptype = "CLI + Desktop" if p.cli_dir.is_dir() else "Desktop only"
        if p.account_uuid:
            acct = p.email or f"{p.account_uuid[:8]}…"
            sess_str = f"{len(active)} active" + (f" (+{arch_n})" if arch_n else "")
        else:
            acct = "(not signed in)"
            sess_str = "-"

        peers = [
            n for n in proj_groups.get(os.path.realpath(p.projects_dir), [])
            if n != p.name
        ] if p.projects_dir.exists() else []
        shared_str = ", ".join(peers) if peers else "isolated"

        if p.sessions_dir and p.sessions_dir.exists():
            speers = [
                n for n in sess_groups.get(os.path.realpath(p.sessions_dir), [])
                if n != p.name
            ]
            if speers:
                shared_str += f" (sidebar↔{','.join(speers)})"

        print(
            f"  {ST.cyan(f'{p.name:<10}')} {ptype:<14} {trunc(acct, 28):<28} {sess_str:<17} {shared_str}"
        )
        if len(p.all_accounts) > 1:
            others = [a for a in p.all_accounts if a[0] != p.account_uuid and a[2] > 0]
            if others:
                extra = ", ".join(f"{a[0][:8]} ({a[2]})" for a in others)
                first_prefix = others[0][0][:8]
                print(ST.dim(f"             └─ older account(s) on disk: {extra}  (use --account {p.name}={first_prefix})"))

    for cp in cli_only:
        acct = cp.email or (f"{cp.account_uuid[:8]}…" if cp.account_uuid else "(CLI profile)")
        peers = [
            n for n in proj_groups.get(os.path.realpath(cp.projects_dir), [])
            if n != cp.name
        ] if cp.projects_dir.exists() else []
        shared_str = ", ".join(peers) if peers else "isolated"
        print(
            f"  {ST.cyan(f'{cp.name:<10}')} {'CLI only':<14} {trunc(acct, 28):<28} {'-':<17} {shared_str}"
        )


def render_sessions_table(
    sessions: Sequence[DeskSession],
    show_profile: bool = False,
    numbered: bool = False,
    offset: int = 0,
) -> None:
    if not sessions:
        print(ST.dim("  (no matching sessions)"))
        return

    w = term_width()
    num_w = 4 if numbered else 0
    prof_w = 9 if show_profile else 0
    id_w = 9
    repo_w = 18
    age_w = 9
    fixed = 2 + num_w + prof_w + id_w + repo_w + age_w + 10
    title_w = max(20, min(52, w - fixed))

    parts = []
    if numbered:
        parts.append(f"{'#':>3}")
    if show_profile:
        parts.append(f"{'Profile':<8}")
    parts.append(f"{'ID':<8}")
    parts.append(f"{'Title':<{title_w}}")
    parts.append(f"{'Repo':<{repo_w}}")
    parts.append(f"{'Updated':<{age_w}}")
    print(ST.dim("  " + " ".join(parts)))
    print(ST.dim("  " + "-" * min(w - 2, sum([num_w, prof_w, id_w, title_w, repo_w, age_w, 8]))))

    for idx, s in enumerate(sessions, start=offset + 1):
        short_id = s.session_id.removeprefix("local_")[:8]
        badges: List[str] = []
        if s.is_archived:
            badges.append("arch")
        if s.has_side_notes:
            badges.append("notes")
        badge_str = (" " + ST.dim(f"[{','.join(badges)}]")) if badges else ""

        row = []
        if numbered:
            row.append(ST.bold(f"{idx:>3}"))
        if show_profile:
            row.append(ST.cyan(f"{s.profile.name:<8}"))
        row.append(ST.dim(f"{short_id:<8}"))
        title_cell = trunc(s.title, title_w)
        row.append(ST.dim(f"{title_cell:<{title_w}}") if s.is_archived else f"{title_cell:<{title_w}}")
        row.append(f"{trunc(s.repo_name, repo_w):<{repo_w}}")
        row.append(f"{human_age(s.last_activity_at):<{age_w}}")
        print("  " + " ".join(row) + badge_str)


def prompt_profile(prompt_text: str, profiles: Sequence[DeskProfile], exclude: Optional[str] = None) -> DeskProfile:
    choices = [p for p in profiles if p.name != exclude and p.account_uuid]
    if not choices:
        raise SystemExit("error: need at least two signed-in Claude Desktop profiles.")
    if len(choices) == 1:
        print(f"{prompt_text}: {ST.cyan(choices[0].label())} {ST.dim('(only other signed-in profile)')}")
        return choices[0]

    print(f"\n{ST.bold(prompt_text)}")
    for i, p in enumerate(choices, 1):
        cnt = len(load_sessions(p, include_archived=False))
        print(f"  {ST.bold(str(i))}. {ST.cyan(p.name):<18} {p.email or (p.account_uuid or '')[:8]}  {ST.dim(f'({cnt} active)')}")

    while True:
        try:
            raw = input(f"\nChoose profile [1-{len(choices)} or name, q to quit]: ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            raise SystemExit(130)
        if raw.lower() in ("q", "quit"):
            raise SystemExit(0)
        if raw.isdigit():
            idx = int(raw)
            if 1 <= idx <= len(choices):
                return choices[idx - 1]
        for p in choices:
            if p.name == raw.lower():
                return p
        print(ST.yellow("  Please enter a valid number or profile name."))


def render_cli_sessions_table(
    sessions: Sequence[CliSession],
    show_profile: bool = False,
    numbered: bool = False,
    offset: int = 0,
) -> None:
    if not sessions:
        print(ST.dim("  (no matching CLI sessions)"))
        return

    w = term_width()
    num_w = 4 if numbered else 0
    prof_w = 10 if show_profile else 0
    id_w = 9
    repo_w = 18
    age_w = 9
    fixed = 2 + num_w + prof_w + id_w + repo_w + age_w + 14
    title_w = max(20, min(50, w - fixed))

    parts = []
    if numbered:
        parts.append(f"{'#':>3}")
    if show_profile:
        parts.append(f"{'Profile':<9}")
    parts.append(f"{'CLI ID':<8}")
    parts.append(f"{'Title':<{title_w}}")
    parts.append(f"{'Repo':<{repo_w}}")
    parts.append(f"{'Updated':<{age_w}}")
    print(ST.dim("  " + " ".join(parts)))
    print(ST.dim("  " + "-" * min(w - 2, sum([num_w, prof_w, id_w, title_w, repo_w, age_w, 10]))))

    for idx, s in enumerate(sessions, start=offset + 1):
        short_id = s.cli_session_id[:8]
        badges: List[str] = []
        if s.desktop_profiles:
            badges.append("desk:" + ",".join(s.desktop_profiles))
        else:
            badges.append("cli-only")
        if s.subagent_dir:
            badges.append("sub")
        badge_str = " " + (ST.dim(f"[{'; '.join(badges)}]") if s.desktop_profiles else ST.green(f"[{'; '.join(badges)}]"))

        row = []
        if numbered:
            row.append(ST.bold(f"{idx:>3}"))
        if show_profile:
            row.append(ST.cyan(f"{trunc(s.profile_name, 9):<9}"))
        row.append(ST.dim(f"{short_id:<8}"))
        row.append(f"{trunc(s.title, title_w):<{title_w}}")
        row.append(f"{trunc(s.repo_name, repo_w):<{repo_w}}")
        row.append(f"{human_age(s.last_activity_at):<{age_w}}")
        print("  " + " ".join(row) + badge_str)


def prompt_any_profile(
    prompt_text: str,
    all_profiles: Sequence[ProfileHandle],
    exclude: Optional[str] = None,
    require_desktop: bool = False,
) -> ProfileHandle:
    choices = [
        h for h in all_profiles
        if h.name != exclude and (h.has_desktop if require_desktop else True)
    ]
    if not choices:
        if require_desktop:
            raise SystemExit("error: no signed-in Claude Desktop profiles found.")
        raise SystemExit("error: no Claude profiles found.")
    if len(choices) == 1:
        print(f"{prompt_text}: {ST.cyan(choices[0].label())} {ST.dim('(only matching profile)')}")
        return choices[0]

    print(f"\n{ST.bold(prompt_text)}")
    for i, h in enumerate(choices, 1):
        kind_tag = "CLI + Desktop" if (h.desk and h.cli_dir.is_dir()) else ("Desktop only" if h.desk else "CLI only")
        acct = h.email or ((h.account_uuid or "")[:8] + "…" if h.account_uuid else "")
        extra_bits: List[str] = [kind_tag]
        if h.desk and h.desk.account_uuid:
            cnt = len(load_sessions(h.desk, include_archived=False))
            extra_bits.append(f"{cnt} desk")
        print(f"  {ST.bold(str(i))}. {ST.cyan(h.name):<18} {acct:<26} {ST.dim('(' + ', '.join(extra_bits) + ')')}")

    while True:
        try:
            raw = input(f"\nChoose profile [1-{len(choices)} or name, q to quit]: ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            raise SystemExit(130)
        if raw.lower() in ("q", "quit"):
            raise SystemExit(0)
        if raw.isdigit():
            idx = int(raw)
            if 1 <= idx <= len(choices):
                return choices[idx - 1]
        for h in choices:
            if h.name == raw.lower():
                return h
        print(ST.yellow("  Please enter a valid number or profile name."))


def prompt_cli_sessions(
    all_cli_sessions: Sequence[CliSession],
    title_label: str,
    initial_filter: str = "",
    unlinked_only: bool = False,
    target_desk_name: Optional[str] = None,
    single: bool = False,
) -> List[CliSession]:
    page_size = 15
    page = 0
    query = initial_filter
    only_unlinked = unlinked_only
    show_prof = len({s.profile_name for s in all_cli_sessions}) > 1

    while True:
        pool = list(all_cli_sessions)
        if only_unlinked:
            if target_desk_name:
                pool = [s for s in pool if target_desk_name not in s.desktop_profiles]
            else:
                pool = [s for s in pool if not s.desktop_profiles]
        filtered = match_cli_sessions(pool, query) if query else pool
        total = len(filtered)
        max_page = max(0, (total - 1) // page_size)
        page = min(page, max_page)
        start = page * page_size
        chunk = filtered[start : start + page_size]

        print()
        meta: List[str] = []
        if query:
            meta.append(f"filter: '{query}'")
        meta.append("unlinked CLI-only" if only_unlinked else "all CLI sessions")
        if total:
            meta.append(f"{start + 1}-{start + len(chunk)} of {total}")
        else:
            meta.append("0 matches")
        print(f"{ST.bold(title_label)} {ST.dim('(' + ', '.join(meta) + ')')}")
        render_cli_sessions_table(chunk, show_profile=show_prof, numbered=True, offset=start)

        hints = ["number" if single else "number(s) e.g. 1 or 1,3", "text to filter"]
        if max_page > 0:
            hints.append("n/p page")
        hints.append("u toggle unlinked")
        if query:
            hints.append("r reset filter")
        hints.append("q quit")

        try:
            raw = input(f"\nSelect [{', '.join(hints)}]: ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            raise SystemExit(130)

        if not raw:
            continue
        low = raw.lower()
        if low in ("q", "quit"):
            raise SystemExit(0)
        if low == "n" and page < max_page:
            page += 1
            continue
        if low == "p" and page > 0:
            page -= 1
            continue
        if low == "u":
            only_unlinked = not only_unlinked
            page = 0
            continue
        if low == "r":
            query = ""
            page = 0
            continue

        picked = _parse_selection(raw, total)
        if picked:
            if single and len(picked) > 1:
                print(ST.yellow("  Please pick a single session number."))
                continue
            return [filtered[i - 1] for i in picked]

        query = raw
        page = 0


def _parse_selection(raw: str, max_idx: int) -> Optional[List[int]]:
    """Parse '2', '1,3', '1-3' into 1-based indices, or return None if not a numeric selection."""
    tokens = [t.strip() for t in raw.split(",") if t.strip()]
    if not tokens:
        return None
    indices: List[int] = []
    for tok in tokens:
        if re.fullmatch(r"\d+", tok):
            n = int(tok)
            if not (1 <= n <= max_idx):
                return None
            indices.append(n)
        elif re.fullmatch(r"\d+-\d+", tok):
            a, b = (int(x) for x in tok.split("-"))
            if not (1 <= a <= b <= max_idx):
                return None
            indices.extend(range(a, b + 1))
        else:
            return None
    # Preserve order, deduplicate
    seen = set()
    out = []
    for i in indices:
        if i not in seen:
            seen.add(i)
            out.append(i)
    return out


def prompt_sessions(
    profile: DeskProfile,
    initial_filter: str = "",
    include_archived: bool = False,
) -> List[DeskSession]:
    page_size = 15
    page = 0
    query = initial_filter
    show_arch = include_archived

    while True:
        all_sessions = load_sessions(profile, include_archived=show_arch)
        filtered = match_sessions(all_sessions, query) if query else all_sessions
        total = len(filtered)
        max_page = max(0, (total - 1) // page_size)
        page = min(page, max_page)
        start = page * page_size
        chunk = filtered[start : start + page_size]

        print()
        header = f"Sessions in {ST.cyan(profile.label())}"
        meta = []
        if query:
            meta.append(f"filter: '{query}'")
        meta.append("active + archived" if show_arch else "active only")
        if total:
            meta.append(f"{start + 1}-{start + len(chunk)} of {total}")
        else:
            meta.append("0 matches")
        print(f"{ST.bold(header)} {ST.dim('(' + ', '.join(meta) + ')')}")
        render_sessions_table(chunk, numbered=True, offset=start)

        hints = ["number(s) e.g. 1 or 1,3", "text to filter"]
        if max_page > 0:
            hints.append("n/p page")
        hints.append("a toggle archived")
        if query:
            hints.append("r reset filter")
        hints.append("q quit")

        try:
            raw = input(f"\nSelect [{', '.join(hints)}]: ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            raise SystemExit(130)

        if not raw:
            continue
        low = raw.lower()
        if low in ("q", "quit"):
            raise SystemExit(0)
        if low == "n" and page < max_page:
            page += 1
            continue
        if low == "p" and page > 0:
            page -= 1
            continue
        if low == "a":
            show_arch = not show_arch
            page = 0
            continue
        if low == "r":
            query = ""
            page = 0
            continue

        picked = _parse_selection(raw, total)
        if picked:
            return [filtered[i - 1] for i in picked]

        # Otherwise treat input as a search filter
        query = raw
        page = 0


def confirm(question: str) -> bool:
    try:
        ans = input(f"\n{question} [y/N]: ").strip().lower()
    except (EOFError, KeyboardInterrupt):
        print()
        return False
    return ans in ("y", "yes")


# ---------------------------------------------------------------------------
# Subcommand handlers
# ---------------------------------------------------------------------------

def cmd_profiles(args: argparse.Namespace, profiles: Sequence[DeskProfile]) -> int:
    if args.json:
        cli_only = discover_cli_only_profiles(profiles)
        out = []
        for p in profiles:
            active = load_sessions(p, include_archived=False)
            all_s = load_sessions(p, include_archived=True)
            out.append({
                "name": p.name,
                "hasDesktop": True,
                "hasCli": p.cli_dir.is_dir(),
                "deskDir": str(p.desk_dir),
                "cliDir": str(p.cli_dir),
                "accountUuid": p.account_uuid,
                "organizationUuid": p.org_uuid,
                "email": p.email or None,
                "activeSessions": len(active),
                "archivedSessions": len(all_s) - len(active),
                "launcher": p.launcher,
            })
        for cp in cli_only:
            out.append({
                "name": cp.name,
                "hasDesktop": False,
                "hasCli": True,
                "deskDir": None,
                "cliDir": str(cp.cli_dir),
                "accountUuid": cp.account_uuid,
                "organizationUuid": cp.org_uuid,
                "email": cp.email or None,
                "activeSessions": None,
                "archivedSessions": None,
                "launcher": cp.launcher,
            })
        print(json.dumps(out, indent=2))
        return 0

    render_profiles_table(profiles)
    return 0


def cmd_list(args: argparse.Namespace, profiles: Sequence[DeskProfile]) -> int:
    all_profiles = discover_all_profiles(profiles)
    source = getattr(args, "source", None)
    if getattr(args, "cli", False):
        source = "cli"
    elif not source:
        source = "desktop"

    prof_handle: Optional[ProfileHandle] = None
    if args.profile:
        prof_handle = resolve_any_profile(args.profile, profiles, all_profiles)
        # If the user explicitly passed a CLI-only profile without --source, list its CLI sessions!
        if prof_handle.is_cli_only and source == "desktop":
            source = "cli"

    if source == "cli":
        cli_sessions = discover_cli_sessions(profiles, profile_filter=prof_handle, quick=True)
        if getattr(args, "unlinked", False):
            cli_sessions = [s for s in cli_sessions if not s.desktop_profiles]
        if args.search:
            cli_sessions = match_cli_sessions(cli_sessions, args.search)
        if args.repo:
            rq = args.repo.lower()
            cli_sessions = [s for s in cli_sessions if rq in s.repo_name.lower() or rq in s.cwd.lower() or rq in s.slug.lower()]
        total = len(cli_sessions)
        if args.limit and args.limit > 0:
            cli_sessions = cli_sessions[: args.limit]

        if args.json:
            out = [
                {
                    "kind": "cli",
                    "profile": s.profile_name,
                    "cliProfiles": s.cli_profiles,
                    "cliSessionId": s.cli_session_id,
                    "title": s.title,
                    "cwd": s.cwd,
                    "slug": s.slug,
                    "gitBranch": s.git_branch or None,
                    "lastActivityAt": s.last_activity_at,
                    "model": s.model,
                    "completedTurns": s.completed_turns,
                    "sizeBytes": s.size_bytes,
                    "hasSubagents": bool(s.subagent_dir),
                    "desktopProfiles": s.desktop_profiles,
                    "transcriptPath": str(s.jsonl_path),
                }
                for s in cli_sessions
            ]
            print(json.dumps(out, indent=2))
            return 0

        scope = prof_handle.label() if prof_handle else "all CLI profiles"
        show_prof = prof_handle is None and len({s.profile_name for s in cli_sessions}) > 1
        print(f"{ST.bold(f'Claude Code CLI sessions — {scope}')} {ST.dim(f'(showing {len(cli_sessions)} of {total})')}")
        render_cli_sessions_table(cli_sessions, show_profile=show_prof)
        return 0

    # Desktop (or 'all': Desktop + unlinked CLI)
    if prof_handle:
        if not prof_handle.desk:
            raise SystemExit(f"error: profile '{prof_handle.name}' is CLI-only (pass --cli to list its CLI sessions).")
        target_profiles = [prof_handle.desk]
        show_prof = False
    else:
        target_profiles = [p for p in profiles if p.account_uuid]
        show_prof = len(target_profiles) > 1

    sessions: List[DeskSession] = []
    for p in target_profiles:
        sessions.extend(load_sessions(p, include_archived=args.all))
    sessions.sort(key=lambda s: s.last_activity_at, reverse=True)

    if args.search:
        sessions = match_sessions(sessions, args.search)
    if args.repo:
        rq = args.repo.lower()
        sessions = [s for s in sessions if rq in s.repo_name.lower() or rq in s.cwd.lower()]

    if source == "all":
        cli_only_sessions = [
            s for s in discover_cli_sessions(profiles, profile_filter=prof_handle, quick=True)
            if not s.desktop_profiles
        ]
        if args.search:
            cli_only_sessions = match_cli_sessions(cli_only_sessions, args.search)
        if args.repo:
            rq = args.repo.lower()
            cli_only_sessions = [s for s in cli_only_sessions if rq in s.repo_name.lower() or rq in s.cwd.lower() or rq in s.slug.lower()]

        if args.json:
            out_all: List[Dict[str, Any]] = []
            for s in sessions:
                out_all.append({
                    "kind": "desktop",
                    "profile": s.profile.name,
                    "sessionId": s.session_id,
                    "cliSessionId": s.cli_session_id,
                    "title": s.title,
                    "cwd": s.cwd,
                    "isArchived": s.is_archived,
                    "lastActivityAt": s.last_activity_at,
                    "model": s.model,
                    "completedTurns": s.completed_turns,
                })
            for cs in cli_only_sessions:
                out_all.append({
                    "kind": "cli",
                    "profile": cs.profile_name,
                    "cliProfiles": cs.cli_profiles,
                    "sessionId": None,
                    "cliSessionId": cs.cli_session_id,
                    "title": cs.title,
                    "cwd": cs.cwd,
                    "isArchived": False,
                    "lastActivityAt": cs.last_activity_at,
                    "model": cs.model,
                    "completedTurns": cs.completed_turns,
                    "desktopProfiles": [],
                })
            out_all.sort(key=lambda x: x["lastActivityAt"], reverse=True)
            if args.limit and args.limit > 0:
                out_all = out_all[: args.limit]
            print(json.dumps(out_all, indent=2))
            return 0

        lim = args.limit if (args.limit and args.limit > 0) else None
        d_shown = sessions[:lim] if lim else sessions
        c_shown = cli_only_sessions[:lim] if lim else cli_only_sessions
        scope = target_profiles[0].label() if len(target_profiles) == 1 else "all profiles"
        print(f"{ST.bold(f'Claude Desktop Code sessions — {scope}')} {ST.dim(f'(showing {len(d_shown)} of {len(sessions)})')}")
        render_sessions_table(d_shown, show_profile=show_prof)
        print()
        print(f"{ST.bold(f'Unlinked Claude Code CLI sessions — {scope}')} {ST.dim(f'(showing {len(c_shown)} of {len(cli_only_sessions)})')}")
        render_cli_sessions_table(c_shown, show_profile=len({s.profile_name for s in c_shown}) > 1)
        return 0

    total = len(sessions)
    if args.limit and args.limit > 0:
        sessions = sessions[: args.limit]

    if args.json:
        out = [
            {
                "profile": s.profile.name,
                "sessionId": s.session_id,
                "cliSessionId": s.cli_session_id,
                "title": s.title,
                "cwd": s.cwd,
                "isArchived": s.is_archived,
                "lastActivityAt": s.last_activity_at,
                "model": s.model,
                "completedTurns": s.completed_turns,
            }
            for s in sessions
        ]
        print(json.dumps(out, indent=2))
        return 0

    scope = target_profiles[0].label() if len(target_profiles) == 1 else "all profiles"
    print(f"{ST.bold(f'Claude Desktop Code sessions — {scope}')} {ST.dim(f'(showing {len(sessions)} of {total})')}")
    render_sessions_table(sessions, show_profile=show_prof)
    return 0


def _show_cli_session(cs: CliSession, all_profiles: Sequence[ProfileHandle], as_json: bool) -> int:
    # Full parse for exact turn count / model / branch
    full = _parse_cli_session_meta(
        cs.jsonl_path,
        profile_name=cs.profile_name,
        cli_dir=cs.cli_dir,
        cli_profiles=cs.cli_profiles,
        quick=False,
    )
    full.desktop_profiles = list(cs.desktop_profiles)
    full.desktop_session_ids = dict(cs.desktop_session_ids)
    pids = find_running_cli_pids(full.cli_session_id)
    handle = next((h for h in all_profiles if h.name == full.profile_name), None)
    resume_cmd = ""
    if handle:
        resume_cmd, _, _ = _format_cli_resume_command(full.cli_session_id, full.cwd, handle, detect_os_name())

    if as_json:
        print(json.dumps({
            "kind": "cli",
            "profile": full.profile_name,
            "cliProfiles": full.cli_profiles,
            "cliSessionId": full.cli_session_id,
            "title": full.title,
            "cwd": full.cwd,
            "originCwd": full.origin_cwd,
            "slug": full.slug,
            "gitBranch": full.git_branch or None,
            "model": full.model,
            "completedTurns": full.completed_turns,
            "lastActivityAt": full.last_activity_at,
            "transcriptPath": str(full.jsonl_path),
            "subagentDir": str(full.subagent_dir) if full.subagent_dir else None,
            "sizeBytes": full.size_bytes,
            "desktopProfiles": full.desktop_profiles,
            "runningPids": pids,
            "resumeCommand": resume_cmd or None,
        }, indent=2))
        return 0

    print(f"{ST.bold(full.title)}  {ST.green('[CLI]')}")
    profs_str = ", ".join(full.cli_profiles) if len(full.cli_profiles) > 1 else full.profile_name
    print(f"  Profile(s)  : {ST.cyan(profs_str)}")
    print(f"  CLI ID      : {full.cli_session_id}")
    print(f"  Repo / CWD  : {short_path(full.cwd) if full.cwd else '-'}")
    if full.git_branch:
        print(f"  Branch      : {full.git_branch}")
    print(f"  Updated     : {human_age(full.last_activity_at)}  (turns: {full.completed_turns}, model: {full.model or '-'})")
    extra = " + subagents" if full.subagent_dir else ""
    print(f"  Transcript  : {short_path(str(full.jsonl_path))} ({human_bytes(full.size_bytes)}{extra})")
    if full.desktop_profiles:
        links = ", ".join(f"{pn} ({full.desktop_session_ids.get(pn, '')[:14]})" for pn in full.desktop_profiles)
        print(f"  Desktop     : linked in {links}")
    else:
        print(f"  Desktop     : {ST.dim('not in Desktop')}  (import with: claudiply import-cli {full.cli_session_id[:8]})")
    if pids:
        print(f"  Status      : {ST.yellow(f'RUNNING PID ' + ', '.join(str(p) for p in pids))}")
    if resume_cmd:
        print(f"  CLI Resume  : {resume_cmd}")
    return 0


def cmd_show(args: argparse.Namespace, profiles: Sequence[DeskProfile]) -> int:
    all_profiles = discover_all_profiles(profiles)
    force_cli = bool(getattr(args, "cli", False))
    from_handle: Optional[ProfileHandle] = (
        resolve_any_profile(args.from_profile, profiles, all_profiles) if args.from_profile else None
    )

    if not force_cli and (from_handle is None or from_handle.desk is not None):
        search_profiles = [from_handle.desk] if (from_handle and from_handle.desk) else [p for p in profiles if p.account_uuid]
        all_s: List[DeskSession] = []
        for p in search_profiles:
            all_s.extend(load_sessions(p, include_archived=True))
        matches = match_sessions(all_s, args.session)
        if len(matches) == 1:
            s = matches[0]
            transcript = find_cli_transcript(s.profile.projects_dir, s.cli_session_id)
            wt_leases = find_worktree_leases(s.profile, s.session_id)
            pids = find_running_pids(s)
            handle = next((h for h in all_profiles if h.name == s.profile.name), None)
            resume_cmd = ""
            if handle and s.cli_session_id and transcript:
                resume_cmd, _, _ = _format_cli_resume_command(s.cli_session_id, s.cwd, handle, detect_os_name())

            if args.json:
                print(json.dumps({
                    "kind": "desktop",
                    "profile": s.profile.name,
                    "sessionId": s.session_id,
                    "cliSessionId": s.cli_session_id,
                    "title": s.title,
                    "cwd": s.cwd,
                    "model": s.model,
                    "completedTurns": s.completed_turns,
                    "isArchived": s.is_archived,
                    "lastActivityAt": s.last_activity_at,
                    "metadataPath": str(s.json_path),
                    "transcriptPath": str(transcript[1]) if transcript else None,
                    "hasSideNotes": s.has_side_notes,
                    "worktreeLeases": list(wt_leases.keys()),
                    "runningPids": pids,
                    "resumeCommand": resume_cmd or None,
                }, indent=2))
                return 0

            print(f"{ST.bold(s.title)}")
            print(f"  Profile     : {ST.cyan(s.profile.label())}")
            print(f"  Desktop ID  : {s.session_id}")
            print(f"  CLI ID      : {s.cli_session_id or '(none)'}")
            print(f"  Repo / CWD  : {short_path(s.cwd) if s.cwd else '-'}")
            print(f"  Updated     : {human_age(s.last_activity_at)}  (turns: {s.completed_turns}, model: {s.model or '-'})")
            pid_badge = ST.yellow(f"  [RUNNING PID {', '.join(str(p) for p in pids)}]") if pids else ""
            print(f"  Status      : {'archived' if s.is_archived else 'active'}{pid_badge}")
            print(f"  Metadata    : {short_path(str(s.json_path))}")
            if transcript:
                _, tpath, sub = transcript
                extra = " + subagents" if sub else ""
                print(f"  Transcript  : {short_path(str(tpath))} ({human_bytes(tpath.stat().st_size)}{extra})")
            else:
                print(f"  Transcript  : {ST.yellow('not found locally')}")
            if s.has_side_notes:
                print(f"  Side notes  : {short_path(str(s.profile.side_notes_dir / s.session_id))}")
            if wt_leases:
                print(f"  Worktree(s) : {', '.join(wt_leases.keys())}")
            if resume_cmd:
                print(f"  CLI Resume  : {resume_cmd}")
            return 0
        if len(matches) > 1:
            print(ST.yellow(f"Multiple Desktop sessions matched '{args.session}':"))
            render_sessions_table(matches[:15], show_profile=True)
            raise SystemExit("Pass a more specific ID prefix or --from <profile>.")

    # Fallback (or explicit --cli / CLI-only profile): search CLI .jsonl sessions
    cli_pool = discover_cli_sessions(profiles, profile_filter=from_handle, quick=True)
    cli_matches = match_cli_sessions(cli_pool, args.session)
    if not cli_matches:
        raise SystemExit(f"error: no Desktop or CLI session matched '{args.session}'.")
    if len(cli_matches) > 1:
        print(ST.yellow(f"Multiple CLI sessions matched '{args.session}':"))
        render_cli_sessions_table(cli_matches[:15], show_profile=True)
        raise SystemExit("Pass a more specific CLI session ID prefix or --from <profile>.")
    return _show_cli_session(cli_matches[0], all_profiles, as_json=args.json)


def cmd_transfer(mode: str, args: argparse.Namespace, profiles: Sequence[DeskProfile]) -> int:
    """Universal session move/copy supporting Desktop<->Desktop, CLI->Desktop, Desktop->CLI, and CLI<->CLI."""
    is_tty = sys.stdin.isatty() and sys.stdout.isatty()
    all_profiles = discover_all_profiles(profiles)
    if not all_profiles:
        raise SystemExit("error: no Claude Desktop or CLI profiles found. Run 'claudiply profiles' to inspect.")

    from_cli_flag = bool(getattr(args, "cli", False))
    to_cli_flag = bool(getattr(args, "to_cli", False))

    src_handle: Optional[ProfileHandle] = (
        resolve_any_profile(args.from_profile, profiles, all_profiles) if args.from_profile else None
    )
    dst_handle: Optional[ProfileHandle] = (
        resolve_any_profile(args.to_profile, profiles, all_profiles) if args.to_profile else None
    )

    # Determine source kind ("desktop" vs "cli")
    src_kind: Optional[str] = None
    if from_cli_flag or (src_handle is not None and src_handle.is_cli_only):
        src_kind = "cli"

    selected_desk: List[DeskSession] = []
    selected_cli: List[CliSession] = []

    if args.session:
        # Try Desktop first unless --cli or CLI-only --from was given
        if src_kind != "cli":
            search_desk = [src_handle.desk] if (src_handle and src_handle.desk) else [p for p in profiles if p.account_uuid]
            desk_pool: List[DeskSession] = []
            for p in search_desk:
                desk_pool.extend(load_sessions(p, include_archived=True))
            d_matches = match_sessions(desk_pool, args.session)
            if d_matches:
                src_kind = "desktop"
                if len(d_matches) == 1:
                    selected_desk = d_matches
                    src_handle = next((h for h in all_profiles if h.name == d_matches[0].profile.name), None)
                elif is_tty:
                    if not src_handle:
                        uniq = {m.profile.name: m.profile for m in d_matches}
                        if len(uniq) == 1:
                            p0 = next(iter(uniq.values()))
                        else:
                            p0 = prompt_profile("Matches span multiple profiles — choose source profile", list(uniq.values()))
                        src_handle = next((h for h in all_profiles if h.name == p0.name), None)
                    assert src_handle is not None and src_handle.desk is not None
                    selected_desk = prompt_sessions(src_handle.desk, initial_filter=args.session, include_archived=args.all)
                else:
                    print(f"error: '{args.session}' matched {len(d_matches)} Desktop sessions; be more specific or pass --from:", file=sys.stderr)
                    render_sessions_table(d_matches[:15], show_profile=True)
                    return 1

        # Fallback to CLI sessions if no Desktop match (or --cli was specified)
        if src_kind is None or src_kind == "cli":
            cli_pool = discover_cli_sessions(profiles, profile_filter=src_handle, quick=True)
            c_matches = match_cli_sessions(cli_pool, args.session)
            if not c_matches:
                raise SystemExit(f"error: no Desktop or CLI session matched '{args.session}'.")
            src_kind = "cli"
            if len(c_matches) == 1:
                selected_cli = c_matches
                if not src_handle:
                    src_handle = next((h for h in all_profiles if h.name == c_matches[0].profile_name), None)
            elif is_tty:
                selected_cli = prompt_cli_sessions(c_matches, f"CLI sessions matching '{args.session}'", initial_filter=args.session)
                if not src_handle and selected_cli:
                    src_handle = next((h for h in all_profiles if h.name == selected_cli[0].profile_name), None)
            else:
                print(f"error: '{args.session}' matched {len(c_matches)} CLI sessions; be more specific or pass --from:", file=sys.stderr)
                render_cli_sessions_table(c_matches[:15], show_profile=True)
                return 1
    else:
        if not is_tty:
            raise SystemExit("error: specify <session> and <to-profile> when running non-interactively.")
        if not src_handle:
            src_handle = prompt_any_profile("Source profile (where the session lives now)", all_profiles)
        if src_kind is None:
            if src_handle.has_desktop and src_handle.projects_dir.is_dir():
                try:
                    k_in = input("\nSource type: [1] Desktop Code sessions (default)  [2] Claude Code CLI sessions: ").strip().lower()
                except (EOFError, KeyboardInterrupt):
                    print()
                    return 130
                src_kind = "cli" if k_in in ("2", "cli", "c") else "desktop"
            elif src_handle.has_desktop:
                src_kind = "desktop"
            else:
                src_kind = "cli"

        if src_kind == "desktop":
            assert src_handle.desk is not None
            selected_desk = prompt_sessions(src_handle.desk, include_archived=args.all)
        else:
            cli_pool = discover_cli_sessions(profiles, profile_filter=src_handle, quick=True)
            if not cli_pool:
                raise SystemExit(f"error: no CLI sessions found in '{src_handle.name}'.")
            selected_cli = prompt_cli_sessions(cli_pool, f"CLI sessions in {ST.cyan(src_handle.label())}")

    assert src_handle is not None and src_kind is not None

    if not dst_handle:
        if not is_tty:
            raise SystemExit("error: specify <to-profile> when running non-interactively.")
        # Allow selecting the same profile when converting CLI <-> Desktop or when copying
        excl = src_handle.name if (mode == "move" and src_kind == "desktop" and not to_cli_flag) else None
        # Only exclude same profile if we're guaranteed same-kind move; if user picks same profile in Desktop->CLI or CLI->Desktop that's valid!
        if mode == "move" and src_kind == "desktop" and len([h for h in all_profiles if h.name != src_handle.name]) > 0 and not to_cli_flag:
            excl = None  # allow same profile if user wants Desktop -> CLI demotion, or validate below
        dst_handle = prompt_any_profile(
            f"Destination profile ({mode} into)",
            all_profiles,
            exclude=excl,
        )

    # Determine destination kind ("desktop" vs "cli")
    if to_cli_flag or dst_handle.is_cli_only or not dst_handle.has_desktop:
        dst_kind = "cli"
    elif src_kind == "desktop" and dst_handle.name == src_handle.name and mode == "move":
        # Moving Desktop -> same profile only makes sense if demoting to CLI-only
        if is_tty:
            if confirm(f"'{dst_handle.name}' is the same profile. Remove Desktop wrapper and keep as CLI-only?"):
                dst_kind = "cli"
            else:
                raise SystemExit(f"error: source and destination profile are both '{src_handle.name}'.")
        else:
            raise SystemExit(f"error: source and destination profile are both '{src_handle.name}' (pass --to-cli to demote to CLI-only).")
    else:
        dst_kind = "desktop"

    # Dispatch across all 4 combinations!
    # 1. Desktop -> Desktop
    if src_kind == "desktop" and dst_kind == "desktop":
        assert dst_handle.desk is not None
        if mode == "move" and src_handle.name == dst_handle.name:
            raise SystemExit(f"error: source and destination profile are both '{src_handle.name}'.")
        if getattr(args, "with_children", False) and src_handle.desk:
            all_src = load_sessions(src_handle.desk, include_archived=True)
            selected_desk = collect_subtree(all_src, [s.session_id for s in selected_desk])
        plans = [build_plan(mode, s, dst_handle.desk) for s in selected_desk]
        id_map = {p.session.session_id: p.new_session_id for p in plans} if (mode == "copy" and len(plans) > 1) else None
        print_plan(plans)
        if id_map:
            print(f"\n  {ST.dim('Tree copy: internal parent-child & peer session IDs will be remapped to the cloned IDs.')}")
        if args.dry_run:
            print(f"\n{ST.dim('[dry-run] No changes made.')}")
            return 0
        if not args.yes:
            if not is_tty:
                raise SystemExit("error: pass --yes to confirm in non-interactive mode (or --dry-run to preview).")
            if not confirm(f"Proceed with {mode}?"):
                print("Cancelled.")
                return 0
        for plan in plans:
            execute_plan(plan, force=args.force, id_map=id_map)
        verb_past = "Moved" if mode == "move" else "Copied"
        plural = "session" if len(plans) == 1 else "sessions"
        print(f"\n{ST.green(f'Done! {verb_past} {len(plans)} {plural} -> {dst_handle.desk.label()}.')}")
        reopen_hint = (
            f"Press Cmd+R (macOS) / Ctrl+R or reopen Claude Desktop ({dst_handle.desk.launcher or dst_handle.name})"
            if detect_os_name() == "macos"
            else f"Reload (Ctrl+R) or reopen Claude Desktop ({dst_handle.desk.launcher or dst_handle.name})"
        )
        print(ST.dim(f"Next: {reopen_hint} to see the updated Code sidebar."))
        return 0

    # 2. CLI -> Desktop
    if src_kind == "cli" and dst_kind == "desktop":
        assert dst_handle.desk is not None
        c2d_plans = [build_cli_to_desk_plan(mode, s, src_handle, dst_handle.desk) for s in selected_cli]
        print_cli_to_desk_plan(c2d_plans)
        if args.dry_run:
            print(f"\n{ST.dim('[dry-run] No changes made.')}")
            return 0
        if not args.yes:
            if not is_tty:
                raise SystemExit("error: pass --yes to confirm in non-interactive mode (or --dry-run to preview).")
            if not confirm(f"Proceed with {mode}?"):
                print("Cancelled.")
                return 0
        for plan in c2d_plans:
            execute_cli_to_desk_plan(plan, force=args.force)
        verb_past = "Moved" if mode == "move" else "Copied"
        plural = "session" if len(c2d_plans) == 1 else "sessions"
        print(f"\n{ST.green(f'Done! {verb_past} {len(c2d_plans)} CLI {plural} -> {dst_handle.desk.label()} (Desktop).')}")
        reopen_hint = (
            f"Press Cmd+R (macOS) / Ctrl+R or reopen Claude Desktop ({dst_handle.desk.launcher or dst_handle.name})"
            if detect_os_name() == "macos"
            else f"Reload (Ctrl+R) or reopen Claude Desktop ({dst_handle.desk.launcher or dst_handle.name})"
        )
        print(ST.dim(f"Next: {reopen_hint} to see the session in the Code sidebar."))
        return 0

    # 3. Desktop -> CLI
    if src_kind == "desktop" and dst_kind == "cli":
        if getattr(args, "with_children", False) and src_handle.desk:
            all_src = load_sessions(src_handle.desk, include_archived=True)
            selected_desk = collect_subtree(all_src, [s.session_id for s in selected_desk])
        d2c_plans = [build_desk_to_cli_plan(mode, s, dst_handle) for s in selected_desk]
        print_desk_to_cli_plan(d2c_plans)
        if args.dry_run:
            print(f"\n{ST.dim('[dry-run] No changes made.')}")
            return 0
        if not args.yes:
            if not is_tty:
                raise SystemExit("error: pass --yes to confirm in non-interactive mode (or --dry-run to preview).")
            if not confirm(f"Proceed with {mode}?"):
                print("Cancelled.")
                return 0
        for plan in d2c_plans:
            execute_desk_to_cli_plan(plan, force=args.force)
        verb_past = "Moved" if mode == "move" else "Copied"
        plural = "session" if len(d2c_plans) == 1 else "sessions"
        print(f"\n{ST.green(f'Done! {verb_past} {len(d2c_plans)} Desktop {plural} -> {dst_handle.label()} (CLI).')}")
        if len(d2c_plans) == 1:
            cmd_str, _, _ = _format_cli_resume_command(
                d2c_plans[0].new_cli_session_id, d2c_plans[0].session.cwd, dst_handle, detect_os_name()
            )
            print(ST.dim(f"Next: {cmd_str}"))
        return 0

    # 4. CLI -> CLI
    c2c_plans = [build_cli_to_cli_plan(mode, s, src_handle, dst_handle) for s in selected_cli]
    print_cli_to_cli_plan(c2c_plans)
    if args.dry_run:
        print(f"\n{ST.dim('[dry-run] No changes made.')}")
        return 0
    if mode == "move" and all(p.shared_projects_dir for p in c2c_plans):
        return 0
    if not args.yes:
        if not is_tty:
            raise SystemExit("error: pass --yes to confirm in non-interactive mode (or --dry-run to preview).")
        if not confirm(f"Proceed with {mode}?"):
            print("Cancelled.")
            return 0
    for plan in c2c_plans:
        execute_cli_to_cli_plan(plan, force=args.force)
    verb_past = "Moved" if mode == "move" else "Copied"
    plural = "session" if len(c2c_plans) == 1 else "sessions"
    print(f"\n{ST.green(f'Done! {verb_past} {len(c2c_plans)} CLI {plural} -> {dst_handle.label()} (CLI).')}")
    if len(c2c_plans) == 1:
        cmd_str, _, _ = _format_cli_resume_command(
            c2c_plans[0].new_cli_session_id, c2c_plans[0].session.cwd, dst_handle, detect_os_name()
        )
        print(ST.dim(f"Next: {cmd_str}"))
    return 0


def cmd_import_cli(args: argparse.Namespace, profiles: Sequence[DeskProfile]) -> int:
    """Promote/import Claude Code CLI session(s) (.jsonl) into a Claude Desktop Code sidebar."""
    is_tty = sys.stdin.isatty() and sys.stdout.isatty()
    all_profiles = discover_all_profiles(profiles)
    signed_in_desk = [p for p in profiles if p.account_uuid]
    if not signed_in_desk:
        raise SystemExit(
            "error: no signed-in Claude Desktop profiles found.\n"
            "Launch Claude Desktop once and sign in, or run 'claudiply new-profile'."
        )

    src_handle: Optional[ProfileHandle] = (
        resolve_any_profile(args.from_profile, profiles, all_profiles) if args.from_profile else None
    )
    dst_desk: Optional[DeskProfile] = (
        resolve_profile(args.to_profile, profiles) if args.to_profile else None
    )

    cli_pool = discover_cli_sessions(profiles, profile_filter=src_handle, quick=True)
    if not cli_pool:
        scope = src_handle.name if src_handle else "any profile"
        raise SystemExit(f"error: no Claude Code CLI (.jsonl) sessions found in {scope}.")

    selected: List[CliSession] = []
    if args.session:
        matches = match_cli_sessions(cli_pool, args.session)
        if not matches:
            raise SystemExit(f"error: no CLI session matched '{args.session}'.")
        if len(matches) == 1:
            selected = matches
        elif is_tty:
            selected = prompt_cli_sessions(
                matches,
                f"CLI sessions matching '{args.session}'",
                initial_filter=args.session,
                unlinked_only=args.unlinked,
                target_desk_name=dst_desk.name if dst_desk else None,
            )
        else:
            print(f"error: '{args.session}' matched {len(matches)} CLI sessions; be more specific or pass --from:", file=sys.stderr)
            render_cli_sessions_table(matches[:15], show_profile=True)
            return 1
    else:
        if not is_tty:
            raise SystemExit("error: specify <session> when running non-interactively.")
        selected = prompt_cli_sessions(
            cli_pool,
            f"Choose CLI session(s) to import into Claude Desktop",
            unlinked_only=args.unlinked,
            target_desk_name=dst_desk.name if dst_desk else None,
        )

    if not src_handle:
        src_handle = next((h for h in all_profiles if h.name == selected[0].profile_name), None)
        if not src_handle:
            src_handle = ProfileHandle(
                name=selected[0].profile_name,
                cli_dir=selected[0].cli_dir,
                projects_dir=selected[0].cli_dir / "projects",
                account_uuid=None,
                org_uuid=None,
                email="",
                cli_launcher=_detect_cli_launcher(selected[0].profile_name),
                desk=None,
            )

    if not dst_desk:
        # Prefer matching Desktop profile if only 1 exists; else prompt in TTY
        same_desk = next((p for p in signed_in_desk if p.name == src_handle.name), None)
        if len(signed_in_desk) == 1:
            dst_desk = signed_in_desk[0]
        elif not is_tty:
            if same_desk:
                dst_desk = same_desk
            else:
                raise SystemExit("error: multiple Desktop profiles exist — specify <to-profile>.")
        else:
            dst_desk = prompt_profile("Target Claude Desktop profile (import into)", profiles)

    if args.copy and args.move:
        raise SystemExit("error: --copy and --move cannot be used together.")
    plan_mode = "copy" if args.copy else ("move" if args.move else "link")
    title_ov = args.title if (args.title and len(selected) == 1) else None
    plans = [build_cli_to_desk_plan(plan_mode, s, src_handle, dst_desk, title_override=title_ov) for s in selected]
    print_cli_to_desk_plan(plans)

    if args.dry_run:
        print(f"\n{ST.dim('[dry-run] No changes made.')}")
        return 0
    if not args.yes:
        if not is_tty:
            raise SystemExit("error: pass --yes to confirm in non-interactive mode (or --dry-run to preview).")
        if not confirm(f"Import {len(plans)} CLI session(s) into {dst_desk.name} Desktop?"):
            print("Cancelled.")
            return 0

    for plan in plans:
        execute_cli_to_desk_plan(plan, force=args.force)

    plural = "session" if len(plans) == 1 else "sessions"
    print(f"\n{ST.green(f'Done! Imported {len(plans)} CLI {plural} into {dst_desk.label()}.')}")
    reopen_hint = (
        f"Press Cmd+R (macOS) / Ctrl+R or reopen Claude Desktop ({dst_desk.launcher or dst_desk.name})"
        if detect_os_name() == "macos"
        else f"Reload (Ctrl+R) or reopen Claude Desktop ({dst_desk.launcher or dst_desk.name})"
    )
    print(ST.dim(f"Next: {reopen_hint} to see the session in the Code sidebar."))
    return 0


def cmd_resume(args: argparse.Namespace, profiles: Sequence[DeskProfile]) -> int:
    """Resume any Claude Desktop Code or CLI session directly in Claude Code CLI."""
    is_tty = sys.stdin.isatty() and sys.stdout.isatty()
    all_profiles = discover_all_profiles(profiles)
    if not all_profiles:
        raise SystemExit("error: no Claude profiles found.")

    from_handle: Optional[ProfileHandle] = (
        resolve_any_profile(args.from_profile, profiles, all_profiles) if args.from_profile else None
    )
    as_handle: Optional[ProfileHandle] = (
        resolve_any_profile(args.as_profile, profiles, all_profiles) if args.as_profile else None
    )

    picked_desk: Optional[DeskSession] = None
    picked_cli: Optional[CliSession] = None
    src_handle: Optional[ProfileHandle] = from_handle

    if args.session:
        if not args.cli and (from_handle is None or from_handle.desk is not None):
            search_desk = [from_handle.desk] if (from_handle and from_handle.desk) else [p for p in profiles if p.account_uuid]
            dpool: List[DeskSession] = []
            for p in search_desk:
                dpool.extend(load_sessions(p, include_archived=True))
            dm = match_sessions(dpool, args.session)
            # If --as is explicitly given and all matches are synced copies of the exact same CLI session, pick the first
            if (
                len(dm) > 1
                and as_handle is not None
                and all(x.cli_session_id for x in dm)
                and len({(x.cli_session_id, os.path.realpath(x.profile.projects_dir)) for x in dm}) == 1
            ):
                dm = [dm[0]]
            if len(dm) == 1:
                picked_desk = dm[0]
                src_handle = next((h for h in all_profiles if h.name == picked_desk.profile.name), src_handle)
            elif len(dm) > 1:
                if is_tty:
                    p0 = dm[0].profile if len({x.profile.name for x in dm}) == 1 else prompt_profile("Multiple profiles matched — choose profile", list({x.profile.name: x.profile for x in dm}.values()))
                    res_list = prompt_sessions(p0, initial_filter=args.session, include_archived=True)
                    picked_desk = res_list[0]
                    src_handle = next((h for h in all_profiles if h.name == picked_desk.profile.name), src_handle)
                else:
                    print(f"error: '{args.session}' matched {len(dm)} Desktop sessions; pass a more specific ID or --from:", file=sys.stderr)
                    render_sessions_table(dm[:15], show_profile=True)
                    return 1

        if picked_desk is None:
            cpool = discover_cli_sessions(profiles, profile_filter=from_handle, quick=True)
            cm = match_cli_sessions(cpool, args.session)
            if not cm:
                raise SystemExit(f"error: no Desktop or CLI session matched '{args.session}'.")
            if len(cm) == 1:
                picked_cli = cm[0]
            elif is_tty:
                picked_cli = prompt_cli_sessions(cm, f"CLI sessions matching '{args.session}'", initial_filter=args.session, single=True)[0]
            else:
                print(f"error: '{args.session}' matched {len(cm)} CLI sessions; pass a more specific ID or --from:", file=sys.stderr)
                render_cli_sessions_table(cm[:15], show_profile=True)
                return 1
            if not src_handle:
                src_handle = next((h for h in all_profiles if h.name == picked_cli.profile_name), None)
    else:
        if not is_tty:
            raise SystemExit("error: specify <session> when running non-interactively.")
        if not src_handle:
            src_handle = prompt_any_profile("Which profile has the session you want to resume?", all_profiles)
        if not args.cli and src_handle.has_desktop:
            try:
                k_in = input("\nSession source: [1] Desktop Code sessions (default)  [2] Claude Code CLI sessions: ").strip().lower()
            except (EOFError, KeyboardInterrupt):
                print()
                return 130
            use_cli = k_in in ("2", "cli", "c")
        else:
            use_cli = True

        if not use_cli and src_handle.desk:
            picked_desk = prompt_sessions(src_handle.desk, include_archived=False)[0]
        else:
            cpool = discover_cli_sessions(profiles, profile_filter=src_handle, quick=True)
            if not cpool:
                raise SystemExit(f"error: no CLI sessions found in '{src_handle.name}'.")
            picked_cli = prompt_cli_sessions(cpool, f"CLI sessions in {ST.cyan(src_handle.label())}", single=True)[0]

    assert src_handle is not None
    if picked_desk is not None:
        title = picked_desk.title
        cli_sid = picked_desk.cli_session_id
        cwd = picked_desk.cwd
        transcript = find_cli_transcript(picked_desk.profile.projects_dir, cli_sid)
        if not cli_sid or not transcript:
            raise SystemExit(
                f"error: Desktop session '{title}' ({picked_desk.session_id}) has no local CLI transcript to resume."
            )
        slug, src_jsonl, src_sub = transcript
        src_kind = "desktop"
    else:
        assert picked_cli is not None
        title = picked_cli.title
        cli_sid = picked_cli.cli_session_id
        cwd = picked_cli.cwd
        slug, src_jsonl, src_sub = picked_cli.slug, picked_cli.jsonl_path, picked_cli.subagent_dir
        src_kind = "cli"

    # Optional interactive target profile switch
    if as_handle is None and is_tty and not args.session and len(all_profiles) > 1:
        try:
            as_in = input(f"\nRun Claude Code CLI as profile [Enter={src_handle.name}]: ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            return 130
        if as_in:
            as_handle = resolve_any_profile(as_in, profiles, all_profiles)

    target = as_handle or src_handle
    shared_pdir = (
        src_handle.projects_dir.exists()
        and target.projects_dir.exists()
        and os.path.realpath(src_handle.projects_dir) == os.path.realpath(target.projects_dir)
    )
    transfer_mode = getattr(args, "transfer", None)

    if not shared_pdir:
        if not transfer_mode:
            if is_tty and not args.dry_run:
                print(
                    f"\n{ST.yellow('Note:')} '{target.name}' uses an isolated projects/ directory "
                    f"({short_path(str(target.projects_dir))})."
                )
                try:
                    t_in = input("Transfer transcript there before resuming? [c]opy (default) / [m]ove / [n]o: ").strip().lower()
                except (EOFError, KeyboardInterrupt):
                    print()
                    return 130
                if t_in in ("", "c", "copy"):
                    transfer_mode = "copy"
                elif t_in in ("m", "move"):
                    transfer_mode = "move"
                else:
                    print("Cancelled.")
                    return 0
            else:
                raise SystemExit(
                    f"error: target profile '{target.name}' has an isolated projects/ directory from '{src_handle.name}'.\n"
                    f"Re-run with --transfer copy (or --transfer move) to transfer the transcript first."
                )

    eff_cli_sid = cli_sid
    if not shared_pdir and transfer_mode:
        if src_kind == "desktop":
            assert picked_desk is not None
            d2c = build_desk_to_cli_plan(transfer_mode, picked_desk, target)
            print_desk_to_cli_plan([d2c])
            eff_cli_sid = d2c.new_cli_session_id
            if not args.dry_run:
                if not args.yes and is_tty and not confirm(f"Proceed with {transfer_mode} before resuming?"):
                    print("Cancelled.")
                    return 0
                execute_desk_to_cli_plan(d2c, force=args.force)
        else:
            assert picked_cli is not None
            c2c = build_cli_to_cli_plan(transfer_mode, picked_cli, src_handle, target)
            print_cli_to_cli_plan([c2c])
            eff_cli_sid = c2c.new_cli_session_id
            if not args.dry_run:
                if not args.yes and is_tty and not confirm(f"Proceed with {transfer_mode} before resuming?"):
                    print("Cancelled.")
                    return 0
                execute_cli_to_cli_plan(c2c, force=args.force)

    os_name = detect_os_name()
    cmd_str, argv, env_ov = _format_cli_resume_command(eff_cli_sid, cwd, target, os_name)
    pids = find_running_cli_pids(eff_cli_sid)

    print(f"\n{ST.bold('Resume in Claude Code CLI')}")
    print(f"  Session : {ST.bold(title)}  {ST.dim(eff_cli_sid)}")
    print(f"  Profile : {ST.cyan(target.label())}")
    print(f"  CWD     : {short_path(cwd) if cwd else ST.red('(unknown)')}")
    if cwd and not Path(cwd).is_dir():
        print(f"  {ST.red('WARNING : working directory does not exist on disk!')} (use 'claudiply relocate' to move it)")
    if pids:
        print(f"  {ST.yellow('WARNING : session appears active in running Claude PID(s): ' + ', '.join(str(p) for p in pids))}")
    print(f"  Command : {cmd_str}")

    if args.dry_run:
        print(f"\n{ST.dim('[dry-run] No process started.')}")
        return 0

    use_exec = bool(args.exec)
    tmux_sess = args.tmux

    # Interactive launch choice when invoked from wizard / without flags
    if not use_exec and tmux_sess is None and is_tty and not args.session:
        print("\nHow would you like to resume?")
        print(f"  {ST.bold('1')}. Print command only")
        print(f"  {ST.bold('2')}. Launch right here (--exec)")
        if os_name != "windows" and shutil.which("tmux"):
            print(f"  {ST.bold('3')}. Launch in tmux session")
        try:
            how = input("Choose [1]: ").strip().lower()
        except (EOFError, KeyboardInterrupt):
            print()
            return 130
        if how in ("2", "exec", "e"):
            use_exec = True
        elif how in ("3", "tmux", "t") and os_name != "windows":
            try:
                tn = input("tmux session name [claudiply-cli]: ").strip()
            except (EOFError, KeyboardInterrupt):
                print()
                return 130
            tmux_sess = tn or "claudiply-cli"

    if use_exec:
        if not cwd or not Path(cwd).is_dir():
            raise SystemExit(f"error: working directory does not exist: {cwd or '(unknown)'} (relocate it first with 'claudiply relocate').")
        claude_bin = shutil.which("claude")
        if not claude_bin:
            raise SystemExit("error: 'claude' executable not found on PATH.")
        if not args.yes and is_tty and not confirm(f"Resume '{title}' as {target.name} in this terminal?"):
            print("Cancelled.")
            return 0
        env = {**os.environ, **env_ov}
        return exec_replace(claude_bin, argv, env, cwd)

    if tmux_sess is not None:
        if os_name == "windows":
            raise SystemExit("error: --tmux is only supported on macOS and Linux.")
        tmux_bin = shutil.which("tmux")
        if not tmux_bin:
            raise SystemExit("error: 'tmux' is not installed or not on PATH.")
        if not cwd or not Path(cwd).is_dir():
            raise SystemExit(f"error: working directory does not exist: {cwd or '(unknown)'}.")
        sess_name = tmux_sess or "claudiply-cli"
        if not args.yes and is_tty and not confirm(f"Launch '{title}' in tmux session '{sess_name}'?"):
            print("Cancelled.")
            return 0
        has_sess = subprocess.run(
            [tmux_bin, "has-session", "-t", sess_name],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        ).returncode == 0
        win_name = re.sub(r"[^A-Za-z0-9_-]", "-", Path(cwd).name or eff_cli_sid[:8])[:20] or "claude"
        shell_cmd = (
            f"CLAUDE_CONFIG_DIR={shlex.quote(env_ov['CLAUDE_CONFIG_DIR'])} "
            f"{' '.join(shlex.quote(a) for a in argv)}"
        )
        if not has_sess:
            subprocess.run([tmux_bin, "new-session", "-d", "-s", sess_name, "-n", win_name, "-c", cwd, shell_cmd], check=True)
        else:
            subprocess.run([tmux_bin, "new-window", "-t", sess_name, "-n", win_name, "-c", cwd, shell_cmd], check=True)
        print(f"\n{ST.green(f'Started session in tmux session {sess_name!r} (window {win_name!r}).')}")
        print(ST.dim(f"Attach with: tmux attach -t {sess_name}"))
        return 0

    print(ST.dim("\nTip: re-run with --exec to launch directly, or --tmux [name] to open in tmux."))
    return 0


# ---------------------------------------------------------------------------
# Session working-directory relocation (claudiply relocate)
# ---------------------------------------------------------------------------

def encode_project_slug(path: str) -> str:
    """Encode a filesystem path into Claude Code's projects/<slug> folder name."""
    return re.sub(r"[^A-Za-z0-9-]", "-", path)


def _append_relocated_record(
    jsonl_path: Path,
    cli_session_id: str,
    new_cwd: str,
    old_cwd: str = "",
    rewrite_cwd: bool = False,
) -> None:
    """Append Claude Code's native `relocated` record (and optionally rewrite historical cwd fields)."""
    reloc_rec = json.dumps(
        {"type": "relocated", "sessionId": cli_session_id, "relocatedCwd": new_cwd},
        ensure_ascii=False,
    ) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=".tmp-", suffix=".jsonl", dir=str(jsonl_path.parent))
    try:
        with open(jsonl_path, encoding="utf-8", errors="replace") as fin, os.fdopen(
            fd, "w", encoding="utf-8"
        ) as fout:
            last_ended_nl = True
            for line in fin:
                last_ended_nl = line.endswith("\n")
                if rewrite_cwd and old_cwd and old_cwd in line:
                    stripped = line.strip()
                    if stripped.startswith("{"):
                        try:
                            rec = json.loads(stripped)
                            if isinstance(rec, dict) and rec.get("cwd") == old_cwd:
                                rec["cwd"] = new_cwd
                                fout.write(json.dumps(rec, ensure_ascii=False) + "\n")
                                last_ended_nl = True
                                continue
                        except Exception:
                            pass
                fout.write(line)
            if not last_ended_nl:
                fout.write("\n")
            fout.write(reloc_rec)
        try:
            os.chmod(tmp_name, 0o600)
        except OSError:
            pass
        os.replace(tmp_name, jsonl_path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


@dataclass
class RelocatePlan:
    title: str
    cli_session_id: str
    old_cwd: str
    new_cwd: str
    new_slug: str
    src_handle: ProfileHandle
    transcript: Optional[Tuple[str, Path, Optional[Path]]]
    dst_jsonl: Optional[Path]
    dst_sub: Optional[Path]
    will_move_transcript: bool
    affected_desk: List[DeskSession]
    running_pids: List[int]
    rewrite_cwd: bool


def build_relocate_plan(
    new_cwd: str,
    src_handle: ProfileHandle,
    profiles: Sequence[DeskProfile],
    desk_session: Optional[DeskSession] = None,
    cli_session: Optional[CliSession] = None,
    rewrite_cwd: bool = False,
    single_profile: bool = False,
) -> RelocatePlan:
    if desk_session is not None:
        title = desk_session.title
        cli_sid = desk_session.cli_session_id
        old_cwd = desk_session.cwd
        transcript = find_cli_transcript(desk_session.profile.projects_dir, cli_sid) if cli_sid else None
        pids = find_running_pids(desk_session)
    else:
        assert cli_session is not None
        title = cli_session.title
        cli_sid = cli_session.cli_session_id
        old_cwd = cli_session.cwd
        transcript = (cli_session.slug, cli_session.jsonl_path, cli_session.subagent_dir)
        pids = find_running_cli_pids(cli_sid)

    new_slug = encode_project_slug(new_cwd)
    affected_desk: List[DeskSession] = []
    if desk_session is not None and (single_profile or not cli_sid):
        affected_desk = [desk_session]
    elif cli_sid:
        src_proj_rp = os.path.realpath(src_handle.projects_dir) if src_handle.projects_dir.exists() else ""
        for dp in profiles:
            if not dp.account_uuid:
                continue
            if single_profile and desk_session and dp.name != desk_session.profile.name:
                continue
            if src_proj_rp and dp.projects_dir.exists() and os.path.realpath(dp.projects_dir) != src_proj_rp:
                continue
            for ds in load_sessions(dp, include_archived=True):
                if ds.cli_session_id == cli_sid:
                    affected_desk.append(ds)
        if desk_session and all(d.json_path != desk_session.json_path for d in affected_desk):
            affected_desk.insert(0, desk_session)

    dst_jsonl: Optional[Path] = None
    dst_sub: Optional[Path] = None
    will_move = False
    if transcript:
        _, src_jsonl, src_sub = transcript
        dst_proj_dir = src_jsonl.parent.parent / new_slug
        dst_jsonl = dst_proj_dir / src_jsonl.name
        dst_sub = (dst_proj_dir / src_sub.name) if src_sub else None
        will_move = os.path.realpath(src_jsonl.parent) != os.path.realpath(dst_proj_dir)

    return RelocatePlan(
        title=title,
        cli_session_id=cli_sid,
        old_cwd=old_cwd,
        new_cwd=new_cwd,
        new_slug=new_slug,
        src_handle=src_handle,
        transcript=transcript,
        dst_jsonl=dst_jsonl,
        dst_sub=dst_sub,
        will_move_transcript=will_move,
        affected_desk=affected_desk,
        running_pids=pids,
        rewrite_cwd=rewrite_cwd,
    )


def execute_relocate_plan(plan: RelocatePlan, force: bool = False) -> None:
    if plan.running_pids and not force:
        raise SystemExit(
            f"error: refusing to relocate active session '{plan.title}' "
            f"(running Claude PID {', '.join(str(p) for p in plan.running_pids)}).\n"
            f"Stop the session first, or pass --force."
        )
    if plan.transcript and plan.will_move_transcript and plan.dst_jsonl and plan.dst_jsonl.exists() and not force:
        raise SystemExit(f"error: destination transcript already exists: {plan.dst_jsonl} (pass --force to overwrite).")

    if plan.transcript and plan.dst_jsonl is not None:
        _, src_jsonl, src_sub = plan.transcript
        plan.dst_jsonl.parent.mkdir(parents=True, exist_ok=True)
        if plan.will_move_transcript:
            shutil.copy2(src_jsonl, plan.dst_jsonl)
            if src_sub and plan.dst_sub is not None:
                if plan.dst_sub.exists():
                    shutil.rmtree(plan.dst_sub)
                shutil.copytree(src_sub, plan.dst_sub)
        target_jsonl = plan.dst_jsonl if plan.will_move_transcript else src_jsonl
        _append_relocated_record(
            target_jsonl,
            plan.cli_session_id,
            plan.new_cwd,
            old_cwd=plan.old_cwd,
            rewrite_cwd=plan.rewrite_cwd,
        )
        if plan.will_move_transcript:
            if src_jsonl.exists():
                src_jsonl.unlink()
            if src_sub and src_sub.exists():
                shutil.rmtree(src_sub)

    now_ms = int(time.time() * 1000)
    new_path = Path(plan.new_cwd)
    real_new = os.path.realpath(plan.new_cwd) if new_path.exists() else plan.new_cwd
    for ds in plan.affected_desk:
        payload = json.loads(json.dumps(ds.raw))
        payload["cwd"] = plan.new_cwd
        payload["originCwd"] = plan.new_cwd
        payload["folderPlace"] = {"cwd": plan.new_cwd, "realPath": real_new}
        moves = payload.get("cwdMoves")
        if not isinstance(moves, list):
            moves = []
        moves.append({"at": now_ms, "directory": plan.new_cwd})
        payload["cwdMoves"] = moves
        for stale_k in ("gitAnchors", "gitAnchorsFolderRealpath", "gitAnchorsLookupOnly", "worktreePath", "worktreeName", "sourceRepo", "sourceBranch"):
            payload.pop(stale_k, None)
        atomic_write_json(ds.json_path, payload, indent=None, mode=0o600)


def cmd_relocate(args: argparse.Namespace, profiles: Sequence[DeskProfile]) -> int:
    """Change the working directory (CWD) of a Claude Desktop Code or CLI session (or entire subtree)."""
    is_tty = sys.stdin.isatty() and sys.stdout.isatty()
    all_profiles = discover_all_profiles(profiles)
    if not all_profiles:
        raise SystemExit("error: no Claude profiles found.")

    from_handle: Optional[ProfileHandle] = (
        resolve_any_profile(args.from_profile, profiles, all_profiles) if args.from_profile else None
    )

    picked_desk: Optional[DeskSession] = None
    picked_cli: Optional[CliSession] = None
    src_handle: Optional[ProfileHandle] = from_handle

    if args.session:
        if not args.cli and (from_handle is None or from_handle.desk is not None):
            search_desk = [from_handle.desk] if (from_handle and from_handle.desk) else [p for p in profiles if p.account_uuid]
            dpool: List[DeskSession] = []
            for p in search_desk:
                dpool.extend(load_sessions(p, include_archived=True))
            dm = match_sessions(dpool, args.session)
            if (
                len(dm) > 1
                and not args.single_profile
                and all(x.cli_session_id for x in dm)
                and len({(x.cli_session_id, os.path.realpath(x.profile.projects_dir)) for x in dm}) == 1
            ):
                dm = [dm[0]]
            if len(dm) == 1:
                picked_desk = dm[0]
                src_handle = next((h for h in all_profiles if h.name == picked_desk.profile.name), src_handle)
            elif len(dm) > 1:
                if is_tty:
                    p0 = dm[0].profile if len({x.profile.name for x in dm}) == 1 else prompt_profile("Multiple profiles matched — choose profile", list({x.profile.name: x.profile for x in dm}.values()))
                    picked_desk = prompt_sessions(p0, initial_filter=args.session, include_archived=True)[0]
                    src_handle = next((h for h in all_profiles if h.name == picked_desk.profile.name), src_handle)
                else:
                    print(f"error: '{args.session}' matched {len(dm)} Desktop sessions; pass a more specific ID or --from:", file=sys.stderr)
                    render_sessions_table(dm[:15], show_profile=True)
                    return 1
        if picked_desk is None:
            cpool = discover_cli_sessions(profiles, profile_filter=from_handle, quick=True)
            cm = match_cli_sessions(cpool, args.session)
            if not cm:
                raise SystemExit(f"error: no Desktop or CLI session matched '{args.session}'.")
            if len(cm) == 1:
                picked_cli = cm[0]
            elif is_tty:
                picked_cli = prompt_cli_sessions(cm, f"CLI sessions matching '{args.session}'", initial_filter=args.session, single=True)[0]
            else:
                print(f"error: '{args.session}' matched {len(cm)} CLI sessions; pass a more specific ID or --from:", file=sys.stderr)
                render_cli_sessions_table(cm[:15], show_profile=True)
                return 1
            if not src_handle:
                src_handle = next((h for h in all_profiles if h.name == picked_cli.profile_name), None)
    else:
        if not is_tty:
            raise SystemExit("error: specify <session> and <new-dir> when running non-interactively.")
        if not src_handle:
            src_handle = prompt_any_profile("Which profile has the session you want to relocate?", all_profiles)
        if not args.cli and src_handle.has_desktop:
            try:
                k_in = input("\nSession source: [1] Desktop Code sessions (default)  [2] Claude Code CLI sessions: ").strip().lower()
            except (EOFError, KeyboardInterrupt):
                print()
                return 130
            use_cli = k_in in ("2", "cli", "c")
        else:
            use_cli = True
        if not use_cli and src_handle.desk:
            picked_desk = prompt_sessions(src_handle.desk, include_archived=False)[0]
        else:
            cpool = discover_cli_sessions(profiles, profile_filter=src_handle, quick=True)
            if not cpool:
                raise SystemExit(f"error: no CLI sessions found in '{src_handle.name}'.")
            picked_cli = prompt_cli_sessions(cpool, f"CLI sessions in {ST.cyan(src_handle.label())}", single=True)[0]

    assert src_handle is not None
    old_cwd_display = picked_desk.cwd if picked_desk else (picked_cli.cwd if picked_cli else "")

    raw_new_dir = args.new_dir
    if not raw_new_dir:
        if not is_tty:
            raise SystemExit("error: specify <new-dir> when running non-interactively.")
        print(f"\nCurrent working directory: {short_path(old_cwd_display) if old_cwd_display else '(unknown)'}")
        try:
            raw_new_dir = input("New working directory path: ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            return 130
        if not raw_new_dir:
            print("Cancelled.")
            return 0

    new_path = Path(os.path.normpath(os.path.abspath(os.path.expanduser(raw_new_dir))))
    new_cwd = str(new_path)
    if not new_path.is_dir() and not args.force:
        raise SystemExit(
            f"error: target directory does not exist: {new_cwd}\n"
            f"Create it first, or pass --force to relocate anyway."
        )

    rel_plans: List[RelocatePlan] = []
    if picked_desk is not None:
        targets = [picked_desk]
        if getattr(args, "with_children", False):
            all_src = load_sessions(picked_desk.profile, include_archived=True)
            targets = collect_subtree(all_src, [picked_desk.session_id])
        for t in targets:
            if t.cwd and os.path.normpath(t.cwd) == new_cwd and len(targets) == 1:
                print(ST.yellow(f"Session '{t.title}' is already in {short_path(new_cwd)}."))
                return 0
            rel_plans.append(
                build_relocate_plan(
                    new_cwd,
                    src_handle,
                    profiles,
                    desk_session=t,
                    rewrite_cwd=bool(args.rewrite_cwd),
                    single_profile=bool(args.single_profile),
                )
            )
    else:
        assert picked_cli is not None
        if picked_cli.cwd and os.path.normpath(picked_cli.cwd) == new_cwd:
            print(ST.yellow(f"Session '{picked_cli.title}' is already in {short_path(new_cwd)}."))
            return 0
        rel_plans.append(
            build_relocate_plan(
                new_cwd,
                src_handle,
                profiles,
                cli_session=picked_cli,
                rewrite_cwd=bool(args.rewrite_cwd),
                single_profile=bool(args.single_profile),
            )
        )

    plural = "session" if len(rel_plans) == 1 else "sessions"
    print(f"\n{ST.bold(f'Plan: RELOCATE {len(rel_plans)} {plural} -> {short_path(new_cwd)}')}")
    if not new_path.is_dir():
        print(f"  {ST.yellow('Note     : target directory does not currently exist on disk (--force)')}")
    for i, plan in enumerate(rel_plans, 1):
        prefix = f"\n  [{i}] " if len(rel_plans) > 1 else "\n  "
        print(f"{prefix}{ST.bold(plan.title)}  {ST.dim(plan.cli_session_id or '')}")
        print(f"      Old CWD  : {short_path(plan.old_cwd) if plan.old_cwd else '(unknown)'}")
        if plan.transcript:
            old_slug, src_jsonl, src_sub = plan.transcript
            extra = " + subagents" if src_sub else ""
            if plan.will_move_transcript:
                print(f"      CLI Move : {old_slug}/{src_jsonl.name}{extra} -> {plan.new_slug}/")
            else:
                print(f"      CLI Move : already under {plan.new_slug}/")
            rw_note = " + rewrite old cwd records" if plan.rewrite_cwd else ""
            print(f"      JSONL    : append native `relocated` record{rw_note}")
            if plan.will_move_transcript and plan.dst_jsonl and plan.dst_jsonl.exists():
                print(f"      {ST.yellow(f'Conflict : destination {plan.new_slug}/{src_jsonl.name} already exists (requires --force)')}")
        else:
            print(f"      CLI Move : {ST.yellow('no local .jsonl transcript found (Desktop metadata only)')}")
        if plan.affected_desk:
            labels = ", ".join(f"{d.profile.name}:{d.session_id[:14]}" for d in plan.affected_desk)
            print(f"      Desktop  : update cwd, originCwd, folderPlace, cwdMoves on {len(plan.affected_desk)} entry/entries ({labels})")
            if any(d.raw.get("worktreePath") or d.raw.get("gitAnchors") for d in plan.affected_desk):
                print("      Cleanup  : clear old gitAnchors / worktreePath metadata so Desktop re-anchors cleanly")
        if plan.running_pids:
            print(f"      {ST.red('WARNING  : session appears active in running Claude PID(s): ' + ', '.join(str(p) for p in plan.running_pids))}")

    if args.dry_run:
        print(f"\n{ST.dim('[dry-run] No changes made.')}")
        return 0

    if not args.yes:
        if not is_tty:
            raise SystemExit("error: pass --yes to confirm in non-interactive mode (or --dry-run to preview).")
        if not confirm(f"Relocate {len(rel_plans)} {plural} to {short_path(new_cwd)}?"):
            print("Cancelled.")
            return 0

    for plan in rel_plans:
        execute_relocate_plan(plan, force=args.force)

    print(f"\n{ST.green(f'Done! Relocated {len(rel_plans)} {plural} -> {short_path(new_cwd)}.')}")
    if len(rel_plans) == 1 and rel_plans[0].cli_session_id:
        cmd_str, _, _ = _format_cli_resume_command(rel_plans[0].cli_session_id, new_cwd, src_handle, detect_os_name())
        print(ST.dim(f"CLI resume : {cmd_str}"))
    if any(p.affected_desk for p in rel_plans):
        print(ST.dim("Desktop    : Reload (Cmd+R / Ctrl+R) or reopen Claude Desktop to see the updated folder."))
    return 0


# ---------------------------------------------------------------------------
# Parent-child session tree visualization & reparenting (tree / reparent)
# ---------------------------------------------------------------------------

def cmd_tree(args: argparse.Namespace, profiles: Sequence[DeskProfile]) -> int:
    """Render parent-child session trees across Desktop (and optionally CLI) profiles."""
    if args.profile:
        target_profiles = [resolve_profile(args.profile, profiles)]
    else:
        target_profiles = [p for p in profiles if p.account_uuid]

    if args.json:
        out_profs = []
        for p in target_profiles:
            sessions = load_sessions(p, include_archived=args.all)
            if args.repo:
                rq = args.repo.lower()
                sessions = [s for s in sessions if rq in s.repo_name.lower() or rq in s.cwd.lower()]
            graph = build_session_graph(sessions)
            if args.search:
                matched_ids = {s.session_id for s in match_sessions(sessions, args.search)}
                # Include ancestors & descendants of matched nodes so trees stay coherent
                keep: set = set(matched_ids)
                for mid in list(matched_ids):
                    cur = mid
                    while cur in graph.links and graph.links[cur].parent_id and graph.links[cur].parent_id in graph.by_id:
                        par = graph.links[cur].parent_id
                        assert par is not None
                        if par in keep:
                            break
                        keep.add(par)
                        cur = par
                    for desc in collect_subtree(sessions, [mid]):
                        keep.add(desc.session_id)
                sessions = [s for s in sessions if s.session_id in keep]
                graph = build_session_graph(sessions)

            nodes = []
            for s in sessions:
                lk = graph.links[s.session_id]
                nodes.append({
                    "sessionId": s.session_id,
                    "cliSessionId": s.cli_session_id,
                    "title": s.title,
                    "cwd": s.cwd,
                    "repo": s.repo_name,
                    "isArchived": s.is_archived,
                    "lastActivityAt": s.last_activity_at,
                    "parentId": lk.parent_id,
                    "parentKind": lk.parent_kind or None,
                    "isOrphan": s.session_id in graph.orphans,
                    "children": graph.children_by_id.get(s.session_id, []),
                    "peers": lk.peer_ids,
                    "isWorktree": lk.is_worktree,
                })
            out_profs.append({"profile": p.name, "roots": graph.roots, "nodes": nodes})
        print(json.dumps(out_profs, indent=2))
        return 0

    if not target_profiles:
        print(ST.yellow("No signed-in Claude Desktop profiles found."))
        return 0

    for p in target_profiles:
        sessions = load_sessions(p, include_archived=args.all)
        if args.repo:
            rq = args.repo.lower()
            sessions = [s for s in sessions if rq in s.repo_name.lower() or rq in s.cwd.lower()]
        graph = build_session_graph(sessions)
        if args.search:
            matched_ids = {s.session_id for s in match_sessions(sessions, args.search)}
            keep: set = set(matched_ids)
            for mid in list(matched_ids):
                cur = mid
                while cur in graph.links and graph.links[cur].parent_id and graph.links[cur].parent_id in graph.by_id:
                    par = graph.links[cur].parent_id
                    assert par is not None
                    if par in keep:
                        break
                    keep.add(par)
                    cur = par
                for desc in collect_subtree(sessions, [mid]):
                    keep.add(desc.session_id)
            sessions = [s for s in sessions if s.session_id in keep]
            graph = build_session_graph(sessions)

        print(f"\n{ST.bold(f'Session tree — {p.label()}')} {ST.dim(f'({len(sessions)} sessions, {len(graph.roots)} roots)')}")
        if not sessions:
            print(ST.dim("  (no matching sessions)"))
            continue

        # Group roots by repo_name for readability
        by_repo: Dict[str, List[str]] = {}
        for rid in graph.roots:
            rname = graph.by_id[rid].repo_name
            by_repo.setdefault(rname, []).append(rid)

        printed: set = set()

        def _render_node(sid: str, prefix: str, is_last: bool, is_root: bool) -> None:
            if sid in printed:
                return
            printed.add(sid)
            s = graph.by_id[sid]
            lk = graph.links[sid]
            short_id = sid.removeprefix("local_")[:8]
            tags: List[str] = []
            if not is_root and lk.parent_kind:
                tags.append(lk.parent_kind)
            if sid in graph.orphans:
                tags.append(f"orphan->{graph.orphans[sid].removeprefix('local_')[:8]}")
            if lk.is_worktree:
                tags.append("wt")
            if s.is_archived:
                tags.append("arch")
            if args.peers and lk.peer_ids:
                tags.append(f"{len(lk.peer_ids)} peer(s)")
            tag_str = (" " + ST.cyan(f"[{', '.join(tags)}]")) if tags else ""
            branch = "" if is_root else ("└── " if is_last else "├── ")
            title_s = ST.dim(s.title) if s.is_archived else ST.bold(s.title) if is_root else s.title
            print(f"  {prefix}{branch}{title_s}  {ST.dim(short_id)}  {ST.dim(human_age(s.last_activity_at))}{tag_str}")
            kids = graph.children_by_id.get(sid, [])
            next_prefix = prefix + ("" if is_root else ("    " if is_last else "│   "))
            for k_i, cid in enumerate(kids):
                _render_node(cid, next_prefix, k_i == len(kids) - 1, False)

        for rname, rids in sorted(by_repo.items(), key=lambda kv: max(graph.by_id[x].last_activity_at for x in kv[1]), reverse=True):
            print(f"\n  {ST.yellow(rname)}")
            for r_i, rid in enumerate(rids):
                _render_node(rid, "  ", r_i == len(rids) - 1, True)

    return 0


def cmd_reparent(args: argparse.Namespace, profiles: Sequence[DeskProfile]) -> int:
    """Re-link a Desktop session under a new parent session or detach it into a standalone root."""
    is_tty = sys.stdin.isatty() and sys.stdout.isatty()
    search_profiles = [resolve_profile(args.from_profile, profiles)] if args.from_profile else [p for p in profiles if p.account_uuid]
    if not search_profiles:
        raise SystemExit("error: no signed-in Claude Desktop profiles found.")

    pool: List[DeskSession] = []
    for p in search_profiles:
        pool.extend(load_sessions(p, include_archived=True))

    if args.child:
        matches = match_sessions(pool, args.child)
        if not matches:
            raise SystemExit(f"error: no Desktop session matched child '{args.child}'.")
        if len(matches) > 1:
            if is_tty:
                p0 = matches[0].profile if len({m.profile.name for m in matches}) == 1 else prompt_profile("Matches span multiple profiles — choose profile", list({m.profile.name: m.profile for m in matches}.values()))
                child = prompt_sessions(p0, initial_filter=args.child, include_archived=True)[0]
            else:
                print(f"error: '{args.child}' matched {len(matches)} sessions; pass --from or a fuller ID:", file=sys.stderr)
                render_sessions_table(matches[:15], show_profile=True)
                return 1
        else:
            child = matches[0]
    else:
        if not is_tty:
            raise SystemExit("error: specify <child> when running non-interactively.")
        p0 = search_profiles[0] if len(search_profiles) == 1 else prompt_profile("Which profile has the session to reparent?", search_profiles)
        child = prompt_sessions(p0, include_archived=False)[0]

    prof_sessions = load_sessions(child.profile, include_archived=True)
    graph = build_session_graph(prof_sessions)
    old_link = graph.links.get(child.session_id)

    new_parent: Optional[DeskSession] = None
    if not args.detach:
        if args.new_parent:
            p_matches = match_sessions(prof_sessions, args.new_parent)
            if not p_matches:
                raise SystemExit(f"error: no session in '{child.profile.name}' matched new parent '{args.new_parent}'.")
            if len(p_matches) > 1:
                if is_tty:
                    new_parent = prompt_sessions(child.profile, initial_filter=args.new_parent, include_archived=True)[0]
                else:
                    print(f"error: '{args.new_parent}' matched {len(p_matches)} sessions; be more specific:", file=sys.stderr)
                    render_sessions_table(p_matches[:15])
                    return 1
            else:
                new_parent = p_matches[0]
        elif is_tty:
            if confirm("Detach this session into a standalone root (no parent)?"):
                args.detach = True
            else:
                new_parent = prompt_sessions(child.profile, include_archived=False)[0]
        else:
            raise SystemExit("error: specify <new-parent> or pass --detach.")

    if new_parent is not None:
        if is_descendant(graph, child.session_id, new_parent.session_id):
            raise SystemExit(
                f"error: cannot reparent '{child.title}' under '{new_parent.title}' — that would create a cycle."
            )

    print(f"\n{ST.bold('Plan: DETACH session' if args.detach else 'Plan: REPARENT session')}")
    print(f"  Profile    : {ST.cyan(child.profile.label())}")
    print(f"  Child      : {ST.bold(child.title)}  {ST.dim(child.session_id)}")
    old_p_str = f"{old_link.parent_id} ({old_link.parent_kind})" if (old_link and old_link.parent_id) else "(none / root)"
    print(f"  Old Parent : {old_p_str}")
    if args.detach:
        print(f"  New Parent : {ST.cyan('(none — standalone root)')}")
    else:
        assert new_parent is not None
        print(f"  New Parent : {ST.cyan(new_parent.title)}  {ST.dim(new_parent.session_id)} ({args.kind})")

    if args.dry_run:
        print(f"\n{ST.dim('[dry-run] No changes made.')}")
        return 0
    if not args.yes:
        if not is_tty:
            raise SystemExit("error: pass --yes to confirm in non-interactive mode (or --dry-run to preview).")
        if not confirm("Apply linkage update?"):
            print("Cancelled.")
            return 0

    execute_reparent(child, None if args.detach else (new_parent.session_id if new_parent else None), kind=args.kind)
    print(f"\n{ST.green('Updated parent-child linkage.')}")
    print(ST.dim("Next: reload (Cmd+R / Ctrl+R) or reopen Claude Desktop to see the updated sidebar nesting."))
    return 0


def _import_sibling_module(mod_name: str) -> Any:
    """Import sibling module (`tui` or `ui_server`) whether run as package or standalone script."""
    if __package__:
        return __import__(f"{__package__}.{mod_name}", fromlist=[mod_name])
    here = str(Path(__file__).resolve().parent)
    if here not in sys.path:
        sys.path.insert(0, here)
    return __import__(mod_name)


def cmd_tui(args: argparse.Namespace, profiles: Sequence[DeskProfile]) -> int:
    """Launch the full-screen interactive split-pane TUI."""
    try:
        mod = _import_sibling_module("tui")
    except Exception as exc:
        raise SystemExit(f"error: could not load TUI module ({exc}).")
    return int(mod.run_tui(profiles, desk_root=args.desk_root, dry_run=args.dry_run))


def cmd_ui(args: argparse.Namespace, profiles: Sequence[DeskProfile]) -> int:
    """Launch the local zero-dependency Web Workbench."""
    try:
        mod = _import_sibling_module("ui_server")
    except Exception as exc:
        raise SystemExit(f"error: could not load Web UI module ({exc}).")
    return int(
        mod.run_ui_server(
            desk_root=args.desk_root,
            host=args.host,
            port=args.port,
            open_browser=not args.no_open,
        )
    )


# ---------------------------------------------------------------------------
# Live-sharing & unsharing entire Desktop Code session sidebars
# ---------------------------------------------------------------------------

def is_dir_link(path: Path) -> bool:
    if path.is_symlink():
        return True
    if hasattr(os.path, "isjunction"):
        try:
            return bool(os.path.isjunction(path))
        except OSError:
            return False
    if sys.platform == "win32":
        # Fallback for Windows NTFS junctions on Python 3.9-3.11 (before os.path.isjunction)
        try:
            st = os.lstat(path)
            reparse = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
            attrs = getattr(st, "st_file_attributes", 0)
            return bool(attrs & reparse) and stat.S_ISDIR(st.st_mode)
        except OSError:
            return False
    return False


def remove_dir_link(path: Path) -> None:
    if path.is_symlink():
        path.unlink()
    elif is_dir_link(path):
        os.rmdir(path)
    else:
        raise RuntimeError(f"refusing to unlink non-link path: {path}")


def create_dir_link(src: Path, dst: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    if detect_os_name() == "windows":
        subprocess.run(
            ["cmd.exe", "/c", "mklink", "/J", str(dst), str(src)],
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
        )
    else:
        os.symlink(str(src), str(dst))


def find_running_desk_pids(profile: DeskProfile) -> List[int]:
    """Check whether Claude Desktop is currently running against profile.desk_dir."""
    needle = f"--user-data-dir={profile.desk_dir}"
    is_win = detect_os_name() == "windows"
    needle_cmp = needle.lower() if is_win else needle
    pids: List[int] = []
    for pid, cmd in _list_claude_processes():
        cmd_cmp = cmd.lower() if is_win else cmd
        if needle_cmp in cmd_cmp and "helper" not in cmd.lower() and "--type=" not in cmd:
            pids.append(pid)
    return pids


def _canonical_sync_view(
    data: Dict[str, Any],
    profile: DeskProfile,
    strip_keys: Sequence[str],
) -> Dict[str, Any]:
    """Return a normalized copy of session metadata for equality comparison across accounts."""
    view = json.loads(json.dumps(data))
    for k in strip_keys:
        view.pop(k, None)
    notes_prefix = str(profile.side_notes_dir)
    view = _rewrite_path_strings(view, notes_prefix, "__SIDE_NOTES__")
    return view


def _prepare_synced_payload(
    src_data: Dict[str, Any],
    src_profile: DeskProfile,
    dst_profile: DeskProfile,
    existing_dst: Optional[Dict[str, Any]],
    strip_keys: Sequence[str],
) -> Dict[str, Any]:
    payload = json.loads(json.dumps(src_data))
    for k in strip_keys:
        if existing_dst and k in existing_dst:
            payload[k] = existing_dst[k]
        else:
            payload.pop(k, None)
    src_notes = str(src_profile.side_notes_dir)
    dst_notes = str(dst_profile.side_notes_dir)
    if src_notes != dst_notes:
        payload = _rewrite_path_strings(payload, src_notes, dst_notes)
    return payload


def _session_freshness(data: Dict[str, Any], path: Path) -> Tuple[float, int, float]:
    last_act = float(data.get("lastActivityAt") or data.get("createdAt") or 0)
    turns = int(data.get("completedTurns") or 0)
    try:
        mtime = path.stat().st_mtime
    except OSError:
        mtime = 0.0
    return (last_act, turns, mtime)


def _tombstone_mtime(sdir: Path, session_id: str) -> Optional[float]:
    tomb = sdir / f"deleted_{session_id.removeprefix('local_')}"
    if tomb.exists():
        try:
            return tomb.stat().st_mtime
        except OSError:
            return time.time()
    return None


def _sync_notes_two_way(dir_a: Path, dir_b: Path, dry_run: bool) -> int:
    """Two-way sync side-session-notes files (newest mtime wins)."""
    copied = 0
    for src_root, dst_root in ((dir_a, dir_b), (dir_b, dir_a)):
        if not src_root.is_dir():
            continue
        for root, _, files in os.walk(src_root):
            rel = Path(root).relative_to(src_root)
            for fn in files:
                sf = Path(root) / fn
                df = dst_root / rel / fn
                try:
                    st_s = sf.stat()
                except OSError:
                    continue
                need = False
                if not df.exists():
                    need = True
                else:
                    try:
                        st_d = df.stat()
                        if st_s.st_mtime > st_d.st_mtime + 1.0 and (
                            st_s.st_size != st_d.st_size or sf.read_bytes() != df.read_bytes()
                        ):
                            need = True
                    except OSError:
                        need = True
                if need:
                    copied += 1
                    if not dry_run:
                        df.parent.mkdir(parents=True, exist_ok=True)
                        shutil.copy2(sf, df)
    return copied


def _sync_sessions_once(
    prof_a: DeskProfile,
    prof_b: DeskProfile,
    dry_run: bool = False,
) -> Tuple[List[Tuple[str, str, str]], List[Tuple[str, str, str]], int]:
    """Two-way sync local_*.json metadata + side-session-notes between real directories.

    Returns (a_to_b_events, b_to_a_events, notes_files_copied) where each event is (action, sid, title).
    """
    assert prof_a.sessions_dir and prof_b.sessions_dir
    dir_a, dir_b = prof_a.sessions_dir, prof_b.sessions_dir
    if not dry_run:
        dir_a.mkdir(mode=0o700, parents=True, exist_ok=True)
        dir_b.mkdir(mode=0o700, parents=True, exist_ok=True)

    strip_keys: Sequence[str] = ()
    if prof_a.account_uuid != prof_b.account_uuid:
        strip_keys = (
            ACCOUNT_STRIP_KEYS_DIFF_ORG
            if prof_a.org_uuid != prof_b.org_uuid
            else ACCOUNT_STRIP_KEYS_SAME_ORG
        )

    files_a = {p.name: p for p in dir_a.glob("local_*.json")} if dir_a.is_dir() else {}
    files_b = {p.name: p for p in dir_b.glob("local_*.json")} if dir_b.is_dir() else {}
    all_names = sorted(set(files_a) | set(files_b))

    a_to_b: List[Tuple[str, str, str]] = []
    b_to_a: List[Tuple[str, str, str]] = []

    for fname in all_names:
        pa = files_a.get(fname)
        pb = files_b.get(fname)
        da = load_json_safe(pa) if pa else None
        db = load_json_safe(pb) if pb else None
        if pa and not da:
            continue
        if pb and not db:
            continue

        sid = fname[:-5]  # strip .json

        if da and not db:
            assert pa is not None
            tomb_b = _tombstone_mtime(dir_b, sid)
            if tomb_b is not None and tomb_b >= pa.stat().st_mtime:
                continue
            title = (da.get("title") or "").strip() or "(untitled)"
            a_to_b.append(("add", sid, title))
            if not dry_run:
                payload = _prepare_synced_payload(da, prof_a, prof_b, None, strip_keys)
                atomic_write_json(dir_b / fname, payload, indent=None, mode=0o600)
                st = pa.stat()
                os.utime(dir_b / fname, (st.st_atime, st.st_mtime))
        elif db and not da:
            assert pb is not None
            tomb_a = _tombstone_mtime(dir_a, sid)
            if tomb_a is not None and tomb_a >= pb.stat().st_mtime:
                continue
            title = (db.get("title") or "").strip() or "(untitled)"
            b_to_a.append(("add", sid, title))
            if not dry_run:
                payload = _prepare_synced_payload(db, prof_b, prof_a, None, strip_keys)
                atomic_write_json(dir_a / fname, payload, indent=None, mode=0o600)
                st = pb.stat()
                os.utime(dir_a / fname, (st.st_atime, st.st_mtime))
        elif da and db:
            assert pa is not None and pb is not None
            # Compare normalized views (ignoring per-account connector/bridge fields)
            va = _canonical_sync_view(da, prof_a, strip_keys)
            vb = _canonical_sync_view(db, prof_b, strip_keys)
            if va == vb:
                continue
            fa = _session_freshness(da, pa)
            fb = _session_freshness(db, pb)
            if fa > fb:
                title = (da.get("title") or "").strip() or "(untitled)"
                a_to_b.append(("update", sid, title))
                if not dry_run:
                    payload = _prepare_synced_payload(da, prof_a, prof_b, db, strip_keys)
                    atomic_write_json(dir_b / fname, payload, indent=None, mode=0o600)
                    st = pa.stat()
                    os.utime(dir_b / fname, (st.st_atime, st.st_mtime))
            elif fb > fa:
                title = (db.get("title") or "").strip() or "(untitled)"
                b_to_a.append(("update", sid, title))
                if not dry_run:
                    payload = _prepare_synced_payload(db, prof_b, prof_a, da, strip_keys)
                    atomic_write_json(dir_a / fname, payload, indent=None, mode=0o600)
                    st = pb.stat()
                    os.utime(dir_a / fname, (st.st_atime, st.st_mtime))

    notes_copied = _sync_notes_two_way(prof_a.side_notes_dir, prof_b.side_notes_dir, dry_run=dry_run)
    return a_to_b, b_to_a, notes_copied


def _convert_symlink_to_real_dir(path: Path) -> None:
    """Replace a directory symlink/junction with an empty real 0700 directory (target untouched)."""
    if is_dir_link(path):
        remove_dir_link(path)
        path.mkdir(mode=0o700, parents=True, exist_ok=True)


def cmd_sync(args: argparse.Namespace, profiles: Sequence[DeskProfile]) -> int:
    is_tty = sys.stdin.isatty() and sys.stdout.isatty()
    signed_in = [p for p in profiles if p.account_uuid and p.org_uuid]
    if len(signed_in) < 2:
        raise SystemExit(
            "error: need at least two signed-in Claude Desktop profiles to sync sessions.\n"
            "Run 'claudiply profiles' to check detected profiles."
        )

    if args.profile_a:
        prof_a = resolve_profile(args.profile_a, profiles)
    else:
        if not is_tty:
            raise SystemExit("error: specify <profile-a> and <profile-b>.")
        prof_a = prompt_profile("First profile to sync", profiles)

    if args.profile_b:
        prof_b = resolve_profile(args.profile_b, profiles)
    else:
        if not is_tty:
            raise SystemExit("error: specify <profile-b>.")
        prof_b = prompt_profile(
            f"Second profile to sync with '{prof_a.name}'",
            profiles,
            exclude=prof_a.name,
        )

    if prof_a.name == prof_b.name:
        raise SystemExit(f"error: both profiles resolve to '{prof_a.name}'.")
    if not prof_a.sessions_dir or not prof_b.sessions_dir:
        missing = prof_a.name if not prof_a.sessions_dir else prof_b.name
        raise SystemExit(
            f"error: profile '{missing}' isn't signed into Claude Desktop yet.\n"
            f"Launch it once and sign in, then re-run 'claudiply sync {prof_a.name} {prof_b.name}'."
        )

    shared_projects = (
        prof_a.projects_dir.exists()
        and prof_b.projects_dir.exists()
        and os.path.realpath(prof_a.projects_dir) == os.path.realpath(prof_b.projects_dir)
    )
    if not shared_projects and not args.force:
        raise SystemExit(
            f"error: '{prof_a.name}' and '{prof_b.name}' have separate CLI projects/ directories "
            f"({short_path(str(prof_a.projects_dir))} vs {short_path(str(prof_b.projects_dir))}).\n"
            f"Syncing Desktop sidebars requires shared projects/ so transcripts exist on both sides.\n"
            f"Use 'claudiply move' or 'copy' for cross-family transfers (or pass --force)."
        )

    # Detect any legacy symlinked session dirs (which cause Claude Desktop ENOTDIR on save)
    linked_profiles: List[DeskProfile] = []
    for p in (prof_a, prof_b):
        if (p.sessions_dir and is_dir_link(p.sessions_dir)) or is_dir_link(p.side_notes_dir):
            linked_profiles.append(p)

    # Preview what sync will do
    if linked_profiles:
        print(f"\n{ST.bold('Plan: CONVERT symlinked session dir(s) to real directories + SYNC')}")
        for lp in linked_profiles:
            print(
                f"  • Fix link   : replace symlink in {ST.cyan(lp.name)} with a real directory "
                f"{ST.dim('(fixes Claude Desktop ENOTDIR save error)')}"
            )
            pids = find_running_desk_pids(lp)
            if pids:
                pstr = ", ".join(str(x) for x in pids)
                print(f"  • {ST.yellow(f'Running    : Claude Desktop ({lp.name}) is currently open (PID {pstr})')}")
    else:
        print(f"\n{ST.bold(f'Plan: SYNC Desktop Code sessions ({prof_a.name} <-> {prof_b.name})')}")

    print(f"  Profile A : {ST.cyan(prof_a.label())}")
    print(f"  Profile B : {ST.cyan(prof_b.label())}")
    print(f"  Projects  : {ST.green('shared')} ({short_path(os.path.realpath(prof_a.projects_dir))})")

    # If one side is currently symlinked onto the other, estimate copies as the full real folder
    if linked_profiles and os.path.realpath(prof_a.sessions_dir) == os.path.realpath(prof_b.sessions_dir):
        real_cnt = sum(1 for _ in Path(os.path.realpath(prof_a.sessions_dir)).glob("local_*.json"))
        linked_names = ", ".join(p.name for p in linked_profiles)
        print(f"  Action    : populate real directory for {linked_names} with {real_cnt} session(s) (account fields cleaned)")
        a_to_b, b_to_a, notes_n = [], [], 0
    else:
        a_to_b, b_to_a, notes_n = _sync_sessions_once(prof_a, prof_b, dry_run=True)
        print(f"  {prof_a.name} -> {prof_b.name} : {len(a_to_b)} session(s) to add/update")
        print(f"  {prof_b.name} -> {prof_a.name} : {len(b_to_a)} session(s) to add/update")
        if notes_n:
            print(f"  Side notes : {notes_n} file(s) to sync")
        for label, evs in ((f"{prof_a.name} -> {prof_b.name}", a_to_b), (f"{prof_b.name} -> {prof_a.name}", b_to_a)):
            if evs:
                sample = ", ".join(f"{act} '{trunc(t, 30)}'" for act, _, t in evs[:3])
                extra = f" (+{len(evs) - 3} more)" if len(evs) > 3 else ""
                print(ST.dim(f"    {label}: {sample}{extra}"))

    if args.dry_run:
        print(f"\n{ST.dim('[dry-run] No changes made.')}")
        return 0

    for lp in linked_profiles:
        pids = find_running_desk_pids(lp)
        if pids and not args.force:
            pstr = ", ".join(str(x) for x in pids)
            raise SystemExit(
                f"error: Claude Desktop for '{lp.name}' is currently running (PID {pstr}).\n"
                f"Quit it first (Cmd+Q) before replacing its symlink with a real directory, then re-run (or pass --force)."
            )

    if (linked_profiles or a_to_b or b_to_a or notes_n) and not args.yes and not args.watch:
        if is_tty and not confirm(f"Proceed with syncing '{prof_a.name}' <-> '{prof_b.name}'?"):
            print("Cancelled.")
            return 0

    for lp in linked_profiles:
        assert lp.sessions_dir is not None
        _convert_symlink_to_real_dir(lp.sessions_dir)
        _convert_symlink_to_real_dir(lp.side_notes_dir)

    a_to_b, b_to_a, notes_n = _sync_sessions_once(prof_a, prof_b, dry_run=False)
    print(
        f"\n{ST.green('Synced!')} "
        f"{prof_a.name} -> {prof_b.name}: {len(a_to_b)}, "
        f"{prof_b.name} -> {prof_a.name}: {len(b_to_a)}"
        + (f", side notes: {notes_n}" if notes_n else "")
    )

    if not args.watch:
        if linked_profiles or a_to_b or b_to_a:
            print(ST.dim("Next: reload (Cmd+R / Ctrl+R) or reopen Claude Desktop to refresh the Code sidebar."))
        return 0

    interval = max(0.5, float(args.interval))
    print(ST.dim(f"Watching {prof_a.name} <-> {prof_b.name} every {interval:g}s (Ctrl+C to stop)..."))
    try:
        while True:
            time.sleep(interval)
            ab, ba, nn = _sync_sessions_once(prof_a, prof_b, dry_run=False)
            ts = time.strftime("%H:%M:%S")
            for act, sid, title in ab:
                print(f"  {ST.dim(ts)}  {ST.cyan(prof_a.name)} -> {ST.cyan(prof_b.name)}  [{act}] {trunc(title, 50)}")
            for act, sid, title in ba:
                print(f"  {ST.dim(ts)}  {ST.cyan(prof_b.name)} -> {ST.cyan(prof_a.name)}  [{act}] {trunc(title, 50)}")
            if nn and not ab and not ba:
                print(f"  {ST.dim(ts)}  synced {nn} side-session-notes file(s)")
    except KeyboardInterrupt:
        print("\nStopped watching.")
    return 0


def cmd_unshare(args: argparse.Namespace, profiles: Sequence[DeskProfile]) -> int:
    is_tty = sys.stdin.isatty() and sys.stdout.isatty()
    linked = [p for p in profiles if p.sessions_dir and is_dir_link(p.sessions_dir)]

    if args.profile:
        target = resolve_profile(args.profile, profiles)
    else:
        if not linked:
            print(ST.dim("No Desktop profiles currently have a symlinked session directory."))
            return 0
        if not is_tty:
            raise SystemExit("error: specify <profile> to unshare.")
        target = prompt_profile("Profile to unshare (restore its own real session folder)", linked)

    if not target.sessions_dir or not is_dir_link(target.sessions_dir):
        print(ST.yellow(f"Profile '{target.name}' does not have a symlinked Desktop session directory."))
        return 0

    real_target = Path(os.path.realpath(target.sessions_dir))
    notes_linked = is_dir_link(target.side_notes_dir)
    running_pids = find_running_desk_pids(target)

    print(f"\n{ST.bold(f'Plan: UNSHARE {target.name}')}")
    print(f"  Current link : {short_path(str(target.sessions_dir))} -> {short_path(str(real_target))}")
    if args.copy_sessions:
        cnt = sum(1 for _ in real_target.glob("local_*.json")) if real_target.is_dir() else 0
        print(f"  Sessions     : unlink and create real folder with {cnt} session metadata files")
    else:
        print(f"  Sessions     : unlink and create a fresh empty real folder (original folder untouched)")
    if notes_linked:
        print(f"  Side notes   : unlink {short_path(str(target.side_notes_dir))} and create a real folder")
    if running_pids:
        pids_str = ", ".join(str(p) for p in running_pids)
        print(f"  {ST.yellow(f'Running      : Claude Desktop ({target.name}) is currently open (PID {pids_str})')}")

    if args.dry_run:
        print(f"\n{ST.dim('[dry-run] No changes made.')}")
        return 0

    if running_pids and not args.force:
        pids_str = ", ".join(str(p) for p in running_pids)
        raise SystemExit(
            f"error: Claude Desktop for '{target.name}' is currently running (PID {pids_str}).\n"
            f"Quit it first (Cmd+Q), then re-run (or pass --force)."
        )

    if not args.yes:
        if not is_tty:
            raise SystemExit("error: pass --yes to confirm in non-interactive mode (or --dry-run to preview).")
        if not confirm(f"Unshare '{target.name}' Desktop Code sessions?"):
            print("Cancelled.")
            return 0

    remove_dir_link(target.sessions_dir)
    target.sessions_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    if args.copy_sessions and real_target.is_dir():
        for entry in real_target.glob("local_*.json"):
            data = load_json_safe(entry)
            if data:
                for k in ACCOUNT_STRIP_KEYS_SAME_ORG:
                    data.pop(k, None)
                atomic_write_json(target.sessions_dir / entry.name, data, indent=None, mode=0o600)
                st = entry.stat()
                os.utime(target.sessions_dir / entry.name, (st.st_atime, st.st_mtime))

    if notes_linked:
        real_notes = Path(os.path.realpath(target.side_notes_dir))
        remove_dir_link(target.side_notes_dir)
        target.side_notes_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        if args.copy_sessions and real_notes.is_dir():
            for entry in real_notes.iterdir():
                if entry.is_dir():
                    shutil.copytree(entry, target.side_notes_dir / entry.name)
                else:
                    shutil.copy2(entry, target.side_notes_dir / entry.name)

    print(f"\n{ST.green(f'Done! {target.name} now has its own real Desktop Code session directory.')}")
    return 0


SHARED_CLI_ITEMS: Tuple[Tuple[str, str], ...] = (
    ("CLAUDE.md", "file"),
    ("history.jsonl", "file"),
    ("plugins", "dir"),
    ("projects", "dir"),
    ("settings.json", "file"),
    ("skills", "dir"),
)
PROFILE_NAME_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_-]*$")


def title_case_hyphenated(name: str) -> str:
    return "-".join(part[:1].upper() + part[1:] if part else "" for part in name.split("-"))


def default_bin_dir(os_name: str) -> Path:
    home = Path.home()
    if os_name == "macos":
        return home / "bin"
    if (home / "bin").is_dir() and not (home / ".local" / "bin").is_dir():
        return home / "bin"
    return home / ".local" / "bin"


def desk_root_for_os(os_name: str, override: Optional[Path] = None) -> Path:
    if override is not None:
        return override
    if os_name == "macos":
        return Path.home() / "Library" / "Application Support"
    if os_name == "windows":
        appdata = os.environ.get("APPDATA")
        return Path(appdata) if appdata else Path.home() / "AppData" / "Roaming"
    xdg = os.environ.get("XDG_CONFIG_HOME")
    return Path(xdg) if xdg else Path.home() / ".config"


def desk_dir_for_name(os_name: str, name: str, desk_root: Optional[Path] = None) -> Path:
    root = desk_root_for_os(os_name, desk_root)
    if not name or name == "default":
        return root / "Claude"
    return root / f"Claude-{title_case_hyphenated(name)}"


def normalize_profile_name(raw: str) -> str:
    s = raw.strip()
    if s in ("~/.claude", ".claude", "claude", "default"):
        return "default"
    for prefix in ("~/.claude-", ".claude-", "claude-desk-", "claude-"):
        if s.lower().startswith(prefix):
            s = s[len(prefix):]
            break
    if s.lower().startswith("claude-"):
        s = s[len("claude-"):]
    return s.lower()


def resolve_cli_profile_dir(raw: str) -> Tuple[str, Path]:
    """Resolve a profile name or path into (suffix, cli_dir)."""
    s = raw.strip()
    home = Path.home()
    if "/" in s or "\\" in s or s.startswith((".", "~")):
        expanded = Path(os.path.expanduser(s)).resolve(strict=False)
        base = expanded.name
        if base == ".claude":
            return "default", expanded
        if base.startswith(".claude-"):
            return base[len(".claude-"):].lower(), expanded
        return base.lstrip(".").lower(), expanded

    name = normalize_profile_name(s)
    if name == "default":
        return "default", home / ".claude"
    return name, home / f".claude-{name}"


def _create_platform_link(src: Path, dst: Path, kind: str, os_name: str) -> None:
    if is_dir_link(dst):
        remove_dir_link(dst)
    elif dst.is_symlink():
        dst.unlink()

    if os_name != "windows":
        os.symlink(str(src), str(dst))
        return

    if kind == "dir":
        if not src.exists():
            src.mkdir(parents=True, exist_ok=True)
        create_dir_link(src, dst)
        return

    try:
        os.symlink(str(src), str(dst))
    except OSError:
        if not src.exists():
            print(
                ST.yellow(
                    f"  note: skipped {dst.name} (does not exist in base yet and Windows Developer Mode is off)"
                ),
                file=sys.stderr,
            )
            return
        if src.is_file():
            try:
                os.link(str(src), str(dst))
                print(
                    ST.yellow(
                        f"  warn: Windows Developer Mode disabled; created hardlink for {dst.name} "
                        f"(enable Developer Mode for native file symlinks)"
                    ),
                    file=sys.stderr,
                )
                return
            except OSError:
                pass
        raise SystemExit(
            f"error: failed to create Windows file symlink {dst} -> {src}.\n"
            f"Enable Windows Developer Mode (Settings -> System -> For developers) and retry."
        )


def _resolve_desktop_config_dir(cli_dir: Path) -> Path:
    """Return the real, non-symlinked config directory for Claude Desktop's CLAUDE_CONFIG_DIR.

    Claude Desktop refuses to spawn sessions when $CLAUDE_CONFIG_DIR/projects is a symlink.
    Desktop authenticates via --user-data-dir, so mapped profiles can safely point Desktop
    at the real base config dir (e.g. ~/.claude) while terminal CLI launchers stay isolated.
    """
    proj = cli_dir / "projects"
    if proj.is_symlink() or is_dir_link(proj):
        return Path(os.path.realpath(proj)).parent
    return cli_dir


def _launcher_scripts_for_profile(
    os_name: str,
    name: str,
    cli_dir: Path,
    desk_dir: Path,
    with_desk: bool,
    bin_dir: Path,
    desk_cli_dir: Optional[Path] = None,
) -> List[Tuple[Path, str, bool]]:
    """Return list of (path, content, make_executable) launcher files to write."""
    home = Path.home()
    files: List[Tuple[Path, str, bool]] = []
    eff_desk_cli = desk_cli_dir if desk_cli_dir is not None else _resolve_desktop_config_dir(cli_dir)

    try:
        rel_cli = cli_dir.relative_to(home)
        cli_under_home = True
    except ValueError:
        rel_cli = None
        cli_under_home = False

    try:
        rel_desk_cli = eff_desk_cli.relative_to(home)
        desk_cli_under_home = True
    except ValueError:
        rel_desk_cli = None
        desk_cli_under_home = False

    if os_name == "macos":
        cli_expr = f"~/{rel_cli.as_posix()}" if cli_under_home else f'"{cli_dir}"'
        cli_content = f'#!/bin/zsh\n\nCLAUDE_CONFIG_DIR={cli_expr} claude "$@"\n'
        files.append((bin_dir / f"claude-{name}", cli_content, True))

        if with_desk:
            try:
                rel_desk = desk_dir.relative_to(home)
                desk_expr = f"$HOME/{rel_desk.as_posix()}"
            except ValueError:
                desk_expr = str(desk_dir)
            env_desk_cli = f"$HOME/{rel_desk_cli.as_posix()}" if desk_cli_under_home else str(eff_desk_cli)
            desk_content = (
                "#!/bin/zsh\n\n"
                f'mkdir -p "{desk_expr}"\n\n'
                'open -n -a "Claude" \\\n'
                f'  --env "CLAUDE_CONFIG_DIR={env_desk_cli}" \\\n'
                f'  --args "--user-data-dir={desk_expr}"\n'
            )
            files.append((bin_dir / f"claude-desk-{name}", desk_content, True))

    elif os_name == "linux":
        env_cli = f"$HOME/{rel_cli.as_posix()}" if cli_under_home else str(cli_dir)
        env_desk_cli = f"$HOME/{rel_desk_cli.as_posix()}" if desk_cli_under_home else str(eff_desk_cli)
        cli_content = f'#!/usr/bin/env sh\nCLAUDE_CONFIG_DIR="{env_cli}" exec claude "$@"\n'
        files.append((bin_dir / f"claude-{name}", cli_content, True))

        if with_desk:
            title = title_case_hyphenated(name)
            if not os.environ.get("XDG_CONFIG_HOME") and desk_dir == home / ".config" / f"Claude-{title}":
                desk_expr = f"${{XDG_CONFIG_HOME:-$HOME/.config}}/Claude-{title}"
            else:
                try:
                    rel_desk = desk_dir.relative_to(home)
                    desk_expr = f"$HOME/{rel_desk.as_posix()}"
                except ValueError:
                    desk_expr = str(desk_dir)
            desk_content = (
                "#!/usr/bin/env sh\n"
                "set -eu\n\n"
                f'DESK_DIR="{desk_expr}"\n'
                'mkdir -p -m 700 "$DESK_DIR"\n'
                f'export CLAUDE_CONFIG_DIR="{env_desk_cli}"\n\n'
                'if [ -n "${CLAUDE_DESKTOP_BIN:-}" ]; then\n'
                '  BIN="$CLAUDE_DESKTOP_BIN"\n'
                "elif command -v claude-desktop >/dev/null 2>&1; then\n"
                '  BIN="$(command -v claude-desktop)"\n'
                "elif [ -x /opt/Claude/claude-desktop ]; then\n"
                '  BIN="/opt/Claude/claude-desktop"\n'
                "elif [ -x /usr/bin/claude-desktop ]; then\n"
                '  BIN="/usr/bin/claude-desktop"\n'
                "else\n"
                '  echo "error: claude-desktop executable not found (set CLAUDE_DESKTOP_BIN)" >&2\n'
                "  exit 1\n"
                "fi\n\n"
                'nohup "$BIN" "--user-data-dir=$DESK_DIR" "$@" >/dev/null 2>&1 &\n'
            )
            files.append((bin_dir / f"claude-desk-{name}", desk_content, True))

    else:  # windows
        env_cli_sh = f"$HOME/{rel_cli.as_posix()}" if cli_under_home else str(cli_dir)
        env_cli_cmd = (
            "%USERPROFILE%\\" + str(rel_cli).replace("/", "\\")
            if cli_under_home
            else str(cli_dir).replace("/", "\\")
        )
        env_desk_cli_cmd = (
            "%USERPROFILE%\\" + str(rel_desk_cli).replace("/", "\\")
            if desk_cli_under_home
            else str(eff_desk_cli).replace("/", "\\")
        )
        files.append(
            (
                bin_dir / f"claude-{name}",
                f'#!/usr/bin/env sh\nCLAUDE_CONFIG_DIR="{env_cli_sh}" exec claude "$@"\n',
                True,
            )
        )
        files.append(
            (
                bin_dir / f"claude-{name}.cmd",
                f"@echo off\nsetlocal\nset \"CLAUDE_CONFIG_DIR={env_cli_cmd}\"\nclaude %*\n",
                False,
            )
        )
        if with_desk:
            title = title_case_hyphenated(name)
            desk_cmd_expr = f"%APPDATA%\\Claude-{title}"
            files.append(
                (
                    bin_dir / f"claude-desk-{name}",
                    f'#!/usr/bin/env sh\nset -eu\nexec cmd.exe //c "$(dirname "$0")/claude-desk-{name}.cmd" "$@"\n',
                    True,
                )
            )
            desk_cmd = (
                "@echo off\n"
                "setlocal\n"
                f'set "DESK_DIR={desk_cmd_expr}"\n'
                'if not exist "%DESK_DIR%" mkdir "%DESK_DIR%"\n'
                f'set "CLAUDE_CONFIG_DIR={env_desk_cli_cmd}"\n'
                "if defined CLAUDE_DESKTOP_BIN (\n"
                '  start "" "%CLAUDE_DESKTOP_BIN%" "--user-data-dir=%DESK_DIR%" %*\n'
                ') else if exist "%LOCALAPPDATA%\\AnthropicClaude\\claude.exe" (\n'
                '  start "" "%LOCALAPPDATA%\\AnthropicClaude\\claude.exe" "--user-data-dir=%DESK_DIR%" %*\n'
                ') else if exist "%LOCALAPPDATA%\\Programs\\Claude\\Claude.exe" (\n'
                '  start "" "%LOCALAPPDATA%\\Programs\\Claude\\Claude.exe" "--user-data-dir=%DESK_DIR%" %*\n'
                ') else if exist "%LOCALAPPDATA%\\Programs\\claude-desktop\\Claude.exe" (\n'
                '  start "" "%LOCALAPPDATA%\\Programs\\claude-desktop\\Claude.exe" "--user-data-dir=%DESK_DIR%" %*\n'
                ") else (\n"
                "  echo error: Claude Desktop executable not found ^(set CLAUDE_DESKTOP_BIN^) 1>&2\n"
                "  exit /b 1\n"
                ")\n"
            )
            files.append((bin_dir / f"claude-desk-{name}.cmd", desk_cmd, False))

    return files


def _unroll_base_item(base_dir: Path, item: str) -> Path:
    """If base_dir/item is already a symlink or Windows junction (e.g. .claude-work -> .claude),
    resolve so new profiles point directly at the real owner rather than creating link chains."""
    cand = base_dir / item
    if cand.is_symlink() or is_dir_link(cand):
        rp = os.path.realpath(cand)
        if rp.startswith("\\\\?\\") and not rp.startswith("\\\\?\\UNC\\"):
            rp = rp[4:]
        return Path(rp)
    return cand


PROFILE_BADGE_COLORS: Dict[str, Tuple[int, int, int, str]] = {
    "terracotta": (229, 123, 72, "#e57b48"),
    "cyan": (66, 201, 216, "#42c9d8"),
    "emerald": (62, 207, 142, "#3ecf8e"),
    "violet": (167, 139, 250, "#a78bfa"),
    "amber": (245, 184, 65, "#f5b841"),
    "rose": (242, 109, 133, "#f26d85"),
}

_GLYPHS_5X7: Dict[str, Tuple[str, ...]] = {
    "A": ("01110", "10001", "10001", "11111", "10001", "10001", "10001"),
    "B": ("11110", "10001", "10001", "11110", "10001", "10001", "11110"),
    "C": ("01110", "10001", "10000", "10000", "10000", "10001", "01110"),
    "D": ("11110", "10001", "10001", "10001", "10001", "10001", "11110"),
    "E": ("11111", "10000", "10000", "11110", "10000", "10000", "11111"),
    "F": ("11111", "10000", "10000", "11110", "10000", "10000", "10000"),
    "G": ("01110", "10001", "10000", "10111", "10001", "10001", "01110"),
    "H": ("10001", "10001", "10001", "11111", "10001", "10001", "10001"),
    "I": ("01110", "00100", "00100", "00100", "00100", "00100", "01110"),
    "J": ("00111", "00010", "00010", "00010", "10010", "10010", "01100"),
    "K": ("10001", "10010", "10100", "11000", "10100", "10010", "10001"),
    "L": ("10000", "10000", "10000", "10000", "10000", "10000", "11111"),
    "M": ("10001", "11011", "10101", "10101", "10001", "10001", "10001"),
    "N": ("10001", "11001", "10101", "10011", "10001", "10001", "10001"),
    "O": ("01110", "10001", "10001", "10001", "10001", "10001", "01110"),
    "P": ("11110", "10001", "10001", "11110", "10000", "10000", "10000"),
    "Q": ("01110", "10001", "10001", "10001", "10101", "10010", "01101"),
    "R": ("11110", "10001", "10001", "11110", "10100", "10010", "10001"),
    "S": ("01111", "10000", "10000", "01110", "00001", "00001", "11110"),
    "T": ("11111", "00100", "00100", "00100", "00100", "00100", "00100"),
    "U": ("10001", "10001", "10001", "10001", "10001", "10001", "01110"),
    "V": ("10001", "10001", "10001", "10001", "10001", "01010", "00100"),
    "W": ("10001", "10001", "10001", "10101", "10101", "11011", "10001"),
    "X": ("10001", "10001", "01010", "00100", "01010", "10001", "10001"),
    "Y": ("10001", "10001", "01010", "00100", "00100", "00100", "00100"),
    "Z": ("11111", "00001", "00010", "00100", "01000", "10000", "11111"),
    "0": ("01110", "10011", "10101", "10101", "11001", "10001", "01110"),
    "1": ("00100", "01100", "00100", "00100", "00100", "00100", "01110"),
    "2": ("01110", "10001", "00001", "00110", "01000", "10000", "11111"),
    "3": ("11110", "00001", "00001", "01110", "00001", "00001", "11110"),
    "4": ("00010", "00110", "01010", "10010", "11111", "00010", "00010"),
    "5": ("11111", "10000", "11110", "00001", "00001", "10001", "01110"),
    "6": ("01110", "10000", "11110", "10001", "10001", "10001", "01110"),
    "7": ("11111", "00001", "00010", "00100", "01000", "01000", "01000"),
    "8": ("01110", "10001", "10001", "01110", "10001", "10001", "01110"),
    "9": ("01110", "10001", "10001", "01111", "00001", "00001", "01110"),
}


def profile_badge_color(name: str, desk_dir: Optional[Path] = None) -> str:
    """Return saved badge color name for profile, or a deterministic curated palette color."""
    if desk_dir:
        meta = load_json_safe(desk_dir / ".claudiply-meta.json")
        if isinstance(meta, dict):
            col = str(meta.get("badgeColor") or "").lower()
            if col in PROFILE_BADGE_COLORS:
                return col
    if name == "default":
        return "terracotta"
    keys = list(PROFILE_BADGE_COLORS.keys())
    h = sum((i + 1) * ord(ch) for i, ch in enumerate(name)) % len(keys)
    return keys[h]


def save_profile_badge_color(desk_dir: Path, color: str) -> None:
    if color not in PROFILE_BADGE_COLORS:
        return
    desk_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    meta_path = desk_dir / ".claudiply-meta.json"
    cur = load_json_safe(meta_path) or {}
    cur["badgeColor"] = color
    atomic_write_json(meta_path, cur, indent=2, mode=0o600)


def _profile_badge_monogram(name: str) -> str:
    """Pick 1-2 crisp uppercase badge chars (e.g. 'work2' -> 'W2', 'personal' -> 'P')."""
    clean = re.sub(r"[^A-Za-z0-9]", "", name).upper()
    if not clean:
        return "C"
    if len(clean) >= 2 and clean[-1].isdigit() and not clean[0].isdigit():
        return clean[0] + clean[-1]
    return clean[0]


def _encode_png_rgba(w: int, h: int, rgba: bytearray) -> bytes:
    """Encode raw RGBA bytes into a valid PNG (zero external dependencies)."""
    def _chunk(tag: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(tag + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", crc)

    stride = w * 4
    raw = bytearray()
    for y in range(h):
        raw.append(0)  # filter type 0 (None)
        row_start = y * stride
        raw.extend(rgba[row_start : row_start + stride])
    ihdr = struct.pack(">IIBBBBB", w, h, 8, 6, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + _chunk(b"IHDR", ihdr)
        + _chunk(b"IDAT", zlib.compress(bytes(raw), level=6))
        + _chunk(b"IEND", b"")
    )


def _pack_icns_png(png_256: bytes) -> bytes:
    """Wrap a 256x256 PNG inside a valid Apple .icns file (ic08 chunk)."""
    body = b"ic08" + struct.pack(">I", len(png_256) + 8) + png_256
    return b"icns" + struct.pack(">I", len(body) + 8) + body


def _pack_ico_png(png_256: bytes) -> bytes:
    """Wrap a 256x256 PNG inside a valid Windows .ico container."""
    header = struct.pack("<HHH", 0, 1, 1)
    entry = struct.pack("<BBBBHHII", 0, 0, 0, 0, 1, 32, len(png_256), 22)
    return header + entry + png_256


def _extract_macos_claude_rgba(size: int = 256) -> Optional[bytearray]:
    """Extract Claude.app's real icon into raw RGBA via built-in macOS `sips`, if available."""
    if sys.platform != "darwin" or not shutil.which("sips"):
        return None
    res_dir = Path("/Applications/Claude.app/Contents/Resources")
    if not res_dir.is_dir():
        return None
    icns = res_dir / "electron.icns"
    if not icns.is_file():
        cands = sorted(res_dir.glob("*.icns"))
        if not cands:
            return None
        icns = cands[0]
    tmp_bmp: Optional[Path] = None
    try:
        fd, tmp_name = tempfile.mkstemp(prefix="claudiply-ico-", suffix=".bmp")
        os.close(fd)
        tmp_bmp = Path(tmp_name)
        proc = subprocess.run(
            ["sips", "-s", "format", "bmp", "-z", str(size), str(size), str(icns), "--out", str(tmp_bmp)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        if proc.returncode != 0 or not tmp_bmp.is_file():
            return None
        data = tmp_bmp.read_bytes()
        if len(data) < 54 or data[:2] != b"BM":
            return None
        px_off = struct.unpack_from("<I", data, 10)[0]
        bw, bh = struct.unpack_from("<ii", data, 18)
        bpp = struct.unpack_from("<H", data, 28)[0]
        comp = struct.unpack_from("<I", data, 30)[0]
        top_down = bh < 0
        bh = abs(bh)
        if bw != size or bh != size or bpp not in (24, 32) or comp not in (0, 3):
            return None
        out = bytearray(size * size * 4)
        bytes_per_px = bpp // 8
        row_stride = ((size * bytes_per_px + 3) // 4) * 4
        if px_off + row_stride * size > len(data):
            return None
        alpha_ff = bytes([255]) * size
        for y in range(size):
            src_y = y if top_down else (size - 1 - y)
            s_off = px_off + src_y * row_stride
            row = data[s_off : s_off + size * bytes_per_px]
            d_off = y * size * 4
            out[d_off : d_off + size * 4 : 4] = row[2::bytes_per_px]
            out[d_off + 1 : d_off + size * 4 : 4] = row[1::bytes_per_px]
            out[d_off + 2 : d_off + size * 4 : 4] = row[0::bytes_per_px]
            out[d_off + 3 : d_off + size * 4 : 4] = row[3::4] if bytes_per_px == 4 else alpha_ff
        return out
    except Exception:
        return None
    finally:
        if tmp_bmp and tmp_bmp.exists():
            try:
                tmp_bmp.unlink()
            except OSError:
                pass


def _render_profile_icon_png(name: str, color: str, use_host_claude: bool = False) -> bytes:
    """Render a crisp 256x256 badged PNG icon using fast scanline slices (zero external dependencies)."""
    import math

    size = 256
    cr, cg, cb, _ = PROFILE_BADGE_COLORS.get(color, PROFILE_BADGE_COLORS["terracotta"])
    mono = _profile_badge_monogram(name)
    rgba = _extract_macos_claude_rgba(size) if use_host_claude else None

    if rgba is None:
        rgba = bytearray(size * size * 4)
        margin, rad = 18, 48
        x0, y0, x1, y1 = margin, margin, size - margin - 1, size - margin - 1
        cx, cy = size // 2, size // 2
        accent_px = bytes([229, 123, 72, 255])
        inner_px = bytes([78, 52, 46, 255])
        for y in range(y0, y1 + 1):
            ry = max(y0 + rad - y, 0, y - (y1 - rad))
            inset = rad - math.isqrt(rad * rad - ry * ry) if ry > 0 else 0
            xl, xr = x0 + inset, x1 - inset
            t = y / size
            bg_px = bytes([int(28 - 10 * t), int(30 - 10 * t), int(38 - 10 * t), 255])
            row_off = y * size * 4
            rgba[row_off + xl * 4 : row_off + (xr + 1) * 4] = bg_px * (xr - xl + 1)
            # Crisp geometric terracotta prism diamond
            dy_c = abs(y - cy)
            if dy_c < 78:
                span_o = 78 - dy_c
                ox0, ox1 = max(xl, cx - span_o), min(xr, cx + span_o)
                rgba[row_off + ox0 * 4 : row_off + (ox1 + 1) * 4] = accent_px * (ox1 - ox0 + 1)
                if dy_c < 54:
                    span_i = 54 - dy_c
                    ix0, ix1 = max(xl, cx - span_i), min(xr, cx + span_i)
                    rgba[row_off + ix0 * 4 : row_off + (ix1 + 1) * 4] = inner_px * (ix1 - ix0 + 1)

    # Stamp circular colored badge with crisp dark cutout halo via scanline chord spans
    bcx, bcy = 186, 186
    halo_px = bytes([15, 16, 20, 255])
    badge_px = bytes([cr, cg, cb, 255])
    for r, px in ((60, halo_px), (51, badge_px)):
        r2 = r * r
        for dy in range(-r, r + 1):
            py = bcy + dy
            if not (0 <= py < size):
                continue
            dx = math.isqrt(r2 - dy * dy)
            xl, xr = max(0, bcx - dx), min(size - 1, bcx + dx)
            row_off = py * size * 4
            rgba[row_off + xl * 4 : row_off + (xr + 1) * 4] = px * (xr - xl + 1)

    # Draw crisp white pixel-grid monogram inside badge
    scale = 6 if len(mono) == 1 else 5
    gap = scale
    total_w = len(mono) * (5 * scale) + (len(mono) - 1) * gap
    total_h = 7 * scale
    sx0 = bcx - total_w // 2
    sy0 = bcy - total_h // 2
    white_run = bytes([255, 255, 255, 255]) * scale
    for gi, ch in enumerate(mono):
        glyph = _GLYPHS_5X7.get(ch, _GLYPHS_5X7["C"])
        gx_off = sx0 + gi * (5 * scale + gap)
        for gy, row in enumerate(glyph):
            for gx, bit in enumerate(row):
                if bit != "1":
                    continue
                px0 = gx_off + gx * scale
                if px0 < 0 or px0 + scale > size:
                    continue
                for py in range(sy0 + gy * scale, sy0 + (gy + 1) * scale):
                    if 0 <= py < size:
                        off = (py * size + px0) * 4
                        rgba[off : off + scale * 4] = white_run

    return _encode_png_rgba(size, size, rgba)


def _render_profile_icon_svg(name: str, color: str) -> str:
    """Crisp scalable SVG icon for Linux Freedesktop .desktop launchers."""
    _, _, _, hex_c = PROFILE_BADGE_COLORS.get(color, PROFILE_BADGE_COLORS["terracotta"])
    mono = _profile_badge_monogram(name)
    return (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 128 128">'
        '<rect x="6" y="6" width="116" height="116" rx="28" fill="#14161c" stroke="#2c303c" stroke-width="3"/>'
        '<polygon points="64,22 98,42 98,82 64,102 30,82 30,42" fill="none" stroke="#e57b48" stroke-width="7"/>'
        '<circle cx="94" cy="94" r="28" fill="#0f1014"/>'
        f'<circle cx="94" cy="94" r="23" fill="{hex_c}"/>'
        f'<text x="94" y="102" text-anchor="middle" fill="#ffffff" font-family="sans-serif" '
        f'font-size="{26 if len(mono) == 1 else 21}" font-weight="700">{mono}</text>'
        "</svg>\n"
    )


def default_app_icon_dir(os_name: str) -> Path:
    home = Path.home()
    if os_name == "macos":
        return home / "Applications"
    if os_name == "windows":
        appdata = os.environ.get("APPDATA") or str(home / "AppData" / "Roaming")
        return Path(appdata) / "Microsoft" / "Windows" / "Start Menu" / "Programs"
    xdg_data = os.environ.get("XDG_DATA_HOME")
    base = Path(xdg_data) if xdg_data else (home / ".local" / "share")
    return base / "applications"


def app_icon_path_for_profile(name: str, os_name: str, app_dir: Optional[Path] = None) -> Path:
    base = app_dir if app_dir is not None else default_app_icon_dir(os_name)
    cap = title_case_hyphenated(name)
    if os_name == "macos":
        return base / f"Claude ({cap}).app"
    if os_name == "windows":
        return base / f"Claude ({cap}).lnk"
    return base / f"claudiply-claude-{name}.desktop"


def install_profile_app_icon(
    name: str,
    os_name: str,
    desk_dir: Path,
    desk_cli_dir: Path,
    bin_dir: Path,
    color: Optional[str] = None,
    app_dir: Optional[Path] = None,
) -> Path:
    """Create a native OS clickable app icon / shortcut for a secondary Claude Desktop profile."""
    eff_color = color if (color in PROFILE_BADGE_COLORS) else profile_badge_color(name, desk_dir)
    save_profile_badge_color(desk_dir, eff_color)
    target = app_icon_path_for_profile(name, os_name, app_dir=app_dir)
    cap = title_case_hyphenated(name)
    disp_name = f"Claude ({cap})"
    use_host = os_name == "macos" and sys.platform == "darwin" and app_dir is None

    if os_name == "macos":
        contents = target / "Contents"
        macos_dir = contents / "MacOS"
        res_dir = contents / "Resources"
        macos_dir.mkdir(parents=True, exist_ok=True)
        res_dir.mkdir(parents=True, exist_ok=True)
        plist = (
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            '<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" '
            '"http://www.apple.com/DTDs/PropertyList-1.0.dtd">\n'
            '<plist version="1.0"><dict>\n'
            f"  <key>CFBundleName</key><string>{disp_name}</string>\n"
            f"  <key>CFBundleDisplayName</key><string>{disp_name}</string>\n"
            f"  <key>CFBundleIdentifier</key><string>net.claudiply.claude.{name}</string>\n"
            "  <key>CFBundleVersion</key><string>1.0</string>\n"
            "  <key>CFBundlePackageType</key><string>APPL</string>\n"
            "  <key>CFBundleExecutable</key><string>launch</string>\n"
            "  <key>CFBundleIconFile</key><string>AppIcon</string>\n"
            "  <key>LSUIElement</key><true/>\n"
            "</dict></plist>\n"
        )
        (contents / "Info.plist").write_text(plist, encoding="utf-8")
        launch_sh = macos_dir / "launch"
        launch_sh.write_text(
            "#!/bin/zsh\n"
            f'mkdir -p "{desk_dir}"\n'
            'exec open -n -a "Claude" \\\n'
            f'  --env "CLAUDE_CONFIG_DIR={desk_cli_dir}" \\\n'
            f'  --args "--user-data-dir={desk_dir}"\n',
            encoding="utf-8",
        )
        launch_sh.chmod(0o755)
        png_bytes = _render_profile_icon_png(name, eff_color, use_host_claude=use_host)
        (res_dir / "AppIcon.icns").write_bytes(_pack_icns_png(png_bytes))
        try:
            os.utime(target, None)
        except OSError:
            pass
        return target

    if os_name == "linux":
        target.parent.mkdir(parents=True, exist_ok=True)
        icons_dir = target.parent.parent / "icons" / "hicolor" / "scalable" / "apps"
        icons_dir.mkdir(parents=True, exist_ok=True)
        svg_path = icons_dir / f"claudiply-claude-{name}.svg"
        svg_path.write_text(_render_profile_icon_svg(name, eff_color), encoding="utf-8")
        desk_script = bin_dir / f"claude-desk-{name}"
        exec_line = str(desk_script) if desk_script.is_file() else f'env CLAUDE_CONFIG_DIR="{desk_cli_dir}" claude-desktop "--user-data-dir={desk_dir}"'
        entry = (
            "[Desktop Entry]\n"
            "Type=Application\n"
            "Version=1.0\n"
            f"Name={disp_name}\n"
            f"Comment=Launch Claude Desktop ({name} profile)\n"
            f"Exec={exec_line}\n"
            f"Icon={svg_path}\n"
            "Terminal=false\n"
            "Categories=Development;Utility;\n"
            "StartupNotify=true\n"
        )
        target.write_text(entry, encoding="utf-8")
        try:
            target.chmod(0o755)
        except OSError:
            pass
        return target

    # Windows: write PNG-in-ICO into desk_dir and create Start Menu .lnk via PowerShell COM
    desk_dir.mkdir(parents=True, exist_ok=True)
    ico_path = desk_dir / "claudiply-icon.ico"
    ico_path.write_bytes(_pack_ico_png(_render_profile_icon_png(name, eff_color, use_host_claude=False)))
    target.parent.mkdir(parents=True, exist_ok=True)
    cmd_launcher = bin_dir / f"claude-desk-{name}.cmd"
    if os.name == "nt" and shutil.which("powershell"):
        ps = (
            '$ws = New-Object -ComObject WScript.Shell; '
            f'$sc = $ws.CreateShortcut("{target}"); '
            f'$sc.TargetPath = "{cmd_launcher}"; '
            f'$sc.IconLocation = "{ico_path},0"; '
            '$sc.WindowStyle = 7; '
            f'$sc.Description = "Launch Claude Desktop ({name} profile)"; '
            '$sc.Save()'
        )
        subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", ps], check=False)
    else:
        # Cross-OS dry/test fallback marker when targeting --os windows on non-Windows host
        target.write_text(f"Target={cmd_launcher}\nIcon={ico_path}\n", encoding="utf-8")
    return target


def remove_profile_app_icon(name: str, os_name: str, app_dir: Optional[Path] = None) -> Optional[Path]:
    p = app_icon_path_for_profile(name, os_name, app_dir=app_dir)
    if not p.exists() and not p.is_symlink():
        return None
    if p.is_dir() and not p.is_symlink():
        shutil.rmtree(p)
    else:
        p.unlink()
    if os_name == "linux":
        svg = p.parent.parent / "icons" / "hicolor" / "scalable" / "apps" / f"claudiply-claude-{name}.svg"
        if svg.is_file():
            try:
                svg.unlink()
            except OSError:
                pass
    return p


def launch_profile_desktop(
    handle: ProfileHandle,
    os_name: Optional[str] = None,
    desk_root: Optional[Path] = None,
) -> str:
    """Launch Claude Desktop for a given profile directly (works without PATH wrappers)."""
    eff_os = os_name or detect_os_name()
    desk_dir = handle.desk.desk_dir if handle.desk else desk_dir_for_name(eff_os, handle.name, desk_root)
    desk_cli_dir = _resolve_desktop_config_dir(handle.cli_dir)
    desk_dir.mkdir(mode=0o700, parents=True, exist_ok=True)

    if eff_os == "macos":
        if handle.name == "default" and desk_dir == desk_dir_for_name("macos", "default", None):
            argv = ["open", "-a", "Claude"]
        else:
            argv = [
                "open", "-n", "-a", "Claude",
                "--env", f"CLAUDE_CONFIG_DIR={desk_cli_dir}",
                "--args", f"--user-data-dir={desk_dir}",
            ]
        subprocess.Popen(argv, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return " ".join(shlex.quote(a) for a in argv)

    if eff_os == "linux":
        cand_bins = [
            os.environ.get("CLAUDE_DESKTOP_BIN") or "",
            shutil.which("claude-desktop") or "",
            "/opt/Claude/claude-desktop",
            "/usr/bin/claude-desktop",
        ]
        bin_path = next((b for b in cand_bins if b and Path(b).is_file()), "")
        if not bin_path:
            raise SystemExit("error: claude-desktop executable not found (set CLAUDE_DESKTOP_BIN).")
        env = {**os.environ, "CLAUDE_CONFIG_DIR": str(desk_cli_dir)}
        subprocess.Popen(
            [bin_path, f"--user-data-dir={desk_dir}"],
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        return f'CLAUDE_CONFIG_DIR="{desk_cli_dir}" {bin_path} "--user-data-dir={desk_dir}"'

    # Windows
    local_app = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
    win_cands = [
        os.environ.get("CLAUDE_DESKTOP_BIN") or "",
        str(Path(local_app) / "AnthropicClaude" / "claude.exe"),
        str(Path(local_app) / "Programs" / "Claude" / "Claude.exe"),
        str(Path(local_app) / "Programs" / "claude-desktop" / "Claude.exe"),
    ]
    bin_path = next((b for b in win_cands if b and Path(b).is_file()), "")
    if not bin_path:
        raise SystemExit("error: Claude Desktop executable not found (set CLAUDE_DESKTOP_BIN).")
    env = {**os.environ, "CLAUDE_CONFIG_DIR": str(desk_cli_dir)}
    subprocess.Popen([bin_path, f"--user-data-dir={desk_dir}"], env=env)
    return f'"{bin_path}" "--user-data-dir={desk_dir}"'


def cmd_export(args: argparse.Namespace, profiles: Sequence[DeskProfile]) -> int:
    """Export a Claude Desktop or CLI session to Codex CLI, Antigravity (agy), or Markdown."""
    interop = _import_sibling_module("interop")
    all_profiles = discover_all_profiles(profiles)
    if not all_profiles:
        raise SystemExit("error: no Claude profiles found.")
    from_h = resolve_any_profile(args.from_profile, profiles, all_profiles) if args.from_profile else None
    target_harness = interop._normalize_harness(args.to_harness)

    picked_jsonl: Optional[Path] = None
    picked_title = ""
    picked_cwd = ""
    picked_prof = ""

    if not args.cli:
        if from_h is not None:
            search_desk = [from_h.desk] if from_h.desk else []
        else:
            search_desk = [p for p in profiles if p.account_uuid]
        dpool: List[DeskSession] = []
        for dp in search_desk:
            dpool.extend(load_sessions(dp, include_archived=True))
        dm = match_sessions(dpool, args.session)
        if len(dm) == 1:
            ds = dm[0]
            tr = find_cli_transcript(ds.profile.projects_dir, ds.cli_session_id) if ds.cli_session_id else None
            if not tr:
                raise SystemExit(f"error: Desktop session '{ds.title}' has no local CLI transcript to export.")
            picked_jsonl = tr[1]
            picked_title = ds.title
            picked_cwd = ds.cwd
            picked_prof = ds.profile.name
        elif len(dm) > 1:
            raise SystemExit(f"error: '{args.session}' matched {len(dm)} Desktop sessions; pass a more specific ID or --from.")

    if picked_jsonl is None:
        cpool = discover_cli_sessions(profiles, profile_filter=from_h, quick=True)
        cm = match_cli_sessions(cpool, args.session)
        if not cm:
            raise SystemExit(f"error: no Desktop or CLI session matched '{args.session}'.")
        if len(cm) > 1:
            raise SystemExit(f"error: '{args.session}' matched {len(cm)} CLI sessions; pass a more specific ID or --from.")
        cs = cm[0]
        picked_jsonl = cs.jsonl_path
        picked_title = cs.title
        picked_cwd = cs.cwd
        picked_prof = cs.profile_name

    canon = interop.read_claude_session(
        picked_jsonl,
        title_override=picked_title,
        cwd_override=picked_cwd,
        max_turns=args.max_turns,
    )
    include_tools = not bool(args.no_tools)
    out_path = Path(os.path.expanduser(str(args.out))) if args.out else None
    codex_home = Path(os.path.expanduser(str(args.codex_home))) if args.codex_home else None

    if args.dry_run:
        plan_info = {
            "action": "export",
            "sourceProfile": picked_prof,
            "sourceSessionId": canon.source_id,
            "targetHarness": target_harness,
            "title": canon.title,
            "cwd": canon.cwd,
            "turns": len(canon.turns),
        }
        if args.json:
            print(json.dumps(plan_info, indent=2))
        else:
            print(f"\n{ST.bold(f'Plan: EXPORT Claude -> {target_harness.upper()}')}")
            print(f"  Session : {ST.bold(canon.title)} ({canon.source_id[:8]})")
            print(f"  CWD     : {short_path(canon.cwd) if canon.cwd else '(unspecified)'}")
            print(f"  Turns   : {len(canon.turns)} turn(s)")
            print(f"\n{ST.dim('[dry-run] No files written.')}")
        return 0

    if target_harness == "codex":
        dst, csid, rcmd = interop.write_codex_session(
            canon, codex_home=codex_home, out_path=out_path, include_tools=include_tools
        )
        res_data = {"harness": "codex", "sessionId": csid, "path": str(dst), "turns": len(canon.turns), "resumeCommand": rcmd}
        if args.json:
            print(json.dumps(res_data, indent=2))
        else:
            print(f"\n{ST.green(f'Exported to Codex CLI: {short_path(str(dst))}')}")
            print(f"  Turns  : {len(canon.turns)}")
            print(f"  Resume : {ST.cyan(rcmd)}")
        return 0

    if target_harness == "agy":
        res = interop.write_agy_handoff(
            canon, out_path=out_path, push_live=bool(args.live), include_tools=include_tools
        )
        res_data = {
            "harness": "agy",
            "path": str(res["path"]),
            "turns": len(canon.turns),
            "conversationId": res["conversationId"],
            "note": res["liveNote"],
        }
        if args.json:
            print(json.dumps(res_data, indent=2))
        else:
            agy_out = short_path(str(res["path"]))
            print(f"\n{ST.green(f'Exported Antigravity handoff: {agy_out}')}")
            print(f"  Turns  : {len(canon.turns)}")
            if res["liveNote"]:
                print(f"  Live   : {ST.cyan(res['liveNote'])}")
        return 0

    # markdown
    md = interop.render_markdown_handoff(canon, include_tools=include_tools)
    if out_path is not None:
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(md, encoding="utf-8")
        if args.json:
            print(json.dumps({"harness": "markdown", "path": str(out_path), "turns": len(canon.turns)}, indent=2))
        else:
            print(f"\n{ST.green(f'Exported Markdown handoff: {short_path(str(out_path))}')}")
    else:
        if args.json:
            print(json.dumps({"harness": "markdown", "turns": len(canon.turns), "markdown": md}, indent=2))
        else:
            print(md)
    return 0


def cmd_import_external(args: argparse.Namespace, profiles: Sequence[DeskProfile]) -> int:
    """Discover or import Codex CLI or Antigravity (agy) sessions into a Claude profile."""
    interop = _import_sibling_module("interop")
    harness = interop._normalize_harness(args.from_harness)
    if harness not in ("codex", "agy"):
        raise SystemExit("error: --from must be 'codex' or 'agy'.")
    codex_home = Path(os.path.expanduser(str(args.codex_home))) if args.codex_home else None
    agy_root = Path(os.path.expanduser(str(args.agy_dir))) if args.agy_dir else None

    if args.list_only or not args.session:
        items = interop.discover_external_sessions(harness, codex_home=codex_home, agy_root=agy_root, limit=args.limit)
        if args.json:
            print(json.dumps([
                {
                    "harness": it.harness, "sessionId": it.session_id, "shortId": it.short_id,
                    "path": str(it.path), "title": it.title, "cwd": it.cwd, "repo": it.repo,
                    "gitBranch": it.git_branch, "model": it.model, "age": it.age, "size": it.size_label,
                }
                for it in items
            ], indent=2))
            return 0
        print(f"{ST.bold(f'{harness.upper()} sessions')} {ST.dim(f'({len(items)} found)')}\n")
        if not items:
            print(ST.dim("  (no sessions discovered)"))
            return 0
        for idx, it in enumerate(items, 1):
            print(f"  {ST.bold(f'{idx:>2}')}. {ST.cyan(it.short_id)}  {trunc(it.title, 48):<48}  {ST.dim(it.repo)}  {it.age}")
        return 0

    all_profiles = discover_all_profiles(profiles)
    if not all_profiles:
        raise SystemExit("error: no Claude profiles found.")
    target = resolve_any_profile(args.to_profile or "default", profiles, all_profiles)

    # Resolve source path: explicit file path OR fuzzy match against discovered sessions
    cand_file = Path(os.path.expanduser(args.session))
    if cand_file.is_file():
        src_path = cand_file
    else:
        items = interop.discover_external_sessions(harness, codex_home=codex_home, agy_root=agy_root, limit=200)
        q = args.session.strip().lower()
        matches = [
            it for it in items
            if it.session_id.lower() == q or it.session_id.lower().startswith(q) or q in it.title.lower() or q in it.repo.lower()
        ]
        if not matches:
            raise SystemExit(f"error: no {harness} session matched '{args.session}'. Run 'claudiply import --from {harness} --list'.")
        if len(matches) > 1:
            exact = [m for m in matches if m.session_id.lower().startswith(q)]
            if len(exact) == 1:
                matches = exact
            else:
                raise SystemExit(f"error: '{args.session}' matched {len(matches)} {harness} sessions; pass a more specific ID prefix.")
        src_path = matches[0].path

    canon = interop.read_codex_session(src_path, max_turns=args.max_turns) if harness == "codex" else interop.read_agy_session(src_path, max_turns=args.max_turns)
    eff_cwd = str(Path(os.path.abspath(os.path.expanduser(args.cwd)))) if args.cwd else (canon.cwd or os.getcwd())
    eff_title = args.title or canon.title
    to_desktop = (not args.to_cli) and bool(target.desk and target.desk.sessions_dir)
    include_tools = not bool(args.no_tools)

    if args.dry_run:
        info = {
            "action": "import",
            "sourceHarness": harness,
            "sourceId": canon.source_id,
            "targetProfile": target.name,
            "toDesktop": to_desktop,
            "title": eff_title,
            "cwd": eff_cwd,
            "turns": len(canon.turns),
        }
        if args.json:
            print(json.dumps(info, indent=2))
        else:
            print(f"\n{ST.bold(f'Plan: IMPORT {harness.upper()} -> Claude ({target.name})')}")
            print(f"  Title   : {ST.bold(eff_title)}")
            print(f"  CWD     : {short_path(eff_cwd)}")
            print(f"  Turns   : {len(canon.turns)} turn(s)")
            print(f"  Target  : {'CLI + Desktop sidebar' if to_desktop else 'CLI transcript only'}")
            print(f"\n{ST.dim('[dry-run] No files written.')}")
        return 0

    res = interop.write_claude_session(
        canon,
        target,
        to_desktop=to_desktop,
        cwd_override=eff_cwd,
        title_override=eff_title,
        include_tools=include_tools,
    )
    if args.json:
        print(json.dumps({
            "cliSessionId": res["cliSessionId"],
            "deskSessionId": res["deskSessionId"],
            "jsonlPath": str(res["jsonlPath"]),
            "deskJsonPath": str(res["deskJsonPath"]) if res["deskJsonPath"] else None,
            "title": res["title"],
            "cwd": res["cwd"],
            "turns": res["turns"],
            "resumeCommand": res["resumeCommand"],
        }, indent=2))
    else:
        print(f"\n{ST.green(f'Imported {harness.upper()} session into Claude ({target.name})!')}")
        print(f"  Title   : {ST.bold(res['title'])} ({res['turns']} turns)")
        print(f"  CLI     : {short_path(str(res['jsonlPath']))}")
        if res["deskJsonPath"]:
            print(f"  Desktop : {short_path(str(res['deskJsonPath']))}")
        print(f"  Resume  : {ST.cyan(res['resumeCommand'])}")
    return 0


def cmd_install_icon(args: argparse.Namespace, profiles: Sequence[DeskProfile]) -> int:
    """Install or update a clickable native OS App Icon / Shortcut for a secondary Desktop profile."""
    is_tty = sys.stdin.isatty() and sys.stdout.isatty()
    os_name = args.os_override or detect_os_name()
    bin_dir = Path(os.path.expanduser(str(args.bin_dir))) if args.bin_dir else default_bin_dir(os_name)
    all_p = discover_all_profiles(profiles)
    eligible = [h for h in all_p if h.name != "default"]
    if not eligible:
        raise SystemExit("error: create a secondary profile first ('default' already uses the standard Claude app icon).")

    if args.profile:
        target = resolve_any_profile(args.profile, profiles, all_p)
        if target.name == "default":
            raise SystemExit("error: 'default' already uses the built-in Claude Desktop app icon.")
    elif is_tty:
        target = prompt_any_profile("Install native OS App Icon for which profile?", eligible)
    else:
        raise SystemExit("error: specify <profile> name.")

    desk_dir = target.desk.desk_dir if target.desk else desk_dir_for_name(os_name, target.name, args.desk_root)
    desk_cli_dir = _resolve_desktop_config_dir(target.cli_dir)
    app_dir = Path(os.path.expanduser(str(args.app_dir))) if getattr(args, "app_dir", None) else None
    eff_color = getattr(args, "color", None) or profile_badge_color(target.name, desk_dir)
    dst = app_icon_path_for_profile(target.name, os_name, app_dir=app_dir)

    print(f"\n{ST.bold(f'Plan: INSTALL APP ICON ({target.name}) [{os_name}]')}")
    print(f"  App icon    : {short_path(str(dst))}")
    print(f"  Badge color : {eff_color} ({_profile_badge_monogram(target.name)})")
    print(f"  Desktop dir : {short_path(str(desk_dir))}")
    print(f"  Config env  : CLAUDE_CONFIG_DIR={short_path(str(desk_cli_dir))}")

    if args.dry_run:
        print(f"\n{ST.dim('[dry-run] No files written.')}")
        return 0
    if not args.yes and is_tty and not confirm(f"Install app icon at {short_path(str(dst))}?"):
        print("Cancelled.")
        return 0

    created = install_profile_app_icon(
        target.name, os_name, desk_dir, desk_cli_dir, bin_dir, color=eff_color, app_dir=app_dir
    )
    print(f"\n{ST.green(f'Installed app icon: {short_path(str(created))}')}")
    if os_name == "macos":
        print(ST.dim("  Tip: drag it into your Dock or launch via Spotlight!"))
    return 0


def cmd_open(args: argparse.Namespace, profiles: Sequence[DeskProfile]) -> int:
    """Launch Claude Desktop for any profile without needing launcher scripts on PATH."""
    is_tty = sys.stdin.isatty() and sys.stdout.isatty()
    os_name = detect_os_name()
    all_p = discover_all_profiles(profiles)
    if not all_p:
        raise SystemExit("error: no Claude profiles found.")
    if args.profile:
        target = resolve_any_profile(args.profile, profiles, all_p)
    elif is_tty:
        target = prompt_any_profile("Which Claude Desktop profile do you want to open?", all_p)
    else:
        raise SystemExit("error: specify <profile> (e.g. claudiply open work2).")

    desk_dir = target.desk.desk_dir if target.desk else desk_dir_for_name(os_name, target.name, args.desk_root)
    desk_cli_dir = _resolve_desktop_config_dir(target.cli_dir)
    print(f"{ST.bold(f'Opening Claude Desktop ({target.name})')}")
    print(f"  Desktop dir : {short_path(str(desk_dir))}")
    print(f"  Config env  : CLAUDE_CONFIG_DIR={short_path(str(desk_cli_dir))}")
    if args.dry_run:
        print(ST.dim("[dry-run] Would launch Claude Desktop."))
        return 0
    cmd_s = launch_profile_desktop(target, os_name=os_name, desk_root=args.desk_root)
    print(ST.green(f"Launched: {cmd_s}"))
    return 0


def cmd_run(args: argparse.Namespace, profiles: Sequence[DeskProfile]) -> int:
    """Run Claude Code CLI directly under a profile's CLAUDE_CONFIG_DIR (works without PATH wrappers)."""
    all_p = discover_all_profiles(profiles)
    if not all_p:
        raise SystemExit("error: no Claude profiles found.")
    target = resolve_any_profile(args.profile, profiles, all_p)
    extra = list(getattr(args, "claude_args", None) or [])
    dry_run = bool(getattr(args, "dry_run", False))
    # Support `claudiply run <profile> --dry-run -- <claude args>` even when REMAINDER captures --dry-run
    cleaned: List[str] = []
    seen_sep = False
    for tok in extra:
        if not seen_sep and tok == "--":
            seen_sep = True
            continue
        if not seen_sep and tok in ("-n", "--dry-run"):
            dry_run = True
            continue
        cleaned.append(tok)
    argv = ["claude", *cleaned]
    env = {**os.environ, "CLAUDE_CONFIG_DIR": str(target.cli_dir)}
    if dry_run:
        print(f"CLAUDE_CONFIG_DIR={short_path(str(target.cli_dir))} {' '.join(shlex.quote(a) for a in argv)}")
        return 0
    claude_bin = shutil.which("claude")
    if not claude_bin:
        raise SystemExit("error: 'claude' executable not found on PATH.")
    return exec_replace(claude_bin, argv, env, os.getcwd())


def cmd_new_profile(args: argparse.Namespace, profiles: Sequence[DeskProfile]) -> int:
    is_tty = sys.stdin.isatty() and sys.stdout.isatty()
    os_name = args.os_override or detect_os_name()
    bin_dir = (
        Path(os.path.expanduser(str(args.bin_dir)))
        if args.bin_dir
        else default_bin_dir(os_name)
    )
    by_account, cli_dirs = discover_cli_accounts()
    desk_by_name = {p.name: p for p in profiles}

    # 1. Determine new profile name & CLI dir
    raw_name = args.name
    if not raw_name:
        if not is_tty:
            raise SystemExit("error: specify <name> for the new profile (e.g. claudiply new-profile work2 work).")
        while True:
            try:
                raw_name = input("\nNew profile name (e.g. work2, personal): ").strip()
            except (EOFError, KeyboardInterrupt):
                print()
                return 130
            if not raw_name:
                continue
            cand_suffix, _ = resolve_cli_profile_dir(raw_name)
            if cand_suffix == "default":
                print(ST.yellow("  Cannot create 'default' (~/.claude is reserved). Pick another name."))
                continue
            if not PROFILE_NAME_RE.match(cand_suffix):
                print(ST.yellow("  Use letters, digits, hyphens, or underscores only."))
                continue
            break

    new_suffix, new_cli_dir = resolve_cli_profile_dir(raw_name)
    if new_suffix == "default":
        raise SystemExit("error: refusing to overwrite default ~/.claude as the new profile.")
    if not PROFILE_NAME_RE.match(new_suffix):
        raise SystemExit(f"error: invalid profile name '{new_suffix}' (use letters, digits, hyphens, underscores).")

    # 2. Determine base profile (mapped vs standalone)
    standalone = bool(args.standalone)
    base_arg = args.base_profile
    base_suffix: Optional[str] = None
    base_cli_dir: Optional[Path] = None

    if not standalone and not base_arg:
        if not is_tty:
            raise SystemExit(
                "error: specify <base-profile> to share CLI settings/projects with, or pass --standalone for an isolated profile."
            )
        # Build friendly list of existing CLI/Desktop profiles
        all_names = sorted(set(cli_dirs.keys()) | set(desk_by_name.keys()))
        all_names = [n for n in all_names if n != new_suffix]
        print(f"\n{ST.bold('Share CLI config, skills, plugins & projects with an existing profile?')}")
        for i, pname in enumerate(all_names, 1):
            dp = desk_by_name.get(pname)
            desc = dp.email if (dp and dp.email) else short_path(str(cli_dirs.get(pname, Path.home() / f'.claude-{pname}')))
            print(f"  {ST.bold(str(i))}. {ST.cyan(f'{pname:<12}')} {ST.dim(desc)}")
        stand_idx = len(all_names) + 1
        print(f"  {ST.bold(str(stand_idx))}. {ST.magenta('standalone'):<12} {ST.dim('completely isolated (no shared CLI links)')}")

        while True:
            try:
                pick = input(f"\nChoose base [1-{stand_idx} or name, q to quit]: ").strip()
            except (EOFError, KeyboardInterrupt):
                print()
                return 130
            if pick.lower() in ("q", "quit"):
                return 0
            if pick.isdigit():
                idx = int(pick)
                if 1 <= idx <= len(all_names):
                    base_arg = all_names[idx - 1]
                    break
                if idx == stand_idx:
                    standalone = True
                    break
            elif pick.lower() == "standalone":
                standalone = True
                break
            elif normalize_profile_name(pick) in all_names:
                base_arg = pick
                break
            print(ST.yellow("  Please enter a valid number, profile name, or 'standalone'."))

    if not standalone:
        assert base_arg is not None
        base_suffix, base_cli_dir = resolve_cli_profile_dir(base_arg)
        if base_cli_dir == new_cli_dir:
            raise SystemExit(f"error: new profile and base profile resolve to the same directory: {new_cli_dir}")
        if not base_cli_dir.is_dir():
            raise SystemExit(f"error: base CLI profile directory does not exist: {base_cli_dir}")

    # 3. Determine whether to set up Claude Desktop too
    if args.cli_only:
        with_desk = False
    elif args.desk:
        with_desk = True
    elif is_tty and not args.name:
        try:
            ans = input("\nAlso set up Claude Desktop profile & launcher? [Y/n]: ").strip().lower()
        except (EOFError, KeyboardInterrupt):
            print()
            return 130
        with_desk = ans not in ("n", "no")
    else:
        # On headless Linux without Desktop profiles or display, default to CLI-only unless --desk given
        if os_name == "linux" and not profiles and not (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")):
            with_desk = False
        else:
            with_desk = True

    new_desk_dir = desk_dir_for_name(os_name, new_suffix, args.desk_root)
    desk_seed_name: Optional[str] = None
    base_desk_dir: Optional[Path] = None
    if with_desk:
        if args.desk_base:
            desk_seed_name = normalize_profile_name(args.desk_base)
            base_desk_dir = desk_dir_for_name(os_name, desk_seed_name, args.desk_root)
        elif base_suffix:
            desk_seed_name = base_suffix
            base_desk_dir = desk_dir_for_name(os_name, base_suffix, args.desk_root)

    # 4. Compute link plan & pre-flight conflict checks
    if new_cli_dir.exists() and not new_cli_dir.is_dir():
        raise SystemExit(f"error: {new_cli_dir} exists and is not a directory.")

    link_actions: List[Tuple[str, str, Path, Path, str]] = []  # (item, kind, src, dst, status)
    if not standalone and base_cli_dir is not None:
        for item, kind in SHARED_CLI_ITEMS:
            src = _unroll_base_item(base_cli_dir, item)
            dst = new_cli_dir / item
            if dst.is_symlink() or is_dir_link(dst):
                cur = Path(os.path.realpath(dst))
                if cur == Path(os.path.realpath(src)):
                    link_actions.append((item, kind, src, dst, "skip"))
                elif args.force:
                    link_actions.append((item, kind, src, dst, "relink"))
                else:
                    raise SystemExit(
                        f"error: {dst} already links to {cur} (pass --force to relink to {src})."
                    )
            elif dst.exists():
                raise SystemExit(
                    f"error: {dst} already exists as a real file/directory; refusing to overwrite."
                )
            else:
                link_actions.append((item, kind, src, dst, "link"))

    desk_cli_dir = new_cli_dir
    if not standalone and base_cli_dir is not None:
        resolved_proj_src = _unroll_base_item(base_cli_dir, "projects")
        desk_cli_dir = resolved_proj_src.parent
    else:
        desk_cli_dir = _resolve_desktop_config_dir(new_cli_dir)

    launchers: List[Tuple[Path, str, bool, str]] = []
    if not args.no_bin:
        for path, content, exe in _launcher_scripts_for_profile(
            os_name, new_suffix, new_cli_dir, new_desk_dir, with_desk, bin_dir, desk_cli_dir=desk_cli_dir
        ):
            if path.exists() or path.is_symlink():
                if path.is_file() and path.read_text(encoding="utf-8", errors="ignore") == content:
                    launchers.append((path, content, exe, "skip"))
                elif args.force:
                    launchers.append((path, content, exe, "overwrite"))
                else:
                    raise SystemExit(
                        f"error: launcher {path} already exists with different contents (pass --force to overwrite)."
                    )
            else:
                launchers.append((path, content, exe, "write"))

    src_desk_cfg: Optional[Path] = None
    dst_desk_cfg = new_desk_dir / "claude_desktop_config.json"
    desk_cfg_status = "none"
    if with_desk and not args.no_desk_config and base_desk_dir is not None:
        cand_cfg = base_desk_dir / "claude_desktop_config.json"
        if cand_cfg.is_file():
            src_desk_cfg = cand_cfg
            if dst_desk_cfg.exists() and not args.force:
                desk_cfg_status = "skip"
            else:
                desk_cfg_status = "seed"

    want_app_icon = with_desk and not bool(getattr(args, "no_app_icon", False))
    app_dir_opt = Path(os.path.expanduser(str(args.app_dir))) if getattr(args, "app_dir", None) else None
    badge_col = getattr(args, "color", None) or profile_badge_color(new_suffix)
    app_icon_dst = app_icon_path_for_profile(new_suffix, os_name, app_dir=app_dir_opt) if want_app_icon else None

    # 5. Print clear pre-flight plan
    mode_label = "STANDALONE" if standalone else f"MAPPED onto {base_suffix}"
    print(f"\n{ST.bold(f'Plan: NEW PROFILE ({new_suffix}) — {mode_label} [{os_name}]')}")
    cli_dir_note = " (already exists)" if new_cli_dir.is_dir() else " (create)"
    print(f"  CLI dir     : {short_path(str(new_cli_dir))}{ST.dim(cli_dir_note)}")
    if link_actions:
        for item, _, src, _, status in link_actions:
            missing_note = "" if (src.exists() or src.is_symlink()) else ST.dim(" (not in base yet)")
            tag = ST.dim("skip ") if status == "skip" else ST.cyan(f"{status:<5}")
            print(f"    {tag} {item:<14} -> {short_path(str(src))}{missing_note}")
    else:
        print(f"    {ST.dim('(isolated — separate settings, skills, plugins, and projects)')}")

    if with_desk:
        desk_note = " (already exists)" if new_desk_dir.is_dir() else " (create)"
        print(f"  Desktop dir : {short_path(str(new_desk_dir))}{ST.dim(desk_note)}")
        if desk_cli_dir != new_cli_dir:
            print(f"    {ST.dim(f'env   CLAUDE_CONFIG_DIR={short_path(str(desk_cli_dir))} (real base; avoids Desktop symlink refusal)')}")
        if desk_cfg_status == "seed" and src_desk_cfg:
            print(f"    {ST.cyan('seed ')} claude_desktop_config.json <- {short_path(str(src_desk_cfg))}")
        elif desk_cfg_status == "skip":
            print(f"    {ST.dim('skip  claude_desktop_config.json (already exists)')}")
        if app_icon_dst is not None:
            print(f"  App icon    : {ST.cyan('create   ')} {short_path(str(app_icon_dst))} {ST.dim(f'(badge: {badge_col})')}")

    if launchers:
        print("  Launchers   :")
        for path, _, _, status in launchers:
            tag = ST.dim("skip     ") if status == "skip" else ST.cyan(f"{status:<9}")
            print(f"    {tag} {short_path(str(path))}")

    if args.dry_run:
        print(f"\n{ST.dim('[dry-run] No changes made.')}")
        return 0

    if not args.yes:
        if not is_tty:
            raise SystemExit("error: pass --yes to confirm in non-interactive mode (or --dry-run to preview).")
        if not confirm(f"Create profile '{new_suffix}'?"):
            print("Cancelled.")
            return 0

    # 6. Execute creation
    new_cli_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    for item, kind, src, dst, status in link_actions:
        if status != "skip":
            _create_platform_link(src, dst, kind, os_name)

    if with_desk:
        new_desk_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        save_profile_badge_color(new_desk_dir, badge_col)
        if desk_cfg_status == "seed" and src_desk_cfg is not None:
            shutil.copy2(src_desk_cfg, dst_desk_cfg)
            try:
                os.chmod(dst_desk_cfg, 0o600)
            except OSError:
                pass

    for path, content, exe, status in launchers:
        if status == "skip":
            continue
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        if exe:
            try:
                os.chmod(path, 0o755)
            except OSError:
                pass

    created_icon: Optional[Path] = None
    if want_app_icon:
        created_icon = install_profile_app_icon(
            new_suffix, os_name, new_desk_dir, desk_cli_dir, bin_dir, color=badge_col, app_dir=app_dir_opt
        )

    print(f"\n{ST.green(f'Done! Profile {new_suffix!r} is ready.')}")
    print(f"  CLI     : {ST.cyan(f'claude-{new_suffix}')}  {ST.dim(f'(or: claudiply run {new_suffix})')}")
    if with_desk:
        print(f"  Desktop : {ST.cyan(f'claude-desk-{new_suffix}')}  {ST.dim(f'(or: claudiply open {new_suffix})')}")
        if created_icon is not None:
            print(f"  App Icon: {ST.cyan(short_path(str(created_icon)))}  {ST.dim('(drag to Dock or launch via Spotlight / Start Menu)')}")
        if not standalone and desk_seed_name:
            print(
                f"  Sync    : {ST.dim(f'After signing into Desktop once, run: claudiply sync {desk_seed_name} {new_suffix}')}"
            )

    path_entries = os.environ.get("PATH", "").split(os.pathsep)
    if launchers and str(bin_dir) not in path_entries:
        print(ST.yellow(f"\n  Note: {short_path(str(bin_dir))} is not currently on your PATH."))
        print(ST.dim(f"  Works immediately via: claudiply open {new_suffix}  |  claudiply run {new_suffix}"))
    return 0


def _find_profile_launchers(name: str, os_name: str, bin_dir: Path, cli_only: bool, desk_only: bool) -> List[Path]:
    """Locate launcher scripts for a profile across bin_dir, ~/bin, and ~/.local/bin."""
    home = Path.home()
    dirs: List[Path] = []
    for d in (bin_dir, home / "bin", home / ".local" / "bin"):
        if d not in dirs:
            dirs.append(d)

    names: List[str] = []
    if not desk_only:
        names.extend([f"claude-{name}", f"claude-{name}.cmd"])
    if not cli_only:
        names.extend([f"claude-desk-{name}", f"claude-desk-{name}.cmd"])

    found: List[Path] = []
    for d in dirs:
        for fn in names:
            p = d / fn
            if p.exists() or p.is_symlink():
                found.append(p)
    return found


def _collect_links_inside_cli(cli_dir: Path) -> Tuple[List[Path], List[str]]:
    """Return (link_paths_to_unlink_safely, real_entries_to_delete) inside cli_dir."""
    links: List[Path] = []
    reals: List[str] = []
    if not cli_dir.is_dir():
        return links, reals
    for entry in sorted(cli_dir.iterdir()):
        if entry.is_symlink() or is_dir_link(entry):
            links.append(entry)
        else:
            reals.append(entry.name)
    return links, reals


def _collect_links_inside_desk(desk_dir: Path) -> List[Path]:
    """Find any symlink/junction directories inside a Desktop profile dir so rmtree never follows them."""
    links: List[Path] = []
    if not desk_dir.is_dir():
        return links
    notes = desk_dir / "side-session-notes"
    if notes.is_symlink() or is_dir_link(notes):
        links.append(notes)
    sess_root = desk_dir / "claude-code-sessions"
    if sess_root.is_dir():
        for acc_dir in sess_root.iterdir():
            if acc_dir.is_symlink() or is_dir_link(acc_dir):
                links.append(acc_dir)
                continue
            if acc_dir.is_dir():
                for org_dir in acc_dir.iterdir():
                    if org_dir.is_symlink() or is_dir_link(org_dir):
                        links.append(org_dir)
    return links


def cmd_remove_profile(args: argparse.Namespace, profiles: Sequence[DeskProfile]) -> int:
    is_tty = sys.stdin.isatty() and sys.stdout.isatty()
    os_name = args.os_override or detect_os_name()
    bin_dir = (
        Path(os.path.expanduser(str(args.bin_dir)))
        if args.bin_dir
        else default_bin_dir(os_name)
    )
    if args.cli_only and args.desk_only:
        raise SystemExit("error: cannot pass both --cli-only and --desk-only.")

    _, cli_dirs = discover_cli_accounts()
    desk_by_name = {p.name: p for p in profiles}
    all_removable = sorted((set(cli_dirs.keys()) | set(desk_by_name.keys())) - {"default"})

    raw_name = args.name
    if not raw_name:
        if not all_removable:
            print(ST.dim("No secondary profiles found (default profile cannot be removed)."))
            return 0
        if not is_tty:
            raise SystemExit("error: specify <name> of the profile to remove.")
        print(f"\n{ST.bold('Which profile would you like to remove?')}")
        for i, pname in enumerate(all_removable, 1):
            dp = desk_by_name.get(pname)
            desc = dp.email if (dp and dp.email) else short_path(str(cli_dirs.get(pname, Path.home() / f'.claude-{pname}')))
            print(f"  {ST.bold(str(i))}. {ST.cyan(f'{pname:<12}')} {ST.dim(desc)}")
        while True:
            try:
                raw_name = input(f"\nChoose profile [1-{len(all_removable)} or name, q to quit]: ").strip()
            except (EOFError, KeyboardInterrupt):
                print()
                return 130
            if raw_name.lower() in ("q", "quit", ""):
                return 0
            if raw_name.isdigit():
                idx = int(raw_name)
                if 1 <= idx <= len(all_removable):
                    raw_name = all_removable[idx - 1]
                    break
            elif normalize_profile_name(raw_name) in all_removable:
                raw_name = normalize_profile_name(raw_name)
                break
            print(ST.yellow("  Please enter a valid number or profile name."))

    target_name, target_cli_dir = resolve_cli_profile_dir(raw_name)
    if target_name == "default":
        raise SystemExit("error: refusing to remove the 'default' profile (~/.claude / Claude).")

    target_desk = desk_by_name.get(target_name)
    target_desk_dir = target_desk.desk_dir if target_desk else desk_dir_for_name(os_name, target_name, args.desk_root)

    remove_cli_dir = (not args.desk_only) and (not args.keep_data) and (target_cli_dir.exists() or target_cli_dir.is_symlink())
    remove_desk_dir = (not args.cli_only) and (not args.keep_data) and (target_desk_dir.exists() or target_desk_dir.is_symlink())
    launchers = _find_profile_launchers(target_name, os_name, bin_dir, args.cli_only, args.desk_only)
    app_dir_opt = Path(os.path.expanduser(str(args.app_dir))) if getattr(args, "app_dir", None) else None
    app_icon_cand = app_icon_path_for_profile(target_name, os_name, app_dir=app_dir_opt)
    remove_app_icon = (not args.cli_only) and (app_icon_cand.exists() or app_icon_cand.is_symlink())

    if not remove_cli_dir and not remove_desk_dir and not launchers and not remove_app_icon:
        raise SystemExit(f"error: nothing found on disk for profile '{target_name}'.")

    running_desk_pids = find_running_desk_pids(target_desk) if (remove_desk_dir and target_desk) else []
    cli_links, cli_reals = _collect_links_inside_cli(target_cli_dir) if remove_cli_dir else ([], [])
    desk_links = _collect_links_inside_desk(target_desk_dir) if remove_desk_dir else []

    print(f"\n{ST.bold(f'Plan: REMOVE PROFILE ({target_name})')}")
    if args.keep_data:
        print(f"  Data        : {ST.green('kept')} (--keep-data; only launcher scripts & app icon will be removed)")
    if remove_cli_dir:
        print(f"  CLI dir     : delete {short_path(str(target_cli_dir))}")
        if cli_links:
            link_names = ", ".join(p.name for p in cli_links)
            print(f"    unlink    : {link_names}  {ST.green('(shared base data untouched)')}")
        if cli_reals:
            print(f"    delete    : {len(cli_reals)} local item(s) ({', '.join(cli_reals[:5])}{'…' if len(cli_reals) > 5 else ''})")
    if remove_desk_dir:
        print(f"  Desktop dir : delete {short_path(str(target_desk_dir))}")
        if desk_links:
            print(f"    unlink    : {len(desk_links)} linked dir(s) first {ST.green('(shared sessions untouched)')}")
    if remove_app_icon:
        print(f"  App icon    : delete {short_path(str(app_icon_cand))}")
    if launchers:
        print("  Launchers   :")
        for lp in launchers:
            print(f"    delete    {short_path(str(lp))}")
    if running_desk_pids:
        pstr = ", ".join(str(x) for x in running_desk_pids)
        print(f"  {ST.yellow(f'Running     : Claude Desktop ({target_name}) is currently open (PID {pstr})')}")

    if args.dry_run:
        print(f"\n{ST.dim('[dry-run] No changes made.')}")
        return 0

    if running_desk_pids and not args.force:
        pstr = ", ".join(str(x) for x in running_desk_pids)
        raise SystemExit(
            f"error: Claude Desktop for '{target_name}' is currently running (PID {pstr}).\n"
            f"Quit it first, then re-run (or pass --force)."
        )

    if not args.yes:
        if not is_tty:
            raise SystemExit("error: pass --yes to confirm in non-interactive mode (or --dry-run to preview).")
        if not confirm(f"Remove profile '{target_name}'?"):
            print("Cancelled.")
            return 0

    # Safely unlink any symlinks/junctions BEFORE recursive removal
    for lp in cli_links:
        if is_dir_link(lp):
            remove_dir_link(lp)
        elif lp.is_symlink():
            lp.unlink()
    if remove_cli_dir:
        if target_cli_dir.is_symlink() or is_dir_link(target_cli_dir):
            remove_dir_link(target_cli_dir)
        elif target_cli_dir.is_dir():
            shutil.rmtree(target_cli_dir)

    for dl in desk_links:
        if is_dir_link(dl):
            remove_dir_link(dl)
        elif dl.is_symlink():
            dl.unlink()
    if remove_desk_dir:
        if target_desk_dir.is_symlink() or is_dir_link(target_desk_dir):
            remove_dir_link(target_desk_dir)
        elif target_desk_dir.is_dir():
            shutil.rmtree(target_desk_dir)

    for lp in launchers:
        if lp.is_symlink() or lp.exists():
            lp.unlink()

    if remove_app_icon:
        remove_profile_app_icon(target_name, os_name, app_dir=app_dir_opt)

    print(f"\n{ST.green(f'Done! Removed profile {target_name!r}.')}")
    return 0


def inspect_profile_links(
    cli_dir: Path,
    all_cli_dirs: Optional[Dict[str, Path]] = None,
) -> List[Dict[str, Any]]:
    """Inspect each SHARED_CLI_ITEMS entry in cli_dir to show whether it is linked to a base profile, local, broken, or missing."""
    if all_cli_dirs is None:
        _, all_cli_dirs = discover_cli_accounts()
    # Map realpath of each profile's cli_dir -> profile name
    real_owners: Dict[str, str] = {}
    for pname, pdir in sorted(all_cli_dirs.items()):
        if pdir.is_dir():
            rp = os.path.realpath(pdir)
            if rp not in real_owners or pname == "default":
                real_owners[rp] = pname

    out: List[Dict[str, Any]] = []
    self_rp = os.path.realpath(cli_dir) if cli_dir.exists() else ""
    for item, kind in SHARED_CLI_ITEMS:
        p = cli_dir / item
        is_lnk = p.is_symlink() or is_dir_link(p)
        if is_lnk:
            target = os.path.realpath(p)
            broken = not Path(target).exists()
            owner: Optional[str] = None
            parent_rp = os.path.realpath(Path(target).parent)
            if parent_rp in real_owners:
                owner = real_owners[parent_rp]
            out.append({
                "item": item,
                "kind": kind,
                "state": "broken" if broken else "linked",
                "target": short_path(target),
                "ownerProfile": owner,
            })
        elif p.exists():
            # Also detect Windows hardlinked files sharing same inode/stat with another profile
            state = "local"
            owner = None
            if kind == "file" and self_rp:
                try:
                    st = p.stat()
                    for rp_other, pname_other in real_owners.items():
                        if rp_other == self_rp:
                            continue
                        cand = Path(rp_other) / item
                        if cand.is_file() and not cand.is_symlink():
                            cst = cand.stat()
                            if cst.st_ino and cst.st_ino == st.st_ino and cst.st_dev == st.st_dev:
                                state = "linked"
                                owner = pname_other
                                break
                except OSError:
                    pass
            out.append({
                "item": item,
                "kind": kind,
                "state": state,
                "target": short_path(str(p)),
                "ownerProfile": owner,
            })
        else:
            out.append({
                "item": item,
                "kind": kind,
                "state": "missing",
                "target": None,
                "ownerProfile": None,
            })
    return out


def cmd_link_profile(args: argparse.Namespace, profiles: Sequence[DeskProfile]) -> int:
    """Link an existing Claude profile's shared config/projects onto a base profile (or --unlink into standalone)."""
    is_tty = sys.stdin.isatty() and sys.stdout.isatty()
    os_name = args.os_override or detect_os_name()
    bin_dir = (
        Path(os.path.expanduser(str(args.bin_dir)))
        if args.bin_dir
        else default_bin_dir(os_name)
    )
    _, cli_dirs = discover_cli_accounts()
    desk_by_name = {p.name: p for p in profiles}
    all_names = sorted(set(cli_dirs.keys()) | set(desk_by_name.keys()))

    raw_prof = args.profile
    if not raw_prof:
        candidates = [n for n in all_names if n != "default"]
        if not candidates:
            raise SystemExit("error: no secondary profiles found to link/unlink.")
        if not is_tty:
            raise SystemExit("error: specify <profile> to link (or --unlink).")
        print(f"\n{ST.bold('Which profile do you want to link/unlink?')}")
        for i, n in enumerate(candidates, 1):
            print(f"  {ST.bold(str(i))}. {ST.cyan(n)}")
        try:
            pick = input(f"\nChoose [1-{len(candidates)} or name, q]: ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            return 130
        if pick.lower() in ("q", "quit", ""):
            return 0
        raw_prof = candidates[int(pick) - 1] if (pick.isdigit() and 1 <= int(pick) <= len(candidates)) else pick

    target_name, target_cli_dir = resolve_cli_profile_dir(raw_prof)
    if target_name == "default":
        raise SystemExit("error: refusing to re-link the 'default' profile (~/.claude). Link a secondary profile onto 'default' instead.")
    if not target_cli_dir.exists():
        target_cli_dir.mkdir(parents=True, exist_ok=True) if not args.dry_run else None

    unlink_mode = bool(getattr(args, "unlink", False))

    if unlink_mode:
        links_info = inspect_profile_links(target_cli_dir, cli_dirs)
        linked_items = [x for x in links_info if x["state"] in ("linked", "broken")]
        print(f"\n{ST.bold(f'Plan: UNLINK profile {target_name!r} -> standalone')}")
        print(f"  CLI Dir  : {short_path(str(target_cli_dir))}")
        if not linked_items:
            print(f"  {ST.dim('Profile already has no shared links.')}")
            return 0
        for x in linked_items:
            copy_note = " (copy current contents locally)" if (args.copy_data and x["state"] == "linked") else " (replace with clean local dir/file)"
            print(f"  Unlink   : {x['item']} -> {x['target']}{copy_note}")
        has_desk = target_name in desk_by_name
        if has_desk:
            print(f"  Launcher : update claude-desk-{target_name} CLAUDE_CONFIG_DIR -> {short_path(str(target_cli_dir))}")
        if args.dry_run:
            print(f"\n{ST.dim('[dry-run] No changes made.')}")
            return 0
        if not args.yes:
            if not is_tty:
                raise SystemExit("error: pass --yes to confirm in non-interactive mode (or --dry-run to preview).")
            if not confirm(f"Unlink '{target_name}' into a standalone profile?"):
                print("Cancelled.")
                return 0
        for x in linked_items:
            dst = target_cli_dir / x["item"]
            real_src = Path(os.path.realpath(dst)) if (dst.is_symlink() or is_dir_link(dst)) else None
            if is_dir_link(dst):
                remove_dir_link(dst)
            elif dst.is_symlink():
                dst.unlink()
            if args.copy_data and real_src and real_src.exists():
                if real_src.is_dir():
                    shutil.copytree(real_src, dst)
                elif real_src.is_file():
                    shutil.copy2(real_src, dst)
            elif x["kind"] == "dir":
                dst.mkdir(parents=True, exist_ok=True)
        if has_desk and not args.no_bin:
            scripts = _launcher_scripts_for_profile(
                os_name, target_name, target_cli_dir, desk_by_name[target_name].desk_dir,
                with_desk=True, bin_dir=bin_dir, desk_cli_dir=target_cli_dir,
            )
            for lpath, content, is_exec in scripts:
                if "desk" in lpath.name:
                    lpath.parent.mkdir(parents=True, exist_ok=True)
                    lpath.write_text(content, encoding="utf-8")
                    if is_exec:
                        try:
                            lpath.chmod(0o755)
                        except OSError:
                            pass
        print(f"\n{ST.green(f'Done! {target_name!r} is now a standalone profile.')}")
        return 0

    # Link mode: map target_name onto base_profile
    raw_base = args.base_profile
    if not raw_base:
        base_cands = [n for n in all_names if n != target_name]
        if not base_cands:
            raise SystemExit("error: no base profile available to link onto.")
        if not is_tty:
            raise SystemExit("error: specify <base-profile> to link onto (or pass --unlink).")
        print(f"\n{ST.bold(f'Link {target_name!r} onto which base profile?')}")
        for i, n in enumerate(base_cands, 1):
            print(f"  {ST.bold(str(i))}. {ST.cyan(n)}")
        try:
            pick = input(f"\nChoose [1-{len(base_cands)} or name, q]: ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            return 130
        if pick.lower() in ("q", "quit", ""):
            return 0
        raw_base = base_cands[int(pick) - 1] if (pick.isdigit() and 1 <= int(pick) <= len(base_cands)) else pick

    base_name, base_cli_dir = resolve_cli_profile_dir(raw_base)
    if base_cli_dir == target_cli_dir:
        raise SystemExit(f"error: cannot link profile '{target_name}' onto itself.")
    if not base_cli_dir.is_dir():
        raise SystemExit(f"error: base CLI profile directory does not exist: {base_cli_dir}")

    actions: List[Tuple[str, str, Path, Path, str]] = []  # (item, kind, src, dst, status)
    conflicts: List[str] = []
    for item, kind in SHARED_CLI_ITEMS:
        src = _unroll_base_item(base_cli_dir, item)
        dst = target_cli_dir / item
        if not src.exists() and kind == "file":
            actions.append((item, kind, src, dst, "skip_missing"))
            continue
        if (dst.is_symlink() or is_dir_link(dst)) and os.path.realpath(dst) == os.path.realpath(src):
            actions.append((item, kind, src, dst, "already_linked"))
            continue
        if dst.is_symlink() or is_dir_link(dst):
            actions.append((item, kind, src, dst, "relink"))
        elif dst.exists():
            is_empty_dir = dst.is_dir() and not any(dst.iterdir())
            if is_empty_dir:
                actions.append((item, kind, src, dst, "replace_empty"))
            else:
                actions.append((item, kind, src, dst, "backup_and_link"))
                conflicts.append(item)
        else:
            actions.append((item, kind, src, dst, "create_link"))

    resolved_proj_src = _unroll_base_item(base_cli_dir, "projects")
    desk_cli_dir = Path(os.path.realpath(resolved_proj_src)).parent if resolved_proj_src.exists() else _resolve_desktop_config_dir(base_cli_dir)
    has_desk = target_name in desk_by_name

    print(f"\n{ST.bold(f'Plan: LINK profile {target_name!r} -> {base_name!r}')}")
    print(f"  Profile  : {short_path(str(target_cli_dir))}")
    print(f"  Base     : {short_path(str(base_cli_dir))}")
    for item, kind, src, dst, status in actions:
        if status == "already_linked":
            print(f"  {item:<15} {ST.green('already linked')} -> {short_path(str(src))}")
        elif status == "skip_missing":
            print(f"  {item:<15} {ST.dim('not present in base (skipped)')}")
        elif status == "backup_and_link":
            print(f"  {item:<15} {ST.yellow('backup existing local -> .pre-link-* & link')} -> {short_path(str(src))}")
        else:
            print(f"  {item:<15} link -> {short_path(str(src))}")
    if has_desk:
        print(f"  Launcher : update claude-desk-{target_name} CLAUDE_CONFIG_DIR -> {short_path(str(desk_cli_dir))}")
    if conflicts and not args.force:
        print(f"\n  {ST.yellow('Note:')} existing local item(s) ({', '.join(conflicts)}) will be backed up to .pre-link-* (pass --force to proceed).")

    if args.dry_run:
        print(f"\n{ST.dim('[dry-run] No changes made.')}")
        return 0
    if conflicts and not args.force:
        raise SystemExit(
            f"error: profile '{target_name}' already has local non-empty data for: {', '.join(conflicts)}.\n"
            f"Pass --force to safely move them to <item>.pre-link-<timestamp> backups and link to '{base_name}'."
        )
    if not args.yes:
        if not is_tty:
            raise SystemExit("error: pass --yes to confirm in non-interactive mode (or --dry-run to preview).")
        if not confirm(f"Link '{target_name}' onto '{base_name}'?"):
            print("Cancelled.")
            return 0

    target_cli_dir.mkdir(parents=True, exist_ok=True)
    ts = time.strftime("%Y%m%d-%H%M%S")
    for item, kind, src, dst, status in actions:
        if status in ("already_linked", "skip_missing"):
            continue
        if kind == "dir" and not src.exists():
            src.mkdir(parents=True, exist_ok=True)
        if status == "relink":
            if is_dir_link(dst):
                remove_dir_link(dst)
            elif dst.is_symlink():
                dst.unlink()
        elif status == "replace_empty":
            dst.rmdir()
        elif status == "backup_and_link":
            bak = dst.parent / f"{dst.name}.pre-link-{ts}"
            dst.rename(bak)
        _create_platform_link(src, dst, kind, os_name)

    if has_desk and not args.no_bin:
        scripts = _launcher_scripts_for_profile(
            os_name, target_name, target_cli_dir, desk_by_name[target_name].desk_dir,
            with_desk=True, bin_dir=bin_dir, desk_cli_dir=desk_cli_dir,
        )
        for lpath, content, is_exec in scripts:
            if "desk" in lpath.name:
                lpath.parent.mkdir(parents=True, exist_ok=True)
                lpath.write_text(content, encoding="utf-8")
                if is_exec:
                    try:
                        lpath.chmod(0o755)
                    except OSError:
                        pass

    print(f"\n{ST.green(f'Done! Linked {target_name!r} onto {base_name!r}.')}")
    if has_desk and base_name in desk_by_name:
        print(ST.dim(f"Next: run 'claudiply sync {base_name} {target_name}' to sync Desktop Code sessions too."))
    return 0


# ---------------------------------------------------------------------------
# Remote Control bridge-pointer.json inspection, rewriting, and reattach
# ---------------------------------------------------------------------------

WORKTREE_BRIDGE_MARKER = "--claude-worktrees-bridge-cse-"
BRIDGE_CONTINUE_STALE_MS = 4 * 3600 * 1000  # ~4h window for `claude remote-control --continue`


@dataclass
class BridgePointer:
    path: Path
    slug: str
    cli_profiles: List[str]
    primary_profile: str
    primary_cli_dir: Path
    session_id: str
    environment_id: str
    source: str
    pid: Optional[int]
    proc_start: str
    proc_start_ts_ms: Optional[float]
    cwd: str
    machine_id: str
    account_uuid: str
    organization_uuid: str
    account_email: str
    account_mismatch: bool
    live_pids: List[int]
    is_worktree: bool
    has_backups: bool
    raw: Dict[str, Any]

    @property
    def is_live(self) -> bool:
        return bool(self.live_pids)

    @property
    def repo_label(self) -> str:
        if self.is_worktree:
            suffix = self.slug.split(WORKTREE_BRIDGE_MARKER, 1)[1][:10]
            if self.cwd:
                # <repo>/.claude/worktrees/bridge-cse_...
                parts = Path(self.cwd).parts
                if ".claude" in parts:
                    idx = parts.index(".claude")
                    if idx > 0:
                        return f"{parts[idx - 1]} (bridge {suffix})"
            parent_slug = self.slug.split(WORKTREE_BRIDGE_MARKER, 1)[0]
            return f"{parent_slug.rsplit('-', 1)[-1]} (bridge {suffix})"
        if self.cwd:
            return Path(self.cwd).name or self.cwd
        return self.slug

    @property
    def is_stale_for_continue(self) -> bool:
        if not self.proc_start_ts_ms:
            return False
        return (time.time() * 1000.0 - self.proc_start_ts_ms) > BRIDGE_CONTINUE_STALE_MS

    @property
    def parent_slug(self) -> str:
        if self.is_worktree:
            return self.slug.split(WORKTREE_BRIDGE_MARKER, 1)[0]
        return self.slug


def _parse_proc_start_ms(proc_start: str) -> Optional[float]:
    if not proc_start:
        return None
    normalized = " ".join(proc_start.split())
    for fmt in ("%a %b %d %H:%M:%S %Y", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M:%S"):
        try:
            return datetime.strptime(normalized, fmt).timestamp() * 1000.0
        except ValueError:
            continue
    return None


def _read_cli_profile_meta(cli_dirs: Dict[str, Path]) -> Dict[str, Dict[str, str]]:
    home = Path.home()
    meta: Dict[str, Dict[str, str]] = {}
    for name, cdir in cli_dirs.items():
        cj = (home / ".claude.json") if name == "default" else (cdir / ".claude.json")
        data = load_json_safe(cj) or {}
        oa = data.get("oauthAccount") or {}
        meta[name] = {
            "accountUuid": str(oa.get("accountUuid") or ""),
            "organizationUuid": str(oa.get("organizationUuid") or ""),
            "email": str(oa.get("emailAddress") or ""),
            "remoteControlMachineId": str(data.get("remoteControlMachineId") or ""),
        }
    return meta


def _infer_cwd_from_jsonl(project_dir: Path) -> str:
    """Fallback: read `cwd` from the first few JSONL records in the newest transcript."""
    try:
        candidates = sorted(
            project_dir.glob("*.jsonl"),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
    except OSError:
        return ""
    for jf in candidates[:3]:
        try:
            with open(jf, encoding="utf-8", errors="ignore") as f:
                for i, line in enumerate(f):
                    if i >= 25:
                        break
                    s = line.strip()
                    if not s or '"cwd"' not in s:
                        continue
                    try:
                        rec = json.loads(s)
                    except Exception:
                        continue
                    cwd = rec.get("cwd")
                    if isinstance(cwd, str) and cwd:
                        return cwd
        except OSError:
            continue
    return ""


def _resolve_cli_target_dir(cli_profile_name: str, cli_dirs: Dict[str, Path]) -> Tuple[str, Path]:
    norm = normalize_profile_name(cli_profile_name)
    if norm in cli_dirs:
        return norm, cli_dirs[norm]
    matches = [n for n in sorted(cli_dirs) if n.startswith(norm)]
    if len(matches) == 1:
        return matches[0], cli_dirs[matches[0]]
    avail = ", ".join(sorted(cli_dirs)) or "(none)"
    raise SystemExit(f"error: unknown CLI profile '{cli_profile_name}'. Available: {avail}")


def discover_bridge_pointers(
    profile_filter: Optional[str] = None,
) -> Tuple[List[BridgePointer], Dict[str, Path], Dict[str, Dict[str, str]]]:
    """Scan all unique CLI projects/ directories for bridge-pointer.json files."""
    by_account, cli_dirs = discover_cli_accounts()
    cli_meta = _read_cli_profile_meta(cli_dirs)

    if profile_filter:
        pf_name, _ = _resolve_cli_target_dir(profile_filter, cli_dirs)
    else:
        pf_name = None

    # Group CLI profile names sharing the same real projects/ directory
    real_proj_to_profiles: Dict[str, Tuple[Path, List[str]]] = {}
    for pname, cdir in sorted(cli_dirs.items()):
        pdir = cdir / "projects"
        if not pdir.is_dir():
            continue
        rpath = os.path.realpath(pdir)
        entry = real_proj_to_profiles.setdefault(rpath, (Path(rpath), []))
        entry[1].append(pname)

    # Read running Claude processes once for fast live-PID checks
    procs = _list_claude_processes()

    # Pass 1: collect raw pointer records + main checkout dirs
    raw_items: List[Tuple[Path, List[str], Dict[str, Any]]] = []
    main_dirs_by_slug: Dict[str, str] = {}

    for _, (real_pdir, pnames) in sorted(real_proj_to_profiles.items()):
        if pf_name and pf_name not in pnames:
            continue
        for bp in sorted(real_pdir.glob("*/bridge-pointer.json")):
            data = load_json_safe(bp)
            if not data:
                continue
            slug = bp.parent.name
            d_val = str(data.get("dir") or "")
            if d_val and WORKTREE_BRIDGE_MARKER not in slug:
                main_dirs_by_slug[slug] = d_val
            raw_items.append((bp, pnames, data))

    # Pass 2: construct BridgePointer records
    pointers: List[BridgePointer] = []
    for bp, pnames, data in raw_items:
        slug = bp.parent.name
        is_wt = WORKTREE_BRIDGE_MARKER in slug
        sid = str(data.get("sessionId") or "")
        env_id = str(data.get("environmentId") or "")
        source = str(data.get("source") or "")
        raw_pid = data.get("pid")
        pid = int(raw_pid) if isinstance(raw_pid, int) and raw_pid > 0 else None
        proc_start = str(data.get("procStart") or "")
        proc_ts = _parse_proc_start_ms(proc_start)
        machine_id = str(data.get("machineId") or "")
        acc_uuid = str(data.get("accountUuid") or "")
        org_uuid = str(data.get("organizationUuid") or "")

        cwd = str(data.get("dir") or "")
        if not cwd and is_wt:
            parent_slug, cse_suffix = slug.split(WORKTREE_BRIDGE_MARKER, 1)
            parent_dir = main_dirs_by_slug.get(parent_slug, "")
            if parent_dir:
                cand_wt = str(Path(parent_dir) / ".claude" / "worktrees" / f"bridge-cse_{cse_suffix}")
                cwd = cand_wt
        if not cwd:
            cwd = _infer_cwd_from_jsonl(bp.parent)

        # Pick primary profile: explicit filter > matching machineId > matching accountUuid > first
        primary = pnames[0]
        if pf_name and pf_name in pnames:
            primary = pf_name
        elif machine_id:
            for pn in pnames:
                if cli_meta.get(pn, {}).get("remoteControlMachineId") == machine_id:
                    primary = pn
                    break
        elif acc_uuid:
            for pn in pnames:
                if cli_meta.get(pn, {}).get("accountUuid") == acc_uuid:
                    primary = pn
                    break

        # Account email & mismatch detection
        email = ""
        if acc_uuid:
            if acc_uuid in by_account:
                email = by_account[acc_uuid].get("email", "")
            else:
                for m in cli_meta.values():
                    if m.get("accountUuid") == acc_uuid and m.get("email"):
                        email = m["email"]
                        break
        primary_acc = cli_meta.get(primary, {}).get("accountUuid", "")
        mismatch = bool(acc_uuid and primary_acc and acc_uuid != primary_acc)

        # Match live remote-control processes
        live_pids: List[int] = []
        for ppid, pcmd in procs:
            cmd_l = pcmd.lower()
            if "remote-control" not in cmd_l:
                continue
            if sid and sid in pcmd:
                live_pids.append(ppid)
            elif pid and ppid == pid:
                live_pids.append(ppid)
        live_pids = sorted(set(live_pids))

        has_baks = any(bp.parent.glob("bridge-pointer.json.bak*"))

        pointers.append(
            BridgePointer(
                path=bp,
                slug=slug,
                cli_profiles=list(pnames),
                primary_profile=primary,
                primary_cli_dir=cli_dirs[primary],
                session_id=sid,
                environment_id=env_id,
                source=source,
                pid=pid,
                proc_start=proc_start,
                proc_start_ts_ms=proc_ts,
                cwd=cwd,
                machine_id=machine_id,
                account_uuid=acc_uuid,
                organization_uuid=org_uuid,
                account_email=email,
                account_mismatch=mismatch,
                live_pids=live_pids,
                is_worktree=is_wt,
                has_backups=has_baks,
                raw=data,
            )
        )

    # Sort: live first, then main repos before worktrees, then newest procStart
    pointers.sort(
        key=lambda p: (
            0 if p.is_live else 1,
            1 if p.is_worktree else 0,
            -(p.proc_start_ts_ms or 0.0),
            p.slug,
        )
    )
    return pointers, cli_dirs, cli_meta


def _match_bridge_pointers(pointers: Sequence[BridgePointer], query: str) -> List[BridgePointer]:
    q = query.strip()
    if not q:
        return list(pointers)
    q_low = q.lower()

    # Exact path match (bridge-pointer.json or its containing dir or repo cwd)
    exp_q = os.path.realpath(os.path.expanduser(q)) if (os.sep in q or q.startswith("~") or q.endswith(".json")) else ""
    if exp_q:
        exact_path = [
            p for p in pointers
            if os.path.realpath(str(p.path)) == exp_q
            or (p.cwd and os.path.realpath(p.cwd) == exp_q)
            or os.path.realpath(str(p.path.parent)) == exp_q
        ]
        if exact_path:
            return exact_path

    # Exact sessionId or environmentId match
    exact_id = [
        p for p in pointers
        if p.session_id.lower() == q_low or p.environment_id.lower() == q_low
    ]
    if exact_id:
        return exact_id

    # Prefix ID match
    prefix_id = [
        p for p in pointers
        if p.session_id.lower().startswith(q_low)
        or p.session_id.lower().removeprefix("session_").startswith(q_low)
        or p.environment_id.lower().startswith(q_low)
    ]
    if prefix_id:
        return prefix_id

    # Exact repo basename match (prefer non-worktree match unless none exist)
    repo_exact = [p for p in pointers if p.cwd and Path(p.cwd).name.lower() == q_low]
    if repo_exact:
        return repo_exact

    # Substring match on slug, cwd, or repo_label
    return [
        p for p in pointers
        if q_low in p.slug.lower()
        or q_low in p.cwd.lower()
        or q_low in p.repo_label.lower()
        or q_low in p.session_id.lower()
    ]


def _render_bridge_table(pointers: Sequence[BridgePointer], numbered: bool = False) -> None:
    if not pointers:
        print(ST.dim("  (no bridge-pointer.json files found)"))
        return

    w = term_width()
    num_w = 4 if numbered else 0
    stat_w = 13
    prof_w = 14
    sid_w = 18
    fixed = 2 + num_w + stat_w + prof_w + sid_w + 14
    repo_w = max(18, min(36, w - fixed))

    parts = []
    if numbered:
        parts.append(f"{'#':>3}")
    parts.append(f"{'Status':<{stat_w}}")
    parts.append(f"{'Profile(s)':<{prof_w}}")
    parts.append(f"{'Repo / Worktree':<{repo_w}}")
    parts.append(f"{'Session ID':<{sid_w}}")
    parts.append("Age")
    print(ST.dim("  " + " ".join(parts)))
    print(ST.dim("  " + "-" * min(w - 2, num_w + stat_w + prof_w + repo_w + sid_w + 12)))

    for idx, p in enumerate(pointers, 1):
        if p.is_live:
            raw_stat = f"live ({p.live_pids[0]})"
            stat_cell = ST.green(f"{raw_stat:<{stat_w}}")
        elif p.is_stale_for_continue:
            raw_stat = "stale (>4h)"
            stat_cell = ST.yellow(f"{raw_stat:<{stat_w}}")
        else:
            raw_stat = "dead"
            stat_cell = ST.dim(f"{raw_stat:<{stat_w}}")

        prof_txt = ",".join(p.cli_profiles) if len(p.cli_profiles) > 1 else p.primary_profile
        sid_short = p.session_id
        if len(sid_short) > sid_w:
            sid_short = sid_short[: sid_w - 1] + "…"
        age_txt = human_age(p.proc_start_ts_ms) if p.proc_start_ts_ms else "-"

        badges: List[str] = []
        if p.account_mismatch:
            badges.append(ST.yellow("acct-mismatch"))
        if p.has_backups:
            badges.append(ST.dim("bak"))
        badge_str = (" " + " ".join(f"[{b}]" for b in badges)) if badges else ""

        row = []
        if numbered:
            row.append(ST.bold(f"{idx:>3}"))
        row.append(stat_cell)
        row.append(ST.cyan(f"{trunc(prof_txt, prof_w):<{prof_w}}"))
        row.append(f"{trunc(p.repo_label, repo_w):<{repo_w}}")
        row.append(ST.dim(f"{sid_short:<{sid_w}}"))
        row.append(f"{age_txt:<9}")
        print("  " + " ".join(row) + badge_str)


def _prompt_bridge_pointer(pointers: Sequence[BridgePointer], prompt_text: str) -> BridgePointer:
    if not pointers:
        raise SystemExit("error: no bridge-pointer.json files found.")
    print(f"\n{ST.bold(prompt_text)}")
    _render_bridge_table(pointers, numbered=True)
    while True:
        try:
            raw = input(f"\nSelect [1-{len(pointers)}, q to quit]: ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            raise SystemExit(130)
        if raw.lower() in ("q", "quit", ""):
            raise SystemExit(0)
        if raw.isdigit():
            idx = int(raw)
            if 1 <= idx <= len(pointers):
                return pointers[idx - 1]
        print(ST.yellow("  Please enter a valid number."))


def _format_reattach_command(pointer: BridgePointer, mode: str, os_name: str) -> Tuple[str, List[str], Dict[str, str]]:
    """Return (display_cmd, argv_list, env_overrides) for reattaching a Remote Control session."""
    if mode == "continue":
        rc_args = ["remote-control", "--continue"]
    else:
        rc_args = ["remote-control", "--session-id", pointer.session_id]

    env_overrides = {"CLAUDE_CONFIG_DIR": str(pointer.primary_cli_dir)}
    argv = ["claude", *rc_args]

    cwd_str = pointer.cwd or "<repo-dir>"
    cli_short = short_path(str(pointer.primary_cli_dir))
    if os_name == "windows":
        cmd_str = (
            f'cd /d "{cwd_str}" && set "CLAUDE_CONFIG_DIR={pointer.primary_cli_dir}" && '
            f"claude {' '.join(rc_args)}"
        )
    else:
        cli_expr = f"$HOME/{pointer.primary_cli_dir.relative_to(Path.home()).as_posix()}" if str(pointer.primary_cli_dir).startswith(str(Path.home()) + os.sep) else str(pointer.primary_cli_dir)
        cmd_str = f"cd {shlex.quote(cwd_str)} && CLAUDE_CONFIG_DIR={shlex.quote(cli_expr) if ' ' in cli_expr else cli_expr} claude {' '.join(shlex.quote(a) for a in rc_args)}"
    return cmd_str, argv, env_overrides


def cmd_bridge_list(args: argparse.Namespace) -> int:
    pointers, _, _ = discover_bridge_pointers(profile_filter=args.profile)
    if args.repo:
        rq = args.repo.lower()
        pointers = [p for p in pointers if rq in p.cwd.lower() or rq in p.slug.lower() or rq in p.repo_label.lower()]
    if args.live:
        pointers = [p for p in pointers if p.is_live]
    if args.dead:
        pointers = [p for p in pointers if not p.is_live]

    if args.json:
        out = [
            {
                "path": str(p.path),
                "slug": p.slug,
                "cliProfiles": p.cli_profiles,
                "primaryProfile": p.primary_profile,
                "sessionId": p.session_id,
                "environmentId": p.environment_id,
                "source": p.source,
                "pid": p.pid,
                "procStart": p.proc_start or None,
                "livePids": p.live_pids,
                "cwd": p.cwd or None,
                "machineId": p.machine_id or None,
                "accountUuid": p.account_uuid or None,
                "organizationUuid": p.organization_uuid or None,
                "accountEmail": p.account_email or None,
                "accountMismatch": p.account_mismatch,
                "isWorktree": p.is_worktree,
                "staleForContinue": p.is_stale_for_continue,
                "hasBackups": p.has_backups,
            }
            for p in pointers
        ]
        print(json.dumps(out, indent=2))
        return 0

    scope = args.profile or "all CLI profiles"
    print(f"{ST.bold(f'Remote Control bridge pointers — {scope}')} {ST.dim(f'({len(pointers)} found)')}")
    print()
    _render_bridge_table(pointers)
    return 0


def cmd_bridge_rewrite(args: argparse.Namespace) -> int:
    is_tty = sys.stdin.isatty() and sys.stdout.isatty()
    pointers, cli_dirs, cli_meta = discover_bridge_pointers()

    if args.target:
        matches = _match_bridge_pointers(pointers, args.target)
        if args.profile and len(matches) > 1:
            pf_name, _ = _resolve_cli_target_dir(args.profile, cli_dirs)
            narrowed = [m for m in matches if pf_name in m.cli_profiles]
            if narrowed:
                matches = narrowed
        # Allow creating/rewriting an explicit path to a bridge-pointer.json that doesn't exist yet
        if not matches and args.target.endswith(".json"):
            cand_path = Path(os.path.expanduser(args.target)).resolve(strict=False)
            if cand_path.name == "bridge-pointer.json":
                prof_name = normalize_profile_name(args.profile) if args.profile else next(iter(sorted(cli_dirs)), "default")
                if prof_name not in cli_dirs:
                    raise SystemExit(f"error: unknown CLI profile '{prof_name}'.")
                bp = BridgePointer(
                    path=cand_path,
                    slug=cand_path.parent.name,
                    cli_profiles=[prof_name],
                    primary_profile=prof_name,
                    primary_cli_dir=cli_dirs[prof_name],
                    session_id="",
                    environment_id="",
                    source="standalone",
                    pid=None,
                    proc_start="",
                    proc_start_ts_ms=None,
                    cwd="",
                    machine_id="",
                    account_uuid="",
                    organization_uuid="",
                    account_email="",
                    account_mismatch=False,
                    live_pids=[],
                    is_worktree=WORKTREE_BRIDGE_MARKER in cand_path.parent.name,
                    has_backups=False,
                    raw={},
                )
                matches = [bp]
        if not matches:
            raise SystemExit(f"error: no bridge-pointer.json matched '{args.target}'. Run 'claudiply bridge list' to inspect.")
        if len(matches) > 1:
            if is_tty:
                pointer = _prompt_bridge_pointer(matches, f"Multiple bridge pointers matched '{args.target}':")
            else:
                print(f"error: '{args.target}' matched {len(matches)} bridge pointers; pass a more specific path or session ID:", file=sys.stderr)
                _render_bridge_table(matches)
                return 1
        else:
            pointer = matches[0]
    else:
        if not is_tty:
            raise SystemExit("error: specify <target> (repo name, path, or session ID) when running non-interactively.")
        pointer = _prompt_bridge_pointer(pointers, "Which bridge-pointer.json do you want to rewrite?")

    new_session_id = args.session_id
    new_env_id = args.env_id
    new_dir = args.dir
    new_source = args.source
    update_account = bool(args.update_account)
    clear_pid = bool(args.clear_pid)

    has_explicit_change = any([
        new_session_id,
        new_env_id,
        new_dir,
        new_source,
        update_account,
        clear_pid,
    ])

    if not has_explicit_change:
        if not is_tty:
            raise SystemExit("error: specify at least one field to update (--session-id, --env-id, --dir, --update-account, or --clear-pid).")
        print(f"\n{ST.bold('Editing')} {short_path(str(pointer.path))}")
        print(ST.dim("Press Enter to keep the current value."))
        try:
            in_sid = input(f"  sessionId [{pointer.session_id or '(empty)'}]: ").strip()
            in_env = input(f"  environmentId [{pointer.environment_id or '(empty)'}]: ").strip()
            in_dir = input(f"  dir [{pointer.cwd or '(unset)'}]: ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            return 130
        if in_sid:
            new_session_id = in_sid
        if in_env:
            new_env_id = in_env
        if in_dir and in_dir != pointer.cwd:
            new_dir = in_dir
        if not (new_session_id and new_session_id != pointer.session_id) and (pointer.pid or pointer.proc_start):
            if confirm("Clear stale pid/procStart fields?"):
                clear_pid = True
        if len(cli_dirs) > 1 or pointer.account_uuid:
            try:
                ans = input(
                    f"  Sync machineId/accountUuid/orgUuid from a CLI profile? [y/N]: "
                ).strip().lower()
            except (EOFError, KeyboardInterrupt):
                print()
                return 130
            if ans in ("y", "yes"):
                update_account = True
                if not args.profile:
                    names = sorted(cli_dirs.keys())
                    print(f"\n{ST.bold('Choose CLI profile for account/machine IDs:')}")
                    for i, pn in enumerate(names, 1):
                        em = cli_meta.get(pn, {}).get("email", "")
                        default_tag = " (current)" if pn == pointer.primary_profile else ""
                        print(f"  {ST.bold(str(i))}. {ST.cyan(f'{pn:<12}')} {ST.dim(em + default_tag)}")
                    while True:
                        try:
                            pk = input(f"Profile [1-{len(names)} or name, Enter={pointer.primary_profile}]: ").strip()
                        except (EOFError, KeyboardInterrupt):
                            print()
                            return 130
                        if not pk:
                            args.profile = pointer.primary_profile
                            break
                        if pk.isdigit() and 1 <= int(pk) <= len(names):
                            args.profile = names[int(pk) - 1]
                            break
                        if normalize_profile_name(pk) in cli_dirs:
                            args.profile = normalize_profile_name(pk)
                            break
                        print(ST.yellow("  Please enter a valid number or profile name."))
        if not any([new_session_id, new_env_id, new_dir, update_account, clear_pid]):
            print("No changes requested.")
            return 0

    if new_session_id and not new_session_id.startswith("session_"):
        print(ST.yellow(f"  note: sessionId usually starts with 'session_' (got '{new_session_id}')."))
    if new_env_id and not new_env_id.startswith("env_"):
        print(ST.yellow(f"  note: environmentId usually starts with 'env_' (got '{new_env_id}')."))

    updated = dict(pointer.raw)
    if new_session_id:
        updated["sessionId"] = new_session_id
    if new_env_id:
        updated["environmentId"] = new_env_id
    if new_source:
        updated["source"] = new_source
    elif "source" not in updated:
        updated["source"] = "standalone"
    if new_dir:
        updated["dir"] = os.path.expanduser(new_dir)

    if clear_pid or (new_session_id and new_session_id != pointer.session_id and not args.keep_pid):
        updated.pop("pid", None)
        updated.pop("procStart", None)

    target_prof_name = pointer.primary_profile
    if args.profile:
        target_prof_name, _ = _resolve_cli_target_dir(args.profile, cli_dirs)
    target_meta = cli_meta.get(target_prof_name, {})

    if update_account:
        if not target_meta.get("accountUuid") or not target_meta.get("organizationUuid"):
            raise SystemExit(
                f"error: CLI profile '{target_prof_name}' does not have accountUuid/organizationUuid in its .claude.json."
            )
        if target_meta.get("remoteControlMachineId"):
            updated["machineId"] = target_meta["remoteControlMachineId"]
        updated["accountUuid"] = target_meta["accountUuid"]
        updated["organizationUuid"] = target_meta["organizationUuid"]

    # Compute field diff
    all_keys = list(dict.fromkeys(list(pointer.raw.keys()) + list(updated.keys())))
    changes: List[Tuple[str, Any, Any]] = [
        (k, pointer.raw.get(k), updated.get(k))
        for k in all_keys
        if pointer.raw.get(k) != updated.get(k)
    ]

    print(f"\n{ST.bold('Plan: REWRITE bridge-pointer.json')}")
    print(f"  File    : {short_path(str(pointer.path))}")
    if pointer.cwd:
        print(f"  Repo    : {short_path(pointer.cwd)}")
    if len(pointer.cli_profiles) > 1:
        print(
            f"  {ST.yellow('Shared  :')} projects/ is shared by {', '.join(pointer.cli_profiles)} — "
            f"there is only one bridge-pointer.json for this repo."
        )
    if args.profile and not update_account and pointer.account_uuid and target_meta.get("accountUuid") and pointer.account_uuid != target_meta.get("accountUuid"):
        print(
            f"  {ST.yellow('Account :')} pointer belongs to {pointer.account_uuid[:8]}… while '{target_prof_name}' uses "
            f"{target_meta['accountUuid'][:8]}… (pass --update-account when switching accounts)."
        )
    if pointer.is_live:
        pstr = ", ".join(str(x) for x in pointer.live_pids)
        print(f"  {ST.red(f'WARNING : active remote-control process detected (PID {pstr})!')}")

    if not changes:
        print(ST.dim("\n  No fields would change."))
        return 0

    print("\n  Changes :")
    for k, old_v, new_v in changes:
        old_s = "(unset)" if old_v is None else json.dumps(old_v)
        new_s = "(removed)" if new_v is None else json.dumps(new_v)
        print(f"    {k:<18} {ST.dim(old_s)} -> {ST.cyan(new_s)}")

    bak_path = pointer.path.parent / f"bridge-pointer.json.bak-{time.strftime('%Y%m%d-%H%M%S')}"
    if pointer.path.exists() and not args.no_backup:
        print(f"  Backup  : {short_path(str(bak_path))}")

    if args.dry_run:
        print(f"\n{ST.dim('[dry-run] No changes made.')}")
        return 0

    if pointer.is_live and not args.force:
        pstr = ", ".join(str(x) for x in pointer.live_pids)
        raise SystemExit(
            f"error: refusing to rewrite bridge-pointer.json while remote-control PID {pstr} is live.\n"
            f"Stop that process first, or pass --force."
        )

    if not args.yes:
        if not is_tty:
            raise SystemExit("error: pass --yes to confirm in non-interactive mode (or --dry-run to preview).")
        if not confirm("Write updated bridge-pointer.json?"):
            print("Cancelled.")
            return 0

    if pointer.path.exists() and not args.no_backup:
        shutil.copy2(pointer.path, bak_path)
    atomic_write_json(pointer.path, updated, indent=None, mode=0o600)

    print(f"\n{ST.green('Updated bridge-pointer.json.')}")
    if updated.get("sessionId"):
        reattach_hint = f"claudiply bridge reattach {updated['sessionId']}"
        if args.profile:
            reattach_hint += f" --profile {target_prof_name}"
        print(ST.dim(f"Next: run '{reattach_hint}' (add --exec or --tmux to launch directly)."))
    return 0


def cmd_bridge_reattach(args: argparse.Namespace) -> int:
    is_tty = sys.stdin.isatty() and sys.stdout.isatty()
    pointers, cli_dirs, cli_meta = discover_bridge_pointers()

    if args.repo:
        rq = args.repo.lower()
        pointers = [p for p in pointers if rq in p.cwd.lower() or rq in p.slug.lower() or rq in p.repo_label.lower()]

    if args.all_dead:
        pool = pointers
        if args.profile:
            pf_name, _ = _resolve_cli_target_dir(args.profile, cli_dirs)
            pool = [p for p in pool if pf_name in p.cli_profiles]
        selected = [p for p in pool if not p.is_live]
        if not selected:
            print(ST.dim("No dead bridge pointers found to reattach."))
            return 0
    elif args.target:
        matches = _match_bridge_pointers(pointers, args.target)
        if args.profile and len(matches) > 1:
            pf_name, _ = _resolve_cli_target_dir(args.profile, cli_dirs)
            narrowed = [m for m in matches if pf_name in m.cli_profiles]
            if narrowed:
                matches = narrowed
        if not matches:
            raise SystemExit(f"error: no bridge-pointer.json matched '{args.target}'. Run 'claudiply bridge list' to inspect.")
        if args.include_worktrees:
            parent_slugs = {m.parent_slug for m in matches}
            selected = [p for p in pointers if p.parent_slug in parent_slugs]
        else:
            selected = matches
            if len(selected) > 1 and not args.tmux:
                # Non-tmux default: prefer exact main repo if present, else pick
                mains = [p for p in selected if not p.is_worktree]
                if len(mains) == 1 and not is_tty:
                    selected = mains
                elif is_tty and not args.yes:
                    selected = [_prompt_bridge_pointer(selected, f"Multiple bridge pointers matched '{args.target}':")]
    else:
        if not is_tty:
            raise SystemExit("error: specify <target> (repo/session ID) or --all-dead when running non-interactively.")
        dead_or_all = [p for p in pointers if not p.is_live] or pointers
        selected = [_prompt_bridge_pointer(dead_or_all, "Which Remote Control session do you want to reattach?")]
        if args.include_worktrees:
            parent_slugs = {selected[0].parent_slug}
            selected = [p for p in pointers if p.parent_slug in parent_slugs]

    # Filter out live sessions unless --force
    skipped_live = [p for p in selected if p.is_live and not args.force]
    selected = [p for p in selected if not p.is_live or args.force]
    if not selected:
        print(ST.green("All matched Remote Control session(s) are already live."))
        return 0

    # If user passed --profile, override primary profile / cli_dir on selected items for launch command
    override_prof = None
    override_cli_dir = None
    if args.profile:
        override_prof, override_cli_dir = _resolve_cli_target_dir(args.profile, cli_dirs)

    os_name = detect_os_name()
    plans: List[Tuple[BridgePointer, str, List[str], Dict[str, str], str]] = []
    for p in selected:
        eff_p = p
        if override_prof and override_cli_dir:
            eff_acc = cli_meta.get(override_prof, {}).get("accountUuid", "")
            eff_p = BridgePointer(
                **{
                    **p.__dict__,
                    "primary_profile": override_prof,
                    "primary_cli_dir": override_cli_dir,
                    "account_mismatch": bool(p.account_uuid and eff_acc and p.account_uuid != eff_acc),
                }
            )
        mode = args.mode
        if mode == "auto":
            mode = "session-id" if eff_p.session_id else "continue"
        if mode == "session-id" and not eff_p.session_id:
            print(ST.yellow(f"  skip {eff_p.repo_label}: bridge-pointer.json has no sessionId"))
            continue
        cmd_str, argv, env_ov = _format_reattach_command(eff_p, mode, os_name)
        plans.append((eff_p, cmd_str, argv, env_ov, mode))

    if not plans:
        raise SystemExit("error: no runnable Remote Control sessions found.")

    print(f"\n{ST.bold(f'Plan: REATTACH {len(plans)} Remote Control session(s)')}")
    if skipped_live:
        print(ST.dim(f"  (skipping {len(skipped_live)} already-live session(s); pass --force to include)"))

    missing_cwds: List[BridgePointer] = []
    for i, (eff_p, cmd_str, _, _, mode) in enumerate(plans, 1):
        prefix = f"  [{i}] " if len(plans) > 1 else "  "
        print(f"\n{prefix}{ST.bold(eff_p.repo_label)}  {ST.dim(eff_p.session_id)}")
        print(f"      Profile : {ST.cyan(eff_p.primary_profile)} ({short_path(str(eff_p.primary_cli_dir))})")
        print(f"      CWD     : {short_path(eff_p.cwd) if eff_p.cwd else ST.red('(unknown — missing dir field)')}")
        print(f"      Mode    : {mode}" + (ST.yellow(" (pointer >4h old; --continue may fail)") if mode == "continue" and eff_p.is_stale_for_continue else ""))
        if eff_p.cwd and not Path(eff_p.cwd).is_dir():
            missing_cwds.append(eff_p)
            print(f"      {ST.red('WARNING : working directory does not exist on disk!')}")
        if eff_p.account_mismatch:
            print(
                f"      {ST.yellow('WARNING : accountUuid mismatch!')} Pointer belongs to {eff_p.account_uuid[:8]}… "
                f"but profile '{eff_p.primary_profile}' is a different account. "
                f"Server-side session_* IDs cannot be resumed across accounts."
            )
        print(f"      Command : {cmd_str}")

    if args.dry_run:
        print(f"\n{ST.dim('[dry-run] No processes started.')}")
        return 0

    if args.exec:
        if len(plans) != 1:
            raise SystemExit(f"error: --exec requires exactly 1 target (matched {len(plans)}). Narrow the target or use --tmux.")
        eff_p, _, argv, env_ov, _ = plans[0]
        if not eff_p.cwd or not Path(eff_p.cwd).is_dir():
            raise SystemExit(f"error: working directory does not exist: {eff_p.cwd or '(unknown)'}")
        claude_bin = shutil.which("claude")
        if not claude_bin:
            raise SystemExit("error: 'claude' executable not found on PATH.")
        if not args.yes and is_tty and not confirm(f"Reattach '{eff_p.repo_label}' in this terminal?"):
            print("Cancelled.")
            return 0
        env = {**os.environ, **env_ov}
        return exec_replace(claude_bin, argv, env, eff_p.cwd)

    if args.tmux is not None:
        if os_name == "windows":
            raise SystemExit("error: --tmux is only supported on macOS and Linux.")
        tmux_bin = shutil.which("tmux")
        if not tmux_bin:
            raise SystemExit("error: 'tmux' is not installed or not on PATH.")
        if missing_cwds and not args.force:
            raise SystemExit("error: one or more target working directories do not exist (pass --force to skip them).")
        runnable = [pl for pl in plans if pl[0].cwd and Path(pl[0].cwd).is_dir()]
        if not runnable:
            raise SystemExit("error: no sessions have an existing working directory.")
        sess_name = args.tmux or "claudiply-rc"
        if not args.yes and is_tty and not confirm(f"Launch {len(runnable)} session(s) in tmux session '{sess_name}'?"):
            print("Cancelled.")
            return 0

        has_sess = subprocess.run(
            [tmux_bin, "has-session", "-t", sess_name],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        ).returncode == 0

        for idx, (eff_p, _, argv, env_ov, _) in enumerate(runnable):
            win_base = eff_p.session_id.removeprefix("session_")[:10] if eff_p.is_worktree else Path(eff_p.cwd).name
            win_name = re.sub(r"[^A-Za-z0-9_-]", "-", win_base)[:20] or f"rc-{idx}"
            shell_cmd = (
                f"CLAUDE_CONFIG_DIR={shlex.quote(env_ov['CLAUDE_CONFIG_DIR'])} "
                f"{' '.join(shlex.quote(a) for a in argv)}; "
                f"echo EXITED $?; sleep 3600"
            )
            if not has_sess and idx == 0:
                subprocess.run(
                    [tmux_bin, "new-session", "-d", "-s", sess_name, "-n", win_name, "-c", eff_p.cwd, shell_cmd],
                    check=True,
                )
                has_sess = True
            else:
                subprocess.run(
                    [tmux_bin, "new-window", "-t", sess_name, "-n", win_name, "-c", eff_p.cwd, shell_cmd],
                    check=True,
                )

        print(f"\n{ST.green(f'Started {len(runnable)} Remote Control session(s) in tmux session {sess_name!r}.')}")
        print(ST.dim(f"Attach with: tmux attach -t {sess_name}"))
        return 0

    print(ST.dim("\nTip: run the command(s) above, or re-run with --exec (single session) or --tmux [name] (batch)."))
    return 0


@dataclass
class BrokenBridgeItem:
    path: Path                        # target bridge-pointer.json path (may not exist if missing_with_backup)
    slug: str
    cli_profiles: List[str]
    primary_profile: str
    primary_cli_dir: Path
    issues: List[str]                 # e.g. corrupt_json, missing_with_backup, stale_pid, missing_dir, dead_dir, missing_ids, stale_continue, account_mismatch
    pointer: Optional[BridgePointer]  # parsed BridgePointer if valid JSON existed
    latest_valid_backup: Optional[Path]
    backup_data: Optional[Dict[str, Any]]
    inferred_cwd: str
    local_transcripts: List[Path]     # top-level UUID .jsonl transcripts in the same project dir
    jsonl_bridge_hint: Optional[Dict[str, Any]]  # latest bridge-session record from local .jsonl

    @property
    def repo_label(self) -> str:
        if self.pointer:
            return self.pointer.repo_label
        if self.inferred_cwd:
            return Path(self.inferred_cwd).name or self.inferred_cwd
        return self.slug


def _find_valid_bridge_backups(proj_dir: Path) -> List[Tuple[Path, Dict[str, Any]]]:
    """Return valid parsed bridge-pointer.json.bak* files sorted newest first."""
    baks = sorted(proj_dir.glob("bridge-pointer.json.bak*"), key=lambda p: p.stat().st_mtime, reverse=True)
    out: List[Tuple[Path, Dict[str, Any]]] = []
    for b in baks:
        if not b.is_file():
            continue
        data = load_json_safe(b)
        if isinstance(data, dict) and (data.get("sessionId") or data.get("environmentId") or data.get("dir")):
            out.append((b, data))
    return out


def _find_jsonl_bridge_hints(proj_dir: Path) -> Tuple[List[Path], Optional[Dict[str, Any]]]:
    """Find top-level UUID .jsonl transcripts and the most recent bridge-session record inside proj_dir."""
    jsonls = sorted(
        [p for p in proj_dir.glob("*.jsonl") if p.is_file() and UUID_RE.match(p.stem)],
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    hint: Optional[Dict[str, Any]] = None
    for jf in jsonls[:8]:
        for line in reversed(_read_jsonl_sample_lines(jf, quick=True)):
            if '"bridge-session"' not in line:
                continue
            try:
                rec = json.loads(line.strip())
            except Exception:
                continue
            if isinstance(rec, dict) and rec.get("type") == "bridge-session":
                hint = rec
                break
        if hint:
            break
    return jsonls, hint


def discover_broken_bridges(
    profile_filter: Optional[str] = None,
) -> Tuple[List[BrokenBridgeItem], Dict[str, Path], Dict[str, Dict[str, str]]]:
    """Diagnose corrupt, missing-with-backup, stale, or broken Remote Control bridge pointers."""
    pointers, cli_dirs, cli_meta = discover_bridge_pointers(profile_filter=profile_filter)
    by_path: Dict[str, BridgePointer] = {os.path.realpath(p.path): p for p in pointers}

    if profile_filter:
        pf_name, _ = _resolve_cli_target_dir(profile_filter, cli_dirs)
    else:
        pf_name = None

    real_proj_to_profiles: Dict[str, Tuple[Path, List[str]]] = {}
    for pname, cdir in sorted(cli_dirs.items()):
        pdir = cdir / "projects"
        if not pdir.is_dir():
            continue
        rpath = os.path.realpath(pdir)
        entry = real_proj_to_profiles.setdefault(rpath, (Path(rpath), []))
        entry[1].append(pname)

    # Map main checkout dirs for worktree CWD reconstruction
    main_dirs_by_slug: Dict[str, str] = {}
    for p in pointers:
        if p.cwd and not p.is_worktree:
            main_dirs_by_slug[p.slug] = p.cwd

    items: List[BrokenBridgeItem] = []
    seen_dirs: set = set()

    for _, (real_pdir, pnames) in sorted(real_proj_to_profiles.items()):
        if pf_name and pf_name not in pnames:
            continue
        if not real_pdir.is_dir():
            continue
        for proj_dir in sorted(real_pdir.iterdir()):
            if not proj_dir.is_dir():
                continue
            rp_dir = os.path.realpath(proj_dir)
            if rp_dir in seen_dirs:
                continue
            bp = proj_dir / "bridge-pointer.json"
            valid_baks = _find_valid_bridge_backups(proj_dir)
            has_bp = bp.exists()
            if not has_bp and not valid_baks:
                continue
            seen_dirs.add(rp_dir)

            slug = proj_dir.name
            ptr = by_path.get(os.path.realpath(bp)) if has_bp else None
            jsonls, jhint = _find_jsonl_bridge_hints(proj_dir)

            primary = ptr.primary_profile if ptr else (pf_name if (pf_name and pf_name in pnames) else pnames[0])
            inferred_cwd = ""
            if ptr and ptr.cwd:
                inferred_cwd = ptr.cwd
            elif valid_baks and valid_baks[0][1].get("dir"):
                inferred_cwd = str(valid_baks[0][1]["dir"])
            if not inferred_cwd and WORKTREE_BRIDGE_MARKER in slug:
                parent_slug, cse_suffix = slug.split(WORKTREE_BRIDGE_MARKER, 1)
                parent_dir = main_dirs_by_slug.get(parent_slug, "")
                if parent_dir:
                    inferred_cwd = str(Path(parent_dir) / ".claude" / "worktrees" / f"bridge-cse_{cse_suffix}")
            if not inferred_cwd:
                inferred_cwd = _infer_cwd_from_jsonl(proj_dir)

            issues: List[str] = []
            if not has_bp and valid_baks:
                issues.append("missing_with_backup")
            elif has_bp and ptr is None:
                issues.append("corrupt_json")
            elif ptr is not None:
                if not ptr.is_live:
                    if not ptr.session_id or not ptr.environment_id:
                        issues.append("missing_ids")
                    if ptr.pid is not None or ptr.proc_start:
                        issues.append("stale_pid")
                    if not ptr.raw.get("dir"):
                        issues.append("missing_dir")
                    if inferred_cwd and not Path(inferred_cwd).is_dir():
                        issues.append("dead_dir")
                    if ptr.is_stale_for_continue:
                        issues.append("stale_continue")
                    try:
                        age_h = (time.time() - bp.stat().st_mtime) / 3600.0
                        if age_h > 4.0 and "stale_continue" not in issues:
                            issues.append("stale_continue")
                    except OSError:
                        pass
                    if ptr.account_mismatch:
                        issues.append("account_mismatch")
                    elif not ptr.account_uuid and cli_meta.get(primary, {}).get("accountUuid"):
                        issues.append("missing_account")

            if issues:
                items.append(
                    BrokenBridgeItem(
                        path=bp,
                        slug=slug,
                        cli_profiles=list(pnames),
                        primary_profile=primary,
                        primary_cli_dir=cli_dirs[primary],
                        issues=issues,
                        pointer=ptr,
                        latest_valid_backup=valid_baks[0][0] if valid_baks else None,
                        backup_data=valid_baks[0][1] if valid_baks else None,
                        inferred_cwd=inferred_cwd,
                        local_transcripts=jsonls,
                        jsonl_bridge_hint=jhint,
                    )
                )

    return items, cli_dirs, cli_meta


def _render_broken_bridges_table(items: Sequence[BrokenBridgeItem], numbered: bool = False) -> None:
    if not items:
        print(ST.green("  No broken Remote Control bridge pointers detected."))
        return
    for idx, it in enumerate(items, 1):
        prefix = f"  {ST.bold(f'{idx:>2}')}. " if numbered else "  - "
        sid = (it.pointer.session_id if it.pointer else (it.backup_data.get("sessionId") if it.backup_data else "")) or "(missing)"
        iss_str = ", ".join(it.issues)
        tr_note = f"  ({len(it.local_transcripts)} local transcript(s))" if it.local_transcripts else ""
        print(f"{prefix}{ST.bold(it.repo_label)}  {ST.dim(sid)}  {ST.yellow('[' + iss_str + ']')}{ST.dim(tr_note)}")
        print(f"      Profile : {ST.cyan(it.primary_profile)}   File: {short_path(str(it.path))}")
        if it.inferred_cwd:
            exists_tag = "" if Path(it.inferred_cwd).is_dir() else ST.red(" (MISSING ON DISK)")
            print(f"      CWD     : {short_path(it.inferred_cwd)}{exists_tag}")


def cmd_bridge_repair(args: argparse.Namespace, desk_profiles: Optional[Sequence[DeskProfile]] = None) -> int:
    """Diagnose and repair/restore broken `claude remote-control` server session pointers."""
    is_tty = sys.stdin.isatty() and sys.stdout.isatty()
    items, cli_dirs, cli_meta = discover_broken_bridges(profile_filter=args.profile)

    if getattr(args, "json", False) and not args.target and not args.all_broken and not args.reset:
        out = [
            {
                "path": str(it.path),
                "slug": it.slug,
                "profile": it.primary_profile,
                "cliProfiles": it.cli_profiles,
                "repo": it.repo_label,
                "inferredCwd": it.inferred_cwd or None,
                "issues": it.issues,
                "latestValidBackup": str(it.latest_valid_backup) if it.latest_valid_backup else None,
                "localTranscripts": [str(p) for p in it.local_transcripts],
            }
            for it in items
        ]
        print(json.dumps(out, indent=2))
        return 0

    if not items and not args.target:
        print(ST.green("No broken Remote Control bridge pointers found."))
        return 0

    selected: List[BrokenBridgeItem] = []
    if args.all_broken:
        selected = items
    elif args.target:
        q = args.target.strip().lower()
        exp_q = os.path.realpath(os.path.expanduser(args.target)) if ("/" in args.target or "\\" in args.target or args.target.startswith("~")) else ""
        matches = [
            it for it in items
            if (exp_q and (os.path.realpath(it.path) == exp_q or os.path.realpath(it.path.parent) == exp_q or (it.inferred_cwd and os.path.realpath(it.inferred_cwd) == exp_q)))
            or q in it.slug.lower()
            or q in it.repo_label.lower()
            or (it.inferred_cwd and q in it.inferred_cwd.lower())
            or (it.pointer and (it.pointer.session_id.lower().startswith(q) or it.pointer.environment_id.lower().startswith(q)))
            or (it.backup_data and str(it.backup_data.get("sessionId") or "").lower().startswith(q))
        ]
        if not matches and args.reset:
            # Allow --reset against a healthy/dead pointer that had no static JSON issues (e.g. server expired!)
            all_ptrs, _, _ = discover_bridge_pointers(profile_filter=args.profile)
            pm = _match_bridge_pointers(all_ptrs, args.target)
            for p in pm:
                jsonls, jhint = _find_jsonl_bridge_hints(p.path.parent)
                baks = _find_valid_bridge_backups(p.path.parent)
                matches.append(
                    BrokenBridgeItem(
                        path=p.path,
                        slug=p.slug,
                        cli_profiles=p.cli_profiles,
                        primary_profile=p.primary_profile,
                        primary_cli_dir=p.primary_cli_dir,
                        issues=["reset_requested"],
                        pointer=p,
                        latest_valid_backup=baks[0][0] if baks else None,
                        backup_data=baks[0][1] if baks else None,
                        inferred_cwd=p.cwd,
                        local_transcripts=jsonls,
                        jsonl_bridge_hint=jhint,
                    )
                )
        if not matches:
            raise SystemExit(
                f"error: no broken Remote Control pointer matched '{args.target}'.\n"
                f"Run 'claudiply bridge list' or 'claudiply bridge repair --all' to inspect."
            )
        selected = matches
    else:
        if not is_tty:
            print(f"{ST.bold('Broken / degraded Remote Control bridge pointers')} {ST.dim(f'({len(items)} found)')}")
            _render_broken_bridges_table(items)
            print(ST.dim("\nRun 'claudiply bridge repair <target> --yes' or '--all --yes' to repair, or '--reset' to archive expired pointers."))
            return 0
        print(f"\n{ST.bold('Broken / degraded Remote Control bridge pointers')} {ST.dim(f'({len(items)} found)')}")
        _render_broken_bridges_table(items, numbered=True)
        try:
            pick = input(f"\nChoose item(s) to repair [1-{len(items)}, 'all', or q]: ").strip().lower()
        except (EOFError, KeyboardInterrupt):
            print()
            return 130
        if pick in ("q", "quit", ""):
            return 0
        if pick in ("a", "all"):
            selected = items
        else:
            idxs = _parse_selection(pick, len(items))
            if not idxs:
                print(ST.yellow("Invalid selection."))
                return 1
            selected = [items[i - 1] for i in idxs]

    # Resolve optional rescue-to-desktop profile
    rescue_desk: Optional[DeskProfile] = None
    if getattr(args, "rescue_to_desktop", None):
        dp_list = list(desk_profiles) if desk_profiles is not None else discover_profiles()
        rescue_desk = resolve_profile(args.rescue_to_desktop, dp_list)

    target_prof_override = None
    if args.profile:
        target_prof_override, _ = _resolve_cli_target_dir(args.profile, cli_dirs)

    # Build per-item repair actions
    actions: List[Tuple[BrokenBridgeItem, str, Optional[Dict[str, Any]], List[str]]] = []
    for it in selected:
        if it.pointer and it.pointer.is_live and not args.force:
            print(ST.yellow(f"  skip {it.repo_label}: remote-control PID {it.pointer.live_pids} is currently live (pass --force to override)"))
            continue

        eff_prof = target_prof_override or it.primary_profile
        tmeta = cli_meta.get(eff_prof, {})

        if args.reset:
            steps = [
                f"archive broken/expired {short_path(str(it.path))} -> bridge-pointer.json.bak-<timestamp> and remove active pointer",
                "allows starting a fresh `claude remote-control` server cleanly in this directory",
            ]
            if it.local_transcripts:
                steps.append(f"preserve {len(it.local_transcripts)} local CLI transcript(s) (printable resume / import-cli commands)")
            actions.append((it, "reset", None, steps))
            continue

        # Repair / restore JSON payload
        steps = []
        base_data: Dict[str, Any]
        if it.pointer is not None:
            base_data = dict(it.pointer.raw)
        elif it.backup_data is not None:
            base_data = dict(it.backup_data)
            steps.append(f"restore JSON from backup {it.latest_valid_backup.name if it.latest_valid_backup else ''}")
        else:
            base_data = {"source": "standalone"}
            steps.append("reconstruct fresh bridge-pointer.json")

        # Fill missing sessionId / environmentId from backup or flags
        if args.session_id:
            base_data["sessionId"] = args.session_id
            steps.append(f"set sessionId -> {args.session_id}")
        elif not base_data.get("sessionId") and it.backup_data and it.backup_data.get("sessionId"):
            base_data["sessionId"] = it.backup_data["sessionId"]
            steps.append(f"restore sessionId from backup ({base_data['sessionId']})")

        if args.env_id:
            base_data["environmentId"] = args.env_id
            steps.append(f"set environmentId -> {args.env_id}")
        elif not base_data.get("environmentId") and it.backup_data and it.backup_data.get("environmentId"):
            base_data["environmentId"] = it.backup_data["environmentId"]
            steps.append(f"restore environmentId from backup ({base_data['environmentId']})")

        # Clear stale pid / procStart
        if "pid" in base_data or "procStart" in base_data:
            base_data.pop("pid", None)
            base_data.pop("procStart", None)
            steps.append("clear stale pid & procStart")

        # Fix / backfill dir
        if args.dir:
            norm_dir = os.path.normpath(os.path.abspath(os.path.expanduser(args.dir)))
            base_data["dir"] = norm_dir
            steps.append(f"set dir -> {short_path(norm_dir)}")
        elif not base_data.get("dir") and it.inferred_cwd:
            base_data["dir"] = it.inferred_cwd
            steps.append(f"backfill dir -> {short_path(it.inferred_cwd)}")

        if not base_data.get("source"):
            base_data["source"] = "standalone"

        # Backfill or update account/machine identity
        if args.update_account or not base_data.get("accountUuid"):
            if tmeta.get("remoteControlMachineId"):
                base_data["machineId"] = tmeta["remoteControlMachineId"]
            if tmeta.get("accountUuid"):
                base_data["accountUuid"] = tmeta["accountUuid"]
            if tmeta.get("organizationUuid"):
                base_data["organizationUuid"] = tmeta["organizationUuid"]
            if tmeta.get("accountUuid") or tmeta.get("remoteControlMachineId"):
                steps.append(f"sync machineId/accountUuid/organizationUuid from '{eff_prof}'")

        if "stale_continue" in it.issues:
            steps.append("refresh file mtime so `claude remote-control --continue` accepts pointer")

        actions.append((it, "repair", base_data, steps))

    if not actions:
        print(ST.yellow("Nothing to repair."))
        return 0

    plan_verb = "RESET" if args.reset else "REPAIR"
    print(f"\n{ST.bold(f'Plan: {plan_verb} {len(actions)} Remote Control pointer(s)')}")
    for i, (it, kind, payload, steps) in enumerate(actions, 1):
        prefix = f"\n  [{i}] " if len(actions) > 1 else "\n  "
        print(f"{prefix}{ST.bold(it.repo_label)}  {ST.dim(short_path(str(it.path)))}")
        print(f"      Issues  : {', '.join(it.issues)}")
        for st_line in steps:
            print(f"      Action  : {st_line}")
        if payload is not None:
            if not payload.get("sessionId"):
                print(f"      {ST.yellow('Warning : no sessionId recovered (pass --session-id or use --reset to start fresh)')}")
            pdir_str = str(payload.get("dir") or "")
            if pdir_str and not Path(pdir_str).is_dir():
                print(f"      {ST.red('Warning : dir does not exist on disk: ' + short_path(pdir_str) + ' (pass --dir <new-path>)')}")
        if rescue_desk and it.local_transcripts:
            print(f"      Rescue  : import {len(it.local_transcripts)} local transcript(s) -> {rescue_desk.label()} (Desktop)")

    if args.dry_run:
        print(f"\n{ST.dim('[dry-run] No files modified.')}")
        return 0

    if not args.yes:
        if not is_tty:
            raise SystemExit("error: pass --yes to confirm in non-interactive mode (or --dry-run to preview).")
        if not confirm(f"Proceed with {'resetting' if args.reset else 'repairing'} {len(actions)} pointer(s)?"):
            print("Cancelled.")
            return 0

    ts_tag = time.strftime("%Y%m%d-%H%M%S")
    repaired_targets: List[str] = []
    all_profiles_cache = discover_all_profiles(desk_profiles or discover_profiles())

    for it, kind, payload, _ in actions:
        if it.path.exists():
            bak = it.path.parent / f"bridge-pointer.json.bak-{ts_tag}"
            shutil.copy2(it.path, bak)
        if kind == "reset":
            if it.path.exists():
                it.path.unlink()
            print(f"\n{ST.green(f'Archived & cleared broken pointer for {it.repo_label}.')}")
        else:
            assert payload is not None
            atomic_write_json(it.path, payload, indent=None, mode=0o600)
            try:
                os.utime(it.path, None)
            except OSError:
                pass
            repaired_targets.append(str(payload.get("sessionId") or it.slug))
            print(f"\n{ST.green(f'Repaired {short_path(str(it.path))}.')}")

        # Print rescue info (or import to Desktop if --rescue-to-desktop)
        if it.local_transcripts:
            src_h = next((h for h in all_profiles_cache if h.name == (target_prof_override or it.primary_profile)), None)
            if rescue_desk and src_h:
                for jf in it.local_transcripts:
                    cs = _parse_cli_session_meta(jf, src_h.name, src_h.cli_dir, it.cli_profiles, quick=False)
                    plan_c2d = build_cli_to_desk_plan("link", cs, src_h, rescue_desk)
                    if not plan_c2d.existing_desk_sid:
                        execute_cli_to_desk_plan(plan_c2d, force=args.force)
                        print(f"  {ST.green('Rescued')} {cs.cli_session_id[:8]} ({cs.title}) -> {rescue_desk.name} Desktop")
            else:
                print(f"  {ST.dim('Local transcript(s) in this directory (safe to resume locally or import to Desktop):')}")
                for jf in it.local_transcripts[:5]:
                    print(f"    - claudiply resume {jf.stem[:8]} --exec   |   claudiply import-cli {jf.stem[:8]}")

    # Optional immediate reattach after repair
    if not args.reset and repaired_targets and (args.exec or args.tmux is not None or getattr(args, "reattach", False)):
        if len(repaired_targets) == 1:
            ns = argparse.Namespace(
                target=repaired_targets[0],
                profile=args.profile,
                repo="",
                include_worktrees=False,
                all_dead=False,
                mode="auto",
                tmux=args.tmux,
                exec=args.exec,
                dry_run=False,
                yes=args.yes,
                force=args.force,
            )
            return cmd_bridge_reattach(ns)
        if args.tmux is not None:
            ns = argparse.Namespace(
                target=None,
                profile=args.profile,
                repo="",
                include_worktrees=False,
                all_dead=True,
                mode="auto",
                tmux=args.tmux,
                exec=False,
                dry_run=False,
                yes=args.yes,
                force=args.force,
            )
            return cmd_bridge_reattach(ns)

    if not args.reset and repaired_targets:
        print(ST.dim(f"\nNext: run 'claudiply bridge reattach {repaired_targets[0]} --exec' (or --tmux) to bring the server back up."))
    return 0


@dataclass
class ReconstructPointerPlan:
    path: Path
    slug: str
    repo_label: str
    cwd: str
    is_worktree: bool
    source_hint: str  # "backup", "jsonl:bridge-session", "desktop:bridgeSessionIds", "worktree"
    payload: Dict[str, Any]
    profile_name: str
    cli_dir: Path
    warnings: List[str] = field(default_factory=list)


@dataclass
class AssembleUnit:
    kind: str  # "resume-rc", "reattach-rc", "listener-rc"
    title: str
    rc_name: str
    cwd: str
    repo: str
    src_profile: str
    target_profile: str
    target_cli_dir: Path
    session_id: str
    cli_session_id: str
    command: str
    argv: List[str]
    env: Dict[str, str]
    needs_transfer: bool = False
    transfer_mode: str = ""  # "", "copy", "move"
    src_jsonl: Optional[Path] = None
    src_sub: Optional[Path] = None
    slug: str = ""
    new_cli_session_id: str = ""
    cross_account: bool = False
    reconstruct_plan: Optional[ReconstructPointerPlan] = None
    warnings: List[str] = field(default_factory=list)
    live_pids: List[int] = field(default_factory=list)


@dataclass
class AssemblePlan:
    units: List[AssembleUnit]
    reconstruct_plans: List[ReconstructPointerPlan]
    launch_mode: str  # "commands", "tmux", "bg", "exec"
    tmux_session: str
    target_profile: str
    warnings: List[str]
    script_text: str


def _sanitize_rc_name(title: str, prefix: Optional[str] = None, max_len: int = 56) -> str:
    clean = " ".join((title or "session").split()).strip()
    if prefix:
        clean = f"{prefix.strip()}: {clean}" if clean else prefix.strip()
    if len(clean) > max_len:
        clean = clean[: max_len - 1].rstrip() + "…"
    return clean or "session"


def _format_rc_resume_command(
    cli_session_id: str,
    cwd: str,
    target: ProfileHandle,
    os_name: str,
    rc_name: Optional[str] = None,
    bg: bool = False,
    permission_mode: Optional[str] = None,
    allow_account_switch: bool = False,
) -> Tuple[str, List[str], Dict[str, str]]:
    """Format a `claude [--bg] --resume <uuid> --remote-control [name]` command."""
    argv: List[str] = ["claude"]
    if bg:
        argv.append("--bg")
    argv.extend(["--resume", cli_session_id, "--remote-control"])
    if rc_name:
        argv.append(rc_name)
    if permission_mode:
        argv.extend(["--permission-mode", permission_mode])
    if allow_account_switch:
        argv.append("--allow-account-switch")

    env_override: Dict[str, str] = {"CLAUDE_CONFIG_DIR": str(target.cli_dir)}
    cwd_str = cwd or "<repo-dir>"
    tail = argv[1:]

    if os_name == "windows":
        q_tail = " ".join(f'"{a}"' if (" " in a or not a) else a for a in tail)
        if target.cli_launcher and target.name != "default":
            cmd_str = f'cd /d "{cwd_str}" && {target.cli_launcher} {q_tail}'
        elif target.name == "default" and os.path.realpath(target.cli_dir) == os.path.realpath(Path.home() / ".claude"):
            cmd_str = f'cd /d "{cwd_str}" && claude {q_tail}'
        else:
            cmd_str = f'cd /d "{cwd_str}" && set "CLAUDE_CONFIG_DIR={target.cli_dir}" && claude {q_tail}'
        return cmd_str, argv, env_override

    q_tail = " ".join(shlex.quote(a) for a in tail)
    if target.cli_launcher and target.name != "default":
        cmd_str = f"cd {shlex.quote(cwd_str)} && {shlex.quote(target.cli_launcher)} {q_tail}"
    elif target.name == "default" and os.path.realpath(target.cli_dir) == os.path.realpath(Path.home() / ".claude"):
        cmd_str = f"cd {shlex.quote(cwd_str)} && claude {q_tail}"
    else:
        cli_expr = short_path(str(target.cli_dir))
        cli_q = shlex.quote(cli_expr) if " " in cli_expr else cli_expr
        cmd_str = f"cd {shlex.quote(cwd_str)} && CLAUDE_CONFIG_DIR={cli_q} claude {q_tail}"
    return cmd_str, argv, env_override


def _format_rc_listener_command(
    cwd: str,
    target: ProfileHandle,
    os_name: str,
    spawn: str = "worktree",
    capacity: int = 32,
    permission_mode: Optional[str] = None,
    name: Optional[str] = None,
) -> Tuple[str, List[str], Dict[str, str]]:
    """Format a persistent `claude remote-control --spawn ...` server listener command."""
    argv: List[str] = ["claude", "remote-control", "--spawn", spawn, "--capacity", str(capacity)]
    if permission_mode:
        argv.extend(["--permission-mode", permission_mode])
    if name:
        argv.extend(["--name", name])

    env_override: Dict[str, str] = {"CLAUDE_CONFIG_DIR": str(target.cli_dir)}
    cwd_str = cwd or "<repo-dir>"
    tail = argv[1:]

    if os_name == "windows":
        q_tail = " ".join(f'"{a}"' if (" " in a or not a) else a for a in tail)
        if target.cli_launcher and target.name != "default":
            cmd_str = f'cd /d "{cwd_str}" && {target.cli_launcher} {q_tail}'
        elif target.name == "default" and os.path.realpath(target.cli_dir) == os.path.realpath(Path.home() / ".claude"):
            cmd_str = f'cd /d "{cwd_str}" && claude {q_tail}'
        else:
            cmd_str = f'cd /d "{cwd_str}" && set "CLAUDE_CONFIG_DIR={target.cli_dir}" && claude {q_tail}'
        return cmd_str, argv, env_override

    q_tail = " ".join(shlex.quote(a) for a in tail)
    if target.cli_launcher and target.name != "default":
        cmd_str = f"cd {shlex.quote(cwd_str)} && {shlex.quote(target.cli_launcher)} {q_tail}"
    elif target.name == "default" and os.path.realpath(target.cli_dir) == os.path.realpath(Path.home() / ".claude"):
        cmd_str = f"cd {shlex.quote(cwd_str)} && claude {q_tail}"
    else:
        cli_expr = short_path(str(target.cli_dir))
        cli_q = shlex.quote(cli_expr) if " " in cli_expr else cli_expr
        cmd_str = f"cd {shlex.quote(cwd_str)} && CLAUDE_CONFIG_DIR={cli_q} claude {q_tail}"
    return cmd_str, argv, env_override


def discover_reconstructable_bridges(
    desk_profiles: Optional[Sequence[DeskProfile]] = None,
    profile_filter: Optional[str] = None,
    repo_filter: str = "",
) -> List[ReconstructPointerPlan]:
    """Find project dirs with missing/corrupt bridge-pointer.json recoverable from backups, .jsonl bridge-session records, or Desktop metadata."""
    pointers, cli_dirs, cli_meta = discover_bridge_pointers(profile_filter=profile_filter)
    pf_name: Optional[str] = None
    if profile_filter:
        pf_name, _ = _resolve_cli_target_dir(profile_filter, cli_dirs)

    # Known valid environments/dirs by parent slug (for worktree reconstruction)
    known_env_by_slug: Dict[str, str] = {}
    known_dir_by_slug: Dict[str, str] = {}
    for p in pointers:
        if p.environment_id and not p.is_worktree:
            known_env_by_slug[p.slug] = p.environment_id
        if p.cwd and not p.is_worktree:
            known_dir_by_slug[p.slug] = p.cwd

    # Index Desktop sessions with bridgeSessionIds by cliSessionId and slug
    desk_bridge_by_cli: Dict[str, Tuple[str, str, str]] = {}  # cli_sid -> (bridge_sid, env_id, cwd)
    desk_bridge_by_slug: Dict[str, Tuple[str, str, str]] = {}
    for dp in (desk_profiles or []):
        if not dp.account_uuid:
            continue
        for ds in load_sessions(dp, include_archived=True):
            bsids = ds.raw.get("bridgeSessionIds")
            if not isinstance(bsids, list) or not bsids:
                continue
            bsid = str(bsids[-1] or "").strip()
            if not bsid:
                continue
            env_id = str(ds.raw.get("startedFromEnvironmentId") or "").strip()
            if ds.cli_session_id:
                desk_bridge_by_cli[ds.cli_session_id] = (bsid, env_id, ds.cwd)
            if ds.cwd:
                desk_bridge_by_slug[encode_project_slug(ds.cwd)] = (bsid, env_id, ds.cwd)

    real_proj_to_profiles: Dict[str, Tuple[Path, List[str]]] = {}
    for pname, cdir in sorted(cli_dirs.items()):
        pdir = cdir / "projects"
        if not pdir.is_dir():
            continue
        rpath = os.path.realpath(pdir)
        entry = real_proj_to_profiles.setdefault(rpath, (Path(rpath), []))
        entry[1].append(pname)

    rq = repo_filter.strip().lower()
    plans: List[ReconstructPointerPlan] = []
    seen_dirs: set = set()

    for _, (real_pdir, pnames) in sorted(real_proj_to_profiles.items()):
        if pf_name and pf_name not in pnames:
            continue
        for proj_dir in sorted(real_pdir.iterdir()):
            if not proj_dir.is_dir():
                continue
            rp_dir = os.path.realpath(proj_dir)
            if rp_dir in seen_dirs:
                continue
            bp = proj_dir / "bridge-pointer.json"
            existing = load_json_safe(bp) if bp.exists() else None
            # Skip directories that already have a valid pointer with sessionId
            if isinstance(existing, dict) and existing.get("sessionId"):
                continue

            slug = proj_dir.name
            is_wt = WORKTREE_BRIDGE_MARKER in slug
            valid_baks = _find_valid_bridge_backups(proj_dir)
            jsonls, jhint = _find_jsonl_bridge_hints(proj_dir)

            source_hint = ""
            sid = ""
            env_id = ""
            cwd = ""
            acc_uuid = ""
            org_uuid = ""
            machine_id = ""

            if valid_baks:
                bdata = valid_baks[0][1]
                source_hint = "backup"
                sid = str(bdata.get("sessionId") or "")
                env_id = str(bdata.get("environmentId") or "")
                cwd = str(bdata.get("dir") or "")
                acc_uuid = str(bdata.get("accountUuid") or "")
                org_uuid = str(bdata.get("organizationUuid") or "")
                machine_id = str(bdata.get("machineId") or "")
            elif jhint:
                source_hint = "jsonl:bridge-session"
                sid = str(jhint.get("bridgeSessionId") or jhint.get("remoteSessionId") or jhint.get("bridgeId") or "")
                env_id = str(jhint.get("environmentId") or jhint.get("envId") or "")
                acc_uuid = str(jhint.get("ownerAccountUuid") or jhint.get("accountUuid") or "")
                org_uuid = str(jhint.get("ownerOrganizationUuid") or jhint.get("organizationUuid") or "")
            else:
                # Try Desktop metadata hints
                for jf in jsonls:
                    if jf.stem in desk_bridge_by_cli:
                        sid, env_id, cwd = desk_bridge_by_cli[jf.stem]
                        source_hint = "desktop:bridgeSessionIds"
                        break
                if not sid and slug in desk_bridge_by_slug:
                    sid, env_id, cwd = desk_bridge_by_slug[slug]
                    source_hint = "desktop:bridgeSessionIds"

            if not sid and not (is_wt and valid_baks):
                continue

            if not cwd and is_wt:
                parent_slug, cse_suffix = slug.split(WORKTREE_BRIDGE_MARKER, 1)
                pdir_str = known_dir_by_slug.get(parent_slug, "")
                if pdir_str:
                    cwd = str(Path(pdir_str) / ".claude" / "worktrees" / f"bridge-cse_{cse_suffix}")
            if not cwd:
                cwd = _infer_cwd_from_jsonl(proj_dir)
            if not env_id and is_wt:
                parent_slug = slug.split(WORKTREE_BRIDGE_MARKER, 1)[0]
                env_id = known_env_by_slug.get(parent_slug, "")

            repo_label = Path(cwd).name if cwd else slug
            if rq and rq not in slug.lower() and rq not in cwd.lower() and rq not in repo_label.lower():
                continue

            primary = pf_name if (pf_name and pf_name in pnames) else pnames[0]
            if not pf_name and acc_uuid:
                for pn in pnames:
                    if cli_meta.get(pn, {}).get("accountUuid") == acc_uuid:
                        primary = pn
                        break

            pmeta = cli_meta.get(primary, {})
            payload: Dict[str, Any] = {
                "sessionId": sid,
                "source": "standalone",
            }
            if env_id:
                payload["environmentId"] = env_id
            if cwd:
                payload["dir"] = cwd
            if not is_wt:
                eff_mid = machine_id or pmeta.get("remoteControlMachineId", "")
                eff_acc = acc_uuid or pmeta.get("accountUuid", "")
                eff_org = org_uuid or pmeta.get("organizationUuid", "")
                if eff_mid:
                    payload["machineId"] = eff_mid
                if eff_acc:
                    payload["accountUuid"] = eff_acc
                if eff_org:
                    payload["organizationUuid"] = eff_org

            warnings: List[str] = []
            if not env_id:
                warnings.append("environmentId not present in hint (reattach via --session-id still works if server session is active)")
            if cwd and not Path(cwd).is_dir():
                warnings.append(f"inferred CWD does not exist on disk: {short_path(cwd)}")
            if acc_uuid and pmeta.get("accountUuid") and acc_uuid != pmeta["accountUuid"]:
                warnings.append(f"bridge hint belongs to another account ({acc_uuid[:8]}…)")

            seen_dirs.add(rp_dir)
            plans.append(
                ReconstructPointerPlan(
                    path=bp,
                    slug=slug,
                    repo_label=repo_label,
                    cwd=cwd,
                    is_worktree=is_wt,
                    source_hint=source_hint,
                    payload=payload,
                    profile_name=primary,
                    cli_dir=cli_dirs[primary],
                    warnings=warnings,
                )
            )
    return plans


def execute_reconstruct_pointer(plan: ReconstructPointerPlan) -> Optional[Path]:
    """Atomically write a reconstructed bridge-pointer.json (backing up any existing corrupt file first)."""
    bak_path: Optional[Path] = None
    if plan.path.exists():
        ts = datetime.now().strftime("%Y%m%d-%H%M%S")
        bak_path = plan.path.parent / f"bridge-pointer.json.bak-{ts}"
        shutil.copy2(plan.path, bak_path)
    plan.path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_json(plan.path, plan.payload, indent=2, mode=0o600)
    return bak_path


def build_assemble_plan(
    desk_profiles: Sequence[DeskProfile],
    session_queries: Sequence[str] = (),
    from_profile: Optional[str] = None,
    as_profile: Optional[str] = None,
    transfer_mode: str = "copy",
    repo_filter: str = "",
    cli_only_search: bool = False,
    with_children: bool = False,
    reconstruct: bool = False,
    reattach: bool = False,
    with_listener: bool = False,
    spawn_mode: str = "worktree",
    capacity: int = 32,
    listener_dir: Optional[str] = None,
    permission_mode: Optional[str] = None,
    name_prefix: Optional[str] = None,
    allow_account_switch: bool = False,
    launch_mode: str = "commands",
    tmux_session: str = "claudiply-rc",
) -> AssemblePlan:
    """Build a unified Remote Control reassembly plan (resumed sessions + pointer reconstruction + optional spawn listener)."""
    all_profiles = discover_all_profiles(desk_profiles)
    if not all_profiles:
        raise SystemExit("error: no Claude profiles found.")
    handle_by_name = {h.name: h for h in all_profiles}
    from_h = resolve_any_profile(from_profile, desk_profiles, all_profiles) if from_profile else None
    as_h = resolve_any_profile(as_profile, desk_profiles, all_profiles) if as_profile else None
    os_name = detect_os_name()
    running_procs = _list_claude_processes()

    # 1. Reconstructable missing/corrupt bridge pointers
    recon_plans: List[ReconstructPointerPlan] = []
    if reconstruct:
        recon_plans = discover_reconstructable_bridges(
            desk_profiles=desk_profiles,
            profile_filter=(as_h.name if as_h else (from_h.name if from_h else None)),
            repo_filter=repo_filter,
        )

    # 2. Resolve Desktop & CLI sessions to resume into Remote Control
    picked_items: List[Tuple[str, str, str, str, ProfileHandle, Path, Optional[Path], str, str]] = []
    # Tuple: (title, desk_sid, cli_sid, cwd, src_handle, src_jsonl, src_sub, slug, repo_name)
    seen_cli_keys: set = set()

    def _add_desk_session(ds: DeskSession) -> None:
        src_h = handle_by_name.get(ds.profile.name)
        if not src_h or not ds.cli_session_id:
            return
        tr = find_cli_transcript(ds.profile.projects_dir, ds.cli_session_id)
        if not tr:
            return
        slug, jf, sub = tr
        key = (os.path.realpath(jf), ds.cli_session_id)
        if key in seen_cli_keys:
            return
        seen_cli_keys.add(key)
        picked_items.append((ds.title, ds.session_id, ds.cli_session_id, ds.cwd, src_h, jf, sub, slug, ds.repo_name))

    def _add_cli_session(cs: CliSession) -> None:
        src_h = handle_by_name.get(cs.profile_name)
        if not src_h:
            return
        key = (os.path.realpath(cs.jsonl_path), cs.cli_session_id)
        if key in seen_cli_keys:
            return
        seen_cli_keys.add(key)
        picked_items.append((cs.title, "", cs.cli_session_id, cs.cwd, src_h, cs.jsonl_path, cs.subagent_dir, cs.slug, cs.repo_name))

    desk_pool_by_prof: Dict[str, List[DeskSession]] = {}
    search_desks = [from_h.desk] if (from_h and from_h.desk) else [p for p in desk_profiles if p.account_uuid]
    for dp in search_desks:
        desk_pool_by_prof[dp.name] = load_sessions(dp, include_archived=True)

    cli_pool: Optional[List[CliSession]] = None
    def _get_cli_pool() -> List[CliSession]:
        nonlocal cli_pool
        if cli_pool is None:
            cli_pool = discover_cli_sessions(desk_profiles, profile_filter=from_h, quick=True)
        return cli_pool

    if session_queries:
        for q in session_queries:
            matched_any = False
            if not cli_only_search:
                d_matches: List[DeskSession] = []
                for ds_list in desk_pool_by_prof.values():
                    d_matches.extend(match_sessions(ds_list, q))
                if d_matches:
                    matched_any = True
                    # Group matches per profile so --with-children expands cleanly
                    by_p: Dict[str, List[str]] = {}
                    for dm in d_matches:
                        by_p.setdefault(dm.profile.name, []).append(dm.session_id)
                    for pn, sids in by_p.items():
                        full_list = desk_pool_by_prof[pn]
                        expanded = collect_subtree(full_list, sids) if with_children else [s for s in full_list if s.session_id in set(sids)]
                        for ds in expanded:
                            _add_desk_session(ds)
            if not matched_any or cli_only_search:
                cm = match_cli_sessions(_get_cli_pool(), q)
                if cm:
                    matched_any = True
                    for cs in cm:
                        _add_cli_session(cs)
            if not matched_any:
                raise SystemExit(f"error: no Desktop or CLI session with a local transcript matched '{q}'.")
    elif repo_filter and not (reconstruct and reattach and not with_listener):
        rq = repo_filter.strip().lower()
        if not cli_only_search:
            for ds_list in desk_pool_by_prof.values():
                for ds in ds_list:
                    if ds.is_archived:
                        continue
                    if rq in ds.repo_name.lower() or rq in ds.cwd.lower():
                        _add_desk_session(ds)
        for cs in _get_cli_pool():
            if rq in cs.repo_name.lower() or rq in cs.cwd.lower():
                _add_cli_session(cs)

    units: List[AssembleUnit] = []
    plan_warnings: List[str] = []

    # 3. Build resume-rc units
    for title, desk_sid, cli_sid, cwd, src_h, src_jsonl, src_sub, slug, repo_name in picked_items:
        target = as_h or src_h
        shared_pdir = (
            src_h.projects_dir.exists()
            and target.projects_dir.exists()
            and os.path.realpath(src_h.projects_dir) == os.path.realpath(target.projects_dir)
        )
        cross_acct = bool(src_h.account_uuid and target.account_uuid and src_h.account_uuid != target.account_uuid)
        needs_transfer = not shared_pdir
        eff_tmode = transfer_mode if needs_transfer else ""
        eff_cli_sid = str(uuid.uuid4()) if (needs_transfer and eff_tmode == "copy") else cli_sid
        eff_allow_switch = allow_account_switch or (cross_acct and shared_pdir)
        rc_name = _sanitize_rc_name(title, prefix=name_prefix)
        use_bg = launch_mode == "bg"
        cmd_str, argv, env_ov = _format_rc_resume_command(
            eff_cli_sid,
            cwd,
            target,
            os_name,
            rc_name=rc_name,
            bg=use_bg,
            permission_mode=permission_mode,
            allow_account_switch=eff_allow_switch,
        )
        needles = [n for n in (cli_sid, desk_sid) if n]
        pids = [pid for pid, cmd in running_procs if any(n in cmd for n in needles)]
        u_warns: List[str] = []
        if not cwd or not Path(cwd).is_dir():
            u_warns.append(f"CWD does not exist on disk: {cwd or '(unknown)'}")
        if pids:
            u_warns.append(f"session appears live (PID {pids})")
        units.append(
            AssembleUnit(
                kind="resume-rc",
                title=title,
                rc_name=rc_name,
                cwd=cwd,
                repo=repo_name,
                src_profile=src_h.name,
                target_profile=target.name,
                target_cli_dir=target.cli_dir,
                session_id=desk_sid,
                cli_session_id=cli_sid,
                command=cmd_str,
                argv=argv,
                env=env_ov,
                needs_transfer=needs_transfer,
                transfer_mode=eff_tmode,
                src_jsonl=src_jsonl,
                src_sub=src_sub,
                slug=slug,
                new_cli_session_id=eff_cli_sid,
                cross_account=cross_acct,
                warnings=u_warns,
                live_pids=pids,
            )
        )

    # 4. Build reattach-rc units for reconstructed (and optionally existing dead) pointers
    if reattach:
        added_bp_paths: set = set()
        for rp in recon_plans:
            sid = str(rp.payload.get("sessionId") or "")
            if not sid:
                continue
            target = as_h or handle_by_name.get(rp.profile_name) or all_profiles[0]
            tmp_ptr = BridgePointer(
                path=rp.path, slug=rp.slug, cli_profiles=[target.name],
                primary_profile=target.name, primary_cli_dir=target.cli_dir,
                session_id=sid, environment_id=str(rp.payload.get("environmentId") or ""),
                source="standalone", pid=None, proc_start="", proc_start_ts_ms=None,
                cwd=rp.cwd, machine_id=str(rp.payload.get("machineId") or ""),
                account_uuid=str(rp.payload.get("accountUuid") or ""),
                organization_uuid=str(rp.payload.get("organizationUuid") or ""),
                account_email="", account_mismatch=False, live_pids=[],
                is_worktree=rp.is_worktree, has_backups=False, raw=rp.payload,
            )
            cmd_str, argv, env_ov = _format_reattach_command(tmp_ptr, "session-id", os_name)
            added_bp_paths.add(os.path.realpath(rp.path))
            units.append(
                AssembleUnit(
                    kind="reattach-rc",
                    title=f"Reattach {rp.repo_label}",
                    rc_name=rp.repo_label,
                    cwd=rp.cwd,
                    repo=rp.repo_label,
                    src_profile=rp.profile_name,
                    target_profile=target.name,
                    target_cli_dir=target.cli_dir,
                    session_id=sid,
                    cli_session_id="",
                    command=cmd_str,
                    argv=argv,
                    env=env_ov,
                    reconstruct_plan=rp,
                    warnings=list(rp.warnings),
                )
            )
        # Also include dead existing pointers matching repo_filter if requested without explicit session_queries
        if not session_queries:
            ptrs, _, _ = discover_bridge_pointers(profile_filter=(as_h.name if as_h else (from_h.name if from_h else None)))
            rq = repo_filter.strip().lower()
            for p in ptrs:
                if p.is_live or os.path.realpath(p.path) in added_bp_paths or not p.session_id:
                    continue
                if rq and rq not in p.cwd.lower() and rq not in p.slug.lower() and rq not in p.repo_label.lower():
                    continue
                target = as_h or handle_by_name.get(p.primary_profile) or all_profiles[0]
                eff_p = BridgePointer(**{**p.__dict__, "primary_profile": target.name, "primary_cli_dir": target.cli_dir})
                cmd_str, argv, env_ov = _format_reattach_command(eff_p, "session-id", os_name)
                u_warns = []
                if p.account_mismatch:
                    u_warns.append("accountUuid mismatch — server-side session_* IDs cannot be resumed across accounts")
                units.append(
                    AssembleUnit(
                        kind="reattach-rc",
                        title=f"Reattach {p.repo_label}",
                        rc_name=p.repo_label,
                        cwd=p.cwd,
                        repo=p.repo_label,
                        src_profile=p.primary_profile,
                        target_profile=target.name,
                        target_cli_dir=target.cli_dir,
                        session_id=p.session_id,
                        cli_session_id="",
                        command=cmd_str,
                        argv=argv,
                        env=env_ov,
                        warnings=u_warns,
                    )
                )

    # 5. Optional hybrid persistent spawn listener (`claude remote-control --spawn ...`)
    if with_listener:
        target = as_h or (handle_by_name.get(units[0].target_profile) if units else None) or from_h or all_profiles[0]
        eff_dir = ""
        if listener_dir:
            eff_dir = str(Path(os.path.normpath(os.path.abspath(os.path.expanduser(listener_dir)))))
        elif units and units[0].cwd:
            eff_dir = units[0].cwd
        elif repo_filter and Path(os.path.expanduser(repo_filter)).is_dir():
            eff_dir = str(Path(os.path.expanduser(repo_filter)).resolve())
        else:
            eff_dir = os.getcwd()
        repo_lbl = Path(eff_dir).name or eff_dir
        l_name = _sanitize_rc_name(f"{repo_lbl} server", prefix=name_prefix)
        cmd_str, argv, env_ov = _format_rc_listener_command(
            eff_dir, target, os_name, spawn=spawn_mode, capacity=capacity,
            permission_mode=permission_mode, name=l_name,
        )
        u_warns = []
        if not Path(eff_dir).is_dir():
            u_warns.append(f"listener directory does not exist on disk: {eff_dir}")
        units.append(
            AssembleUnit(
                kind="listener-rc",
                title=f"Remote Control Server ({spawn_mode}, cap {capacity})",
                rc_name=l_name,
                cwd=eff_dir,
                repo=repo_lbl,
                src_profile=target.name,
                target_profile=target.name,
                target_cli_dir=target.cli_dir,
                session_id="",
                cli_session_id="",
                command=cmd_str,
                argv=argv,
                env=env_ov,
                warnings=u_warns,
            )
        )

    if not units and not recon_plans:
        raise SystemExit(
            "error: nothing selected to assemble. Pass session ID(s)/title(s), --repo <name>, "
            "--reconstruct, or --with-listener."
        )

    if launch_mode == "bg" and any(u.kind != "resume-rc" for u in units):
        plan_warnings.append(
            "`claude --bg` applies to resumed sessions; persistent listeners / reattach servers print commands (use --tmux to host everything together)."
        )
    for u in units:
        for w in u.warnings:
            plan_warnings.append(f"{u.title}: {w}")
    for rp in recon_plans:
        for w in rp.warnings:
            plan_warnings.append(f"reconstruct {rp.repo_label}: {w}")

    # Build copy-pasteable shell script
    script_lines = [
        f"# claudiply bridge assemble ({len(units)} unit(s), mode={launch_mode})",
    ]
    for i, u in enumerate(units, 1):
        script_lines.append(f"# [{i}] {u.kind}: {u.title} ({u.target_profile})")
        script_lines.append(u.command)
    script_text = "\n".join(script_lines)

    eff_target = (as_h.name if as_h else (units[0].target_profile if units else (from_h.name if from_h else all_profiles[0].name)))
    return AssemblePlan(
        units=units,
        reconstruct_plans=recon_plans,
        launch_mode=launch_mode,
        tmux_session=tmux_session or "claudiply-rc",
        target_profile=eff_target,
        warnings=plan_warnings,
        script_text=script_text,
    )


def execute_assemble_plan(
    plan: AssemblePlan,
    force: bool = False,
) -> Dict[str, Any]:
    """Execute disk preparations (pointer reconstruction + cross-profile transfers) and launch mode."""
    reconstructed: List[str] = []
    transferred: List[str] = []
    launched: List[Dict[str, Any]] = []
    notes: List[str] = []

    # 1. Reconstruct missing/corrupt bridge-pointer.json files
    for rp in plan.reconstruct_plans:
        execute_reconstruct_pointer(rp)
        reconstructed.append(f"{rp.repo_label} ({rp.source_hint}) -> {short_path(str(rp.path))}")

    # 2. Cross-family transcript transfers (isolated projects/ -> target profile projects/)
    for u in plan.units:
        if u.kind != "resume-rc" or not u.needs_transfer or not u.src_jsonl:
            continue
        dst_jsonl = u.target_cli_dir / "projects" / u.slug / f"{u.new_cli_session_id}.jsonl"
        dst_sub = u.target_cli_dir / "projects" / u.slug / u.new_cli_session_id
        if dst_jsonl.exists() and not force:
            raise SystemExit(
                f"error: destination transcript already exists: {short_path(str(dst_jsonl))} (pass --force to overwrite)."
            )
        _copy_jsonl_rewriting_session_id(
            u.src_jsonl,
            dst_jsonl,
            u.cli_session_id,
            u.new_cli_session_id,
            strip_bridge_sessions=u.cross_account,
        )
        if u.src_sub and u.src_sub.is_dir():
            _copy_subagent_dir(
                u.src_sub,
                dst_sub,
                u.cli_session_id,
                u.new_cli_session_id,
                strip_bridge_sessions=u.cross_account,
            )
        if u.transfer_mode == "move":
            try:
                u.src_jsonl.unlink()
            except OSError:
                pass
            if u.src_sub and u.src_sub.is_dir():
                shutil.rmtree(u.src_sub, ignore_errors=True)
        transferred.append(f"{u.transfer_mode} {u.src_profile} -> {u.target_profile}: {u.new_cli_session_id[:8]}.jsonl")

    os_name = detect_os_name()

    # 3. Launch units according to launch_mode
    if plan.launch_mode == "commands":
        notes.append("Prepared commands/script without starting processes.")
    elif plan.launch_mode == "tmux":
        if os_name == "windows":
            raise SystemExit("error: --tmux is only supported on macOS and Linux.")
        tmux_bin = shutil.which("tmux")
        if not tmux_bin:
            raise SystemExit("error: 'tmux' is not installed or not on PATH.")
        runnable = [u for u in plan.units if u.cwd and Path(u.cwd).is_dir()]
        if len(runnable) < len(plan.units) and not force:
            missing = [u.cwd or "(unknown)" for u in plan.units if not u.cwd or not Path(u.cwd).is_dir()]
            raise SystemExit(f"error: working directory missing for {missing[0]} (pass --force to skip missing).")
        if not runnable:
            raise SystemExit("error: no units have an existing working directory to launch.")

        sess_name = plan.tmux_session or "claudiply-rc"
        has_sess = subprocess.run(
            [tmux_bin, "has-session", "-t", sess_name],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        ).returncode == 0

        # Launch listener windows first so server sits on window 0
        ordered = sorted(runnable, key=lambda u: (0 if u.kind == "listener-rc" else 1))
        for idx, u in enumerate(ordered):
            base_lbl = "rc-server" if u.kind == "listener-rc" else (u.repo or u.rc_name)
            win_name = re.sub(r"[^A-Za-z0-9_-]", "-", base_lbl)[:18] or f"rc-{idx}"
            if idx > 0:
                win_name = f"{win_name[:14]}-{idx}"
            shell_cmd = (
                f"CLAUDE_CONFIG_DIR={shlex.quote(u.env['CLAUDE_CONFIG_DIR'])} "
                f"{' '.join(shlex.quote(a) for a in u.argv)}; "
                f"echo EXITED $?; sleep 3600"
            )
            if not has_sess and idx == 0:
                subprocess.run(
                    [tmux_bin, "new-session", "-d", "-s", sess_name, "-n", win_name, "-c", u.cwd, shell_cmd],
                    check=True,
                )
                has_sess = True
            else:
                subprocess.run(
                    [tmux_bin, "new-window", "-t", sess_name, "-n", win_name, "-c", u.cwd, shell_cmd],
                    check=True,
                )
            launched.append({"kind": u.kind, "title": u.title, "window": win_name, "tmux": sess_name})
        notes.append(f"Started {len(ordered)} window(s) in tmux session '{sess_name}'. Attach with: tmux attach -t {sess_name}")

    elif plan.launch_mode == "bg":
        claude_bin = shutil.which("claude")
        if not claude_bin:
            raise SystemExit("error: 'claude' executable not found on PATH.")
        for u in plan.units:
            if u.kind != "resume-rc":
                notes.append(f"Run manually (non-bg unit): {u.command}")
                continue
            if not u.cwd or not Path(u.cwd).is_dir():
                if not force:
                    raise SystemExit(f"error: working directory does not exist: {u.cwd or '(unknown)'}")
                continue
            env = {**os.environ, **u.env}
            proc = subprocess.run(
                [claude_bin, *u.argv[1:]],
                cwd=u.cwd,
                env=env,
                text=True,
                capture_output=True,
            )
            if proc.returncode != 0:
                err_msg = (proc.stderr or proc.stdout or f"exit {proc.returncode}").strip()
                raise SystemExit(f"error: failed launching background session '{u.title}': {err_msg}")
            out_line = (proc.stdout or "").strip().splitlines()[0] if (proc.stdout or "").strip() else "started"
            launched.append({"kind": u.kind, "title": u.title, "output": out_line})
        if launched:
            notes.append(f"Started {len(launched)} background Remote Control session(s). Inspect with: claude agents")

    elif plan.launch_mode == "exec":
        if len(plan.units) != 1:
            raise SystemExit(f"error: --exec requires exactly 1 assembled unit (got {len(plan.units)}). Use --tmux or --bg for multiple sessions.")
        u = plan.units[0]
        if not u.cwd or not Path(u.cwd).is_dir():
            raise SystemExit(f"error: working directory does not exist: {u.cwd or '(unknown)'}")
        claude_bin = shutil.which("claude")
        if not claude_bin:
            raise SystemExit("error: 'claude' executable not found on PATH.")
        env = {**os.environ, **u.env}
        rc = exec_replace(claude_bin, u.argv, env, u.cwd)
        return {"exitCode": rc, "reconstructed": reconstructed, "transferred": transferred, "launched": launched, "notes": notes}

    return {
        "exitCode": 0,
        "reconstructed": reconstructed,
        "transferred": transferred,
        "launched": launched,
        "notes": notes,
        "script": plan.script_text,
    }


def cmd_bridge_assemble(args: argparse.Namespace, desk_profiles: Optional[Sequence[DeskProfile]] = None) -> int:
    """Reassemble Desktop/CLI sessions, reconstructed bridge pointers, and/or a persistent spawn listener into Remote Control."""
    is_tty = sys.stdin.isatty() and sys.stdout.isatty()
    dp_list = list(desk_profiles) if desk_profiles is not None else discover_profiles()

    launch_mode = "commands"
    if getattr(args, "exec", False):
        launch_mode = "exec"
    elif getattr(args, "bg", False):
        launch_mode = "bg"
    elif getattr(args, "tmux", None) is not None:
        launch_mode = "tmux"

    sessions_arg = list(getattr(args, "sessions", None) or [])
    repo_arg = str(getattr(args, "repo", "") or "")
    reconstruct = bool(getattr(args, "reconstruct", False))
    reattach = bool(getattr(args, "reattach", False))
    with_listener = bool(getattr(args, "with_listener", False))

    # Interactive selection when called bare on a TTY
    if not sessions_arg and not repo_arg and not reconstruct and not with_listener:
        if not is_tty:
            raise SystemExit(
                "error: specify session ID(s)/title(s), --repo <name>, --reconstruct, or --with-listener."
            )
        all_p = discover_all_profiles(dp_list)
        if not all_p:
            raise SystemExit("error: no Claude profiles found.")
        src_p = prompt_any_profile("Which profile has the session(s) to reassemble into Remote Control?", all_p)
        args.from_profile = src_p.name
        if src_p.desk:
            picked = prompt_sessions(src_p.desk, include_archived=False)
            sessions_arg = [s.session_id for s in picked]
        else:
            cpool = discover_cli_sessions(dp_list, profile_filter=src_p, quick=True)
            if not cpool:
                raise SystemExit(f"error: no CLI sessions found in '{src_p.name}'.")
            picked_c = prompt_cli_sessions(cpool, f"CLI sessions in {src_p.label()}", single=False)
            sessions_arg = [c.cli_session_id for c in picked_c]
            args.cli = True
        with_listener = confirm("Also include a persistent `claude remote-control --spawn=worktree` listener?")

    plan = build_assemble_plan(
        desk_profiles=dp_list,
        session_queries=sessions_arg,
        from_profile=getattr(args, "from_profile", None),
        as_profile=getattr(args, "as_profile", None),
        transfer_mode=str(getattr(args, "transfer", "copy") or "copy"),
        repo_filter=repo_arg,
        cli_only_search=bool(getattr(args, "cli", False)),
        with_children=bool(getattr(args, "with_children", False)),
        reconstruct=reconstruct,
        reattach=reattach,
        with_listener=with_listener,
        spawn_mode=str(getattr(args, "spawn", "worktree") or "worktree"),
        capacity=int(getattr(args, "capacity", 32) or 32),
        listener_dir=getattr(args, "listener_dir", None),
        permission_mode=getattr(args, "permission_mode", None),
        name_prefix=getattr(args, "name_prefix", None),
        allow_account_switch=bool(getattr(args, "allow_account_switch", False)),
        launch_mode=launch_mode,
        tmux_session=str(getattr(args, "tmux", None) or "claudiply-rc"),
    )

    if getattr(args, "json", False) and (args.dry_run or launch_mode == "commands"):
        out = {
            "launchMode": plan.launch_mode,
            "tmuxSession": plan.tmux_session,
            "targetProfile": plan.target_profile,
            "reconstruct": [
                {
                    "path": str(rp.path),
                    "slug": rp.slug,
                    "repo": rp.repo_label,
                    "cwd": rp.cwd,
                    "sourceHint": rp.source_hint,
                    "payload": rp.payload,
                    "warnings": rp.warnings,
                }
                for rp in plan.reconstruct_plans
            ],
            "units": [
                {
                    "kind": u.kind,
                    "title": u.title,
                    "rcName": u.rc_name,
                    "repo": u.repo,
                    "cwd": u.cwd,
                    "srcProfile": u.src_profile,
                    "targetProfile": u.target_profile,
                    "sessionId": u.session_id,
                    "cliSessionId": u.cli_session_id,
                    "newCliSessionId": u.new_cli_session_id,
                    "needsTransfer": u.needs_transfer,
                    "transferMode": u.transfer_mode,
                    "command": u.command,
                    "argv": u.argv,
                    "warnings": u.warnings,
                }
                for u in plan.units
            ],
            "warnings": plan.warnings,
            "script": plan.script_text,
        }
        print(json.dumps(out, indent=2))
        if args.dry_run:
            return 0

    if not getattr(args, "json", False):
        print(f"\n{ST.bold(f'Plan: ASSEMBLE Remote Control Server Fleet ({len(plan.units)} unit(s), mode={plan.launch_mode})')}")
        if plan.reconstruct_plans:
            print(f"\n  {ST.cyan(f'Reconstruct {len(plan.reconstruct_plans)} missing/corrupt bridge-pointer.json:')}")
            for rp in plan.reconstruct_plans:
                sid = rp.payload.get("sessionId", "")
                print(f"    - {ST.bold(rp.repo_label)}  {ST.dim(sid)}  ({rp.source_hint}) -> {short_path(str(rp.path))}")
        for idx, u in enumerate(plan.units, 1):
            tag = ST.green(u.kind) if u.kind == "resume-rc" else (ST.cyan(u.kind) if u.kind == "listener-rc" else ST.yellow(u.kind))
            print(f"\n  [{idx}] {ST.bold(u.title)}  [{tag}]")
            print(f"      Profile : {ST.cyan(u.target_profile)}" + (f" (from {u.src_profile}, {u.transfer_mode} transcript)" if u.needs_transfer else ""))
            print(f"      CWD     : {short_path(u.cwd) if u.cwd else ST.red('(unknown)')}")
            print(f"      Command : {u.command}")
        for w in plan.warnings:
            print(f"\n  {ST.yellow('WARNING :')} {w}")

    if args.dry_run:
        if not getattr(args, "json", False):
            print(f"\n{ST.dim('[dry-run] No files written and no processes started.')}")
        return 0

    needs_confirm = bool(plan.reconstruct_plans or any(u.needs_transfer for u in plan.units) or plan.launch_mode != "commands")
    if needs_confirm and not args.yes and is_tty:
        if not confirm(f"Apply reassembly plan ({len(plan.units)} unit(s), mode={plan.launch_mode})?"):
            print("Cancelled.")
            return 0

    res = execute_assemble_plan(plan, force=bool(getattr(args, "force", False)))
    if getattr(args, "json", False):
        print(json.dumps(res, indent=2))
        return int(res.get("exitCode", 0))

    for ln in res.get("reconstructed", []):
        print(f"  {ST.green('reconstructed')} {ln}")
    for ln in res.get("transferred", []):
        print(f"  {ST.cyan('transferred')} {ln}")
    for ln in res.get("notes", []):
        print(f"\n{ST.green(ln)}")
    if plan.launch_mode == "commands":
        print(ST.dim("\nTip: run the commands above, or add --tmux [name], --bg, or --exec (single target) to launch directly."))
    return int(res.get("exitCode", 0))


def run_bridge_wizard(dry_run: bool = False, desk_profiles: Optional[Sequence[DeskProfile]] = None) -> int:
    """Interactive submenu for inspecting, rewriting, repairing, and reattaching bridge-pointer.json files."""
    os_name = detect_os_name()
    while True:
        pointers, cli_dirs, cli_meta = discover_bridge_pointers()
        broken, _, _ = discover_broken_bridges()
        print()
        print(f"{ST.bold('Remote Control bridge pointers')} {ST.dim(f'({len(pointers)} found, {len(broken)} with issues)')}")
        print()
        _render_bridge_table(pointers)
        corrupt_or_missing = [b for b in broken if "corrupt_json" in b.issues or "missing_with_backup" in b.issues]
        if corrupt_or_missing:
            print(f"\n{ST.yellow(f'Broken / missing pointers ({len(corrupt_or_missing)} recoverable):')}")
            _render_broken_bridges_table(corrupt_or_missing)
        if not pointers and not broken:
            return 0

        dead_count = sum(1 for p in pointers if not p.is_live)
        print(f"\n{ST.bold('Remote Control actions')}")
        if pointers:
            print(f"  {ST.bold('1')}. Rewrite a bridge-pointer.json (sessionId / envId / account)")
            print(f"  {ST.bold('2')}. Reattach a Remote Control session (or repo + worktrees)")
            if dead_count:
                print(f"  {ST.bold('3')}. Reattach all dead session(s) ({dead_count})")
        if broken:
            print(f"  {ST.bold('4')}. Repair / restore broken Remote Control server session(s) ({len(broken)})")
        print(f"  {ST.bold('5')}. Reset an expired server pointer & rescue local transcripts")
        print(f"  {ST.bold('6')}. Assemble Desktop/CLI sessions (+ optional spawn listener) into Remote Control")
        print(f"  {ST.bold('r')}. Refresh list")
        print(f"  {ST.bold('q')}. Back / quit")

        try:
            choice = input("\nChoose: ").strip().lower()
        except (EOFError, KeyboardInterrupt):
            print()
            return 130

        if choice in ("q", "quit", "b", "back", ""):
            return 0
        if choice in ("r", "refresh"):
            continue

        if choice in ("1", "rewrite", "edit") and pointers:
            ns = argparse.Namespace(
                target=None, profile=None, session_id=None, env_id=None,
                dir=None, source=None, update_account=False, clear_pid=False,
                keep_pid=False, no_backup=False, dry_run=dry_run, yes=False, force=False,
            )
            cmd_bridge_rewrite(ns)
            continue

        if choice in ("4", "repair", "restore", "heal", "fix"):
            ns = argparse.Namespace(
                target=None, profile=None, dir=None, session_id=None, env_id=None,
                update_account=False, all_broken=False, reset=False,
                rescue_to_desktop=None, reattach=False, tmux=None, exec=False,
                dry_run=dry_run, yes=False, force=False, json=False,
            )
            cmd_bridge_repair(ns, desk_profiles=desk_profiles)
            continue

        if choice in ("5", "reset", "rescue"):
            pool_t = pointers
            tgt: Optional[str] = None
            if pool_t:
                picked = _prompt_bridge_pointer(pool_t, "Which expired Remote Control pointer do you want to archive & reset?")
                tgt = picked.session_id or picked.slug
            elif broken:
                tgt = broken[0].slug
            rescue_prof: Optional[str] = None
            dp_list = list(desk_profiles) if desk_profiles is not None else discover_profiles()
            signed_dp = [p for p in dp_list if p.account_uuid]
            if signed_dp and confirm("Also import local transcript(s) from that directory into Claude Desktop?"):
                rescue_prof = prompt_profile("Target Claude Desktop profile", dp_list).name
            ns = argparse.Namespace(
                target=tgt, profile=None, dir=None, session_id=None, env_id=None,
                update_account=False, all_broken=False, reset=True,
                rescue_to_desktop=rescue_prof, reattach=False, tmux=None, exec=False,
                dry_run=dry_run, yes=False, force=False, json=False,
            )
            cmd_bridge_repair(ns, desk_profiles=dp_list)
            continue

        if choice in ("6", "assemble", "serve", "fleet"):
            ns = argparse.Namespace(
                sessions=[], from_profile=None, as_profile=None, transfer="copy",
                repo="", cli=False, with_children=True, reconstruct=False, reattach=False,
                with_listener=False, spawn="worktree", capacity=32, listener_dir=None,
                permission_mode=None, name_prefix=None, allow_account_switch=False,
                tmux=None, bg=False, exec=False, json=False, dry_run=dry_run, yes=False, force=False,
            )
            cmd_bridge_assemble(ns, desk_profiles=desk_profiles)
            continue

        if (choice in ("2", "reattach", "attach") or (choice == "3" and dead_count)) and pointers:
            all_dead = choice == "3"
            target_arg: Optional[str] = None
            inc_wt = False
            chosen_prof: Optional[str] = None

            if not all_dead:
                pool = [p for p in pointers if not p.is_live] or pointers
                picked = _prompt_bridge_pointer(pool, "Which Remote Control session do you want to reattach?")
                target_arg = picked.session_id or picked.slug
                siblings = [p for p in pointers if p.parent_slug == picked.parent_slug and p.path != picked.path]
                if siblings:
                    inc_wt = confirm(f"Include {len(siblings)} sibling bridge worktree(s) for this repo?")
                if len(cli_dirs) > 1:
                    try:
                        p_in = input(f"\nRun under CLI profile [Enter={picked.primary_profile}]: ").strip()
                    except (EOFError, KeyboardInterrupt):
                        print()
                        return 130
                    if p_in:
                        chosen_prof = p_in

            try:
                mode_in = input("Mode: [1] --session-id (default, bypasses ~4h cutoff)  [2] --continue: ").strip().lower()
            except (EOFError, KeyboardInterrupt):
                print()
                return 130
            mode = "continue" if mode_in in ("2", "continue", "c") else "session-id"

            use_exec = False
            tmux_sess: Optional[str] = None
            single_likely = (not all_dead) and (not inc_wt)
            print("\nHow would you like to reattach?")
            print(f"  {ST.bold('1')}. Print shell command(s) only")
            opt_idx = 2
            exec_opt = ""
            tmux_opt = ""
            if single_likely:
                exec_opt = str(opt_idx)
                print(f"  {ST.bold(exec_opt)}. Replace this terminal (--exec)")
                opt_idx += 1
            if os_name != "windows" and shutil.which("tmux"):
                tmux_opt = str(opt_idx)
                print(f"  {ST.bold(tmux_opt)}. Launch in detached tmux session (--tmux)")
            try:
                launch_pick = input("Choose [default 1]: ").strip() or "1"
            except (EOFError, KeyboardInterrupt):
                print()
                return 130

            if exec_opt and launch_pick == exec_opt:
                use_exec = True
            elif tmux_opt and launch_pick == tmux_opt:
                try:
                    tname = input("tmux session name [claudiply-rc]: ").strip()
                except (EOFError, KeyboardInterrupt):
                    print()
                    return 130
                tmux_sess = tname or "claudiply-rc"

            ns = argparse.Namespace(
                target=target_arg, profile=chosen_prof, repo="",
                include_worktrees=inc_wt, all_dead=all_dead, mode=mode,
                tmux=tmux_sess, exec=use_exec, dry_run=dry_run, yes=False, force=False,
            )
            rc = cmd_bridge_reattach(ns)
            if use_exec:
                return rc
            continue

        print(ST.yellow("  Please choose a valid option."))


def cmd_bridge(args: argparse.Namespace, desk_profiles: Optional[Sequence[DeskProfile]] = None) -> int:
    action = getattr(args, "bridge_cmd", None)
    if action is None:
        if sys.stdin.isatty() and sys.stdout.isatty():
            return run_bridge_wizard(dry_run=bool(getattr(args, "dry_run", False)), desk_profiles=desk_profiles)
        args.profile = None
        args.repo = ""
        args.live = False
        args.dead = False
        args.json = False
        return cmd_bridge_list(args)
    if action in ("list", "ls"):
        if not hasattr(args, "profile"):
            args.profile = None
            args.repo = ""
            args.live = False
            args.dead = False
            args.json = False
        return cmd_bridge_list(args)
    if action in ("rewrite", "set", "edit"):
        return cmd_bridge_rewrite(args)
    if action in ("reattach", "attach"):
        return cmd_bridge_reattach(args)
    if action in ("repair", "restore", "heal", "fix"):
        return cmd_bridge_repair(args, desk_profiles=desk_profiles)
    if action in ("assemble", "serve", "fleet"):
        return cmd_bridge_assemble(args, desk_profiles=desk_profiles)
    raise SystemExit(f"error: unknown bridge subcommand '{action}'.")


def run_doctor_checks(
    profiles: Sequence[DeskProfile],
    desk_root: Optional[Path] = None,
) -> List[Dict[str, Optional[str]]]:
    """Run health checks across CLI binaries, launchers, CLI symlinks, and Desktop session dirs."""
    results: List[Dict[str, Optional[str]]] = []
    os_name = detect_os_name()
    home = Path.home()

    def add(level: str, check: str, message: str, fix: Optional[str] = None) -> None:
        results.append({"level": level, "check": check, "message": message, "fix": fix})

    # 1. Claude CLI binary on PATH
    claude_bin = shutil.which("claude")
    if claude_bin:
        add("ok", "claude-cli", f"Claude CLI found at {short_path(claude_bin)}")
    else:
        add(
            "warn",
            "claude-cli",
            "Claude CLI ('claude') was not found on PATH.",
            "Install Claude Code CLI or add its bin directory to PATH.",
        )

    # 2. Launcher bin dir on PATH
    path_entries = {
        os.path.normcase(os.path.normpath(os.path.expanduser(p)))
        for p in os.environ.get("PATH", "").split(os.pathsep)
        if p
    }
    candidate_bins = [home / "bin", home / ".local" / "bin"]
    active_bin_dirs = [
        d for d in candidate_bins
        if d.is_dir() and any(d.glob("claude-*"))
    ]
    if not active_bin_dirs:
        active_bin_dirs = [default_bin_dir(os_name)]
    missing_path_bins = [
        d for d in active_bin_dirs
        if os.path.normcase(os.path.normpath(str(d))) not in path_entries
    ]
    if missing_path_bins:
        dirs_str = ", ".join(short_path(str(d)) for d in missing_path_bins)
        fix_cmd = (
            f'Add {dirs_str} to your PATH (e.g. export PATH="{missing_path_bins[0]}:$PATH")'
            if os_name != "windows"
            else f"Add {missing_path_bins[0]} to your User PATH environment variable."
        )
        add("warn", "path", f"Launcher bin directory not on PATH: {dirs_str}", fix_cmd)
    else:
        add("ok", "path", f"Launcher bin directory on PATH ({', '.join(short_path(str(d)) for d in active_bin_dirs)})")

    # 3. Desktop symlink trap (ENOTDIR) + launcher CLAUDE_CONFIG_DIR check
    proj_real_map: Dict[str, List[DeskProfile]] = {}
    for p in profiles:
        if p.projects_dir.exists():
            proj_real_map.setdefault(os.path.realpath(p.projects_dir), []).append(p)

    for p in profiles:
        if p.sessions_dir and is_dir_link(p.sessions_dir):
            all_peers = [
                other.name for other in profiles
                if other.name != p.name
                and other.projects_dir.exists()
                and p.projects_dir.exists()
                and os.path.realpath(other.projects_dir) == os.path.realpath(p.projects_dir)
                and other.sessions_dir
                and not is_dir_link(other.sessions_dir)
            ]
            peer = all_peers[0] if all_peers else None
            fix = (
                f"Quit Claude Desktop ({p.name}), then run: claudiply sync {peer} {p.name}"
                if peer
                else f"Quit Claude Desktop ({p.name}), then run: claudiply unshare {p.name} --copy-sessions"
            )
            add(
                "error",
                "desk-sessions-link",
                f"Desktop profile '{p.name}' uses a symlinked claude-code-sessions directory (causes ENOTDIR save errors).",
                fix,
            )
        elif is_dir_link(p.side_notes_dir):
            add(
                "error",
                "desk-notes-link",
                f"Desktop profile '{p.name}' uses a symlinked side-session-notes directory.",
                f"Quit Claude Desktop ({p.name}), then run: claudiply unshare {p.name} --copy-sessions",
            )

        if p.name != "default":
            wrapper = f"claude-desk-{p.name}"
            for bdir in (home / "bin", home / ".local" / "bin"):
                for fn in (wrapper, f"{wrapper}.cmd"):
                    cand = bdir / fn
                    if cand.is_file():
                        txt = cand.read_text(encoding="utf-8", errors="ignore")
                        if fn == wrapper and (bdir / f"{wrapper}.cmd").is_file() and f"{wrapper}.cmd" in txt:
                            continue  # Git Bash shim delegating to .cmd wrapper (checked below)
                        if "CLAUDE_CONFIG_DIR" not in txt:
                            suggested = _resolve_desktop_config_dir(home / f".claude-{p.name}")
                            add(
                                "warn",
                                "desk-launcher-env",
                                f"{short_path(str(cand))} does not set CLAUDE_CONFIG_DIR (Desktop Code tab falls back to ~/.claude).",
                                f"Update {short_path(str(cand))} to pass CLAUDE_CONFIG_DIR={short_path(str(suggested))}.",
                            )
                        else:
                            m = re.search(
                                r'CLAUDE_CONFIG_DIR\s*=\s*(?:"([^"]+)"|\'([^\']+)\'|([^\s"]+))',
                                txt,
                            )
                            if m:
                                raw_cfg = next(g for g in m.groups() if g is not None)
                                raw_cfg = raw_cfg.replace("$HOME", str(home)).replace("%USERPROFILE%", str(home))
                                cfg_dir = Path(os.path.expanduser(raw_cfg))
                                proj_path = cfg_dir / "projects"
                                if proj_path.is_symlink() or is_dir_link(proj_path):
                                    real_base = Path(os.path.realpath(proj_path)).parent
                                    add(
                                        "error",
                                        "desk-launcher-symlink-projects",
                                        f"{short_path(str(cand))} points CLAUDE_CONFIG_DIR to {short_path(str(cfg_dir))}, whose projects/ is a symlink (Claude Desktop refuses to start sessions).",
                                        f"Change CLAUDE_CONFIG_DIR in {short_path(str(cand))} to {short_path(str(real_base))} and relaunch Desktop.",
                                    )

    # 4. Broken CLI symlinks in ~/.claude-*
    _, cli_dirs = discover_cli_accounts()
    broken_found = False
    for pname, cdir in sorted(cli_dirs.items()):
        for item, _ in SHARED_CLI_ITEMS:
            entry = cdir / item
            if (entry.is_symlink() or is_dir_link(entry)) and not entry.exists():
                if item == "CLAUDE.md":
                    continue  # optional file; valid if base doesn't have global CLAUDE.md yet
                broken_found = True
                try:
                    target = os.readlink(entry)
                except OSError:
                    target = os.path.realpath(entry)
                add(
                    "error",
                    "broken-cli-link",
                    f"Broken symlink in profile '{pname}': {short_path(str(entry))} -> {target}",
                    f"Create {target} or run 'claudiply new-profile {pname} <base> --force' / 'claudiply remove-profile {pname}'.",
                )
    if cli_dirs and not broken_found:
        add("ok", "cli-links", f"All CLI profile links healthy across {len(cli_dirs)} profile(s).")

    # 5. Unsynced shared-projects Desktop profiles tip
    for _, group in proj_real_map.items():
        signed = [p for p in group if p.account_uuid and p.sessions_dir and not is_dir_link(p.sessions_dir)]
        if len(signed) < 2:
            continue
        counts = {p.name: len(load_sessions(p, include_archived=False)) for p in signed}
        nonempty = [p for p in signed if counts[p.name] > 0]
        empty = [p for p in signed if counts[p.name] == 0]
        if nonempty and empty:
            add(
                "ok",
                "desk-sync-tip",
                f"Profiles '{nonempty[0].name}' ({counts[nonempty[0].name]} sessions) and '{empty[0].name}' (0) share projects.",
                f"Run 'claudiply sync {nonempty[0].name} {empty[0].name}' to copy Desktop sessions over.",
            )

    # 6. Stale or account-mismatched Remote Control bridge pointers (informational tip)
    b_pointers, _, _ = discover_bridge_pointers()
    if b_pointers:
        dead_n = sum(1 for bp in b_pointers if not bp.is_live)
        mismatch_n = sum(1 for bp in b_pointers if bp.account_mismatch)
        parts: List[str] = []
        if dead_n:
            parts.append(f"{dead_n} dead")
        if mismatch_n:
            parts.append(f"{mismatch_n} account-mismatched")
        if parts:
            add(
                "ok",
                "bridge-pointers",
                f"Found {len(b_pointers)} Remote Control bridge-pointer.json file(s) ({', '.join(parts)}).",
                "Run 'claudiply bridge list' to inspect, rewrite, or reattach.",
            )

    return results


def cmd_doctor(args: argparse.Namespace, profiles: Sequence[DeskProfile]) -> int:
    results = run_doctor_checks(profiles, desk_root=args.desk_root)
    if args.json:
        print(json.dumps(results, indent=2))
    else:
        print(ST.bold("claudiply doctor"))
        print()
        for item in results:
            lvl = item["level"]
            msg = item["message"] or ""
            fix = item.get("fix")
            if lvl == "ok":
                icon = ST.green("✓")
            elif lvl == "warn":
                icon = ST.yellow("!")
            else:
                icon = ST.red("✗")
            print(f"  {icon} {msg}")
            if fix:
                label = "Tip: " if lvl == "ok" else "Fix: "
                print(f"    {ST.dim(label + fix)}")

        errs = sum(1 for r in results if r["level"] == "error")
        warns = sum(1 for r in results if r["level"] == "warn")
        print()
        if errs:
            print(ST.red(f"Found {errs} error(s) and {warns} warning(s)."))
        elif warns:
            print(ST.yellow(f"No errors; {warns} warning(s)."))
        else:
            print(ST.green("Everything looks good."))

    has_err = any(r["level"] == "error" for r in results)
    has_warn = any(r["level"] == "warn" for r in results)
    if has_err or (args.strict and has_warn):
        return 1
    return 0


def run_wizard(profiles: Sequence[DeskProfile], dry_run: bool = False, desk_root: Optional[Path] = None) -> int:
    print()
    render_profiles_table(profiles)
    all_profiles = discover_all_profiles(profiles)
    signed_in_desk = [p for p in profiles if p.account_uuid]
    _, cli_dirs = discover_cli_accounts()
    has_removable = bool((set(cli_dirs.keys()) | {p.name for p in profiles}) - {"default"})
    has_bridges = bool(discover_bridge_pointers()[0]) or bool(discover_broken_bridges()[0])

    print(f"\n{ST.bold('What would you like to do?')}")
    actions: Dict[str, Tuple[str, str]] = {}
    idx = 1

    actions[str(idx)] = ("ui", "Open graphical Web Workbench in browser (Board + Interactive Graph)")
    idx += 1
    actions[str(idx)] = ("tui", "Launch full-screen interactive split-pane TUI (tree + inspector)")
    idx += 1

    if len(all_profiles) >= 2:
        actions[str(idx)] = ("move", "Move session(s) across profiles or CLI <-> Desktop")
        idx += 1
        actions[str(idx)] = ("copy", "Copy (clone) session(s) across profiles or CLI <-> Desktop")
        idx += 1
    elif len(all_profiles) == 1:
        print(ST.dim("  Tip: Create a second profile to move, copy, or sync sessions across accounts.\n"))
        actions[str(idx)] = ("copy", "Copy (clone) a session")
        idx += 1

    if signed_in_desk:
        actions[str(idx)] = ("import-cli", "Import a Claude Code CLI session into Claude Desktop (CLI -> Desktop)")
        idx += 1
    if all_profiles:
        actions[str(idx)] = ("resume", "Resume a Desktop or CLI session in Claude Code CLI (Desktop/CLI -> CLI)")
        idx += 1
        actions[str(idx)] = ("relocate", "Change a session's working directory (relocate CWD)")
        idx += 1
    if signed_in_desk:
        actions[str(idx)] = ("tree", "View parent-child session tree / reparent sessions")
        idx += 1
    if len(signed_in_desk) >= 2:
        actions[str(idx)] = ("sync", "Sync Desktop Code sessions between two profiles")
        idx += 1

    actions[str(idx)] = ("new", "Create a new Claude profile (CLI + Desktop)")
    idx += 1
    if has_removable:
        actions[str(idx)] = ("remove", "Remove a profile")
        idx += 1
    if has_bridges or len(signed_in_desk) >= 2:
        actions[str(idx)] = ("bridge", "Manage / repair Remote Control server sessions (list / rewrite / repair / reattach)")
        idx += 1
    if all_profiles:
        actions[str(idx)] = ("list", "Browse / search sessions (Desktop & CLI)")
        idx += 1
    actions[str(idx)] = ("doctor", "Run health check (doctor)")
    idx += 1

    for k, (_, label) in actions.items():
        print(f"  {ST.bold(k)}. {label}")
    print(f"  {ST.bold('q')}. Quit")

    try:
        choice = input(f"\nChoose [1-{len(actions)}, q]: ").strip().lower()
    except (EOFError, KeyboardInterrupt):
        print()
        return 130

    if choice in ("q", "quit", ""):
        return 0

    selected_act = actions.get(choice, (choice,))[0]
    if selected_act in ("ui", "web", "gui"):
        ns = argparse.Namespace(host="127.0.0.1", port=0, no_open=False, desk_root=desk_root)
        return cmd_ui(ns, profiles)
    if selected_act in ("tui", "curses"):
        ns = argparse.Namespace(desk_root=desk_root, dry_run=dry_run)
        return cmd_tui(ns, profiles)
    if selected_act in ("tree", "reparent"):
        ns = argparse.Namespace(profile=None, repo="", search="", all=False, peers=True, json=False)
        return cmd_tree(ns, profiles)
    if selected_act in ("move", "m"):
        ns = argparse.Namespace(
            session=None, to_profile=None, from_profile=None,
            cli=False, to_cli=False, with_children=False,
            dry_run=dry_run, yes=False, force=False, all=False,
        )
        return cmd_transfer("move", ns, profiles)
    if selected_act in ("copy", "c"):
        ns = argparse.Namespace(
            session=None, to_profile=None, from_profile=None,
            cli=False, to_cli=False, with_children=False,
            dry_run=dry_run, yes=False, force=False, all=False,
        )
        return cmd_transfer("copy", ns, profiles)
    if selected_act in ("import-cli", "promote", "to-desktop", "i"):
        ns = argparse.Namespace(
            session=None, to_profile=None, from_profile=None,
            copy=False, move=False, title=None, unlinked=True,
            dry_run=dry_run, yes=False, force=False,
        )
        return cmd_import_cli(ns, profiles)
    if selected_act in ("resume", "to-cli", "open-cli"):
        ns = argparse.Namespace(
            session=None, from_profile=None, as_profile=None,
            cli=False, transfer=None, tmux=None, exec=False,
            dry_run=dry_run, yes=False, force=False,
        )
        return cmd_resume(ns, profiles)
    if selected_act in ("relocate", "mv-cwd", "rehome"):
        ns = argparse.Namespace(
            session=None, new_dir=None, from_profile=None,
            cli=False, rewrite_cwd=False, single_profile=False, with_children=False,
            dry_run=dry_run, yes=False, force=False,
        )
        return cmd_relocate(ns, profiles)
    if selected_act in ("sync", "share", "s"):
        ns = argparse.Namespace(
            profile_a=None, profile_b=None,
            watch=False, interval=2.0,
            dry_run=dry_run, yes=False, force=False,
        )
        return cmd_sync(ns, profiles)
    if selected_act in ("new", "new-profile", "create"):
        ns = argparse.Namespace(
            name=None, base_profile=None, standalone=False,
            desk=False, cli_only=False, desk_base=None, no_desk_config=False,
            bin_dir=None, no_bin=False, os_override=None, desk_root=None,
            dry_run=dry_run, yes=False, force=False,
        )
        return cmd_new_profile(ns, profiles)
    if selected_act in ("remove", "remove-profile", "rm"):
        ns = argparse.Namespace(
            name=None, cli_only=False, desk_only=False, keep_data=False,
            bin_dir=None, os_override=None, desk_root=None,
            dry_run=dry_run, yes=False, force=False,
        )
        return cmd_remove_profile(ns, profiles)
    if selected_act in ("list", "l"):
        prof = prompt_any_profile("Which profile do you want to browse?", all_profiles)
        browse_cli = prof.is_cli_only
        if prof.has_desktop and prof.projects_dir.is_dir():
            try:
                k_in = input("\nBrowse: [1] Desktop Code sessions (default)  [2] Claude Code CLI sessions: ").strip().lower()
            except (EOFError, KeyboardInterrupt):
                print()
                return 130
            browse_cli = k_in in ("2", "cli", "c")
        if browse_cli:
            cpool = discover_cli_sessions(profiles, profile_filter=prof, quick=True)
            if not cpool:
                print(ST.dim(f"No CLI sessions found in '{prof.name}'."))
                return 0
            picked_c = prompt_cli_sessions(cpool, f"CLI sessions in {ST.cyan(prof.label())}", single=True)
            if picked_c:
                ns = argparse.Namespace(session=picked_c[0].cli_session_id, from_profile=prof.name, cli=True, json=False)
                print()
                return cmd_show(ns, profiles)
        elif prof.desk:
            picked = prompt_sessions(prof.desk)
            if picked:
                ns = argparse.Namespace(session=picked[0].session_id, from_profile=prof.name, cli=False, json=False)
                print()
                return cmd_show(ns, profiles)
    if selected_act in ("doctor", "doc", "d"):
        ns = argparse.Namespace(strict=False, json=False, desk_root=None)
        return cmd_doctor(ns, profiles)
    if selected_act in ("bridge", "rc"):
        return run_bridge_wizard(dry_run=dry_run, desk_profiles=profiles)
    return 0


# ---------------------------------------------------------------------------
# Argument parser
# ---------------------------------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    epilog = """examples:
  claudiply                                  Interactive wizard
  claudiply new-profile work2 work           Create 'work2' mapped onto 'work'
  claudiply new-profile sandbox --standalone Create a completely isolated profile
  claudiply remove-profile work2             Remove 'work2' safely (keeps shared base data)
  claudiply profiles                         List all CLI & Desktop profiles
  claudiply list work --search "auth"        Search Desktop sessions in 'work'
  claudiply list --cli --unlinked            List CLI sessions not yet in Claude Desktop
  claudiply show local_a1b2c3d4              Inspect a Desktop or CLI session
  claudiply move "auth refactor" work2       Move a session across profiles or CLI <-> Desktop
  claudiply copy a1b2c3d4 personal --dry-run Preview cloning a session to 'personal'
  claudiply import-cli a1b2c3d4 work         Promote a CLI session into 'work' Desktop sidebar
  claudiply resume local_a1b2c3d4 --exec     Continue a Desktop session in Claude Code CLI
  claudiply relocate a1b2c3d4 ~/new-repo     Move a session to a new working directory
  claudiply sync work work2 --watch          Keep Desktop sidebars in sync live
  claudiply bridge list                      List Remote Control bridge-pointer.json files
  claudiply bridge repair --all              Repair corrupt/stale Remote Control pointers
  claudiply bridge reattach myrepo --tmux    Reattach Remote Control session(s) via tmux
  claudiply doctor                           Check for broken links or config issues"""

    parser = argparse.ArgumentParser(
        prog="claudiply",
        description="Multiply Claude CLI & Desktop profiles and move, copy, import, resume, relocate, sync, or repair sessions.",
        epilog=epilog,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "-V", "--version",
        action="version",
        version=f"%(prog)s {__version__}",
    )
    parser.add_argument(
        "--desk-root",
        type=Path,
        default=None,
        help="Override Desktop profiles root directory (default: OS Application Support / ~/.config / %%APPDATA%%)",
    )
    parser.add_argument(
        "--account",
        action="append",
        default=[],
        metavar="PROFILE=UUID",
        help="Override active accountUuid for a profile (e.g. --account work=11111111)",
    )
    parser.add_argument(
        "-n", "--dry-run",
        action="store_true",
        default=False,
        help="Preview actions without modifying any files",
    )
    parser.add_argument(
        "--demo",
        action="store_true",
        default=False,
        help="Run against a disposable pre-seeded demo sandbox (never touches real ~/.claude)",
    )

    sub = parser.add_subparsers(dest="cmd")

    p_new = sub.add_parser(
        "new-profile",
        aliases=["new", "create-profile"],
        help="Create a new Claude CLI (+ Desktop) profile mapped onto an existing profile or standalone",
    )
    p_new.add_argument("name", nargs="?", help="New profile name (e.g. work2, personal)")
    p_new.add_argument("base_profile", nargs="?", help="Existing profile to share CLI config/projects with (e.g. default, work)")
    p_new.add_argument("--standalone", action="store_true", help="Create an isolated profile with no shared CLI symlinks")
    p_new.add_argument("--desk", action="store_true", help="Include Claude Desktop profile & launcher (default on desktop OS)")
    p_new.add_argument("--cli-only", action="store_true", help="Only set up CLI profile & launcher (skip Claude Desktop)")
    p_new.add_argument("--desk-base", default=None, help="Override Desktop profile to seed claude_desktop_config.json from")
    p_new.add_argument("--no-desk-config", action="store_true", help="Do not copy claude_desktop_config.json from base Desktop profile")
    p_new.add_argument("--bin-dir", type=Path, default=None, help="Override directory for launcher scripts")
    p_new.add_argument("--no-bin", action="store_true", help="Do not create launcher scripts")
    p_new.add_argument("--color", choices=list(PROFILE_BADGE_COLORS.keys()), default=None, help="Badge color for the profile's OS app icon and UI card")
    p_new.add_argument("--no-app-icon", action="store_true", help="Do not create a clickable OS app icon / Start Menu shortcut")
    p_new.add_argument("--app-dir", type=Path, default=None, help="Override directory for OS app icon / shortcut (default: ~/Applications on macOS)")
    p_new.add_argument("--os", dest="os_override", choices=["macos", "linux", "windows"], default=None, help="Override OS detection")
    p_new.add_argument("-n", "--dry-run", action="store_true", default=argparse.SUPPRESS, help="Preview plan without modifying files")
    p_new.add_argument("-y", "--yes", action="store_true", help="Skip confirmation prompt")
    p_new.add_argument("-f", "--force", action="store_true", help="Overwrite existing links, launchers, or Desktop config")

    p_rm = sub.add_parser(
        "remove-profile",
        aliases=["rm-profile", "delete-profile"],
        help="Safely remove a secondary Claude profile without touching shared base data",
    )
    p_rm.add_argument("name", nargs="?", help="Profile name to remove (cannot be 'default')")
    p_rm.add_argument("--cli-only", action="store_true", help="Only remove CLI profile directory and CLI launcher")
    p_rm.add_argument("--desk-only", action="store_true", help="Only remove Desktop profile directory and Desktop launcher")
    p_rm.add_argument("--keep-data", action="store_true", help="Only remove launcher scripts (keep profile directories)")
    p_rm.add_argument("--bin-dir", type=Path, default=None, help="Override directory for launcher scripts")
    p_rm.add_argument("--app-dir", type=Path, default=None, help="Override directory for OS app icon / shortcut")
    p_rm.add_argument("--os", dest="os_override", choices=["macos", "linux", "windows"], default=None, help="Override OS detection")
    p_rm.add_argument("-n", "--dry-run", action="store_true", default=argparse.SUPPRESS, help="Preview plan without modifying files")
    p_rm.add_argument("-y", "--yes", action="store_true", help="Skip confirmation prompt")
    p_rm.add_argument("-f", "--force", action="store_true", help="Proceed even if Desktop window is currently open")

    p_ico = sub.add_parser(
        "install-icon",
        aliases=["app-icon", "shortcut"],
        help="Install or update a clickable color-badged OS App Icon / Shortcut for a secondary Claude Desktop profile",
    )
    p_ico.add_argument("profile", nargs="?", help="Secondary profile name (e.g. work2, personal)")
    p_ico.add_argument("--color", choices=list(PROFILE_BADGE_COLORS.keys()), default=None, help="Badge accent color")
    p_ico.add_argument("--bin-dir", type=Path, default=None, help="Override launcher scripts directory")
    p_ico.add_argument("--app-dir", type=Path, default=None, help="Override directory for OS app icon / shortcut")
    p_ico.add_argument("--os", dest="os_override", choices=["macos", "linux", "windows"], default=None, help="Override OS detection")
    p_ico.add_argument("-n", "--dry-run", action="store_true", default=argparse.SUPPRESS, help="Preview plan without creating files")
    p_ico.add_argument("-y", "--yes", action="store_true", help="Skip confirmation prompt")

    p_open = sub.add_parser(
        "open",
        aliases=["launch"],
        help="Launch Claude Desktop directly for any profile (works even if ~/bin is not on PATH)",
    )
    p_open.add_argument("profile", nargs="?", help="Profile name (e.g. default, work2, personal)")
    p_open.add_argument("-n", "--dry-run", action="store_true", default=argparse.SUPPRESS, help="Print launch command without starting Desktop")

    p_run = sub.add_parser(
        "run",
        help="Run Claude Code CLI directly under a profile's CLAUDE_CONFIG_DIR (works without PATH wrappers)",
    )
    p_run.add_argument("profile", help="Profile name (e.g. default, work2, sandbox)")
    p_run.add_argument("claude_args", nargs=argparse.REMAINDER, help="Arguments passed straight through to `claude`")
    p_run.add_argument("-n", "--dry-run", action="store_true", default=argparse.SUPPRESS, help="Print command without launching")

    p_lp = sub.add_parser(
        "link-profile",
        aliases=["map-profile", "link-profiles"],
        help="Link an existing profile's shared config/projects onto a base profile (or --unlink into standalone)",
    )
    p_lp.add_argument("profile", nargs="?", help="Secondary profile name to link or unlink (cannot be 'default')")
    p_lp.add_argument("base_profile", nargs="?", help="Existing base profile to share CLAUDE.md/settings/skills/plugins/projects with")
    p_lp.add_argument("--unlink", "--standalone", dest="unlink", action="store_true", help="Unlink shared symlinks so the profile becomes standalone")
    p_lp.add_argument("--copy-data", action="store_true", help="With --unlink, copy currently linked files/folders locally instead of starting empty")
    p_lp.add_argument("--bin-dir", type=Path, default=None, help="Override directory for launcher scripts")
    p_lp.add_argument("--no-bin", action="store_true", help="Do not update Desktop launcher script")
    p_lp.add_argument("--os", dest="os_override", choices=["macos", "linux", "windows"], default=None, help="Override OS detection")
    p_lp.add_argument("-n", "--dry-run", action="store_true", default=argparse.SUPPRESS, help="Preview plan without modifying files")
    p_lp.add_argument("-y", "--yes", action="store_true", help="Skip confirmation prompt")
    p_lp.add_argument("-f", "--force", action="store_true", help="Back up existing non-empty local files/dirs to .pre-link-* and replace with links")

    p_prof = sub.add_parser("profiles", aliases=["p"], help="List discovered Claude CLI & Desktop profiles")
    p_prof.add_argument("--json", action="store_true", help="Output JSON")

    p_list = sub.add_parser("list", aliases=["ls"], help="List Desktop Code and/or Claude Code CLI sessions")
    p_list.add_argument("profile", nargs="?", help="Profile name (omit to list across all profiles)")
    p_list.add_argument("--cli", action="store_true", help="List Claude Code CLI (.jsonl) sessions instead of Desktop")
    p_list.add_argument("--source", choices=["desktop", "cli", "all"], default=None, help="Session source: desktop (default), cli, or all")
    p_list.add_argument("--unlinked", action="store_true", help="With --cli, show only sessions not linked in any Desktop profile")
    p_list.add_argument("-s", "--search", default="", help="Filter by title, repo, or session ID")
    p_list.add_argument("--repo", default="", help="Filter by repo name or path substring")
    p_list.add_argument("-a", "--all", action="store_true", help="Include archived Desktop sessions")
    p_list.add_argument("-l", "--limit", type=int, default=25, help="Max sessions to display (0 = unlimited, default: 25)")
    p_list.add_argument("--json", action="store_true", help="Output JSON")

    p_show = sub.add_parser("show", aliases=["info"], help="Inspect details of a Desktop or CLI session")
    p_show.add_argument("session", help="Session ID (full or prefix), CLI ID, or title substring")
    p_show.add_argument("--from", dest="from_profile", default=None, help="Source profile name")
    p_show.add_argument("--cli", action="store_true", help="Inspect as a Claude Code CLI (.jsonl) session")
    p_show.add_argument("--json", action="store_true", help="Output JSON")

    for name, aliases, help_txt in (
        ("move", ["mv"], "Move session(s) across profiles/accounts or between CLI and Desktop"),
        ("copy", ["cp"], "Copy (clone) session(s) independently across profiles/accounts or CLI <-> Desktop"),
    ):
        p_tr = sub.add_parser(name, aliases=aliases, help=help_txt)
        p_tr.add_argument("session", nargs="?", help="Session ID, CLI ID, or title substring (omit for interactive picker)")
        p_tr.add_argument("to_profile", nargs="?", help="Destination profile name (omit to choose interactively)")
        p_tr.add_argument("--from", dest="from_profile", default=None, help="Source profile name")
        p_tr.add_argument("--cli", action="store_true", help="Pick/match source from Claude Code CLI (.jsonl) sessions")
        p_tr.add_argument("--to-cli", action="store_true", help="Transfer to destination CLI projects/ only (no Desktop wrapper)")
        p_tr.add_argument("--with-children", "--tree", dest="with_children", action="store_true", help="Include all descendant child sessions (remaps internal parent-child IDs on copy)")
        p_tr.add_argument("-a", "--all", action="store_true", help="Include archived Desktop sessions in interactive picker")
        p_tr.add_argument("-n", "--dry-run", action="store_true", default=argparse.SUPPRESS, help="Preview plan without modifying files")
        p_tr.add_argument("-y", "--yes", action="store_true", help="Skip confirmation prompt")
        p_tr.add_argument("-f", "--force", action="store_true", help="Overwrite existing destination or move active session")

    p_imp = sub.add_parser(
        "import-cli",
        aliases=["promote", "to-desktop"],
        help="Promote/import Claude Code CLI session(s) into a Claude Desktop Code sidebar",
    )
    p_imp.add_argument("session", nargs="?", help="CLI session UUID/prefix or title substring (omit for interactive picker)")
    p_imp.add_argument("to_profile", nargs="?", help="Target Claude Desktop profile (default: matching profile or picker)")
    p_imp.add_argument("--from", dest="from_profile", default=None, help="Source CLI profile name")
    p_imp.add_argument("--copy", action="store_true", help="Clone transcript with a fresh UUID instead of linking in place")
    p_imp.add_argument("--move", action="store_true", help="Move transcript when crossing isolated projects/ folders (deletes source)")
    p_imp.add_argument("--title", default=None, help="Override title shown in Claude Desktop sidebar (single session)")
    p_imp.add_argument("--unlinked", action="store_true", help="In interactive picker, show only CLI sessions not yet in Desktop")
    p_imp.add_argument("-n", "--dry-run", action="store_true", default=argparse.SUPPRESS, help="Preview plan without modifying files")
    p_imp.add_argument("-y", "--yes", action="store_true", help="Skip confirmation prompt")
    p_imp.add_argument("-f", "--force", action="store_true", help="Allow duplicate sidebar entry or move active session")

    p_res = sub.add_parser(
        "resume",
        aliases=["to-cli", "open-cli"],
        help="Resume any Desktop Code or CLI session directly in Claude Code CLI",
    )
    p_res.add_argument("session", nargs="?", help="Desktop or CLI session ID/prefix or title (omit for interactive picker)")
    p_res.add_argument("--from", dest="from_profile", default=None, help="Source profile name")
    p_res.add_argument("--as", "-p", "--profile", dest="as_profile", default=None, help="Run Claude Code CLI under a different profile/account")
    p_res.add_argument("--cli", action="store_true", help="Match against CLI (.jsonl) sessions directly")
    p_res.add_argument("--transfer", choices=["copy", "move"], default=None, help="If --as has an isolated projects/ folder, copy or move transcript there first")
    p_res.add_argument("--tmux", nargs="?", const="claudiply-cli", default=None, metavar="SESSION", help="Launch inside a tmux window (default session: claudiply-cli)")
    p_res.add_argument("--exec", action="store_true", help="Replace current shell with `claude --resume <id>`")
    p_res.add_argument("-n", "--dry-run", action="store_true", default=argparse.SUPPRESS, help="Print resume command without modifying files or launching")
    p_res.add_argument("-y", "--yes", action="store_true", help="Skip confirmation prompt")
    p_res.add_argument("-f", "--force", action="store_true", help="Proceed with move/transfer even if session appears active")

    p_rel = sub.add_parser(
        "relocate",
        aliases=["mv-cwd", "rehome"],
        help="Change the working directory (CWD) of a Desktop Code or CLI session (or entire subtree)",
    )
    p_rel.add_argument("session", nargs="?", help="Desktop or CLI session ID/prefix or title (omit for interactive picker)")
    p_rel.add_argument("new_dir", nargs="?", help="New working directory path")
    p_rel.add_argument("--from", dest="from_profile", default=None, help="Source profile name")
    p_rel.add_argument("--cli", action="store_true", help="Match against CLI (.jsonl) sessions directly")
    p_rel.add_argument("--with-children", "--tree", dest="with_children", action="store_true", help="Also relocate all descendant child sessions in the same subtree")
    p_rel.add_argument("--rewrite-cwd", action="store_true", help="Also rewrite historical cwd fields inside the .jsonl transcript (in addition to appending native `relocated` record)")
    p_rel.add_argument("--single-profile", action="store_true", help="Only update the matched Desktop profile (do not update sibling synced Desktop profiles)")
    p_rel.add_argument("-n", "--dry-run", action="store_true", default=argparse.SUPPRESS, help="Preview relocation plan without modifying files")
    p_rel.add_argument("-y", "--yes", action="store_true", help="Skip confirmation prompt")
    p_rel.add_argument("-f", "--force", action="store_true", help="Allow non-existent directory, overwrite collision, or relocate active session")

    p_tree = sub.add_parser(
        "tree",
        aliases=["graph"],
        help="Visualize parent-child session trees (spawnedFrom / fork / startChain / peers)",
    )
    p_tree.add_argument("profile", nargs="?", help="Desktop profile name (omit for all profiles)")
    p_tree.add_argument("--repo", default="", help="Filter by repo name or path substring")
    p_tree.add_argument("-s", "--search", default="", help="Filter sessions (retains matching ancestors & descendants)")
    p_tree.add_argument("-a", "--all", action="store_true", help="Include archived sessions")
    p_tree.add_argument("--peers", action="store_true", help="Display peer-message receipt counts")
    p_tree.add_argument("--json", action="store_true", help="Output JSON tree structure")

    p_rep = sub.add_parser(
        "reparent",
        aliases=["link"],
        help="Re-link a Desktop session under a new parent session or detach it into a standalone root",
    )
    p_rep.add_argument("child", nargs="?", help="Child session ID/prefix or title")
    p_rep.add_argument("new_parent", nargs="?", help="New parent session ID/prefix or title (omit with --detach)")
    p_rep.add_argument("--from", dest="from_profile", default=None, help="Desktop profile name")
    p_rep.add_argument("--detach", action="store_true", help="Remove parent linkage so the session becomes a standalone root")
    p_rep.add_argument("--kind", choices=["spawned", "fork"], default="spawned", help="Linkage field to update (default: spawned)")
    p_rep.add_argument("-n", "--dry-run", action="store_true", default=argparse.SUPPRESS, help="Preview linkage update without modifying files")
    p_rep.add_argument("-y", "--yes", action="store_true", help="Skip confirmation prompt")

    p_tui = sub.add_parser(
        "tui",
        help="Launch the full-screen interactive split-pane TUI (tree navigator, inspector, subtree actions)",
    )
    p_tui.add_argument("--demo", action="store_true", default=argparse.SUPPRESS, help="Run TUI against a disposable demo sandbox (never touches real ~/.claude)")

    p_ui = sub.add_parser(
        "ui",
        aliases=["web", "gui"],
        help="Launch the local zero-dependency Web Workbench (Board + Interactive Graph with drag-and-drop)",
    )
    p_ui.add_argument("--host", default="127.0.0.1", help="Bind address (default: 127.0.0.1)")
    p_ui.add_argument("--port", type=int, default=0, help="Port to listen on (default: 0 = random free port)")
    p_ui.add_argument("--no-open", action="store_true", help="Do not automatically open the browser")
    p_ui.add_argument("--demo", action="store_true", default=argparse.SUPPRESS, help="Launch Web Workbench against a disposable demo sandbox (never touches real ~/.claude)")

    p_sync = sub.add_parser(
        "sync",
        aliases=["share"],
        help="Two-way sync Desktop Code sessions between two profiles (uses real directories; supports --watch)",
    )
    p_sync.add_argument("profile_a", nargs="?", help="First profile name (e.g. work)")
    p_sync.add_argument("profile_b", nargs="?", help="Second profile name (e.g. work2)")
    p_sync.add_argument("-w", "--watch", action="store_true", help="Continuously watch and mirror changes live")
    p_sync.add_argument("--interval", type=float, default=2.0, help="Polling interval in seconds for --watch (default: 2.0)")
    p_sync.add_argument("-n", "--dry-run", action="store_true", default=argparse.SUPPRESS, help="Preview plan without modifying files")
    p_sync.add_argument("-y", "--yes", action="store_true", help="Skip confirmation prompt")
    p_sync.add_argument("-f", "--force", action="store_true", help="Proceed even if Desktop is open or projects/ differ")

    p_unshare = sub.add_parser("unshare", help="Convert a symlinked Desktop Code session folder back to a real folder")
    p_unshare.add_argument("profile", nargs="?", help="Profile to unlink (e.g. work2)")
    p_unshare.add_argument("--copy-sessions", action="store_true", help="Copy session metadata files into the real folder")
    p_unshare.add_argument("-n", "--dry-run", action="store_true", default=argparse.SUPPRESS, help="Preview plan without modifying files")
    p_unshare.add_argument("-y", "--yes", action="store_true", help="Skip confirmation prompt")
    p_unshare.add_argument("-f", "--force", action="store_true", help="Proceed even if Desktop is currently open")

    p_bridge = sub.add_parser(
        "bridge",
        aliases=["rc"],
        help="Inspect, rewrite, repair/restore, and reattach Remote Control bridge-pointer.json sessions",
    )
    b_sub = p_bridge.add_subparsers(dest="bridge_cmd")

    p_bl = b_sub.add_parser("list", aliases=["ls"], help="List discovered bridge-pointer.json files")
    p_bl.add_argument("profile", nargs="?", help="Filter by CLI profile name")
    p_bl.add_argument("-r", "--repo", default="", help="Filter by repo path or slug substring")
    p_bl.add_argument("--live", action="store_true", help="Show only live Remote Control pointers")
    p_bl.add_argument("--dead", action="store_true", help="Show only dead/stale pointers")
    p_bl.add_argument("--json", action="store_true", help="Output JSON")

    p_br = b_sub.add_parser("rewrite", aliases=["set", "edit"], help="Safely rewrite bridge-pointer.json (with .bak backup)")
    p_br.add_argument("target", nargs="?", help="Path to bridge-pointer.json, repo path/name, or session ID prefix")
    p_br.add_argument("-p", "--profile", default=None, help="CLI profile to target (used with --update-account)")
    p_br.add_argument("--session-id", default=None, help="New Remote Control sessionId (session_...)")
    p_br.add_argument("--env-id", default=None, help="New Remote Control environmentId (env_...)")
    p_br.add_argument("--dir", default=None, help="Set dir field (repo working directory)")
    p_br.add_argument("--source", default=None, help="Set source field (default: standalone)")
    p_br.add_argument("--update-account", action="store_true", help="Update machineId, accountUuid, and organizationUuid from profile's .claude.json")
    p_br.add_argument("--clear-pid", action="store_true", help="Remove stale pid and procStart fields")
    p_br.add_argument("--keep-pid", action="store_true", help="Do not clear pid/procStart when changing sessionId")
    p_br.add_argument("--no-backup", action="store_true", help="Skip creating bridge-pointer.json.bak-TIMESTAMP")
    p_br.add_argument("-n", "--dry-run", action="store_true", default=argparse.SUPPRESS, help="Preview diff without modifying files")
    p_br.add_argument("-y", "--yes", action="store_true", help="Skip confirmation prompt")
    p_br.add_argument("-f", "--force", action="store_true", help="Rewrite even if a remote-control process appears live")

    p_ba = b_sub.add_parser("reattach", aliases=["attach"], help="Reattach Remote Control session(s) from the shell")
    p_ba.add_argument("target", nargs="?", help="Repo path/name, slug, or session ID prefix")
    p_ba.add_argument("-p", "--profile", default=None, help="CLI profile to run claude remote-control under")
    p_ba.add_argument("-r", "--repo", default="", help="Filter by repo path or slug substring")
    p_ba.add_argument("--include-worktrees", action="store_true", help="Also include sibling bridge-cse_* worktree pointers for the matched repo")
    p_ba.add_argument("--all-dead", action="store_true", help="Target all dead Remote Control pointers")
    p_ba.add_argument("--mode", choices=["auto", "session-id", "continue"], default="auto", help="Reattach flag (default: session-id when available)")
    p_ba.add_argument("--tmux", nargs="?", const="claudiply-rc", default=None, metavar="SESSION", help="Launch sessions inside a detached tmux session (default: claudiply-rc)")
    p_ba.add_argument("--exec", action="store_true", help="Replace current shell with `claude remote-control` (single target only)")
    p_ba.add_argument("-n", "--dry-run", action="store_true", default=argparse.SUPPRESS, help="Print commands without launching")
    p_ba.add_argument("-y", "--yes", action="store_true", help="Skip confirmation prompt")
    p_ba.add_argument("-f", "--force", action="store_true", help="Include already-live sessions or proceed with missing CWDs")

    p_bf = b_sub.add_parser(
        "repair",
        aliases=["restore", "heal", "fix"],
        help="Diagnose & restore broken `claude remote-control` server sessions (corrupt/missing JSON, stale PIDs, >4h cutoff, or reset & rescue)",
    )
    p_bf.add_argument("target", nargs="?", help="Path to bridge-pointer.json, repo path/name, slug, or session ID prefix")
    p_bf.add_argument("-p", "--profile", default=None, help="CLI profile to target / sync account identity from")
    p_bf.add_argument("--all", dest="all_broken", action="store_true", help="Repair all broken/degraded Remote Control pointers")
    p_bf.add_argument("--dir", default=None, help="Fix/override repo working directory path")
    p_bf.add_argument("--session-id", default=None, help="Supply or override sessionId (session_...)")
    p_bf.add_argument("--env-id", default=None, help="Supply or override environmentId (env_...)")
    p_bf.add_argument("--update-account", action="store_true", help="Sync machineId, accountUuid, and organizationUuid from profile's .claude.json")
    p_bf.add_argument("--reset", action="store_true", help="Archive an expired/broken pointer to .bak-* and clear it so a fresh server can start (prints transcript rescue commands)")
    p_bf.add_argument("--rescue-to-desktop", default=None, metavar="PROFILE", help="Also import local .jsonl transcripts from the broken bridge dir into this Desktop profile")
    p_bf.add_argument("--reattach", action="store_true", help="Print reattach command(s) immediately after repairing")
    p_bf.add_argument("--tmux", nargs="?", const="claudiply-rc", default=None, metavar="SESSION", help="Reattach repaired pointer(s) inside a detached tmux session")
    p_bf.add_argument("--exec", action="store_true", help="Reattach repaired pointer immediately in this terminal (single target)")
    p_bf.add_argument("--json", action="store_true", help="Output JSON diagnostics of broken pointers (when no target/--all)")
    p_bf.add_argument("-n", "--dry-run", action="store_true", default=argparse.SUPPRESS, help="Preview repair plan without modifying files")
    p_bf.add_argument("-y", "--yes", action="store_true", help="Skip confirmation prompt")
    p_bf.add_argument("-f", "--force", action="store_true", help="Proceed even if pointer appears live")

    p_bas = b_sub.add_parser(
        "assemble",
        aliases=["serve", "fleet"],
        help="Reassemble Desktop/CLI sessions, reconstructed pointers, and/or a persistent spawn listener into Remote Control",
    )
    p_bas.add_argument("sessions", nargs="*", help="Desktop or CLI session ID prefix(es) or title substring(s) to reassemble")
    p_bas.add_argument("-p", "--from", dest="from_profile", default=None, help="Filter source profile")
    p_bas.add_argument("--as", dest="as_profile", default=None, help="Host Remote Control under this profile (auto-transfers isolated transcripts)")
    p_bas.add_argument("--transfer", choices=["copy", "move"], default="copy", help="Transfer mode when --as crosses isolated projects/ families (default: copy)")
    p_bas.add_argument("-r", "--repo", default="", help="Select sessions matching this repo path or name substring")
    p_bas.add_argument("--cli", action="store_true", help="Match Claude Code CLI transcripts directly")
    p_bas.add_argument("--with-children", action="store_true", help="Include full parent-child descendant subtrees of matched Desktop sessions")
    p_bas.add_argument("--reconstruct", action="store_true", help="Scan & rebuild missing/corrupt bridge-pointer.json from backups, .jsonl bridge-session records, or Desktop metadata")
    p_bas.add_argument("--reattach", action="store_true", help="Include reattach units for reconstructed and dead bridge-pointer.json servers")
    p_bas.add_argument("--with-listener", action="store_true", help="Include a persistent `claude remote-control --spawn ...` server listener alongside resumed sessions")
    p_bas.add_argument("--spawn", choices=["worktree", "same-dir", "session"], default="worktree", help="Spawn mode for --with-listener (default: worktree)")
    p_bas.add_argument("--capacity", type=int, default=32, help="Max concurrent sessions for --with-listener (default: 32)")
    p_bas.add_argument("--listener-dir", default=None, help="Working directory for --with-listener (defaults to first session's repo CWD)")
    p_bas.add_argument("--permission-mode", choices=["acceptEdits", "auto", "bypassPermissions", "default", "dontAsk", "plan"], default=None, help="Permission mode for launched sessions")
    p_bas.add_argument("--name-prefix", default=None, help="Prefix for Remote Control session display names")
    p_bas.add_argument("--allow-account-switch", action="store_true", help="Pass --allow-account-switch when resuming across accounts")
    p_bas.add_argument("--tmux", nargs="?", const="claudiply-rc", default=None, metavar="SESSION", help="Launch assembled fleet in a detached tmux session (default: claudiply-rc)")
    p_bas.add_argument("--bg", action="store_true", help="Launch resumed sessions as Claude background agents (`claude --bg`)")
    p_bas.add_argument("--exec", action="store_true", help="Replace current terminal with the single assembled Remote Control session")
    p_bas.add_argument("--json", action="store_true", help="Output plan / execution result as JSON")
    p_bas.add_argument("-n", "--dry-run", action="store_true", default=argparse.SUPPRESS, help="Preview plan & commands without writing or launching")
    p_bas.add_argument("-y", "--yes", action="store_true", help="Skip confirmation prompt")
    p_bas.add_argument("-f", "--force", action="store_true", help="Proceed even if sessions appear live or overwrite conflicts")

    p_doc = sub.add_parser("doctor", aliases=["check"], help="Check for broken links, ENOTDIR symlink traps, and launcher issues")
    p_doc.add_argument("--strict", action="store_true", help="Exit non-zero on warnings as well as errors")
    p_doc.add_argument("--json", action="store_true", help="Output JSON")

    p_exp = sub.add_parser(
        "export",
        aliases=["handoff"],
        help="Export a Claude Desktop/CLI session to Codex CLI, Antigravity (agy), or Markdown",
    )
    p_exp.add_argument("session", help="Claude session ID prefix or title substring")
    p_exp.add_argument("--to", dest="to_harness", choices=["codex", "agy", "antigravity", "markdown", "md"], required=True, help="Target harness/format")
    p_exp.add_argument("--from", dest="from_profile", default=None, help="Filter source Claude profile")
    p_exp.add_argument("--cli", action="store_true", help="Match Claude Code CLI transcripts directly")
    p_exp.add_argument("--out", type=Path, default=None, help="Explicit output file path")
    p_exp.add_argument("--codex-home", type=Path, default=None, help="Override CODEX_HOME directory (default: ~/.codex)")
    p_exp.add_argument("--live", action="store_true", help="For --to agy: create a live Antigravity conversation when ANTIGRAVITY_LS_ADDRESS is available")
    p_exp.add_argument("--max-turns", type=int, default=None, help="Limit export to the most recent N turns")
    p_exp.add_argument("--no-tools", action="store_true", help="Omit compact tool-call summaries")
    p_exp.add_argument("--json", action="store_true", help="Output JSON")
    p_exp.add_argument("-n", "--dry-run", action="store_true", default=argparse.SUPPRESS, help="Preview export without writing files")

    p_imp = sub.add_parser(
        "import",
        aliases=["import-external"],
        help="List or import OpenAI Codex CLI or Antigravity (agy) sessions into Claude Desktop & CLI",
    )
    p_imp.add_argument("--from", dest="from_harness", choices=["codex", "agy", "antigravity"], required=True, help="Source harness to import from")
    p_imp.add_argument("session", nargs="?", help="External session ID prefix, title substring, or path to transcript .jsonl")
    p_imp.add_argument("to_profile", nargs="?", default="default", help="Target Claude profile (default: default)")
    p_imp.add_argument("--list", dest="list_only", action="store_true", help="List discovered sessions in the source harness")
    p_imp.add_argument("--to-cli", action="store_true", help="Import as Claude Code CLI transcript only (skip Desktop sidebar entry)")
    p_imp.add_argument("--cwd", default=None, help="Override working directory CWD for imported session")
    p_imp.add_argument("--title", default=None, help="Override display title for imported session")
    p_imp.add_argument("--codex-home", type=Path, default=None, help="Override CODEX_HOME directory")
    p_imp.add_argument("--agy-dir", type=Path, default=None, help="Override Antigravity appDataDir")
    p_imp.add_argument("--max-turns", type=int, default=None, help="Limit import to the most recent N turns")
    p_imp.add_argument("--no-tools", action="store_true", help="Omit compact tool-call summaries")
    p_imp.add_argument("--limit", type=int, default=40, help="Maximum sessions shown with --list (default: 40)")
    p_imp.add_argument("--json", action="store_true", help="Output JSON")
    p_imp.add_argument("-n", "--dry-run", action="store_true", default=argparse.SUPPRESS, help="Preview import without writing files")

    return parser


def _dispatch_main(parser: argparse.ArgumentParser, args: argparse.Namespace, overrides: Dict[str, str]) -> int:
    profiles = discover_profiles(desk_root=args.desk_root, account_overrides=overrides)

    if args.cmd is None:
        if sys.stdin.isatty() and sys.stdout.isatty():
            return run_wizard(profiles, dry_run=args.dry_run, desk_root=args.desk_root)
        parser.print_help()
        return 0

    if args.cmd in ("ui", "web", "gui"):
        return cmd_ui(args, profiles)
    if args.cmd == "tui":
        return cmd_tui(args, profiles)
    if args.cmd in ("tree", "graph"):
        return cmd_tree(args, profiles)
    if args.cmd in ("reparent", "link"):
        return cmd_reparent(args, profiles)

    if args.cmd in ("new-profile", "new", "create-profile"):
        return cmd_new_profile(args, profiles)
    if args.cmd in ("remove-profile", "rm-profile", "delete-profile"):
        return cmd_remove_profile(args, profiles)
    if args.cmd in ("install-icon", "app-icon", "shortcut"):
        return cmd_install_icon(args, profiles)
    if args.cmd in ("open", "launch"):
        return cmd_open(args, profiles)
    if args.cmd == "run":
        return cmd_run(args, profiles)
    if args.cmd in ("link-profile", "map-profile", "link-profiles"):
        return cmd_link_profile(args, profiles)
    if args.cmd in ("profiles", "p"):
        return cmd_profiles(args, profiles)
    if args.cmd in ("list", "ls"):
        return cmd_list(args, profiles)
    if args.cmd in ("show", "info"):
        return cmd_show(args, profiles)
    if args.cmd in ("move", "mv"):
        return cmd_transfer("move", args, profiles)
    if args.cmd in ("copy", "cp"):
        return cmd_transfer("copy", args, profiles)
    if args.cmd in ("import-cli", "promote", "to-desktop"):
        return cmd_import_cli(args, profiles)
    if args.cmd in ("resume", "to-cli", "open-cli"):
        return cmd_resume(args, profiles)
    if args.cmd in ("relocate", "mv-cwd", "rehome"):
        return cmd_relocate(args, profiles)
    if args.cmd in ("sync", "share"):
        return cmd_sync(args, profiles)
    if args.cmd == "unshare":
        return cmd_unshare(args, profiles)
    if args.cmd in ("bridge", "rc"):
        return cmd_bridge(args, desk_profiles=profiles)
    if args.cmd in ("doctor", "check"):
        return cmd_doctor(args, profiles)
    if args.cmd in ("export", "handoff"):
        return cmd_export(args, profiles)
    if args.cmd in ("import", "import-external"):
        return cmd_import_external(args, profiles)

    parser.print_help()
    return 1


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    args.dry_run = bool(getattr(args, "dry_run", False))
    args.desk_root = getattr(args, "desk_root", None)
    is_demo = bool(getattr(args, "demo", False))

    overrides: Dict[str, str] = {}
    for item in args.account:
        if "=" not in item:
            raise SystemExit(f"error: --account expects PROFILE=UUID_PREFIX (got '{item}')")
        k, v = item.split("=", 1)
        overrides[k.strip().lower()] = v.strip()

    if is_demo:
        demo_mod = _import_sibling_module("demo")
        with demo_mod.demo_sandbox_context() as (_, demo_desk_root):
            args.desk_root = demo_desk_root
            if not getattr(args, "json", False) and args.cmd not in ("ui", "web", "gui", "tui"):
                print(ST.yellow("[demo] Using disposable sandbox — your real ~/.claude is untouched."), file=sys.stderr)
            return _dispatch_main(parser, args, overrides)

    return _dispatch_main(parser, args, overrides)


if __name__ == "__main__":
    raise SystemExit(main())
