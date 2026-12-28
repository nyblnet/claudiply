"""Cross-harness session import & export for claudiply.

Converts sessions via a clean Canonical Session IR between:
  - Claude Code CLI & Claude Desktop (.jsonl + local_*.json)
  - OpenAI Codex CLI (~/.codex/sessions/YYYY/MM/DD/rollout-*.jsonl)
  - Antigravity / agy (~/.gemini/antigravity/brain/<id>/.system_generated/logs/transcript*.jsonl)
  - Portable Markdown handoff documents (.md)

Pure Python 3.9+ standard library; zero external dependencies.
"""

from __future__ import annotations

import json
import os
import re
import time
import urllib.error
import urllib.request
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

if __package__:
    from . import cli as core
else:
    import cli as core  # type: ignore


@dataclass
class CanonicalTurn:
    role: str  # "user" or "assistant"
    text: str
    timestamp: str = ""
    model: str = ""
    tool_summary: List[str] = field(default_factory=list)


@dataclass
class CanonicalSession:
    source_harness: str  # "claude", "codex", "agy", "markdown"
    source_id: str
    source_path: Optional[Path]
    title: str
    cwd: str
    git_branch: str = ""
    model: str = ""
    created_at: str = ""
    updated_at_ms: int = 0
    turns: List[CanonicalTurn] = field(default_factory=list)


@dataclass
class ExternalSessionSummary:
    harness: str  # "codex" or "agy"
    session_id: str
    short_id: str
    path: Path
    title: str
    cwd: str
    repo: str
    git_branch: str
    model: str
    updated_at_ms: int
    age: str
    size_label: str


def _iso_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def _parse_iso_ms(ts: str) -> int:
    if not ts:
        return 0
    s = ts.strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        return int(datetime.fromisoformat(s).timestamp() * 1000)
    except Exception:
        return 0


def _clean_title(text: str, fallback: str = "(untitled)") -> str:
    if not text:
        return fallback
    t = re.sub(r"</?USER_REQUEST>", "", text)
    t = re.sub(r"<SYSTEM_MESSAGE>[\s\S]*?</SYSTEM_MESSAGE>", "", t)
    t = " ".join(t.split()).strip()
    if not t:
        return fallback
    return t[:78] + "…" if len(t) > 78 else t


def _short_arg_hint(args: Any) -> str:
    if isinstance(args, str):
        try:
            args = json.loads(args)
        except Exception:
            s = " ".join(args.split())
            return s[:48] + "…" if len(s) > 48 else s
    if not isinstance(args, dict):
        return ""
    for key in ("Path", "path", "file_path", "CommandLine", "command", "cmd", "query", "pattern", "url"):
        val = args.get(key)
        if isinstance(val, str) and val.strip():
            s = " ".join(val.split())
            return s[:48] + "…" if len(s) > 48 else s
    return ""


def _normalize_harness(name: str) -> str:
    low = (name or "").strip().lower()
    if low in ("codex", "codex-cli", "openai"):
        return "codex"
    if low in ("agy", "antigravity"):
        return "agy"
    if low in ("markdown", "md"):
        return "markdown"
    if low in ("claude", "claude-code"):
        return "claude"
    raise SystemExit(f"error: unsupported harness '{name}'. Supported: codex, agy, markdown.")


# ---------------------------------------------------------------------------
# Discovery: Codex CLI & Antigravity (agy)
# ---------------------------------------------------------------------------

def default_codex_home() -> Path:
    env = os.environ.get("CODEX_HOME")
    if env:
        return Path(os.path.expanduser(env))
    return Path.home() / ".codex"


def default_agy_root() -> Path:
    env = os.environ.get("CLAUDIPLY_AGY_DIR")
    if env:
        return Path(os.path.expanduser(env))
    return Path.home() / ".gemini" / "antigravity"


def _quick_parse_codex(path: Path) -> Optional[ExternalSessionSummary]:
    try:
        st = path.stat()
    except OSError:
        return None
    sid = ""
    cwd = ""
    branch = ""
    model = ""
    title = ""
    try:
        with open(path, encoding="utf-8", errors="ignore") as f:
            for i, line in enumerate(f):
                if i >= 160:
                    break
                s = line.strip()
                if not s:
                    continue
                try:
                    rec = json.loads(s)
                except Exception:
                    continue
                rtype = rec.get("type")
                payload = rec.get("payload")
                if not isinstance(payload, dict):
                    continue
                if rtype == "session_meta":
                    sid = str(payload.get("id") or payload.get("session_id") or sid)
                    cwd = str(payload.get("cwd") or cwd)
                    git_d = payload.get("git")
                    if isinstance(git_d, dict) and git_d.get("branch"):
                        branch = str(git_d["branch"])
                elif rtype == "turn_context":
                    cwd = str(payload.get("cwd") or cwd)
                    model = str(payload.get("model") or model)
                elif rtype == "response_item" and payload.get("type") == "message" and payload.get("role") == "user" and not title:
                    parts = payload.get("content")
                    if isinstance(parts, list):
                        for pt in parts:
                            if isinstance(pt, dict) and pt.get("type") in ("input_text", "text"):
                                txt = str(pt.get("text") or "").strip()
                                if txt and not txt.startswith("<environment_context>") and not txt.startswith("# AGENTS.md"):
                                    title = _clean_title(txt)
                                    break
                elif rtype == "event_msg" and payload.get("type") == "user_message" and not title:
                    msg = str(payload.get("message") or "").strip()
                    if msg:
                        title = _clean_title(msg)
                if sid and cwd and title:
                    break
    except OSError:
        return None

    if not sid:
        m = re.search(r"([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})", path.stem)
        sid = m.group(1) if m else path.stem
    mtime_ms = int(st.st_mtime * 1000)
    repo = Path(cwd).name if cwd else "(unknown)"
    return ExternalSessionSummary(
        harness="codex",
        session_id=sid,
        short_id=sid[:8],
        path=path,
        title=title or path.stem,
        cwd=cwd,
        repo=repo,
        git_branch=branch,
        model=model,
        updated_at_ms=mtime_ms,
        age=core.human_age(mtime_ms),
        size_label=core.human_bytes(st.st_size),
    )


def discover_codex_sessions(codex_home: Optional[Path] = None, limit: int = 80) -> List[ExternalSessionSummary]:
    root = (codex_home or default_codex_home()) / "sessions"
    if not root.is_dir():
        return []
    files = [p for p in root.rglob("*.jsonl") if p.is_file()]
    files.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    out: List[ExternalSessionSummary] = []
    for jf in files[: max(limit * 2, 120)]:
        item = _quick_parse_codex(jf)
        if item:
            out.append(item)
        if len(out) >= limit:
            break
    return out


def _quick_parse_agy(transcript_path: Path) -> Optional[ExternalSessionSummary]:
    try:
        st = transcript_path.stat()
    except OSError:
        return None
    conv_id = transcript_path.parents[2].name
    title = ""
    model = ""
    cwd = ""
    try:
        with open(transcript_path, encoding="utf-8", errors="ignore") as f:
            for i, line in enumerate(f):
                if i >= 80:
                    break
                s = line.strip()
                if not s:
                    continue
                try:
                    rec = json.loads(s)
                except Exception:
                    continue
                rtype = rec.get("type")
                if rtype == "USER_INPUT" and not title:
                    txt = str(rec.get("content") or "")
                    # Strip XML wrapper tags if present
                    m_ur = re.search(r"<USER_REQUEST>([\s\S]*?)</USER_REQUEST>", txt)
                    clean_txt = m_ur.group(1) if m_ur else txt
                    cand = _clean_title(clean_txt, fallback="")
                    if cand:
                        title = cand
                elif rtype == "PLANNER_RESPONSE":
                    if rec.get("model") and not model:
                        model = str(rec["model"])
                    if not cwd and isinstance(rec.get("tool_calls"), list):
                        for tc in rec["tool_calls"]:
                            if not isinstance(tc, dict):
                                continue
                            targs = tc.get("args")
                            if isinstance(targs, dict):
                                p_arg = targs.get("Path") or targs.get("Cwd")
                                if isinstance(p_arg, str) and os.path.isabs(p_arg):
                                    cand_p = Path(p_arg)
                                    if cand_p.is_dir():
                                        cwd = str(cand_p)
                                    elif cand_p.parent.is_dir():
                                        cwd = str(cand_p.parent)
                                    break
                if title and model and cwd:
                    break
    except OSError:
        return None

    mtime_ms = int(st.st_mtime * 1000)
    repo = Path(cwd).name if cwd else "(workspace)"
    return ExternalSessionSummary(
        harness="agy",
        session_id=conv_id,
        short_id=conv_id[:8],
        path=transcript_path,
        title=title or f"Antigravity {conv_id[:8]}",
        cwd=cwd,
        repo=repo,
        git_branch="",
        model=model,
        updated_at_ms=mtime_ms,
        age=core.human_age(mtime_ms),
        size_label=core.human_bytes(st.st_size),
    )


def discover_agy_sessions(agy_root: Optional[Path] = None, limit: int = 80) -> List[ExternalSessionSummary]:
    brain = (agy_root or default_agy_root()) / "brain"
    if not brain.is_dir():
        return []
    files = [p for p in brain.glob("*/.system_generated/logs/transcript.jsonl") if p.is_file()]
    files.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    out: List[ExternalSessionSummary] = []
    for tf in files[: max(limit * 2, 120)]:
        item = _quick_parse_agy(tf)
        if item:
            out.append(item)
        if len(out) >= limit:
            break
    return out


def discover_external_sessions(
    harness: str,
    codex_home: Optional[Path] = None,
    agy_root: Optional[Path] = None,
    limit: int = 80,
) -> List[ExternalSessionSummary]:
    h = _normalize_harness(harness)
    if h == "codex":
        return discover_codex_sessions(codex_home=codex_home, limit=limit)
    if h == "agy":
        return discover_agy_sessions(agy_root=agy_root, limit=limit)
    return []


# ---------------------------------------------------------------------------
# Readers -> CanonicalSession
# ---------------------------------------------------------------------------

def _extract_claude_text_and_tools(content: Any) -> Tuple[str, List[str]]:
    if isinstance(content, str):
        return content.strip(), []
    texts: List[str] = []
    tools: List[str] = []
    if isinstance(content, list):
        for blk in content:
            if not isinstance(blk, dict):
                continue
            btype = blk.get("type")
            if btype == "text" and isinstance(blk.get("text"), str):
                t = blk["text"].strip()
                if t:
                    texts.append(t)
            elif btype == "tool_use":
                tname = str(blk.get("name") or "tool")
                hint = _short_arg_hint(blk.get("input"))
                tools.append(f"{tname}({hint})" if hint else tname)
    return "\n\n".join(texts).strip(), tools


def read_claude_session(
    jsonl_path: Path,
    title_override: str = "",
    cwd_override: str = "",
    max_turns: Optional[int] = None,
) -> CanonicalSession:
    sid = jsonl_path.stem
    title = title_override
    cwd = cwd_override
    branch = ""
    model = ""
    created = ""
    turns: List[CanonicalTurn] = []
    pending_tools: List[str] = []

    with open(jsonl_path, encoding="utf-8", errors="replace") as f:
        for line in f:
            s = line.strip()
            if not s:
                continue
            try:
                rec = json.loads(s)
            except Exception:
                continue
            if not isinstance(rec, dict):
                continue
            rtype = rec.get("type")
            ts = str(rec.get("timestamp") or "")
            if ts and not created:
                created = ts
            if rec.get("cwd") and not cwd:
                cwd = str(rec["cwd"])
            if rec.get("gitBranch") and not branch:
                branch = str(rec["gitBranch"])
            if rtype == "relocated" and rec.get("relocatedCwd"):
                cwd = str(rec["relocatedCwd"])
            elif rtype == "custom-title" and rec.get("customTitle") and not title:
                title = str(rec["customTitle"])
            elif rtype == "user":
                msg = rec.get("message") or {}
                txt, _ = _extract_claude_text_and_tools(msg.get("content"))
                if txt:
                    if pending_tools and turns and turns[-1].role == "assistant":
                        turns[-1].tool_summary.extend(pending_tools)
                        pending_tools = []
                    if not title:
                        title = _clean_title(txt)
                    turns.append(CanonicalTurn(role="user", text=txt, timestamp=ts))
            elif rtype == "assistant":
                msg = rec.get("message") or {}
                if msg.get("model"):
                    model = str(msg["model"])
                txt, tools = _extract_claude_text_and_tools(msg.get("content"))
                if tools:
                    pending_tools.extend(tools)
                if txt:
                    if turns and turns[-1].role == "assistant":
                        turns[-1].text = (turns[-1].text + "\n\n" + txt).strip()
                        turns[-1].tool_summary.extend(pending_tools)
                        if ts:
                            turns[-1].timestamp = ts
                    else:
                        turns.append(CanonicalTurn(role="assistant", text=txt, timestamp=ts, model=model, tool_summary=list(pending_tools)))
                    pending_tools = []

    if pending_tools:
        if turns and turns[-1].role == "assistant":
            turns[-1].tool_summary.extend(pending_tools)
        else:
            turns.append(CanonicalTurn(role="assistant", text="(tool actions executed)", model=model, tool_summary=pending_tools))

    if max_turns and max_turns > 0 and len(turns) > max_turns:
        turns = turns[-max_turns:]

    mtime_ms = int(jsonl_path.stat().st_mtime * 1000) if jsonl_path.exists() else int(time.time() * 1000)
    return CanonicalSession(
        source_harness="claude",
        source_id=sid,
        source_path=jsonl_path,
        title=title or f"Claude session {sid[:8]}",
        cwd=cwd,
        git_branch=branch,
        model=model,
        created_at=created or _iso_now(),
        updated_at_ms=mtime_ms,
        turns=turns,
    )


def read_codex_session(jsonl_path: Path, max_turns: Optional[int] = None) -> CanonicalSession:
    sid = ""
    cwd = ""
    branch = ""
    model = ""
    created = ""
    title = ""
    turns: List[CanonicalTurn] = []
    pending_tools: List[str] = []

    with open(jsonl_path, encoding="utf-8", errors="replace") as f:
        for line in f:
            s = line.strip()
            if not s:
                continue
            try:
                rec = json.loads(s)
            except Exception:
                continue
            if not isinstance(rec, dict):
                continue
            rtype = rec.get("type")
            ts = str(rec.get("timestamp") or "")
            if ts and not created:
                created = ts
            payload = rec.get("payload")
            if not isinstance(payload, dict):
                continue

            if rtype == "session_meta":
                sid = str(payload.get("id") or payload.get("session_id") or sid)
                cwd = str(payload.get("cwd") or cwd)
                git_d = payload.get("git")
                if isinstance(git_d, dict) and git_d.get("branch"):
                    branch = str(git_d["branch"])
            elif rtype == "turn_context":
                cwd = str(payload.get("cwd") or cwd)
                model = str(payload.get("model") or model)
            elif rtype == "response_item":
                ptype = payload.get("type")
                if ptype == "message":
                    role = payload.get("role")
                    if role not in ("user", "assistant"):
                        continue
                    parts = payload.get("content")
                    chunks: List[str] = []
                    if isinstance(parts, list):
                        for pt in parts:
                            if isinstance(pt, dict) and pt.get("type") in ("input_text", "output_text", "text"):
                                txt = str(pt.get("text") or "").strip()
                                if txt:
                                    chunks.append(txt)
                    elif isinstance(parts, str) and parts.strip():
                        chunks.append(parts.strip())
                    full_txt = "\n\n".join(chunks).strip()
                    if not full_txt:
                        continue
                    if role == "user":
                        if full_txt.startswith("<environment_context>") or full_txt.startswith("# AGENTS.md"):
                            continue
                        if pending_tools and turns and turns[-1].role == "assistant":
                            turns[-1].tool_summary.extend(pending_tools)
                            pending_tools = []
                        if not title:
                            title = _clean_title(full_txt)
                        turns.append(CanonicalTurn(role="user", text=full_txt, timestamp=ts))
                    else:
                        if turns and turns[-1].role == "assistant":
                            turns[-1].text = (turns[-1].text + "\n\n" + full_txt).strip()
                            turns[-1].tool_summary.extend(pending_tools)
                        else:
                            turns.append(CanonicalTurn(role="assistant", text=full_txt, timestamp=ts, model=model, tool_summary=list(pending_tools)))
                        pending_tools = []
                elif ptype in ("function_call", "custom_tool_call"):
                    tname = str(payload.get("name") or "tool")
                    hint = _short_arg_hint(payload.get("arguments") or payload.get("input"))
                    pending_tools.append(f"{tname}({hint})" if hint else tname)

    if pending_tools:
        if turns and turns[-1].role == "assistant":
            turns[-1].tool_summary.extend(pending_tools)
        else:
            turns.append(CanonicalTurn(role="assistant", text="(tool actions executed)", model=model, tool_summary=pending_tools))

    if not sid:
        m = re.search(r"([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})", jsonl_path.stem)
        sid = m.group(1) if m else jsonl_path.stem
    if max_turns and max_turns > 0 and len(turns) > max_turns:
        turns = turns[-max_turns:]

    mtime_ms = int(jsonl_path.stat().st_mtime * 1000) if jsonl_path.exists() else int(time.time() * 1000)
    return CanonicalSession(
        source_harness="codex",
        source_id=sid,
        source_path=jsonl_path,
        title=title or f"Codex session {sid[:8]}",
        cwd=cwd,
        git_branch=branch,
        model=model,
        created_at=created or _iso_now(),
        updated_at_ms=mtime_ms,
        turns=turns,
    )


def read_agy_session(transcript_path: Path, max_turns: Optional[int] = None) -> CanonicalSession:
    # Prefer transcript_full.jsonl sibling when present for untruncated text
    full_cand = transcript_path.with_name("transcript_full.jsonl")
    src_path = full_cand if full_cand.is_file() else transcript_path
    conv_id = transcript_path.parents[2].name if len(transcript_path.parents) >= 3 else transcript_path.stem
    title = ""
    cwd = ""
    model = ""
    created = ""
    turns: List[CanonicalTurn] = []
    pending_tools: List[str] = []

    with open(src_path, encoding="utf-8", errors="replace") as f:
        for line in f:
            s = line.strip()
            if not s:
                continue
            try:
                rec = json.loads(s)
            except Exception:
                continue
            if not isinstance(rec, dict):
                continue
            rtype = rec.get("type")
            ts = str(rec.get("created_at") or "")
            if ts and not created:
                created = ts

            if rtype == "USER_INPUT":
                raw_txt = str(rec.get("content") or "")
                m_ur = re.search(r"<USER_REQUEST>([\s\S]*?)</USER_REQUEST>", raw_txt)
                txt = (m_ur.group(1) if m_ur else raw_txt).strip()
                if not txt:
                    continue
                if pending_tools and turns and turns[-1].role == "assistant":
                    turns[-1].tool_summary.extend(pending_tools)
                    pending_tools = []
                if not title:
                    title = _clean_title(txt)
                turns.append(CanonicalTurn(role="user", text=txt, timestamp=ts))

            elif rtype == "PLANNER_RESPONSE":
                if rec.get("model"):
                    model = str(rec["model"])
                tcalls = rec.get("tool_calls")
                if isinstance(tcalls, list):
                    for tc in tcalls:
                        if not isinstance(tc, dict):
                            continue
                        tname = str(tc.get("name") or "tool")
                        targs = tc.get("args")
                        hint = _short_arg_hint(targs)
                        pending_tools.append(f"{tname}({hint})" if hint else tname)
                        if not cwd and isinstance(targs, dict):
                            p_arg = targs.get("Path") or targs.get("Cwd")
                            if isinstance(p_arg, str) and os.path.isabs(p_arg):
                                cp = Path(p_arg)
                                if cp.is_dir():
                                    cwd = str(cp)
                                elif cp.parent.is_dir():
                                    cwd = str(cp.parent)
                reply = str(rec.get("content") or "").strip()
                if reply:
                    if turns and turns[-1].role == "assistant":
                        turns[-1].text = (turns[-1].text + "\n\n" + reply).strip()
                        turns[-1].tool_summary.extend(pending_tools)
                    else:
                        turns.append(CanonicalTurn(role="assistant", text=reply, timestamp=ts, model=model, tool_summary=list(pending_tools)))
                    pending_tools = []

    if pending_tools:
        if turns and turns[-1].role == "assistant":
            turns[-1].tool_summary.extend(pending_tools)
        else:
            turns.append(CanonicalTurn(role="assistant", text="(tool actions executed)", model=model, tool_summary=pending_tools))

    if max_turns and max_turns > 0 and len(turns) > max_turns:
        turns = turns[-max_turns:]

    mtime_ms = int(src_path.stat().st_mtime * 1000) if src_path.exists() else int(time.time() * 1000)
    return CanonicalSession(
        source_harness="agy",
        source_id=conv_id,
        source_path=src_path,
        title=title or f"Antigravity {conv_id[:8]}",
        cwd=cwd,
        git_branch="",
        model=model,
        created_at=created or _iso_now(),
        updated_at_ms=mtime_ms,
        turns=turns,
    )


# ---------------------------------------------------------------------------
# Writers: CanonicalSession -> Claude / Codex / Antigravity / Markdown
# ---------------------------------------------------------------------------

def _format_turn_text(turn: CanonicalTurn, include_tools: bool = True) -> str:
    txt = turn.text.strip()
    if include_tools and turn.tool_summary:
        # Keep tool summary compact and scannable (up to 12 distinct calls per turn)
        uniq = list(dict.fromkeys(turn.tool_summary))
        shown = uniq[:12]
        more = f" (+{len(uniq) - 12} more)" if len(uniq) > 12 else ""
        tool_line = f"[Tools used: {', '.join(shown)}{more}]"
        return f"{tool_line}\n\n{txt}" if txt else tool_line
    return txt


def render_markdown_handoff(session: CanonicalSession, include_tools: bool = True) -> str:
    """Render a clean, portable Markdown handoff prompt suitable for Antigravity, Codex, or docs."""
    lines = [
        "---",
        f"title: {json.dumps(session.title)}",
        f"source_harness: {session.source_harness}",
        f"source_session_id: {session.source_id}",
        f"cwd: {json.dumps(session.cwd or '')}",
        f"git_branch: {json.dumps(session.git_branch or '')}",
        f"model: {json.dumps(session.model or '')}",
        f"turns: {len(session.turns)}",
        f"exported_at: {_iso_now()}",
        "---",
        "",
        f"# Session Handoff: {session.title}",
        "",
        f"- **Origin:** `{session.source_harness}` (`{session.source_id}`)",
        f"- **Working Directory:** `{session.cwd or '(unspecified)'}`",
    ]
    if session.git_branch:
        lines.append(f"- **Git Branch:** `{session.git_branch}`")
    if session.model:
        lines.append(f"- **Last Model:** `{session.model}`")
    lines.extend(["", "## Conversation History", ""])
    for idx, t in enumerate(session.turns, 1):
        who = "User" if t.role == "user" else "Assistant"
        body = _format_turn_text(t, include_tools=include_tools)
        lines.append(f"### {idx}. {who}")
        lines.append("")
        lines.append(body)
        lines.append("")
    lines.append("## Continuation")
    lines.append("")
    lines.append("Continue this task from the conversation context above in the working directory listed.")
    lines.append("")
    return "\n".join(lines)


def write_codex_session(
    session: CanonicalSession,
    codex_home: Optional[Path] = None,
    out_path: Optional[Path] = None,
    include_tools: bool = True,
) -> Tuple[Path, str, str]:
    """Write a native Codex CLI rollout JSONL file and return (path, codex_session_id, resume_command)."""
    codex_sid = str(uuid.uuid4())
    now_dt = datetime.now(timezone.utc)
    ts_slug = now_dt.strftime("%Y-%m-%dT%H-%M-%S")
    iso_ts = now_dt.strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"

    if out_path is not None:
        dst = out_path
    else:
        base = codex_home or default_codex_home()
        dst = (
            base
            / "sessions"
            / now_dt.strftime("%Y")
            / now_dt.strftime("%m")
            / now_dt.strftime("%d")
            / f"rollout-{ts_slug}-{codex_sid}.jsonl"
        )
    dst.parent.mkdir(parents=True, exist_ok=True)

    records: List[Dict[str, Any]] = []
    ordinal = 0

    meta_payload: Dict[str, Any] = {
        "id": codex_sid,
        "session_id": codex_sid,
        "timestamp": session.created_at or iso_ts,
        "cwd": session.cwd or os.getcwd(),
        "originator": "claudiply",
        "cli_version": core.__version__,
        "source": "cli",
    }
    if session.git_branch:
        meta_payload["git"] = {"branch": session.git_branch}
    records.append({"timestamp": iso_ts, "type": "session_meta", "ordinal": ordinal, "payload": meta_payload})
    ordinal += 1

    records.append({
        "timestamp": iso_ts,
        "type": "turn_context",
        "ordinal": ordinal,
        "payload": {"cwd": session.cwd or os.getcwd(), "model": session.model or "gpt-5.3-codex"},
    })
    ordinal += 1

    for t in session.turns:
        t_ts = t.timestamp or iso_ts
        body = _format_turn_text(t, include_tools=include_tools)
        if not body:
            continue
        if t.role == "user":
            records.append({
                "timestamp": t_ts,
                "type": "response_item",
                "ordinal": ordinal,
                "payload": {
                    "type": "message",
                    "role": "user",
                    "content": [{"type": "input_text", "text": body}],
                },
            })
            ordinal += 1
        else:
            records.append({
                "timestamp": t_ts,
                "type": "response_item",
                "ordinal": ordinal,
                "payload": {
                    "type": "message",
                    "role": "assistant",
                    "content": [{"type": "output_text", "text": body, "annotations": []}],
                },
            })
            ordinal += 1

    with open(dst, "w", encoding="utf-8") as f:
        for r in records:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")
    try:
        os.chmod(dst, 0o600)
    except OSError:
        pass

    cwd_str = session.cwd or os.getcwd()
    resume_cmd = f"cd {core.shlex.quote(cwd_str)} && codex resume {codex_sid}" if core.detect_os_name() != "windows" else f'cd /d "{cwd_str}" && codex resume {codex_sid}'
    return dst, codex_sid, resume_cmd


def write_agy_handoff(
    session: CanonicalSession,
    out_path: Optional[Path] = None,
    push_live: bool = False,
    include_tools: bool = True,
) -> Dict[str, Any]:
    """Export session for Antigravity: writes a handoff Markdown artifact and optionally creates a live conversation via ConversationService."""
    md = render_markdown_handoff(session, include_tools=include_tools)
    safe_slug = re.sub(r"[^A-Za-z0-9_-]+", "-", session.title.lower()).strip("-")[:32] or "session"
    if out_path is not None:
        dst = out_path
    else:
        handoff_dir = default_agy_root() / "handoffs"
        dst = handoff_dir / f"claudiply-{safe_slug}-{session.source_id[:8]}.md"
    dst.parent.mkdir(parents=True, exist_ok=True)
    dst.write_text(md, encoding="utf-8")

    live_conv_id: Optional[str] = None
    live_note = ""
    if push_live:
        ls_addr = os.environ.get("ANTIGRAVITY_LS_ADDRESS", "").strip()
        csrf = os.environ.get("ANTIGRAVITY_CSRF_TOKEN", "").strip()
        if not ls_addr or not csrf:
            live_note = "ANTIGRAVITY_LS_ADDRESS / ANTIGRAVITY_CSRF_TOKEN not set; saved handoff Markdown file instead."
        else:
            req_body: Dict[str, Any] = {
                "title": session.title,
                "tags": ["claudiply-import"],
                "prompt": [{"text": md}],
            }
            proj_id = os.environ.get("ANTIGRAVITY_PROJECT_ID", "").strip()
            if proj_id:
                req_body["projectId"] = proj_id
            req = urllib.request.Request(
                f"http://{ls_addr}/product.v1.ConversationService/CreateConversation",
                data=json.dumps(req_body).encode("utf-8"),
                method="POST",
                headers={
                    "Content-Type": "application/json",
                    "Connect-Protocol-Version": "1",
                    "x-antigravity-csrf-token": csrf,
                },
            )
            try:
                with urllib.request.urlopen(req, timeout=10) as resp:
                    rdata = json.loads(resp.read().decode("utf-8"))
                conv = rdata.get("conversation") or {}
                live_conv_id = str(conv.get("id") or "")
                live_note = f"Created live Antigravity conversation: {live_conv_id}" if live_conv_id else "Created live Antigravity conversation."
            except Exception as exc:
                live_note = f"Could not reach Antigravity ConversationService ({exc}); saved handoff Markdown file."

    return {
        "path": dst,
        "markdown": md,
        "conversationId": live_conv_id,
        "liveNote": live_note,
    }


def write_claude_session(
    session: CanonicalSession,
    target: core.ProfileHandle,
    to_desktop: bool = True,
    cwd_override: Optional[str] = None,
    title_override: Optional[str] = None,
    include_tools: bool = True,
) -> Dict[str, Any]:
    """Import any CanonicalSession into a Claude CLI (+ optional Desktop) profile."""
    eff_cwd = (cwd_override or session.cwd or os.getcwd()).strip()
    eff_title = (title_override or session.title or f"Imported from {session.source_harness}").strip()
    slug = core.encode_project_slug(eff_cwd)
    new_cli_id = str(uuid.uuid4())
    iso_now = _iso_now()
    now_ms = int(time.time() * 1000)

    dst_jsonl = target.projects_dir / slug / f"{new_cli_id}.jsonl"
    dst_jsonl.parent.mkdir(parents=True, exist_ok=True)

    records: List[Dict[str, Any]] = [
        {"type": "custom-title", "sessionId": new_cli_id, "customTitle": eff_title},
    ]
    parent_uuid: Optional[str] = None
    completed_turns = 0
    for t in session.turns:
        body = _format_turn_text(t, include_tools=include_tools)
        if not body:
            continue
        rec_uuid = str(uuid.uuid4())
        t_ts = t.timestamp or iso_now
        if t.role == "user":
            records.append({
                "type": "user",
                "uuid": rec_uuid,
                "parentUuid": parent_uuid,
                "sessionId": new_cli_id,
                "cwd": eff_cwd,
                "gitBranch": session.git_branch or "",
                "isSidechain": False,
                "userType": "external",
                "version": "2.1.0",
                "timestamp": t_ts,
                "message": {"role": "user", "content": body},
            })
        else:
            completed_turns += 1
            records.append({
                "type": "assistant",
                "uuid": rec_uuid,
                "parentUuid": parent_uuid,
                "sessionId": new_cli_id,
                "cwd": eff_cwd,
                "gitBranch": session.git_branch or "",
                "isSidechain": False,
                "userType": "external",
                "version": "2.1.0",
                "timestamp": t_ts,
                "message": {
                    "id": f"msg_{rec_uuid.replace('-', '')[:24]}",
                    "type": "message",
                    "role": "assistant",
                    "model": session.model or "claude-opus-4-6",
                    "content": [{"type": "text", "text": body}],
                    "stop_reason": "end_turn",
                },
            })
        parent_uuid = rec_uuid

    with open(dst_jsonl, "w", encoding="utf-8") as f:
        for r in records:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")
    try:
        os.chmod(dst_jsonl, 0o600)
    except OSError:
        pass

    desk_sid: Optional[str] = None
    desk_json_path: Optional[Path] = None
    if to_desktop and target.desk and target.desk.sessions_dir:
        desk_sid = f"local_{uuid.uuid4()}"
        created_ms = _parse_iso_ms(session.created_at) or now_ms
        desk_payload: Dict[str, Any] = {
            "recordKind": "ccd",
            "sessionId": desk_sid,
            "cliSessionId": new_cli_id,
            "lastAssistantCliSessionId": new_cli_id,
            "title": eff_title,
            "cwd": eff_cwd,
            "originCwd": eff_cwd,
            "folderPlace": {"cwd": eff_cwd, "type": "folder"},
            "model": "claude-opus-4-6",
            "completedTurns": max(1, completed_turns),
            "createdAt": created_ms,
            "lastActivityAt": session.updated_at_ms or now_ms,
            "isArchived": False,
        }
        target.desk.sessions_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        desk_json_path = target.desk.sessions_dir / f"{desk_sid}.json"
        core.atomic_write_json(desk_json_path, desk_payload, indent=None, mode=0o600)

    resume_cmd, _, _ = core._format_cli_resume_command(new_cli_id, eff_cwd, target, core.detect_os_name())
    return {
        "cliSessionId": new_cli_id,
        "jsonlPath": dst_jsonl,
        "deskSessionId": desk_sid,
        "deskJsonPath": desk_json_path,
        "cwd": eff_cwd,
        "title": eff_title,
        "turns": len(session.turns),
        "resumeCommand": resume_cmd,
    }
