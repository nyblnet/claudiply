#!/usr/bin/env python3
"""claudiply — Create Claude profiles and inspect, move, copy, or sync
Claude Code Desktop sessions across profiles and accounts (macOS, Linux, Windows).

Run with no arguments for an interactive wizard, or use subcommands:
  claudiply new-profile [name] [base-profile] [--cli-only | --desk] [--standalone]
  claudiply remove-profile [name] [--cli-only | --desk-only] [--keep-data]
  claudiply profiles
  claudiply list [profile] [--search TEXT]
  claudiply show <session>
  claudiply move [session] [to-profile] [--from PROFILE] [--dry-run]
  claudiply copy [session] [to-profile] [--from PROFILE] [--dry-run]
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
import subprocess
import sys
import tempfile
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

UUID_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)
__version__ = "0.1.0"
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


def load_sessions(profile: DeskProfile, include_archived: bool = True) -> List[DeskSession]:
    sdir = profile.sessions_dir
    if not sdir or not sdir.is_dir():
        return []
    sessions: List[DeskSession] = []
    for path in sdir.glob("local_*.json"):
        data = load_json_safe(path)
        if not data:
            continue
        is_arch = bool(data.get("isArchived", False))
        if not include_archived and is_arch:
            continue
        sid = data.get("sessionId") or path.stem
        cli_sid = data.get("cliSessionId") or ""
        title = (data.get("title") or "").strip() or "(untitled)"
        cwd = data.get("cwd") or data.get("originCwd") or ""
        created = float(data.get("createdAt") or 0)
        last_act = float(data.get("lastActivityAt") or created or path.stat().st_mtime * 1000)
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


def _copy_jsonl_rewriting_session_id(src_file: Path, dst_file: Path, old_id: str, new_id: str) -> None:
    dst_file.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".tmp-", suffix=".jsonl", dir=str(dst_file.parent))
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
                    if isinstance(rec, dict) and rec.get("sessionId") == old_id:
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


def _copy_subagent_dir(src_dir: Path, dst_dir: Path, old_id: str, new_id: str) -> None:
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
                _copy_jsonl_rewriting_session_id(src_f, dst_f, old_id, new_id)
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


def execute_plan(plan: TransferPlan, force: bool = False) -> None:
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
        if plan.mode == "copy":
            dst_jsonl = dst_proj_slug / f"{plan.new_cli_session_id}.jsonl"
            _copy_jsonl_rewriting_session_id(
                src_jsonl, dst_jsonl, s.cli_session_id, plan.new_cli_session_id
            )
            if src_sub:
                _copy_subagent_dir(
                    src_sub,
                    dst_proj_slug / plan.new_cli_session_id,
                    s.cli_session_id,
                    plan.new_cli_session_id,
                )
        elif not plan.shared_projects_dir:
            dst_proj_slug.mkdir(parents=True, exist_ok=True)
            dst_jsonl = dst_proj_slug / src_jsonl.name
            shutil.copy2(src_jsonl, dst_jsonl)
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
    if args.profile:
        target_profiles = [resolve_profile(args.profile, profiles)]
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


def cmd_show(args: argparse.Namespace, profiles: Sequence[DeskProfile]) -> int:
    if args.from_profile:
        search_profiles = [resolve_profile(args.from_profile, profiles)]
    else:
        search_profiles = [p for p in profiles if p.account_uuid]

    all_s: List[DeskSession] = []
    for p in search_profiles:
        all_s.extend(load_sessions(p, include_archived=True))

    matches = match_sessions(all_s, args.session)
    if not matches:
        raise SystemExit(f"error: no session matched '{args.session}'.")
    if len(matches) > 1:
        print(ST.yellow(f"Multiple sessions matched '{args.session}':"))
        render_sessions_table(matches[:15], show_profile=True)
        raise SystemExit("Pass a more specific ID prefix or --from <profile>.")

    s = matches[0]
    transcript = find_cli_transcript(s.profile.projects_dir, s.cli_session_id)
    wt_leases = find_worktree_leases(s.profile, s.session_id)
    pids = find_running_pids(s)

    if args.json:
        print(json.dumps({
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
    return 0


def cmd_transfer(mode: str, args: argparse.Namespace, profiles: Sequence[DeskProfile]) -> int:
    is_tty = sys.stdin.isatty() and sys.stdout.isatty()
    signed_in = [p for p in profiles if p.account_uuid]
    if len(signed_in) < 2 and mode == "move":
        raise SystemExit(
            "error: need at least two signed-in Claude Desktop profiles to move sessions.\n"
            "Run 'claudiply profiles' to see detected profiles."
        )

    src_profile: Optional[DeskProfile] = (
        resolve_profile(args.from_profile, profiles) if args.from_profile else None
    )
    dst_profile: Optional[DeskProfile] = (
        resolve_profile(args.to_profile, profiles) if args.to_profile else None
    )

    selected: List[DeskSession] = []

    if args.session:
        search_profiles = [src_profile] if src_profile else signed_in
        pool: List[DeskSession] = []
        for p in search_profiles:
            pool.extend(load_sessions(p, include_archived=True))
        matches = match_sessions(pool, args.session)
        if not matches:
            raise SystemExit(f"error: no session matched '{args.session}'.")
        if len(matches) == 1:
            selected = matches
            src_profile = matches[0].profile
        elif is_tty:
            if not src_profile:
                # If all matches belong to one profile, use it directly
                uniq = {m.profile.name: m.profile for m in matches}
                if len(uniq) == 1:
                    src_profile = next(iter(uniq.values()))
                else:
                    src_profile = prompt_profile("Matches span multiple profiles — choose source profile", list(uniq.values()))
            selected = prompt_sessions(src_profile, initial_filter=args.session, include_archived=args.all)
        else:
            print(f"error: '{args.session}' matched {len(matches)} sessions; be more specific or pass --from:", file=sys.stderr)
            render_sessions_table(matches[:15], show_profile=True)
            return 1
    else:
        if not is_tty:
            raise SystemExit(f"error: specify <session> and <to-profile> when running non-interactively.")
        if not src_profile:
            src_profile = prompt_profile(f"Source profile (where the session lives now)", profiles)
        selected = prompt_sessions(src_profile, include_archived=args.all)

    assert src_profile is not None
    if not dst_profile:
        if not is_tty:
            raise SystemExit("error: specify <to-profile> when running non-interactively.")
        dst_profile = prompt_profile(
            f"Destination profile ({mode} into)",
            profiles,
            exclude=src_profile.name if mode == "move" else None,
        )

    if mode == "move" and src_profile.name == dst_profile.name:
        raise SystemExit(f"error: source and destination profile are both '{src_profile.name}'.")

    plans = [build_plan(mode, s, dst_profile) for s in selected]
    print_plan(plans)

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
        execute_plan(plan, force=args.force)

    verb_past = "Moved" if mode == "move" else "Copied"
    plural = "session" if len(plans) == 1 else "sessions"
    print(f"\n{ST.green(f'Done! {verb_past} {len(plans)} {plural} -> {dst_profile.label()}.')}")
    reopen_hint = (
        f"Press Cmd+R (macOS) / Ctrl+R or reopen Claude Desktop ({dst_profile.launcher or dst_profile.name})"
        if detect_os_name() == "macos"
        else f"Reload (Ctrl+R) or reopen Claude Desktop ({dst_profile.launcher or dst_profile.name})"
    )
    print(ST.dim(f"Next: {reopen_hint} to see the updated Code sidebar."))
    return 0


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
    return False


def remove_dir_link(path: Path) -> None:
    if path.is_symlink():
        path.unlink()
    elif hasattr(os.path, "isjunction") and os.path.isjunction(path):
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
        target = Path(os.path.realpath(cand))
        return target
    return cand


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

    print(f"\n{ST.green(f'Done! Profile {new_suffix!r} is ready.')}")
    print(f"  CLI     : {ST.cyan(f'claude-{new_suffix}')}")
    if with_desk:
        print(f"  Desktop : {ST.cyan(f'claude-desk-{new_suffix}')}  {ST.dim('(quit other Claude Desktop windows during first sign-in)')}")
        if not standalone and desk_seed_name:
            print(
                f"  Sync    : {ST.dim(f'After signing into Desktop once, run: claudiply sync {desk_seed_name} {new_suffix}')}"
            )

    path_entries = os.environ.get("PATH", "").split(os.pathsep)
    if launchers and str(bin_dir) not in path_entries:
        print(ST.yellow(f"\n  Note: {short_path(str(bin_dir))} is not currently on your PATH."))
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

    if not remove_cli_dir and not remove_desk_dir and not launchers:
        raise SystemExit(f"error: nothing found on disk for profile '{target_name}'.")

    running_desk_pids = find_running_desk_pids(target_desk) if (remove_desk_dir and target_desk) else []
    cli_links, cli_reals = _collect_links_inside_cli(target_cli_dir) if remove_cli_dir else ([], [])
    desk_links = _collect_links_inside_desk(target_desk_dir) if remove_desk_dir else []

    print(f"\n{ST.bold(f'Plan: REMOVE PROFILE ({target_name})')}")
    if args.keep_data:
        print(f"  Data        : {ST.green('kept')} (--keep-data; only launcher scripts will be removed)")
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

    print(f"\n{ST.green(f'Done! Removed profile {target_name!r}.')}")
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
        os.chdir(eff_p.cwd)
        os.execvpe(claude_bin, [claude_bin, *argv[1:]], env)
        return 0  # unreachable on POSIX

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


def run_bridge_wizard(dry_run: bool = False) -> int:
    """Interactive submenu for inspecting, rewriting, and reattaching bridge-pointer.json files."""
    os_name = detect_os_name()
    while True:
        pointers, cli_dirs, cli_meta = discover_bridge_pointers()
        print()
        print(f"{ST.bold('Remote Control bridge pointers')} {ST.dim(f'({len(pointers)} found)')}")
        print()
        _render_bridge_table(pointers)
        if not pointers:
            return 0

        dead_count = sum(1 for p in pointers if not p.is_live)
        print(f"\n{ST.bold('Remote Control actions')}")
        print(f"  {ST.bold('1')}. Rewrite a bridge-pointer.json (sessionId / envId / account)")
        print(f"  {ST.bold('2')}. Reattach a Remote Control session (or repo + worktrees)")
        if dead_count:
            print(f"  {ST.bold('3')}. Reattach all dead session(s) ({dead_count})")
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

        if choice in ("1", "rewrite", "edit"):
            ns = argparse.Namespace(
                target=None, profile=None, session_id=None, env_id=None,
                dir=None, source=None, update_account=False, clear_pid=False,
                keep_pid=False, no_backup=False, dry_run=dry_run, yes=False, force=False,
            )
            cmd_bridge_rewrite(ns)
            continue

        if choice in ("2", "reattach", "attach", "restore") or (choice == "3" and dead_count):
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


def cmd_bridge(args: argparse.Namespace) -> int:
    action = getattr(args, "bridge_cmd", None)
    if action is None:
        if sys.stdin.isatty() and sys.stdout.isatty():
            return run_bridge_wizard(dry_run=bool(getattr(args, "dry_run", False)))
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
    if action in ("reattach", "attach", "restore"):
        return cmd_bridge_reattach(args)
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
            if entry.is_symlink() and not entry.exists():
                if item == "CLAUDE.md":
                    continue  # optional file; valid if base doesn't have global CLAUDE.md yet
                broken_found = True
                target = os.readlink(entry)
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


def run_wizard(profiles: Sequence[DeskProfile], dry_run: bool = False) -> int:
    print()
    render_profiles_table(profiles)
    signed_in_desk = [p for p in profiles if p.account_uuid]
    _, cli_dirs = discover_cli_accounts()
    has_removable = bool((set(cli_dirs.keys()) | {p.name for p in profiles}) - {"default"})
    has_bridges = bool(discover_bridge_pointers()[0])

    print(f"\n{ST.bold('What would you like to do?')}")
    actions: Dict[str, Tuple[str, str]] = {}
    idx = 1

    if len(signed_in_desk) < 2:
        if profiles or cli_dirs:
            print(ST.dim("  Tip: Create a second profile to move, copy, or sync sessions across accounts.\n"))
        actions[str(idx)] = ("new", "Create a new Claude profile (CLI + Desktop)")
        idx += 1
        if len(signed_in_desk) == 1:
            actions[str(idx)] = ("list", "Browse / search sessions")
            idx += 1
        if has_removable:
            actions[str(idx)] = ("remove", "Remove a profile")
            idx += 1
        if has_bridges:
            actions[str(idx)] = ("bridge", "Manage Remote Control bridge pointers (list / rewrite / reattach)")
            idx += 1
        actions[str(idx)] = ("doctor", "Run health check (doctor)")
        idx += 1
    else:
        actions[str(idx)] = ("move", "Move session(s) to another profile/account")
        idx += 1
        actions[str(idx)] = ("copy", "Copy (clone) session(s) to another profile/account")
        idx += 1
        actions[str(idx)] = ("sync", "Sync Desktop Code sessions between two profiles")
        idx += 1
        actions[str(idx)] = ("new", "Create a new Claude profile (CLI + Desktop)")
        idx += 1
        if has_removable:
            actions[str(idx)] = ("remove", "Remove a profile")
            idx += 1
        actions[str(idx)] = ("bridge", "Manage Remote Control bridge pointers (list / rewrite / reattach)")
        idx += 1
        actions[str(idx)] = ("list", "Browse / search sessions")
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
    if selected_act in ("move", "m"):
        ns = argparse.Namespace(
            session=None, to_profile=None, from_profile=None,
            dry_run=dry_run, yes=False, force=False, all=False,
        )
        return cmd_transfer("move", ns, profiles)
    if selected_act in ("copy", "c"):
        ns = argparse.Namespace(
            session=None, to_profile=None, from_profile=None,
            dry_run=dry_run, yes=False, force=False, all=False,
        )
        return cmd_transfer("copy", ns, profiles)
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
        prof = prompt_profile("Which profile do you want to browse?", profiles)
        picked = prompt_sessions(prof)
        if picked:
            ns = argparse.Namespace(session=picked[0].session_id, from_profile=prof.name, json=False)
            print()
            return cmd_show(ns, profiles)
    if selected_act in ("doctor", "doc", "d"):
        ns = argparse.Namespace(strict=False, json=False, desk_root=None)
        return cmd_doctor(ns, profiles)
    if selected_act in ("bridge", "rc"):
        return run_bridge_wizard(dry_run=dry_run)
    return 0


# ---------------------------------------------------------------------------
# Argument parser
# ---------------------------------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    epilog = """examples:
  claudiply                                  Interactive wizard
  claudiply new-profile                      Guided new-profile setup (CLI + Desktop)
  claudiply new-profile work2 work           Create 'work2' mapped onto 'work'
  claudiply new-profile sandbox --standalone Create a completely isolated profile
  claudiply remove-profile work2             Remove 'work2' safely (keeps shared base data)
  claudiply profiles                         List all CLI & Desktop profiles
  claudiply list work --search "auth"        Search sessions in 'work'
  claudiply show local_a1b2c3d4              Inspect a session
  claudiply move "auth refactor" work2 --from work
  claudiply copy a1b2c3d4 personal --dry-run Preview cloning a session to 'personal'
  claudiply sync work work2                  Two-way sync all Desktop Code sessions
  claudiply sync work work2 --watch          Keep Desktop sidebars in sync live
  claudiply bridge list                      List Remote Control bridge-pointer.json files
  claudiply bridge rewrite myrepo --session-id session_... --env-id env_...
  claudiply bridge reattach myrepo --tmux    Reattach Remote Control session(s) via tmux
  claudiply doctor                           Check for broken links or config issues"""

    parser = argparse.ArgumentParser(
        prog="claudiply",
        description="Create Claude profiles and inspect, move, copy, or sync Claude Code Desktop sessions.",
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
    p_rm.add_argument("--os", dest="os_override", choices=["macos", "linux", "windows"], default=None, help="Override OS detection")
    p_rm.add_argument("-n", "--dry-run", action="store_true", default=argparse.SUPPRESS, help="Preview plan without modifying files")
    p_rm.add_argument("-y", "--yes", action="store_true", help="Skip confirmation prompt")
    p_rm.add_argument("-f", "--force", action="store_true", help="Proceed even if Desktop window is currently open")

    p_prof = sub.add_parser("profiles", aliases=["p"], help="List discovered Claude CLI & Desktop profiles")
    p_prof.add_argument("--json", action="store_true", help="Output JSON")

    p_list = sub.add_parser("list", aliases=["ls"], help="List Desktop Code sessions")
    p_list.add_argument("profile", nargs="?", help="Profile name (omit to list across all profiles)")
    p_list.add_argument("-s", "--search", default="", help="Filter by title, repo, or session ID")
    p_list.add_argument("--repo", default="", help="Filter by repo name or path substring")
    p_list.add_argument("-a", "--all", action="store_true", help="Include archived sessions")
    p_list.add_argument("-l", "--limit", type=int, default=25, help="Max sessions to display (0 = unlimited, default: 25)")
    p_list.add_argument("--json", action="store_true", help="Output JSON")

    p_show = sub.add_parser("show", aliases=["info"], help="Inspect details of a single session")
    p_show.add_argument("session", help="Session ID (full or prefix), CLI ID, or title substring")
    p_show.add_argument("--from", dest="from_profile", default=None, help="Source profile name")
    p_show.add_argument("--json", action="store_true", help="Output JSON")

    for name, aliases, help_txt in (
        ("move", ["mv"], "Move session(s) from one profile/account to another"),
        ("copy", ["cp"], "Copy (clone) session(s) independently to another profile/account"),
    ):
        p_tr = sub.add_parser(name, aliases=aliases, help=help_txt)
        p_tr.add_argument("session", nargs="?", help="Session ID, CLI ID, or title substring (omit for interactive picker)")
        p_tr.add_argument("to_profile", nargs="?", help="Destination profile name (omit to choose interactively)")
        p_tr.add_argument("--from", dest="from_profile", default=None, help="Source profile name")
        p_tr.add_argument("-a", "--all", action="store_true", help="Include archived sessions in interactive picker")
        p_tr.add_argument("-n", "--dry-run", action="store_true", default=argparse.SUPPRESS, help="Preview plan without modifying files")
        p_tr.add_argument("-y", "--yes", action="store_true", help="Skip confirmation prompt")
        p_tr.add_argument("-f", "--force", action="store_true", help="Overwrite existing destination or move active session")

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
        help="Inspect, rewrite, and reattach Remote Control bridge-pointer.json sessions",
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

    p_ba = b_sub.add_parser("reattach", aliases=["attach", "restore"], help="Reattach Remote Control session(s) from the shell")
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

    p_doc = sub.add_parser("doctor", aliases=["check"], help="Check for broken links, ENOTDIR symlink traps, and launcher issues")
    p_doc.add_argument("--strict", action="store_true", help="Exit non-zero on warnings as well as errors")
    p_doc.add_argument("--json", action="store_true", help="Output JSON")

    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    args.dry_run = bool(getattr(args, "dry_run", False))
    args.desk_root = getattr(args, "desk_root", None)

    overrides: Dict[str, str] = {}
    for item in args.account:
        if "=" not in item:
            raise SystemExit(f"error: --account expects PROFILE=UUID_PREFIX (got '{item}')")
        k, v = item.split("=", 1)
        overrides[k.strip().lower()] = v.strip()

    profiles = discover_profiles(desk_root=args.desk_root, account_overrides=overrides)

    if args.cmd is None:
        if sys.stdin.isatty() and sys.stdout.isatty():
            return run_wizard(profiles, dry_run=args.dry_run)
        parser.print_help()
        return 0

    if args.cmd in ("new-profile", "new", "create-profile"):
        return cmd_new_profile(args, profiles)
    if args.cmd in ("remove-profile", "rm-profile", "delete-profile"):
        return cmd_remove_profile(args, profiles)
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
    if args.cmd in ("sync", "share"):
        return cmd_sync(args, profiles)
    if args.cmd == "unshare":
        return cmd_unshare(args, profiles)
    if args.cmd in ("bridge", "rc"):
        return cmd_bridge(args)
    if args.cmd in ("doctor", "check"):
        return cmd_doctor(args, profiles)

    parser.print_help()
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
