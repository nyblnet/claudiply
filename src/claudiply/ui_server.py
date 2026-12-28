"""Local zero-dependency HTTP + JSON API server for `claudiply ui`.

Binds to 127.0.0.1 with a random per-launch auth token and exposes the exact
same discovery, dry-run planning, and atomic execution engine used by the CLI.
"""

from __future__ import annotations

import argparse
import contextlib
import io
import json
import os
import re
import secrets
import sys
import threading
import urllib.parse
import webbrowser
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

if __package__:
    from . import cli as core
else:
    import cli as core  # type: ignore


_ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")


def _strip_ansi(text: str) -> str:
    return _ANSI_RE.sub("", text)


def build_ui_state(
    desk_root: Optional[Path] = None,
    include_archived: bool = False,
) -> Dict[str, Any]:
    """Build complete JSON snapshot of profiles, trees, CLI sessions, bridges, repos, and doctor."""
    desk_profiles = core.discover_profiles(desk_root=desk_root)
    all_profiles = core.discover_all_profiles(desk_profiles)
    _, cli_dirs_map = core.discover_cli_accounts()
    os_name = core.detect_os_name()

    # Map shared projects/ families
    proj_groups: Dict[str, List[str]] = {}
    for h in all_profiles:
        if h.projects_dir.exists():
            proj_groups.setdefault(os.path.realpath(h.projects_dir), []).append(h.name)

    profiles_out: List[Dict[str, Any]] = []
    desktop_trees: Dict[str, Dict[str, Any]] = {}
    repo_map: Dict[str, Dict[str, Any]] = {}

    def _note_repo(cwd: str, label: str) -> None:
        if not cwd:
            return
        norm = os.path.normpath(cwd)
        if norm not in repo_map:
            repo_map[norm] = {
                "cwd": norm,
                "shortPath": core.short_path(norm),
                "name": label or Path(norm).name or norm,
                "exists": Path(norm).is_dir(),
                "count": 0,
            }
        repo_map[norm]["count"] += 1

    handle_by_name = {h.name: h for h in all_profiles}

    # Pre-fetch running Claude processes once (avoid spawning `ps` per session!)
    running_procs = core._list_claude_processes()

    # Pre-index CLI transcripts once per unique projects/ realpath
    transcript_index_by_proj: Dict[str, Dict[str, Tuple[str, Path, Optional[Path]]]] = {}

    def _get_transcript_index(pdir: Path) -> Dict[str, Tuple[str, Path, Optional[Path]]]:
        if not pdir.is_dir():
            return {}
        rp = os.path.realpath(pdir)
        if rp not in transcript_index_by_proj:
            idx: Dict[str, Tuple[str, Path, Optional[Path]]] = {}
            for jf in Path(rp).glob("*/*.jsonl"):
                if not jf.is_file():
                    continue
                cid = jf.stem
                sub = jf.parent / cid
                idx[cid] = (jf.parent.name, jf, sub if sub.is_dir() else None)
            transcript_index_by_proj[rp] = idx
        return transcript_index_by_proj[rp]

    for h in all_profiles:
        rp = os.path.realpath(h.projects_dir) if h.projects_dir.exists() else ""
        peers = [n for n in proj_groups.get(rp, []) if n != h.name] if rp else []
        active_cnt = 0
        arch_cnt = 0
        if h.desk and h.desk.account_uuid:
            all_s = core.load_sessions(h.desk, include_archived=True)
            active_cnt = sum(1 for s in all_s if not s.is_archived)
            arch_cnt = len(all_s) - active_cnt
            shown = all_s if include_archived else [s for s in all_s if not s.is_archived]
            graph = core.build_session_graph(shown)
            tr_idx = _get_transcript_index(h.desk.projects_dir)

            # Read git-worktrees.json once per Desktop profile
            wt_by_sid: Dict[str, List[str]] = {}
            wt_raw = core.load_json_safe(h.desk.worktrees_file) or {}
            wts = wt_raw.get("worktrees")
            if isinstance(wts, dict):
                for wk, wv in wts.items():
                    if isinstance(wv, dict) and wv.get("leasedBy"):
                        wt_by_sid.setdefault(str(wv["leasedBy"]), []).append(wk)

            nodes_out: List[Dict[str, Any]] = []
            for s in shown:
                lk = graph.links[s.session_id]
                tr = tr_idx.get(s.cli_session_id) if s.cli_session_id else None
                wt_leases = wt_by_sid.get(s.session_id, [])
                needles = [n for n in (s.cli_session_id, s.session_id) if n]
                pids = [pid for pid, cmd in running_procs if any(n in cmd for n in needles)] if needles else []
                res_cmd = ""
                if s.cli_session_id and tr:
                    res_cmd, _, _ = core._format_cli_resume_command(s.cli_session_id, s.cwd, h, os_name)
                _note_repo(s.cwd, s.repo_name)
                tr_size = None
                if tr:
                    try:
                        tr_size = core.human_bytes(tr[1].stat().st_size)
                    except OSError:
                        tr_size = None
                nodes_out.append({
                    "sessionId": s.session_id,
                    "shortId": s.session_id.removeprefix("local_")[:8],
                    "cliSessionId": s.cli_session_id,
                    "profile": h.name,
                    "title": s.title,
                    "cwd": s.cwd,
                    "shortCwd": core.short_path(s.cwd) if s.cwd else "",
                    "repo": s.repo_name,
                    "model": s.model,
                    "completedTurns": s.completed_turns,
                    "isArchived": s.is_archived,
                    "createdAt": s.created_at,
                    "lastActivityAt": s.last_activity_at,
                    "age": core.human_age(s.last_activity_at),
                    "hasSideNotes": s.has_side_notes,
                    "worktreeLeases": wt_leases,
                    "runningPids": pids,
                    "hasTranscript": bool(tr),
                    "transcriptSize": tr_size,
                    "hasSubagents": bool(tr and tr[2]),
                    "parentId": lk.parent_id,
                    "parentKind": lk.parent_kind or None,
                    "isOrphan": s.session_id in graph.orphans,
                    "orphanParentId": graph.orphans.get(s.session_id),
                    "children": graph.children_by_id.get(s.session_id, []),
                    "peers": lk.peer_ids,
                    "isWorktree": lk.is_worktree,
                    "resumeCommand": res_cmd,
                })
            desktop_trees[h.name] = {"roots": graph.roots, "nodes": nodes_out}

        links_list = core.inspect_profile_links(h.cli_dir, cli_dirs_map)
        linked_base = None
        for lk_item in links_list:
            if lk_item["item"] == "projects" and lk_item["state"] == "linked" and lk_item["ownerProfile"]:
                linked_base = lk_item["ownerProfile"]
                break
        if not linked_base:
            for lk_item in links_list:
                if lk_item["state"] == "linked" and lk_item["ownerProfile"]:
                    linked_base = lk_item["ownerProfile"]
                    break

        b_color = core.profile_badge_color(h.name, h.desk.desk_dir if h.desk else None)
        b_hex = core.PROFILE_BADGE_COLORS[b_color][3]
        icon_cand = core.app_icon_path_for_profile(h.name, os_name) if h.name != "default" else None
        has_icon = bool(icon_cand and (icon_cand.exists() or icon_cand.is_symlink()))

        profiles_out.append({
            "name": h.name,
            "label": h.label(),
            "hasDesktop": h.has_desktop,
            "hasDesktopDir": h.desk is not None,
            "isSignedIn": h.has_desktop,
            "hasSymlinkedSessions": bool(h.desk and h.desk.sessions_dir and core.is_dir_link(h.desk.sessions_dir)),
            "canRemove": h.name != "default",
            "canLink": h.name != "default",
            "canInstallIcon": bool(h.desk is not None and h.name != "default"),
            "hasAppIcon": has_icon,
            "appIconPath": core.short_path(str(icon_cand)) if has_icon and icon_cand else None,
            "badgeColor": b_color,
            "badgeHex": b_hex,
            "hasCli": h.cli_dir.is_dir(),
            "isCliOnly": h.is_cli_only,
            "email": h.email or None,
            "accountUuid": h.account_uuid,
            "orgUuid": h.org_uuid,
            "cliDir": core.short_path(str(h.cli_dir)),
            "deskDir": core.short_path(str(h.desk.desk_dir)) if h.desk else None,
            "projectsRealpath": rp,
            "sharedPeers": peers,
            "linkedBase": linked_base,
            "links": links_list,
            "activeSessions": active_cnt,
            "archivedSessions": arch_cnt,
            "cliLauncher": h.cli_launcher,
            "deskLauncher": h.desk.launcher if h.desk else None,
        })

    # CLI sessions
    cli_sessions = core.discover_cli_sessions(desk_profiles, quick=True)
    cli_out: List[Dict[str, Any]] = []
    for cs in cli_sessions:
        _note_repo(cs.cwd, cs.repo_name)
        ch = handle_by_name.get(cs.profile_name)
        rcmd = ""
        if ch:
            rcmd, _, _ = core._format_cli_resume_command(cs.cli_session_id, cs.cwd, ch, os_name)
        cli_out.append({
            "cliSessionId": cs.cli_session_id,
            "shortId": cs.cli_session_id[:8],
            "profile": cs.profile_name,
            "cliProfiles": cs.cli_profiles,
            "title": cs.title,
            "cwd": cs.cwd,
            "shortCwd": core.short_path(cs.cwd) if cs.cwd else "",
            "repo": cs.repo_name,
            "slug": cs.slug,
            "gitBranch": cs.git_branch or None,
            "model": cs.model,
            "completedTurns": cs.completed_turns,
            "lastActivityAt": cs.last_activity_at,
            "age": core.human_age(cs.last_activity_at),
            "sizeBytes": cs.size_bytes,
            "sizeLabel": core.human_bytes(cs.size_bytes),
            "hasSubagents": bool(cs.subagent_dir),
            "desktopProfiles": cs.desktop_profiles,
            "resumeCommand": rcmd,
        })

    # Remote Control bridges (merged healthy + broken)
    ptrs, _, _ = core.discover_bridge_pointers()
    broken, _, _ = core.discover_broken_bridges()
    brk_by_rp = {os.path.realpath(b.path): b for b in broken}
    seen_rp: set = set()
    bridges_out: List[Dict[str, Any]] = []
    for p in ptrs:
        rp = os.path.realpath(p.path)
        seen_rp.add(rp)
        bi = brk_by_rp.get(rp)
        cmd_s, _, _ = core._format_reattach_command(p, "session-id" if p.session_id else "continue", os_name)
        bridges_out.append({
            "id": p.session_id or p.slug,
            "path": str(p.path),
            "shortPath": core.short_path(str(p.path)),
            "slug": p.slug,
            "repo": p.repo_label,
            "cwd": p.cwd,
            "shortCwd": core.short_path(p.cwd) if p.cwd else "",
            "profile": p.primary_profile,
            "cliProfiles": p.cli_profiles,
            "sessionId": p.session_id,
            "environmentId": p.environment_id,
            "isLive": p.is_live,
            "livePids": p.live_pids,
            "isWorktree": p.is_worktree,
            "isStale": p.is_stale_for_continue,
            "accountMismatch": p.account_mismatch,
            "hasBackup": p.has_backups,
            "issues": bi.issues if bi else [],
            "localTranscripts": [jf.stem for jf in bi.local_transcripts] if bi else [],
            "reattachCommand": cmd_s,
        })
    for bi in broken:
        rp = os.path.realpath(bi.path)
        if rp in seen_rp:
            continue
        bridges_out.append({
            "id": bi.slug,
            "path": str(bi.path),
            "shortPath": core.short_path(str(bi.path)),
            "slug": bi.slug,
            "repo": bi.repo_label,
            "cwd": bi.inferred_cwd,
            "shortCwd": core.short_path(bi.inferred_cwd) if bi.inferred_cwd else "",
            "profile": bi.primary_profile,
            "cliProfiles": bi.cli_profiles,
            "sessionId": (bi.backup_data or {}).get("sessionId", ""),
            "environmentId": (bi.backup_data or {}).get("environmentId", ""),
            "isLive": False,
            "livePids": [],
            "isWorktree": core.WORKTREE_BRIDGE_MARKER in bi.slug,
            "isStale": True,
            "accountMismatch": False,
            "hasBackup": bi.latest_valid_backup is not None,
            "issues": bi.issues,
            "localTranscripts": [jf.stem for jf in bi.local_transcripts],
            "reattachCommand": "",
        })

    # Reconstructable lost/corrupt bridge pointers from .jsonl / Desktop / backups
    recon_items = core.discover_reconstructable_bridges(desk_profiles=desk_profiles)
    recon_out = [
        {
            "slug": r.slug,
            "repo": r.repo_label,
            "cwd": r.cwd,
            "shortCwd": core.short_path(r.cwd) if r.cwd else "",
            "profile": r.profile_name,
            "sourceHint": r.source_hint,
            "sessionId": str(r.payload.get("sessionId") or ""),
            "environmentId": str(r.payload.get("environmentId") or ""),
            "isWorktree": r.is_worktree,
            "warnings": r.warnings,
        }
        for r in recon_items
    ]

    # Doctor checks
    doc = core.run_doctor_checks(desk_profiles, desk_root=desk_root)
    doc_errs = sum(1 for r in doc if r["level"] == "error")
    doc_warns = sum(1 for r in doc if r["level"] == "warn")

    repos_sorted = sorted(repo_map.values(), key=lambda x: (-x["count"], x["name"].lower()))

    bin_dir = core.default_bin_dir(os_name)
    path_entries = {
        os.path.normcase(os.path.normpath(os.path.expanduser(p)))
        for p in os.environ.get("PATH", "").split(os.pathsep)
        if p
    }
    on_path = os.path.normcase(os.path.normpath(str(bin_dir))) in path_entries
    bin_short = core.short_path(str(bin_dir))
    if os_name == "windows":
        path_fix = f'setx PATH "%PATH%;{bin_dir}"'
    else:
        rc_file = "~/.zshrc" if os_name == "macos" else "~/.bashrc"
        path_fix = f'echo \'export PATH="{bin_short.replace("~", "$HOME")}:$PATH"\' >> {rc_file}'

    return {
        "version": core.__version__,
        "os": os_name,
        "demoMode": os.environ.get("CLAUDIPLY_DEMO") == "1",
        "capabilities": {
            "tmux": bool(os_name != "windows" and core.shutil.which("tmux")),
            "claude": bool(core.shutil.which("claude")),
        },
        "pathStatus": {
            "binDir": bin_short,
            "onPath": on_path,
            "fixCommand": path_fix,
        },
        "badgeColors": {k: v[3] for k, v in core.PROFILE_BADGE_COLORS.items()},
        "profiles": profiles_out,
        "desktopTrees": desktop_trees,
        "cliSessions": cli_out,
        "bridges": bridges_out,
        "reconstructableBridges": recon_out,
        "repos": repos_sorted,
        "doctor": {"checks": doc, "errors": doc_errs, "warnings": doc_warns},
    }


def handle_action(
    body: Dict[str, Any],
    desk_root: Optional[Path],
    execute: bool,
) -> Dict[str, Any]:
    """Plan (execute=False) or apply (execute=True) any UI action using core claudiply primitives."""
    action = str(body.get("action") or "")
    force = bool(body.get("force", False))
    desk_profiles = core.discover_profiles(desk_root=desk_root)
    all_profiles = core.discover_all_profiles(desk_profiles)
    handle_by_name = {h.name: h for h in all_profiles}
    desk_by_name = {p.name: p for p in desk_profiles}

    try:
        # 1. Universal transfer: Desktop<->Desktop, CLI->Desktop, Desktop->CLI, CLI<->CLI
        if action == "transfer":
            mode = str(body.get("mode") or "move")
            if mode not in ("move", "copy"):
                return {"ok": False, "error": f"Invalid mode: {mode}"}
            src_kind = str(body.get("srcKind") or "desktop")
            src_prof_name = str(body.get("srcProfile") or "")
            dst_prof_name = str(body.get("dstProfile") or "")
            dst_kind = str(body.get("dstKind") or "desktop")
            session_ids = [str(x) for x in (body.get("sessionIds") or []) if x]
            with_children = bool(body.get("withChildren", False))

            if not session_ids:
                return {"ok": False, "error": "No sessions selected."}
            if src_prof_name not in handle_by_name:
                return {"ok": False, "error": f"Unknown source profile: {src_prof_name}"}
            if dst_prof_name not in handle_by_name:
                return {"ok": False, "error": f"Unknown destination profile: {dst_prof_name}"}
            src_h = handle_by_name[src_prof_name]
            dst_h = handle_by_name[dst_prof_name]

            if dst_h.is_cli_only or not dst_h.has_desktop:
                dst_kind = "cli"

            warnings: List[str] = []
            details: List[str] = []

            if src_kind == "desktop" and dst_kind == "desktop":
                if not src_h.desk or not dst_h.desk:
                    return {"ok": False, "error": "Both profiles must be signed into Claude Desktop."}
                if mode == "move" and src_h.name == dst_h.name:
                    return {"ok": False, "error": "Source and destination Desktop profile are the same."}
                all_src = core.load_sessions(src_h.desk, include_archived=True)
                by_id = {s.session_id: s for s in all_src}
                picked = [by_id[i] for i in session_ids if i in by_id]
                if not picked:
                    return {"ok": False, "error": "Selected Desktop session(s) not found."}
                if with_children:
                    picked = core.collect_subtree(all_src, [s.session_id for s in picked])
                plans = [core.build_plan(mode, s, dst_h.desk) for s in picked]
                id_map = {p.session.session_id: p.new_session_id for p in plans} if (mode == "copy" and len(plans) > 1) else None
                for p in plans:
                    tr_note = "shared projects/" if (p.mode == "move" and p.shared_projects_dir) else (
                        f"transcript -> {p.new_cli_session_id[:8]}.jsonl" if p.transcript else "metadata only"
                    )
                    details.append(f"{p.session.title} ({p.session.session_id[:14]}) · {tr_note}")
                    if p.strip_keys:
                        details.append(f"  strip account fields: {', '.join(p.strip_keys)}")
                    if p.running_pids:
                        warnings.append(f"'{p.session.title}' appears live (PID {p.running_pids})")
                    if p.dst_already_exists:
                        warnings.append(f"Destination already contains {p.new_session_id}.json (requires force)")
                if id_map:
                    details.append("Remaps internal parent-child & peer session IDs on clone.")
                summary = f"{mode.upper()} {len(plans)} Desktop session(s): {src_h.name} -> {dst_h.name} (Desktop)"
                if execute:
                    for p in plans:
                        core.execute_plan(p, force=force, id_map=id_map)
                    return {"ok": True, "summary": summary, "message": f"Completed: {summary}", "details": details}
                return {"ok": True, "summary": summary, "details": details, "warnings": warnings, "count": len(plans)}

            if src_kind == "desktop" and dst_kind == "cli":
                if not src_h.desk:
                    return {"ok": False, "error": "Source is not a Desktop profile."}
                all_src = core.load_sessions(src_h.desk, include_archived=True)
                by_id = {s.session_id: s for s in all_src}
                picked = [by_id[i] for i in session_ids if i in by_id]
                if not picked:
                    return {"ok": False, "error": "Selected Desktop session(s) not found."}
                if with_children:
                    picked = core.collect_subtree(all_src, [s.session_id for s in picked])
                d2c = [core.build_desk_to_cli_plan(mode, s, dst_h) for s in picked]
                for p in d2c:
                    details.append(f"{p.session.title} -> CLI {p.new_cli_session_id[:8]}.jsonl ({dst_h.name})")
                    if p.running_pids:
                        warnings.append(f"'{p.session.title}' appears live (PID {p.running_pids})")
                    if p.dst_jsonl_exists:
                        warnings.append(f"Destination already has {p.new_cli_session_id}.jsonl (requires force)")
                summary = f"{mode.upper()} {len(d2c)} Desktop session(s) -> {dst_h.name} (CLI)"
                if execute:
                    for p in d2c:
                        core.execute_desk_to_cli_plan(p, force=force)
                    return {"ok": True, "summary": summary, "message": f"Completed: {summary}", "details": details}
                return {"ok": True, "summary": summary, "details": details, "warnings": warnings, "count": len(d2c)}

            # src_kind == "cli"
            cli_pool = core.discover_cli_sessions(desk_profiles, profile_filter=src_h, quick=True)
            c_by_id = {s.cli_session_id: s for s in cli_pool}
            c_picked = [c_by_id[i] for i in session_ids if i in c_by_id]
            if not c_picked:
                # Fallback across all CLI sessions if profile filter differed in shared family
                all_cli = core.discover_cli_sessions(desk_profiles, quick=True)
                c_by_id = {s.cli_session_id: s for s in all_cli}
                c_picked = [c_by_id[i] for i in session_ids if i in c_by_id]
            if not c_picked:
                return {"ok": False, "error": "Selected CLI session(s) not found."}

            if dst_kind == "desktop":
                if not dst_h.desk:
                    return {"ok": False, "error": f"Destination '{dst_h.name}' is not signed into Claude Desktop."}
                imp_mode = str(body.get("importMode") or mode)
                if imp_mode not in ("link", "move", "copy"):
                    imp_mode = mode
                c2d = [core.build_cli_to_desk_plan(imp_mode, s, src_h, dst_h.desk) for s in c_picked]
                for p in c2d:
                    tr_s = "link in place" if (p.shared_projects_dir and p.mode != "copy") else f"{p.mode} transcript"
                    details.append(f"{p.session.title} ({p.new_cli_session_id[:8]}) · {tr_s} -> {p.new_session_id[:14]}.json")
                    if p.existing_desk_sid:
                        warnings.append(f"'{p.session.title}' already linked as {p.existing_desk_sid} (use Copy or force)")
                    if p.running_pids and p.mode == "move" and not p.shared_projects_dir:
                        warnings.append(f"'{p.session.title}' appears live (PID {p.running_pids})")
                summary = f"{imp_mode.upper()} {len(c2d)} CLI session(s) -> {dst_h.name} (Desktop)"
                if execute:
                    for p in c2d:
                        core.execute_cli_to_desk_plan(p, force=force)
                    return {"ok": True, "summary": summary, "message": f"Completed: {summary}", "details": details}
                return {"ok": True, "summary": summary, "details": details, "warnings": warnings, "count": len(c2d)}

            # CLI -> CLI
            c2c = [core.build_cli_to_cli_plan(mode, s, src_h, dst_h) for s in c_picked]
            for p in c2c:
                if p.mode == "move" and p.shared_projects_dir:
                    warnings.append(f"'{p.session.title}': {src_h.name} and {dst_h.name} already share projects/ (no file move needed)")
                else:
                    details.append(f"{p.session.title} -> {dst_h.name}/{p.session.slug}/{p.new_cli_session_id[:8]}.jsonl")
                if p.running_pids and p.mode == "move":
                    warnings.append(f"'{p.session.title}' appears live (PID {p.running_pids})")
            summary = f"{mode.upper()} {len(c2c)} CLI session(s): {src_h.name} -> {dst_h.name} (CLI)"
            if execute:
                for p in c2c:
                    core.execute_cli_to_cli_plan(p, force=force)
                return {"ok": True, "summary": summary, "message": f"Completed: {summary}", "details": details}
            return {"ok": True, "summary": summary, "details": details, "warnings": warnings, "count": len(c2c)}

        # 2. Relocate CWD (single or subtree)
        if action == "relocate":
            src_kind = str(body.get("srcKind") or "desktop")
            src_prof_name = str(body.get("srcProfile") or "")
            session_ids = [str(x) for x in (body.get("sessionIds") or []) if x]
            with_children = bool(body.get("withChildren", False))
            raw_dir = str(body.get("newDir") or "").strip()
            rewrite_cwd = bool(body.get("rewriteCwd", False))
            single_prof = bool(body.get("singleProfile", False))

            if not raw_dir:
                return {"ok": False, "error": "Enter a target directory path."}
            new_path = Path(os.path.normpath(os.path.abspath(os.path.expanduser(raw_dir))))
            new_cwd = str(new_path)
            warnings = []
            if not new_path.is_dir():
                if not force:
                    return {"ok": False, "error": f"Directory does not exist: {new_cwd} (enable Force to relocate anyway)."}
                warnings.append(f"Directory does not currently exist on disk: {new_cwd}")

            if src_prof_name not in handle_by_name:
                return {"ok": False, "error": f"Unknown profile: {src_prof_name}"}
            src_h = handle_by_name[src_prof_name]
            plans_r: List[core.RelocatePlan] = []
            if src_kind == "desktop":
                if not src_h.desk:
                    return {"ok": False, "error": "Source is not a Desktop profile."}
                all_s = core.load_sessions(src_h.desk, include_archived=True)
                by_id = {s.session_id: s for s in all_s}
                picked = [by_id[i] for i in session_ids if i in by_id]
                if not picked:
                    return {"ok": False, "error": "Selected Desktop session(s) not found."}
                if with_children:
                    picked = core.collect_subtree(all_s, [s.session_id for s in picked])
                for ds in picked:
                    plans_r.append(
                        core.build_relocate_plan(
                            new_cwd, src_h, desk_profiles, desk_session=ds,
                            rewrite_cwd=rewrite_cwd, single_profile=single_prof,
                        )
                    )
            else:
                all_cli = core.discover_cli_sessions(desk_profiles, quick=True)
                c_by_id = {s.cli_session_id: s for s in all_cli}
                picked_c = [c_by_id[i] for i in session_ids if i in c_by_id]
                if not picked_c:
                    return {"ok": False, "error": "Selected CLI session(s) not found."}
                for cs in picked_c:
                    plans_r.append(
                        core.build_relocate_plan(
                            new_cwd, src_h, desk_profiles, cli_session=cs,
                            rewrite_cwd=rewrite_cwd, single_profile=single_prof,
                        )
                    )

            details = []
            for p in plans_r:
                tr_txt = f"move .jsonl -> {p.new_slug}/ + append relocated" if p.transcript else "Desktop metadata only"
                desk_txt = f", update {len(p.affected_desk)} Desktop entry/entries" if p.affected_desk else ""
                details.append(f"{p.title} ({core.short_path(p.old_cwd)} -> {core.short_path(new_cwd)}) · {tr_txt}{desk_txt}")
                if p.running_pids:
                    warnings.append(f"'{p.title}' appears live (PID {p.running_pids})")
                if p.transcript and p.will_move_transcript and p.dst_jsonl and p.dst_jsonl.exists():
                    warnings.append(f"Destination {p.new_slug}/{p.dst_jsonl.name} already exists (requires force)")

            summary = f"RELOCATE {len(plans_r)} session(s) -> {core.short_path(new_cwd)}"
            if execute:
                for p in plans_r:
                    core.execute_relocate_plan(p, force=force)
                return {"ok": True, "summary": summary, "message": f"Completed: {summary}", "details": details}
            return {"ok": True, "summary": summary, "details": details, "warnings": warnings, "count": len(plans_r)}

        # 3. Reparent / Detach
        if action == "reparent":
            prof_name = str(body.get("profile") or "")
            child_id = str(body.get("childId") or "")
            new_parent_id = body.get("newParentId")
            kind = str(body.get("kind") or "spawned")
            if prof_name not in desk_by_name:
                return {"ok": False, "error": f"Unknown Desktop profile: {prof_name}"}
            dp = desk_by_name[prof_name]
            all_s = core.load_sessions(dp, include_archived=True)
            graph = core.build_session_graph(all_s)
            if child_id not in graph.by_id:
                return {"ok": False, "error": f"Child session not found: {child_id}"}
            child = graph.by_id[child_id]
            if new_parent_id:
                new_parent_id = str(new_parent_id)
                if new_parent_id not in graph.by_id:
                    return {"ok": False, "error": f"Parent session not found: {new_parent_id}"}
                if core.is_descendant(graph, child_id, new_parent_id):
                    return {"ok": False, "error": "Cannot reparent a session under itself or one of its own descendants (would create a cycle)."}
                par_title = graph.by_id[new_parent_id].title
                summary = f"REPARENT '{child.title}' under '{par_title}' ({kind})"
                details = [f"Profile: {prof_name}", f"Child: {child.title} ({child_id[:14]})", f"New Parent: {par_title} ({new_parent_id[:14]})"]
            else:
                new_parent_id = None
                summary = f"DETACH '{child.title}' into a standalone root session"
                details = [f"Profile: {prof_name}", f"Remove spawnedFrom / forkedFromSessionId / startChain from {child_id[:14]}"]

            if execute:
                core.execute_reparent(child, new_parent_id, kind=kind)
                return {"ok": True, "summary": summary, "message": f"Completed: {summary}", "details": details}
            return {"ok": True, "summary": summary, "details": details, "warnings": [], "count": 1}

        # 4. Two-way Desktop sync
        if action == "sync":
            pa_name = str(body.get("profileA") or "")
            pb_name = str(body.get("profileB") or "")
            if pa_name not in desk_by_name or pb_name not in desk_by_name:
                return {"ok": False, "error": "Choose two signed-in Desktop profiles."}
            if pa_name == pb_name:
                return {"ok": False, "error": "Choose two different profiles to sync."}
            pa, pb = desk_by_name[pa_name], desk_by_name[pb_name]
            a2b, b2a, notes_copied = core._sync_sessions_once(pa, pb, dry_run=not execute)
            n_a2b, n_b2a = len(a2b), len(b2a)
            summary = f"SYNC {pa.name} <-> {pb.name} ({n_a2b} -> {pb.name}, {n_b2a} -> {pa.name})"
            details: List[str] = []
            for act, sid, title in a2b[:20]:
                verb = "copy" if act == "add" else "update"
                details.append(f"{verb} {pa.name} -> {pb.name}: {title} ({sid[:14]})")
            for act, sid, title in b2a[:20]:
                verb = "copy" if act == "add" else "update"
                details.append(f"{verb} {pb.name} -> {pa.name}: {title} ({sid[:14]})")
            if notes_copied:
                details.append(f"copy {notes_copied} side-session note file(s)")
            if not details:
                details.append(f"{pa.name} and {pb.name} are already in sync (0 updates).")
            return {
                "ok": True,
                "summary": summary,
                "message": f"Completed: {summary}",
                "details": details,
                "warnings": [],
                "count": n_a2b + n_b2a,
            }

        # 5. Remote Control bridge repair / reset
        if action == "bridge-repair":
            target = str(body.get("target") or "")
            reset = bool(body.get("reset", False))
            rescue_desk = body.get("rescueToDesktop") or None
            new_dir = body.get("dir") or None
            ns = argparse.Namespace(
                target=target or None,
                profile=body.get("profile") or None,
                dir=new_dir,
                session_id=body.get("sessionId") or None,
                env_id=body.get("envId") or None,
                update_account=bool(body.get("updateAccount", True)),
                all_broken=not bool(target),
                reset=reset,
                rescue_to_desktop=rescue_desk,
                reattach=False,
                tmux=None,
                exec=False,
                dry_run=not execute,
                yes=True,
                force=force,
                json=False,
            )
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
                core.cmd_bridge_repair(ns, desk_profiles=desk_profiles)
            out_lines = [_strip_ansi(ln).strip() for ln in buf.getvalue().splitlines() if ln.strip()]
            summary = f"{'RESET' if reset else 'REPAIR'} Remote Control pointer ({target or 'all broken'})"
            return {
                "ok": True,
                "summary": summary,
                "message": f"Completed: {summary}",
                "details": out_lines[:30],
                "warnings": [],
                "count": 1,
            }

        # 5b. Assemble Remote Control server fleet (resume --remote-control + reconstruct + optional spawn listener)
        if action == "bridge-assemble":
            lmode = str(body.get("launchMode") or "commands")
            if lmode not in ("commands", "tmux", "bg"):
                return {"ok": False, "error": f"Unsupported Web UI launchMode: {lmode}"}
            plan = core.build_assemble_plan(
                desk_profiles=desk_profiles,
                session_queries=[str(x) for x in (body.get("sessionIds") or []) if x],
                from_profile=body.get("fromProfile") or None,
                as_profile=body.get("asProfile") or None,
                transfer_mode=str(body.get("transferMode") or "copy"),
                repo_filter=str(body.get("repo") or ""),
                cli_only_search=bool(body.get("cliOnly", False)),
                with_children=bool(body.get("withChildren", False)),
                reconstruct=bool(body.get("reconstruct", False)),
                reattach=bool(body.get("reattach", False)),
                with_listener=bool(body.get("withListener", False)),
                spawn_mode=str(body.get("spawn") or "worktree"),
                capacity=int(body.get("capacity") or 32),
                listener_dir=body.get("listenerDir") or None,
                permission_mode=body.get("permissionMode") or None,
                name_prefix=body.get("namePrefix") or None,
                allow_account_switch=bool(body.get("allowAccountSwitch", False)),
                launch_mode=lmode,
                tmux_session=str(body.get("tmuxSession") or "claudiply-rc"),
            )
            details = []
            for rp in plan.reconstruct_plans:
                details.append(f"create bridge-pointer.json for {rp.repo_label} ({rp.source_hint}) -> {core.short_path(str(rp.path))}")
            for u in plan.units:
                if u.needs_transfer:
                    details.append(f"{u.transfer_mode} transcript {u.src_profile} -> {u.target_profile}: {u.title} ({u.new_cli_session_id[:8]}.jsonl)")
                details.append(f"launch [{u.kind}] {u.title} ({u.target_profile})")
                details.append(f"  {u.command}")
            summary = f"ASSEMBLE Remote Control fleet ({len(plan.units)} unit(s), mode={plan.launch_mode})"
            if execute:
                res = core.execute_assemble_plan(plan, force=force)
                note_msg = " · ".join(res.get("notes") or []) or f"Completed: {summary}"
                return {
                    "ok": True,
                    "summary": summary,
                    "message": note_msg,
                    "details": details,
                    "warnings": plan.warnings,
                    "script": plan.script_text,
                    "commands": [u.command for u in plan.units],
                    "reconstructed": res.get("reconstructed", []),
                    "transferred": res.get("transferred", []),
                    "launched": res.get("launched", []),
                    "notes": res.get("notes", []),
                    "count": len(plan.units),
                }
            return {
                "ok": True,
                "summary": summary,
                "details": details,
                "warnings": plan.warnings,
                "script": plan.script_text,
                "commands": [u.command for u in plan.units],
                "count": len(plan.units),
            }

        # 6. Create new profile (CLI + Desktop or CLI-only, mapped or standalone)
        if action == "new-profile":
            name = str(body.get("name") or "").strip()
            standalone = bool(body.get("standalone", False))
            base_profile = None if standalone else (str(body.get("baseProfile") or "").strip() or None)
            cli_only = bool(body.get("cliOnly", False))
            no_desk_cfg = bool(body.get("noDeskConfig", False))
            no_bin = bool(body.get("noBin", False))
            no_app_icon = bool(body.get("noAppIcon", False))
            bin_dir_raw = body.get("binDir")
            app_dir_raw = body.get("appDir")
            badge_col = body.get("color") or None
            if not name:
                return {"ok": False, "error": "Enter a name for the new profile (e.g. work2, personal)."}
            if not standalone and not base_profile:
                return {"ok": False, "error": "Choose a base profile to map onto, or enable Standalone."}
            ns = argparse.Namespace(
                name=name,
                base_profile=base_profile,
                standalone=standalone,
                desk=(not cli_only),
                cli_only=cli_only,
                desk_base=body.get("deskBase") or None,
                no_desk_config=no_desk_cfg,
                bin_dir=Path(bin_dir_raw) if bin_dir_raw else None,
                no_bin=no_bin,
                color=badge_col,
                no_app_icon=no_app_icon,
                app_dir=Path(app_dir_raw) if app_dir_raw else None,
                os_override=None,
                desk_root=desk_root,
                dry_run=not execute,
                yes=True,
                force=force,
            )
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
                core.cmd_new_profile(ns, desk_profiles)
            out_lines = [_strip_ansi(ln).rstrip() for ln in buf.getvalue().splitlines() if ln.strip()]
            mode_lbl = "standalone" if standalone else f"mapped onto '{base_profile}'"
            kind_lbl = "CLI only" if cli_only else "CLI + Desktop"
            summary = f"CREATE profile '{name}' ({kind_lbl}, {mode_lbl})"
            return {
                "ok": True,
                "summary": summary,
                "message": f"Created profile '{name}'.",
                "details": out_lines[:40],
                "warnings": [],
                "count": 1,
            }

        # 6b. Install / update clickable OS App Icon for a Desktop profile
        if action == "install-icon":
            prof_name = str(body.get("profile") or "").strip()
            if not prof_name:
                return {"ok": False, "error": "Choose a secondary profile to install an app icon for."}
            app_dir_raw = body.get("appDir")
            bin_dir_raw = body.get("binDir")
            ns = argparse.Namespace(
                profile=prof_name,
                color=body.get("color") or None,
                bin_dir=Path(bin_dir_raw) if bin_dir_raw else None,
                app_dir=Path(app_dir_raw) if app_dir_raw else None,
                os_override=None,
                desk_root=desk_root,
                dry_run=not execute,
                yes=True,
            )
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
                core.cmd_install_icon(ns, desk_profiles)
            out_lines = [_strip_ansi(ln).rstrip() for ln in buf.getvalue().splitlines() if ln.strip()]
            summary = f"INSTALL OS App Icon for '{prof_name}'"
            return {
                "ok": True,
                "summary": summary,
                "message": f"Installed clickable OS app icon for '{prof_name}'.",
                "details": out_lines[:20],
                "warnings": [],
                "count": 1,
            }

        # 6c. One-click Launch Claude Desktop for a profile
        if action == "launch-profile":
            prof_name = str(body.get("profile") or "").strip()
            if prof_name not in handle_by_name:
                return {"ok": False, "error": f"Unknown profile: {prof_name}"}
            h = handle_by_name[prof_name]
            summary = f"LAUNCH Claude Desktop ({h.name})"
            os_name = core.detect_os_name()
            desk_dir = h.desk.desk_dir if h.desk else core.desk_dir_for_name(os_name, h.name, desk_root)
            desk_cli_dir = core._resolve_desktop_config_dir(h.cli_dir)
            details = [
                f"Profile     : {h.name}",
                f"Desktop dir : {core.short_path(str(desk_dir))}",
                f"Config env  : CLAUDE_CONFIG_DIR={core.short_path(str(desk_cli_dir))}",
            ]
            if execute:
                if os.environ.get("CLAUDIPLY_DEMO") == "1":
                    return {
                        "ok": True,
                        "summary": summary,
                        "message": f"[Demo] Simulated launch for '{h.name}' (real Claude Desktop is not opened in --demo mode).",
                        "details": details,
                        "warnings": [],
                        "count": 1,
                    }
                cmd_s = core.launch_profile_desktop(h, os_name=os_name, desk_root=desk_root)
                return {
                    "ok": True,
                    "summary": summary,
                    "message": f"Launched Claude Desktop for '{h.name}'.",
                    "details": details + [f"Command     : {cmd_s}"],
                    "warnings": [],
                    "count": 1,
                }
            return {"ok": True, "summary": summary, "details": details, "warnings": [], "count": 1}

        # 7. Remove secondary profile (safely unlinks symlinks/junctions first)
        if action == "remove-profile":
            name = str(body.get("name") or "").strip()
            cli_only = bool(body.get("cliOnly", False))
            desk_only = bool(body.get("deskOnly", False))
            keep_data = bool(body.get("keepData", False))
            bin_dir_raw = body.get("binDir")
            if not name:
                return {"ok": False, "error": "Specify a profile name to remove."}
            if core.normalize_profile_name(name) == "default":
                return {"ok": False, "error": "Refusing to remove the 'default' profile."}
            ns = argparse.Namespace(
                name=name,
                cli_only=cli_only,
                desk_only=desk_only,
                keep_data=keep_data,
                bin_dir=Path(bin_dir_raw) if bin_dir_raw else None,
                os_override=None,
                desk_root=desk_root,
                dry_run=not execute,
                yes=True,
                force=force,
            )
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
                core.cmd_remove_profile(ns, desk_profiles)
            out_lines = [_strip_ansi(ln).rstrip() for ln in buf.getvalue().splitlines() if ln.strip()]
            warnings = [ln.strip() for ln in out_lines if "WARNING" in ln or "appears open" in ln]
            summary = f"REMOVE profile '{name}'" + (" (launchers only)" if keep_data else (" (CLI only)" if cli_only else (" (Desktop only)" if desk_only else " (CLI + Desktop)")))
            return {
                "ok": True,
                "summary": summary,
                "message": f"Removed profile '{name}'.",
                "details": out_lines[:40],
                "warnings": warnings,
                "count": 1,
            }

        # 8. Unshare legacy symlinked Desktop session directory
        if action == "unshare":
            prof_name = str(body.get("profile") or "").strip()
            if not prof_name:
                return {"ok": False, "error": "Specify a Desktop profile to unshare."}
            ns = argparse.Namespace(
                profile=prof_name,
                copy_sessions=bool(body.get("copySessions", True)),
                dry_run=not execute,
                yes=True,
                force=force,
            )
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
                core.cmd_unshare(ns, desk_profiles)
            out_lines = [_strip_ansi(ln).rstrip() for ln in buf.getvalue().splitlines() if ln.strip()]
            summary = f"UNSHARE Desktop session folder for '{prof_name}'"
            return {
                "ok": True,
                "summary": summary,
                "message": f"Converted '{prof_name}' sessions folder to a real directory.",
                "details": out_lines[:30],
                "warnings": [],
                "count": 1,
            }

        # 9. Link existing profile onto a base profile (or unlink -> standalone)
        if action == "link-profile":
            prof_name = str(body.get("profile") or "").strip()
            unlink = bool(body.get("unlink", False))
            base_prof = None if unlink else (str(body.get("baseProfile") or "").strip() or None)
            copy_data = bool(body.get("copyData", False))
            bin_dir_raw = body.get("binDir")
            if not prof_name:
                return {"ok": False, "error": "Choose a secondary profile to link or unlink."}
            if not unlink and not base_prof:
                return {"ok": False, "error": "Choose a base profile to link onto, or select Unlink."}
            ns = argparse.Namespace(
                profile=prof_name,
                base_profile=base_prof,
                unlink=unlink,
                copy_data=copy_data,
                bin_dir=Path(bin_dir_raw) if bin_dir_raw else None,
                no_bin=bool(body.get("noBin", False)),
                os_override=None,
                dry_run=not execute,
                yes=True,
                force=force,
            )
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
                core.cmd_link_profile(ns, desk_profiles)
            out_lines = [_strip_ansi(ln).rstrip() for ln in buf.getvalue().splitlines() if ln.strip()]
            warnings = [ln.strip() for ln in out_lines if "backup existing local" in ln or "pre-link" in ln]
            summary = f"UNLINK profile '{prof_name}' -> standalone" if unlink else f"LINK profile '{prof_name}' -> '{base_prof}'"
            return {
                "ok": True,
                "summary": summary,
                "message": f"Unlinked '{prof_name}' into standalone." if unlink else f"Linked '{prof_name}' onto '{base_prof}'.",
                "details": out_lines[:40],
                "warnings": warnings,
                "count": 1,
            }

        # 10. Cross-harness export (Claude -> Codex CLI / Antigravity / Markdown)
        if action == "export-session":
            interop = core._import_sibling_module("interop")
            src_kind = str(body.get("srcKind") or "desktop")
            src_prof = str(body.get("srcProfile") or "")
            sid = str(body.get("sessionId") or "")
            to_h = interop._normalize_harness(str(body.get("toHarness") or "codex"))
            include_tools = bool(body.get("includeTools", True))
            push_live = bool(body.get("live", False))
            codex_home = Path(os.path.expanduser(str(body["codexHome"]))) if body.get("codexHome") else None
            out_path = Path(os.path.expanduser(str(body["outPath"]))) if body.get("outPath") else None

            if src_prof not in handle_by_name:
                return {"ok": False, "error": f"Unknown source profile: {src_prof}"}
            src_h = handle_by_name[src_prof]
            jsonl_path: Optional[Path] = None
            title = ""
            cwd = ""
            if src_kind == "desktop":
                if not src_h.desk:
                    return {"ok": False, "error": "Source is not a Desktop profile."}
                ds = next((s for s in core.load_sessions(src_h.desk, include_archived=True) if s.session_id == sid), None)
                if not ds or not ds.cli_session_id:
                    return {"ok": False, "error": "Desktop session or CLI transcript not found."}
                tr = core.find_cli_transcript(src_h.desk.projects_dir, ds.cli_session_id)
                if not tr:
                    return {"ok": False, "error": "Local CLI transcript missing for this Desktop session."}
                jsonl_path, title, cwd = tr[1], ds.title, ds.cwd
            else:
                all_cli = core.discover_cli_sessions(desk_profiles, quick=True)
                cs = next((c for c in all_cli if c.cli_session_id == sid), None)
                if not cs:
                    return {"ok": False, "error": "CLI session not found."}
                jsonl_path, title, cwd = cs.jsonl_path, cs.title, cs.cwd

            canon = interop.read_claude_session(jsonl_path, title_override=title, cwd_override=cwd)
            summary = f"EXPORT '{canon.title}' -> {to_h.upper()} ({len(canon.turns)} turn(s))"
            details = [
                f"create {to_h} session from Claude {src_prof} ({canon.source_id[:8]})",
                f"CWD: {core.short_path(canon.cwd) if canon.cwd else '(unspecified)'} · {len(canon.turns)} turn(s)",
            ]
            if not execute:
                md_preview = interop.render_markdown_handoff(canon, include_tools=include_tools) if to_h in ("agy", "markdown") else None
                return {"ok": True, "summary": summary, "details": details, "warnings": [], "script": md_preview, "count": 1}

            if to_h == "codex":
                dst, csid, rcmd = interop.write_codex_session(canon, codex_home=codex_home, out_path=out_path, include_tools=include_tools)
                return {
                    "ok": True,
                    "summary": summary,
                    "message": f"Exported to Codex CLI ({csid[:8]}).",
                    "details": details + [f"wrote {core.short_path(str(dst))}"],
                    "notes": [f"Resume in Codex CLI: {rcmd}"],
                    "script": rcmd,
                    "path": str(dst),
                    "codexSessionId": csid,
                    "count": 1,
                }
            if to_h == "agy":
                res = interop.write_agy_handoff(canon, out_path=out_path, push_live=push_live, include_tools=include_tools)
                notes = [f"Saved Antigravity handoff: {core.short_path(str(res['path']))}"]
                if res["liveNote"]:
                    notes.append(res["liveNote"])
                return {
                    "ok": True,
                    "summary": summary,
                    "message": notes[-1],
                    "details": details + notes,
                    "notes": notes,
                    "script": res["markdown"],
                    "path": str(res["path"]),
                    "conversationId": res["conversationId"],
                    "count": 1,
                }
            md = interop.render_markdown_handoff(canon, include_tools=include_tools)
            return {
                "ok": True,
                "summary": summary,
                "message": "Generated Markdown handoff.",
                "details": details,
                "notes": ["Copy the Markdown handoff below."],
                "script": md,
                "count": 1,
            }

        # 11. Cross-harness import (Codex CLI / Antigravity -> Claude Desktop & CLI)
        if action == "import-external":
            interop = core._import_sibling_module("interop")
            harness = interop._normalize_harness(str(body.get("fromHarness") or "codex"))
            src_path_raw = str(body.get("path") or "").strip()
            dst_prof = str(body.get("dstProfile") or "default").strip()
            to_desk = bool(body.get("toDesktop", True))
            cwd_ov = str(body.get("cwd") or "").strip() or None
            title_ov = str(body.get("title") or "").strip() or None
            include_tools = bool(body.get("includeTools", True))

            if dst_prof not in handle_by_name:
                return {"ok": False, "error": f"Unknown target Claude profile: {dst_prof}"}
            src_path = Path(os.path.expanduser(src_path_raw))
            if not src_path.is_file():
                return {"ok": False, "error": f"External transcript file not found: {src_path_raw}"}
            target_h = handle_by_name[dst_prof]
            eff_to_desk = to_desk and bool(target_h.desk and target_h.desk.sessions_dir)
            canon = interop.read_codex_session(src_path) if harness == "codex" else interop.read_agy_session(src_path)
            eff_cwd = cwd_ov or canon.cwd or os.getcwd()
            eff_title = title_ov or canon.title
            summary = f"IMPORT {harness.upper()} '{eff_title}' -> Claude ({target_h.name})"
            details = [
                f"import {len(canon.turns)} turn(s) from {harness} ({canon.source_id[:8]})",
                f"create Claude CLI transcript under {target_h.name} ({core.short_path(eff_cwd)})",
            ]
            if eff_to_desk:
                details.append(f"create Claude Desktop sidebar entry in {target_h.name}")
            if not execute:
                return {"ok": True, "summary": summary, "details": details, "warnings": [], "count": 1}
            res = interop.write_claude_session(
                canon, target_h, to_desktop=eff_to_desk, cwd_override=eff_cwd, title_override=eff_title, include_tools=include_tools
            )
            return {
                "ok": True,
                "summary": summary,
                "message": f"Imported '{res['title']}' into Claude ({target_h.name}).",
                "details": details + [f"Resume: {res['resumeCommand']}"],
                "notes": [f"Resume in Claude Code CLI: {res['resumeCommand']}"],
                "script": res["resumeCommand"],
                "cliSessionId": res["cliSessionId"],
                "deskSessionId": res["deskSessionId"],
                "count": 1,
            }

        return {"ok": False, "error": f"Unknown action: {action}"}

    except SystemExit as exc:
        msg = str(exc).strip() or "Operation refused."
        return {"ok": False, "error": msg}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


def _load_ui_html() -> str:
    """Load ui_app.html from disk, zipapp/package resources, or frozen bundle."""
    html_path = Path(__file__).with_name("ui_app.html")
    if html_path.is_file():
        return html_path.read_text(encoding="utf-8")
    try:
        import importlib.resources as _res

        pkg = __package__ or "claudiply"
        return _res.files(pkg).joinpath("ui_app.html").read_text(encoding="utf-8")
    except Exception:
        pass
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        cand = Path(meipass) / "claudiply" / "ui_app.html"
        if cand.is_file():
            return cand.read_text(encoding="utf-8")
    raise SystemExit(f"error: Web UI asset missing at {html_path}")


def create_ui_server(
    desk_root: Optional[Path] = None,
    host: str = "127.0.0.1",
    port: int = 0,
    token: Optional[str] = None,
) -> Tuple[ThreadingHTTPServer, str, str]:
    """Create (but do not block on serve_forever) a token-protected localhost UI server."""
    auth_token = token or secrets.token_urlsafe(24)
    _load_ui_html()  # fail fast if asset is missing

    class ClaudiplyUIHandler(BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args: Any) -> None:  # silence noisy access logs
            return

        def _send_json(self, data: Dict[str, Any], status: int = HTTPStatus.OK) -> None:
            raw = json.dumps(data, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(raw)

        def _check_token(self) -> bool:
            hdr = self.headers.get("X-Claudiply-Token", "")
            return secrets.compare_digest(hdr, auth_token)

        def do_GET(self) -> None:
            parsed = urllib.parse.urlsplit(self.path)
            qs = urllib.parse.parse_qs(parsed.query)

            if parsed.path in ("/", "/index.html"):
                qtok = (qs.get("token") or [""])[0]
                if not secrets.compare_digest(qtok, auth_token):
                    self.send_response(HTTPStatus.FORBIDDEN)
                    self.send_header("Content-Type", "text/plain; charset=utf-8")
                    self.end_headers()
                    self.wfile.write(b"Forbidden: open the tokenized URL printed by `claudiply ui`.\n")
                    return
                html = _load_ui_html().replace("__CLAUDIPLY_TOKEN__", auth_token)
                raw = html.encode("utf-8")
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(raw)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(raw)
                return

            if parsed.path == "/api/state":
                if not self._check_token():
                    self._send_json({"ok": False, "error": "Unauthorized"}, HTTPStatus.UNAUTHORIZED)
                    return
                inc_arch = (qs.get("archived") or ["0"])[0] in ("1", "true", "yes")
                state = build_ui_state(desk_root=desk_root, include_archived=inc_arch)
                self._send_json({"ok": True, **state})
                return

            if parsed.path == "/api/external":
                if not self._check_token():
                    self._send_json({"ok": False, "error": "Unauthorized"}, HTTPStatus.UNAUTHORIZED)
                    return
                src = (qs.get("source") or ["codex"])[0]
                interop = core._import_sibling_module("interop")
                try:
                    items = interop.discover_external_sessions(src, limit=60)
                    out = [
                        {
                            "harness": it.harness,
                            "sessionId": it.session_id,
                            "shortId": it.short_id,
                            "path": str(it.path),
                            "title": it.title,
                            "cwd": it.cwd,
                            "shortCwd": core.short_path(it.cwd) if it.cwd else "",
                            "repo": it.repo,
                            "gitBranch": it.git_branch,
                            "model": it.model,
                            "age": it.age,
                            "size": it.size_label,
                        }
                        for it in items
                    ]
                    self._send_json({"ok": True, "source": src, "sessions": out})
                except Exception as exc:
                    self._send_json({"ok": False, "error": str(exc)}, HTTPStatus.BAD_REQUEST)
                return

            self.send_response(HTTPStatus.NOT_FOUND)
            self.end_headers()

        def do_POST(self) -> None:
            parsed = urllib.parse.urlsplit(self.path)
            if not self._check_token():
                self._send_json({"ok": False, "error": "Unauthorized"}, HTTPStatus.UNAUTHORIZED)
                return

            if parsed.path == "/api/shutdown":
                self._send_json({"ok": True, "message": "Shutting down claudiply ui server."})
                threading.Thread(target=self.server.shutdown, daemon=True).start()
                return

            if parsed.path in ("/api/plan", "/api/execute"):
                try:
                    clen = int(self.headers.get("Content-Length") or "0")
                    raw = self.rfile.read(clen) if clen > 0 else b"{}"
                    body = json.loads(raw.decode("utf-8"))
                    if not isinstance(body, dict):
                        raise ValueError("JSON body must be an object")
                except Exception as exc:
                    self._send_json({"ok": False, "error": f"Invalid JSON: {exc}"}, HTTPStatus.BAD_REQUEST)
                    return
                res = handle_action(body, desk_root=desk_root, execute=(parsed.path == "/api/execute"))
                self._send_json(res, HTTPStatus.OK if res.get("ok") else HTTPStatus.BAD_REQUEST)
                return

            self._send_json({"ok": False, "error": "Not found"}, HTTPStatus.NOT_FOUND)

    srv = ThreadingHTTPServer((host, port), ClaudiplyUIHandler)
    actual_port = srv.server_address[1]
    url = f"http://{host}:{actual_port}/?token={auth_token}"
    return srv, url, auth_token


def run_ui_server(
    desk_root: Optional[Path] = None,
    host: str = "127.0.0.1",
    port: int = 0,
    open_browser: bool = True,
) -> int:
    srv, url, _ = create_ui_server(desk_root=desk_root, host=host, port=port)
    print(f"\n{core.ST.bold('claudiply Web Workbench')} {core.ST.dim(f'v{core.__version__}')}", flush=True)
    if os.environ.get("CLAUDIPLY_DEMO") == "1":
        print(f"  Mode : {core.ST.yellow('DEMO SANDBOX')} {core.ST.dim('(disposable temp workspace — real ~/.claude is untouched)')}", flush=True)
    print(f"  URL  : {core.ST.cyan(url)}", flush=True)
    print(core.ST.dim("  Bound to localhost with a per-session token. Press Ctrl+C (or Stop Server in UI) to exit.\n"), flush=True)
    if open_browser:
        threading.Timer(0.25, lambda: webbrowser.open(url)).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped claudiply Web Workbench.")
    finally:
        srv.server_close()
    return 0
