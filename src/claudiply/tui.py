"""Full-screen zero-dependency split-pane TUI for claudiply (`claudiply tui`).

Uses Python's standard library `curses` on macOS/Linux (or Windows with
`windows-curses`), with a clean fallback notice when `curses` is unavailable.
"""

from __future__ import annotations

import os
import re
import shutil
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

if __package__:
    from . import cli as core
else:
    import cli as core  # type: ignore

try:
    import curses
except ImportError:  # pragma: no cover - Windows without windows-curses
    curses = None  # type: ignore


@dataclass
class TreeRow:
    kind: str  # "repo", "desk", "cli", "bridge"
    key: str   # unique row key for selection/collapse
    label: str
    depth: int = 0
    prefix: str = ""
    has_children: bool = False
    collapsed: bool = False
    badges: List[str] = field(default_factory=list)
    age: str = ""
    dim: bool = False
    accent: str = ""  # "", "green", "yellow", "red", "cyan"
    payload: Any = None


class TuiState:
    """Headless state manager for the split-pane TUI (also directly unit-testable)."""

    def __init__(self, desk_root: Optional[Path] = None, dry_run: bool = False) -> None:
        self.desk_root = desk_root
        self.dry_run = dry_run
        self.tab_idx: int = 0
        self.cursor: int = 0
        self.scroll: int = 0
        self.search: str = ""
        self.show_archived: bool = False
        self.only_unlinked_cli: bool = False
        self.selected_keys: set = set()
        self.collapsed_keys: set = set()
        self.status_msg: str = "Profiles view · Press 'n' New Profile, 'e' Link/Unlink, 'Tab' for Sessions, '?' Help."

        self.desk_profiles: List[core.DeskProfile] = []
        self.all_profiles: List[core.ProfileHandle] = []
        self.sessions_by_prof: Dict[str, List[core.DeskSession]] = {}
        self.graphs_by_prof: Dict[str, core.SessionGraph] = {}
        self.cli_sessions: List[core.CliSession] = []
        self.bridges: List[core.BridgePointer] = []
        self.broken_bridges: List[core.BrokenBridgeItem] = []
        self.doctor_summary: str = ""
        self.tabs: List[Tuple[str, str, Optional[str]]] = []  # (tab_id, label, profile_name)
        self.rows: List[TreeRow] = []
        self.reload()

    def reload(self) -> None:
        self.desk_profiles = core.discover_profiles(desk_root=self.desk_root)
        self.all_profiles = core.discover_all_profiles(self.desk_profiles)
        self.sessions_by_prof = {}
        self.graphs_by_prof = {}
        for p in self.desk_profiles:
            if not p.account_uuid:
                continue
            sess = core.load_sessions(p, include_archived=self.show_archived)
            self.sessions_by_prof[p.name] = sess
            self.graphs_by_prof[p.name] = core.build_session_graph(sess)

        self.cli_sessions = core.discover_cli_sessions(self.desk_profiles, quick=True)
        self.bridges, _, _ = core.discover_bridge_pointers()
        self.broken_bridges, _, _ = core.discover_broken_bridges()

        doc = core.run_doctor_checks(self.desk_profiles, desk_root=self.desk_root)
        errs = sum(1 for r in doc if r["level"] == "error")
        warns = sum(1 for r in doc if r["level"] == "warn")
        if errs:
            self.doctor_summary = f"doctor:{errs}E/{warns}W"
        elif warns:
            self.doctor_summary = f"doctor:{warns}W"
        else:
            self.doctor_summary = "doctor:OK"

        self.tabs = [("profiles", f"Profiles ({len(self.all_profiles)})", None)]
        for p in self.desk_profiles:
            if p.account_uuid:
                cnt = len(self.sessions_by_prof.get(p.name, []))
                self.tabs.append(("desk", f"Desk:{p.name} ({cnt})", p.name))
        self.tabs.append(("cli", f"CLI ({len(self.cli_sessions)})", None))
        rc_total = len(self.bridges) + sum(
            1 for b in self.broken_bridges if "corrupt_json" in b.issues or "missing_with_backup" in b.issues
        )
        self.tabs.append(("bridge", f"RC ({rc_total})", None))

        if self.tab_idx >= len(self.tabs):
            self.tab_idx = 0
        self.rebuild_rows()

    def current_tab(self) -> Tuple[str, str, Optional[str]]:
        return self.tabs[self.tab_idx]

    def rebuild_rows(self) -> None:
        tab_kind, _, prof_name = self.current_tab()
        rows: List[TreeRow] = []
        q = self.search.strip().lower()

        if tab_kind == "desk" and prof_name:
            sessions = self.sessions_by_prof.get(prof_name, [])
            graph = self.graphs_by_prof.get(prof_name)
            if graph:
                keep: Optional[set] = None
                if q:
                    matched = {s.session_id for s in core.match_sessions(sessions, q)}
                    keep = set(matched)
                    for mid in list(matched):
                        cur = mid
                        while cur in graph.links and graph.links[cur].parent_id and graph.links[cur].parent_id in graph.by_id:
                            par = graph.links[cur].parent_id
                            assert par is not None
                            if par in keep:
                                break
                            keep.add(par)
                            cur = par
                        for desc in core.collect_subtree(sessions, [mid]):
                            keep.add(desc.session_id)

                by_repo: Dict[str, List[str]] = {}
                for rid in graph.roots:
                    if keep is not None and rid not in keep:
                        continue
                    rname = graph.by_id[rid].repo_name
                    by_repo.setdefault(rname, []).append(rid)

                visited: set = set()

                def _emit(sid: str, depth: int, prefix: str, is_last: bool, is_root: bool) -> None:
                    if sid in visited:
                        return
                    if keep is not None and sid not in keep:
                        return
                    visited.add(sid)
                    s = graph.by_id[sid]
                    lk = graph.links[sid]
                    kids = [c for c in graph.children_by_id.get(sid, []) if keep is None or c in keep]
                    rkey = f"desk:{prof_name}:{sid}"
                    is_col = rkey in self.collapsed_keys and bool(kids)

                    badges: List[str] = []
                    if not is_root and lk.parent_kind:
                        badges.append(lk.parent_kind)
                    if sid in graph.orphans:
                        badges.append("orphan")
                    if lk.is_worktree:
                        badges.append("wt")
                    if s.is_archived:
                        badges.append("arch")
                    if lk.peer_ids:
                        badges.append(f"{len(lk.peer_ids)}p")
                    if kids:
                        badges.append(f"+{len(kids)}")

                    branch = "" if is_root else ("└─ " if is_last else "├─ ")
                    caret = ("▸ " if is_col else "▾ ") if kids else "  "
                    accent = "yellow" if sid in graph.orphans else ("cyan" if kids else "")
                    rows.append(
                        TreeRow(
                            kind="desk",
                            key=rkey,
                            label=s.title,
                            depth=depth,
                            prefix=f"{prefix}{branch}{caret}",
                            has_children=bool(kids),
                            collapsed=is_col,
                            badges=badges,
                            age=core.human_age(s.last_activity_at),
                            dim=s.is_archived,
                            accent=accent,
                            payload=s,
                        )
                    )
                    if not is_col:
                        next_prefix = prefix + ("" if is_root else ("   " if is_last else "│  "))
                        for ki, cid in enumerate(kids):
                            _emit(cid, depth + 1, next_prefix, ki == len(kids) - 1, False)

                for rname, rids in sorted(
                    by_repo.items(),
                    key=lambda kv: max(graph.by_id[x].last_activity_at for x in kv[1]),
                    reverse=True,
                ):
                    repo_key = f"repo:{prof_name}:{rname}"
                    r_col = repo_key in self.collapsed_keys
                    # Count total sessions under this repo's roots
                    rcnt = sum(len(core.collect_subtree(sessions, [r])) for r in rids)
                    cwd_sample = graph.by_id[rids[0]].cwd
                    rows.append(
                        TreeRow(
                            kind="repo",
                            key=repo_key,
                            label=f"{'▸' if r_col else '▾'} {rname} ({rcnt})",
                            has_children=True,
                            collapsed=r_col,
                            accent="yellow",
                            payload={"repo": rname, "cwd": cwd_sample, "profile": prof_name, "roots": rids},
                        )
                    )
                    if not r_col:
                        for ri, rid in enumerate(rids):
                            _emit(rid, 1, "  ", ri == len(rids) - 1, True)

        elif tab_kind == "cli":
            pool = list(self.cli_sessions)
            if self.only_unlinked_cli:
                pool = [s for s in pool if not s.desktop_profiles]
            if q:
                pool = core.match_cli_sessions(pool, q)
            for s in pool:
                badges = []
                if s.desktop_profiles:
                    badges.append("desk:" + ",".join(s.desktop_profiles))
                else:
                    badges.append("cli-only")
                if s.subagent_dir:
                    badges.append("sub")
                rows.append(
                    TreeRow(
                        kind="cli",
                        key=f"cli:{s.profile_name}:{s.cli_session_id}",
                        label=f"{s.title}  ({s.repo_name})",
                        badges=badges,
                        age=core.human_age(s.last_activity_at),
                        accent="green" if not s.desktop_profiles else "",
                        payload=s,
                    )
                )

        elif tab_kind == "bridge":
            broken_by_path = {os.path.realpath(b.path): b for b in self.broken_bridges}
            seen_rp: set = set()
            for p in self.bridges:
                rp = os.path.realpath(p.path)
                seen_rp.add(rp)
                b_item = broken_by_path.get(rp)
                if q and q not in p.repo_label.lower() and q not in p.cwd.lower() and q not in p.session_id.lower():
                    continue
                badges = []
                if p.is_live:
                    badges.append("LIVE")
                    accent = "green"
                elif b_item:
                    badges.append("ISSUE:" + ",".join(b_item.issues[:2]))
                    accent = "yellow"
                else:
                    badges.append("DEAD")
                    accent = ""
                if p.is_worktree:
                    badges.append("wt")
                rows.append(
                    TreeRow(
                        kind="bridge",
                        key=f"bridge:{rp}",
                        label=f"{p.repo_label}  ({p.primary_profile})",
                        badges=badges,
                        age=core.human_age(p.proc_start_ts_ms) if p.proc_start_ts_ms else "-",
                        accent=accent,
                        payload={"pointer": p, "broken": b_item},
                    )
                )
            for b in self.broken_bridges:
                rp = os.path.realpath(b.path)
                if rp in seen_rp:
                    continue
                if q and q not in b.repo_label.lower() and q not in b.slug.lower():
                    continue
                rows.append(
                    TreeRow(
                        kind="bridge",
                        key=f"bridge:{rp}",
                        label=f"{b.repo_label}  ({b.primary_profile})",
                        badges=["BROKEN:" + ",".join(b.issues[:2])],
                        age="-",
                        accent="red",
                        payload={"pointer": None, "broken": b},
                    )
                )

        elif tab_kind == "profiles":
            _, cli_dirs_map = core.discover_cli_accounts()
            families: Dict[str, List[core.ProfileHandle]] = {}
            for h in self.all_profiles:
                rp = os.path.realpath(h.projects_dir) if h.projects_dir.exists() else f"iso:{h.name}"
                families.setdefault(rp, []).append(h)

            for rp, members in sorted(families.items(), key=lambda kv: (-len(kv[1]), kv[1][0].name)):
                if len(members) > 1:
                    fam_lbl = "Shared Family: " + " ↔ ".join(m.name for m in members)
                    rows.append(TreeRow(kind="family", key=f"fam:{rp}", label=fam_lbl, accent="cyan", payload=members))
                else:
                    rows.append(TreeRow(kind="family", key=f"fam:{rp}", label=f"Standalone / Isolated: {members[0].name}", accent="yellow", payload=members))
                for h in members:
                    if q and q not in h.name.lower() and q not in (h.email or "").lower():
                        continue
                    links = core.inspect_profile_links(h.cli_dir, cli_dirs_map)
                    linked_base = next((x["ownerProfile"] for x in links if x["item"] == "projects" and x["state"] == "linked" and x["ownerProfile"]), None)
                    badges: List[str] = []
                    if h.is_cli_only:
                        badges.append("CLI-only")
                    elif h.has_desktop:
                        badges.append("CLI+Desk")
                    else:
                        badges.append("Desk-unsigned")
                    if linked_base:
                        badges.append(f"->{linked_base}")
                    if h.desk and h.desk.sessions_dir and core.is_dir_link(h.desk.sessions_dir):
                        badges.append("symlink!")
                    cnt_str = f"{len(self.sessions_by_prof.get(h.name, []))}s" if h.has_desktop else "-"
                    rows.append(
                        TreeRow(
                            kind="profile",
                            key=f"prof:{h.name}",
                            label=f"{h.name}  ({h.email or core.short_path(str(h.cli_dir))})",
                            prefix="  ├─ ",
                            badges=badges,
                            age=cnt_str,
                            accent="green" if h.is_cli_only else ("cyan" if h.has_desktop else "yellow"),
                            payload={"handle": h, "links": links, "linked_base": linked_base},
                        )
                    )
            rows.append(
                TreeRow(
                    kind="profile_new",
                    key="prof:__new__",
                    label="+ Create New Profile  (press Enter or 'n')",
                    accent="green",
                    payload=None,
                )
            )

        self.rows = rows
        if not self.rows:
            self.cursor = 0
            self.scroll = 0
        else:
            self.cursor = max(0, min(self.cursor, len(self.rows) - 1))

    def current_row(self) -> Optional[TreeRow]:
        if 0 <= self.cursor < len(self.rows):
            return self.rows[self.cursor]
        return None

    def toggle_collapse(self, row: Optional[TreeRow] = None) -> None:
        r = row or self.current_row()
        if not r or not r.has_children:
            return
        if r.key in self.collapsed_keys:
            self.collapsed_keys.remove(r.key)
        else:
            self.collapsed_keys.add(r.key)
        self.rebuild_rows()

    def toggle_select_current(self) -> None:
        r = self.current_row()
        if not r or r.kind not in ("desk", "cli"):
            return
        if r.key in self.selected_keys:
            self.selected_keys.remove(r.key)
        else:
            self.selected_keys.add(r.key)

    def select_subtree_current(self) -> int:
        r = self.current_row()
        if not r:
            return 0
        if r.kind == "desk":
            s: core.DeskSession = r.payload
            all_s = self.sessions_by_prof.get(s.profile.name, [])
            sub = core.collect_subtree(all_s, [s.session_id])
            for x in sub:
                self.selected_keys.add(f"desk:{s.profile.name}:{x.session_id}")
            self.status_msg = f"Selected subtree: {len(sub)} session(s) under '{s.title[:32]}'."
            return len(sub)
        if r.kind == "repo":
            prof_name = r.payload["profile"]
            all_s = self.sessions_by_prof.get(prof_name, [])
            sub = core.collect_subtree(all_s, r.payload["roots"])
            for x in sub:
                self.selected_keys.add(f"desk:{prof_name}:{x.session_id}")
            self.status_msg = f"Selected repo '{r.payload['repo']}': {len(sub)} session(s)."
            return len(sub)
        return 0

    def get_target_desk_sessions(self) -> List[core.DeskSession]:
        tab_kind, _, prof_name = self.current_tab()
        if tab_kind != "desk" or not prof_name:
            return []
        all_s = self.sessions_by_prof.get(prof_name, [])
        prefix = f"desk:{prof_name}:"
        picked_ids = [k[len(prefix):] for k in self.selected_keys if k.startswith(prefix)]
        if picked_ids:
            by_id = {s.session_id: s for s in all_s}
            return [by_id[i] for i in picked_ids if i in by_id]
        r = self.current_row()
        if r and r.kind == "desk":
            return [r.payload]
        return []

    def get_target_cli_sessions(self) -> List[core.CliSession]:
        if self.current_tab()[0] != "cli":
            return []
        picked = [
            s for s in self.cli_sessions
            if f"cli:{s.profile_name}:{s.cli_session_id}" in self.selected_keys
        ]
        if picked:
            return picked
        r = self.current_row()
        if r and r.kind == "cli":
            return [r.payload]
        return []

    def inspector_lines(self) -> List[Tuple[str, str]]:
        """Return list of (text, color_tag) lines for the right-hand inspector pane."""
        r = self.current_row()
        if not r:
            return [("(no item selected)", "dim")]

        lines: List[Tuple[str, str]] = []
        if r.kind == "repo":
            info = r.payload
            lines.append((f"Repo: {info['repo']}", "bold"))
            lines.append((f"Path: {core.short_path(info['cwd']) if info['cwd'] else '-'}", ""))
            lines.append((f"Profile: {info['profile']}", "cyan"))
            lines.append((f"Root sessions: {len(info['roots'])}", ""))
            lines.append(("", ""))
            lines.append(("Tip: Press 'S' to select every session in this repo,", "dim"))
            lines.append(("then 'm' Move, 'c' Copy, or 'l' Relocate CWD.", "dim"))
            return lines

        if r.kind == "desk":
            s: core.DeskSession = r.payload
            graph = self.graphs_by_prof.get(s.profile.name)
            lk = graph.links.get(s.session_id) if graph else core.extract_session_links(s)
            kids = graph.children_by_id.get(s.session_id, []) if graph else []
            transcript = core.find_cli_transcript(s.profile.projects_dir, s.cli_session_id)
            wt_leases = core.find_worktree_leases(s.profile, s.session_id)
            pids = core.find_running_pids(s)

            lines.append((s.title, "bold"))
            lines.append(("", ""))
            lines.append((f"Profile    : {s.profile.label()}", "cyan"))
            lines.append((f"Desktop ID : {s.session_id}", "dim"))
            lines.append((f"CLI ID     : {s.cli_session_id or '(none)'}", "dim"))
            lines.append((f"Repo / CWD : {core.short_path(s.cwd) if s.cwd else '-'}", ""))
            lines.append((f"Updated    : {core.human_age(s.last_activity_at)}  ({s.completed_turns} turns)", ""))
            lines.append((f"Model      : {s.model or '-'}", ""))
            st_lbl = "archived" if s.is_archived else "active"
            if pids:
                lines.append((f"Status     : {st_lbl}  [LIVE PID {', '.join(str(p) for p in pids)}]", "yellow"))
            else:
                lines.append((f"Status     : {st_lbl}", "green" if not s.is_archived else "dim"))
            if transcript:
                _, tp, sub = transcript
                ex = " + subagents" if sub else ""
                lines.append((f"Transcript : {core.human_bytes(tp.stat().st_size)}{ex}", ""))
            else:
                lines.append(("Transcript : not found locally", "yellow"))
            if s.has_side_notes:
                lines.append(("Side notes : yes", ""))
            if wt_leases:
                lines.append((f"Worktree   : {', '.join(wt_leases.keys())}", ""))

            # Parent-child & peer linkages
            lines.append(("", ""))
            lines.append(("Linkages", "bold"))
            if lk.parent_id:
                if graph and lk.parent_id in graph.by_id:
                    par = graph.by_id[lk.parent_id]
                    lines.append((f"  Parent   : [{lk.parent_kind}] {par.title}", "cyan"))
                    lines.append((f"             {lk.parent_id}", "dim"))
                else:
                    lines.append((f"  Parent   : [{lk.parent_kind}] ORPHAN -> {lk.parent_id}", "yellow"))
                    lines.append(("             (press 'p' to reparent or detach)", "dim"))
            else:
                lines.append(("  Parent   : (root session)", "dim"))

            if kids:
                sub_cnt = len(core.collect_subtree(self.sessions_by_prof.get(s.profile.name, []), [s.session_id])) - 1
                lines.append((f"  Children : {len(kids)} direct ({sub_cnt} total descendants)", "cyan"))
                for cid in kids[:6]:
                    cs = graph.by_id[cid] if graph else None
                    if cs:
                        ck = graph.links[cid].parent_kind if graph else ""
                        lines.append((f"    • [{ck}] {cs.title}", ""))
                if len(kids) > 6:
                    lines.append((f"    … +{len(kids) - 6} more", "dim"))
            else:
                lines.append(("  Children : none", "dim"))

            if lk.peer_ids:
                lines.append((f"  Peers    : {len(lk.peer_ids)} messaged session(s)", ""))
                for pid in lk.peer_ids[:4]:
                    pt = graph.by_id[pid].title if (graph and pid in graph.by_id) else pid
                    lines.append((f"    ↔ {pt}", "dim"))

            handle = next((h for h in self.all_profiles if h.name == s.profile.name), None)
            if handle and s.cli_session_id and transcript:
                cmd_s, _, _ = core._format_cli_resume_command(s.cli_session_id, s.cwd, handle, core.detect_os_name())
                lines.append(("", ""))
                lines.append(("CLI Resume ('g')", "bold"))
                lines.append((f"  {cmd_s}", "dim"))
            return lines

        if r.kind == "cli":
            s_cli: core.CliSession = r.payload
            lines.append((f"{s_cli.title}  [CLI]", "bold"))
            lines.append(("", ""))
            lines.append((f"Profile(s) : {', '.join(s_cli.cli_profiles)}", "cyan"))
            lines.append((f"CLI ID     : {s_cli.cli_session_id}", "dim"))
            lines.append((f"Repo / CWD : {core.short_path(s_cli.cwd) if s_cli.cwd else '-'}", ""))
            if s_cli.git_branch:
                lines.append((f"Branch     : {s_cli.git_branch}", ""))
            lines.append((f"Updated    : {core.human_age(s_cli.last_activity_at)}", ""))
            lines.append((f"Model      : {s_cli.model or '-'}", ""))
            ex = " + subagents" if s_cli.subagent_dir else ""
            lines.append((f"Transcript : {core.human_bytes(s_cli.size_bytes)}{ex}", ""))
            if s_cli.desktop_profiles:
                lines.append((f"Desktop    : linked in {', '.join(s_cli.desktop_profiles)}", "cyan"))
            else:
                lines.append(("Desktop    : CLI-only (press 'i' to import to Desktop)", "green"))
            handle = next((h for h in self.all_profiles if h.name == s_cli.profile_name), None)
            if handle:
                cmd_s, _, _ = core._format_cli_resume_command(s_cli.cli_session_id, s_cli.cwd, handle, core.detect_os_name())
                lines.append(("", ""))
                lines.append(("CLI Resume ('g')", "bold"))
                lines.append((f"  {cmd_s}", "dim"))
            return lines

        if r.kind == "family":
            members = r.payload
            lines.append(("Profile Family", "bold"))
            lines.append(("", ""))
            names = ", ".join(m.name for m in members)
            lines.append((f"Members    : {names}", "cyan"))
            if len(members) > 1:
                lines.append(("Shared     : CLAUDE.md, settings, skills, plugins, projects/", "green"))
                lines.append(("Isolated   : OAuth login, usage limits, Desktop sidebar", "dim"))
                lines.append(("", ""))
                lines.append(("Press 'y' to two-way sync Desktop sessions across this family.", "dim"))
            else:
                lines.append(("Mode       : Standalone (isolated config & projects/)", "yellow"))
                lines.append(("Press 'e' on a secondary profile to link it onto a base.", "dim"))
            return lines

        if r.kind == "profile_new":
            lines.append(("Create New Claude Profile", "bold"))
            lines.append(("", ""))
            lines.append(("Press Enter or 'n' to create a new profile:", "green"))
            lines.append(("  • Mapped onto an existing profile (shares skills/projects)", ""))
            lines.append(("  • Or Standalone (completely isolated sandbox)", ""))
            lines.append(("  • Choose CLI + Claude Desktop or CLI-only", ""))
            return lines

        if r.kind == "profile":
            h: core.ProfileHandle = r.payload["handle"]
            links: List[Dict[str, Any]] = r.payload["links"]
            linked_base: Optional[str] = r.payload["linked_base"]
            lines.append((f"Profile: {h.name}", "bold"))
            lines.append(("", ""))
            ptype = "CLI only" if h.is_cli_only else ("CLI + Desktop" if h.has_desktop else "Desktop (not signed in)")
            lines.append((f"Type       : {ptype}", "cyan"))
            lines.append((f"Account    : {h.email or (h.account_uuid[:8] + '…' if h.account_uuid else '(none)')}", ""))
            lines.append((f"CLI Dir    : {core.short_path(str(h.cli_dir))}", "dim"))
            if h.desk:
                lines.append((f"Desk Dir   : {core.short_path(str(h.desk.desk_dir))}", "dim"))
            if h.cli_launcher or (h.desk and h.desk.launcher):
                lnchs = [x for x in (h.cli_launcher, h.desk.launcher if h.desk else None) if x]
                lines.append((f"Launchers  : {', '.join(lnchs)}", "green"))
            lines.append((f"Mapping    : {'linked -> ' + linked_base if linked_base else 'base / standalone'}", "cyan" if linked_base else ""))
            lines.append(("", ""))
            lines.append(("Shared Config Items", "bold"))
            for lk in links:
                st_s = lk["state"]
                if st_s == "linked":
                    who = f" -> {lk['ownerProfile']}" if lk["ownerProfile"] else ""
                    lines.append((f"  ✓ {lk['item']:<14} linked{who}", "cyan"))
                elif st_s == "broken":
                    lines.append((f"  ! {lk['item']:<14} BROKEN LINK", "red"))
                elif st_s == "local":
                    lines.append((f"  • {lk['item']:<14} local", "dim"))
                else:
                    lines.append((f"  - {lk['item']:<14} (absent)", "dim"))
            lines.append(("", ""))
            lines.append(("Profile Actions", "bold"))
            lines.append(("  n  Create new profile (map from here or standalone)", "green"))
            if h.name != "default":
                lines.append(("  e  Link to a base profile (or Unlink -> standalone)", "cyan"))
                lines.append(("  x  Safely remove this profile (keeps base data)", "yellow"))
            lines.append(("  y  Two-way sync Desktop sessions between two profiles", ""))
            if h.desk and h.desk.sessions_dir and core.is_dir_link(h.desk.sessions_dir):
                lines.append(("  u  Unshare symlinked Desktop session directory!", "red"))
            return lines

        if r.kind == "bridge":
            ptr: Optional[core.BridgePointer] = r.payload["pointer"]
            brk: Optional[core.BrokenBridgeItem] = r.payload["broken"]
            title = ptr.repo_label if ptr else (brk.repo_label if brk else "-")
            lines.append((f"Remote Control: {title}", "bold"))
            lines.append(("", ""))
            if ptr:
                lines.append((f"Profile    : {', '.join(ptr.cli_profiles)} (primary: {ptr.primary_profile})", "cyan"))
                lines.append((f"Session ID : {ptr.session_id or '(missing)'}", ""))
                lines.append((f"Env ID     : {ptr.environment_id or '(missing)'}", ""))
                lines.append((f"Repo / CWD : {core.short_path(ptr.cwd) if ptr.cwd else '(missing)'}", ""))
                lines.append((f"State      : {'LIVE PID ' + str(ptr.live_pids) if ptr.is_live else 'DEAD'}", "green" if ptr.is_live else "yellow"))
                if ptr.account_mismatch:
                    lines.append(("Account    : MISMATCH with profile .claude.json!", "red"))
                if ptr.is_stale_for_continue:
                    lines.append(("Continue   : >4h old (--continue will fail; press 'f' to repair)", "yellow"))
                lines.append((f"File       : {core.short_path(str(ptr.path))}", "dim"))
            if brk:
                lines.append(("", ""))
                lines.append(("Detected Issues (press 'f' to repair / reset)", "yellow"))
                for iss in brk.issues:
                    lines.append((f"  • {iss}", "red" if iss in ("corrupt_json", "dead_dir") else "yellow"))
                if brk.latest_valid_backup:
                    lines.append((f"  Backup   : {brk.latest_valid_backup.name}", "green"))
                if brk.local_transcripts:
                    lines.append((f"  Local    : {len(brk.local_transcripts)} rescuable .jsonl transcript(s)", "cyan"))
            return lines

        return [("(unknown row)", "dim")]


# ---------------------------------------------------------------------------
# Curses drawing & interactive modals
# ---------------------------------------------------------------------------

def _safe_addnstr(win: Any, y: int, x: int, text: str, max_n: int, attr: int = 0) -> None:
    if max_n <= 0 or y < 0 or x < 0:
        return
    h, w = win.getmaxyx()
    if y >= h or x >= w:
        return
    n = min(max_n, w - x - (1 if y == h - 1 else 0))
    if n <= 0:
        return
    try:
        win.addnstr(y, x, text, n, attr)
    except Exception:
        pass


def _color_attr(tag: str, pairs: Dict[str, int]) -> int:
    assert curses is not None
    if tag == "bold":
        return curses.A_BOLD
    if tag == "dim":
        return curses.A_DIM
    if tag in pairs:
        return curses.color_pair(pairs[tag])
    return 0


def _draw_box(stdscr: Any, top: int, left: int, height: int, width: int, title: str, pairs: Dict[str, int]) -> None:
    assert curses is not None
    for y in range(top, top + height):
        _safe_addnstr(stdscr, y, left, " " * width, width, 0)
    horiz = "─" * max(0, width - 2)
    _safe_addnstr(stdscr, top, left, f"┌{horiz}┐", width, curses.color_pair(pairs["cyan"]))
    for y in range(top + 1, top + height - 1):
        _safe_addnstr(stdscr, y, left, "│", 1, curses.color_pair(pairs["cyan"]))
        _safe_addnstr(stdscr, y, left + width - 1, "│", 1, curses.color_pair(pairs["cyan"]))
    _safe_addnstr(stdscr, top + height - 1, left, f"└{horiz}┘", width, curses.color_pair(pairs["cyan"]))
    if title:
        t = f" {title} "
        _safe_addnstr(stdscr, top, left + 2, t, max(0, width - 4), curses.A_BOLD | curses.color_pair(pairs["cyan"]))


def _modal_info(stdscr: Any, title: str, lines: Sequence[str], pairs: Dict[str, int]) -> None:
    assert curses is not None
    scroll = 0
    while True:
        h, w = stdscr.getmaxyx()
        bw = min(max(50, w - 8), w - 2)
        bh = min(max(10, len(lines) + 4), h - 2)
        top = max(0, (h - bh) // 2)
        left = max(0, (w - bw) // 2)
        _draw_box(stdscr, top, left, bh, bw, title, pairs)
        vis = bh - 3
        max_sc = max(0, len(lines) - vis)
        scroll = max(0, min(scroll, max_sc))
        for i in range(vis):
            idx = scroll + i
            if idx < len(lines):
                _safe_addnstr(stdscr, top + 1 + i, left + 2, lines[idx], bw - 4, 0)
        footer = " ↑↓ scroll · Enter/Esc/q close "
        _safe_addnstr(stdscr, top + bh - 1, left + 2, footer, bw - 4, curses.A_DIM)
        stdscr.refresh()
        ch = stdscr.getch()
        if ch in (27, ord("q"), ord("Q"), 10, 13, curses.KEY_ENTER):
            return
        if ch in (curses.KEY_DOWN, ord("j")):
            scroll += 1
        elif ch in (curses.KEY_UP, ord("k")):
            scroll -= 1


def _modal_confirm(stdscr: Any, title: str, lines: Sequence[str], pairs: Dict[str, int]) -> bool:
    assert curses is not None
    scroll = 0
    while True:
        h, w = stdscr.getmaxyx()
        bw = min(max(56, w - 8), w - 2)
        bh = min(max(10, len(lines) + 5), h - 2)
        top = max(0, (h - bh) // 2)
        left = max(0, (w - bw) // 2)
        _draw_box(stdscr, top, left, bh, bw, title, pairs)
        vis = bh - 4
        max_sc = max(0, len(lines) - vis)
        scroll = max(0, min(scroll, max_sc))
        for i in range(vis):
            idx = scroll + i
            if idx < len(lines):
                _safe_addnstr(stdscr, top + 1 + i, left + 2, lines[idx], bw - 4, 0)
        prompt = " [y/Enter] Apply   [n/Esc] Cancel   (↑↓ scroll) "
        _safe_addnstr(stdscr, top + bh - 2, left + 2, prompt, bw - 4, curses.A_BOLD | curses.color_pair(pairs["green"]))
        stdscr.refresh()
        ch = stdscr.getch()
        if ch in (ord("y"), ord("Y"), 10, 13, curses.KEY_ENTER):
            return True
        if ch in (27, ord("n"), ord("N"), ord("q"), ord("Q")):
            return False
        if ch in (curses.KEY_DOWN, ord("j")):
            scroll += 1
        elif ch in (curses.KEY_UP, ord("k")):
            scroll -= 1


def _modal_pick(
    stdscr: Any,
    title: str,
    options: Sequence[Tuple[str, Any]],
    pairs: Dict[str, int],
) -> Optional[Any]:
    assert curses is not None
    if not options:
        return None
    cur = 0
    scroll = 0
    while True:
        h, w = stdscr.getmaxyx()
        bw = min(max(54, w - 12), w - 2)
        bh = min(max(8, len(options) + 4), h - 2)
        top = max(0, (h - bh) // 2)
        left = max(0, (w - bw) // 2)
        _draw_box(stdscr, top, left, bh, bw, title, pairs)
        vis = bh - 3
        if cur < scroll:
            scroll = cur
        elif cur >= scroll + vis:
            scroll = cur - vis + 1
        for i in range(vis):
            idx = scroll + i
            if idx >= len(options):
                break
            lbl = options[idx][0]
            attr = curses.A_REVERSE | curses.A_BOLD if idx == cur else 0
            _safe_addnstr(stdscr, top + 1 + i, left + 2, f" {lbl}".ljust(bw - 4), bw - 4, attr)
        _safe_addnstr(stdscr, top + bh - 1, left + 2, " ↑↓ choose · Enter select · Esc cancel ", bw - 4, curses.A_DIM)
        stdscr.refresh()
        ch = stdscr.getch()
        if ch in (27, ord("q"), ord("Q")):
            return None
        if ch in (10, 13, curses.KEY_ENTER):
            return options[cur][1]
        if ch in (curses.KEY_DOWN, ord("j")):
            cur = min(len(options) - 1, cur + 1)
        elif ch in (curses.KEY_UP, ord("k")):
            cur = max(0, cur - 1)


def _modal_input(stdscr: Any, title: str, prompt: str, pairs: Dict[str, int], initial: str = "") -> Optional[str]:
    assert curses is not None
    buf = list(initial)
    curses.curs_set(1)
    try:
        while True:
            h, w = stdscr.getmaxyx()
            bw = min(max(58, w - 10), w - 2)
            bh = 7
            top = max(0, (h - bh) // 2)
            left = max(0, (w - bw) // 2)
            _draw_box(stdscr, top, left, bh, bw, title, pairs)
            _safe_addnstr(stdscr, top + 2, left + 2, prompt, bw - 4, 0)
            text = "".join(buf)
            field_w = bw - 6
            shown = text[-field_w:] if len(text) > field_w else text
            _safe_addnstr(stdscr, top + 3, left + 2, f"> {shown}".ljust(bw - 4), bw - 4, curses.A_REVERSE)
            _safe_addnstr(stdscr, top + bh - 1, left + 2, " Enter confirm · Esc cancel ", bw - 4, curses.A_DIM)
            stdscr.move(top + 3, min(left + 4 + len(shown), left + bw - 2))
            stdscr.refresh()
            ch = stdscr.getch()
            if ch == 27:
                return None
            if ch in (10, 13, curses.KEY_ENTER):
                return "".join(buf).strip()
            if ch in (curses.KEY_BACKSPACE, 127, 8):
                if buf:
                    buf.pop()
            elif ch == 21:  # Ctrl+U clear
                buf.clear()
            elif 32 <= ch <= 126:
                buf.append(chr(ch))
    finally:
        try:
            curses.curs_set(0)
        except Exception:
            pass


def _tui_main_loop(stdscr: Any, state: TuiState) -> Optional[Tuple[str, Any]]:
    """Run curses UI loop. Returns an optional post-curses handoff action ('exec' or 'ui')."""
    assert curses is not None
    curses.use_default_colors()
    try:
        curses.curs_set(0)
    except Exception:
        pass
    stdscr.keypad(True)

    pairs: Dict[str, int] = {"cyan": 1, "green": 2, "yellow": 3, "red": 4, "sel": 5}
    curses.init_pair(1, curses.COLOR_CYAN, -1)
    curses.init_pair(2, curses.COLOR_GREEN, -1)
    curses.init_pair(3, curses.COLOR_YELLOW, -1)
    curses.init_pair(4, curses.COLOR_RED, -1)
    curses.init_pair(5, curses.COLOR_BLACK, curses.COLOR_CYAN)

    while True:
        stdscr.erase()
        h, w = stdscr.getmaxyx()
        if h < 12 or w < 50:
            _safe_addnstr(stdscr, 0, 0, "Terminal too small for claudiply TUI (need >=50x12). Press q to quit.", w - 1)
            stdscr.refresh()
            ch = stdscr.getch()
            if ch in (ord("q"), ord("Q"), 27):
                return None
            continue

        # --- Top Header & Tab Strip ---
        demo_tag = "[DEMO] " if os.environ.get("CLAUDIPLY_DEMO") == "1" else ""
        hdr_left = f" claudiply v{core.__version__} {demo_tag}"
        _safe_addnstr(stdscr, 0, 0, hdr_left, w, curses.A_BOLD | curses.color_pair(pairs["sel"]))
        x = len(hdr_left) + 1
        for ti, (_, tlbl, _) in enumerate(state.tabs):
            piece = f" {tlbl} "
            attr = (curses.A_BOLD | curses.A_REVERSE) if ti == state.tab_idx else curses.A_DIM
            if x + len(piece) < w - 18:
                _safe_addnstr(stdscr, 0, x, piece, w - x, attr)
                x += len(piece) + 1
        right_meta = f" {state.doctor_summary} "
        if state.dry_run:
            right_meta = " [DRY-RUN] " + right_meta
        _safe_addnstr(stdscr, 0, max(x, w - len(right_meta)), right_meta, len(right_meta), curses.color_pair(pairs["green"] if "OK" in state.doctor_summary else pairs["yellow"]))

        # Sub-header bar (filters & selection count)
        meta_bits: List[str] = []
        if state.search:
            meta_bits.append(f"filter:'{state.search}'")
        if state.show_archived:
            meta_bits.append("+archived")
        if state.current_tab()[0] == "cli" and state.only_unlinked_cli:
            meta_bits.append("unlinked-only")
        if state.selected_keys:
            meta_bits.append(f"{len(state.selected_keys)} selected (Esc to clear)")
        if meta_bits:
            sub_txt = " " + " · ".join(meta_bits)
        elif state.current_tab()[0] == "profiles":
            sub_txt = " Profiles & Shared Config Families · Tab to browse sessions"
        elif state.current_tab()[0] == "bridge":
            sub_txt = " Remote Control pointers · 'f' to repair or reset"
        else:
            sub_txt = " All active sessions · Tree view"
        _safe_addnstr(stdscr, 1, 0, sub_txt.ljust(w), w, curses.A_DIM)
        _safe_addnstr(stdscr, 2, 0, "─" * w, w, curses.A_DIM)

        # --- Split Pane Geometry ---
        body_top = 3
        body_h = h - 6  # bottom 3 lines: divider, status, keybinds
        left_w = max(30, int(w * 0.58))
        right_x = left_w + 1
        right_w = w - right_x

        for y in range(body_top, body_top + body_h):
            _safe_addnstr(stdscr, y, left_w, "│", 1, curses.A_DIM)

        # --- Left Pane: Tree / List ---
        if not state.rows:
            _safe_addnstr(stdscr, body_top + 1, 2, "(no matching items)", left_w - 3, curses.A_DIM)
        else:
            if state.cursor < state.scroll:
                state.scroll = state.cursor
            elif state.cursor >= state.scroll + body_h:
                state.scroll = state.cursor - body_h + 1

            for i in range(body_h):
                ridx = state.scroll + i
                if ridx >= len(state.rows):
                    break
                row = state.rows[ridx]
                is_cur = ridx == state.cursor
                is_sel = row.key in state.selected_keys
                chk = "[*] " if is_sel else ("[ ] " if row.kind in ("desk", "cli") and state.selected_keys else "")
                badge_str = (" [" + ",".join(row.badges) + "]") if row.badges else ""
                age_str = f" {row.age}" if row.age else ""
                avail = left_w - 2 - len(chk) - len(row.prefix) - len(badge_str) - len(age_str)
                lbl = core.trunc(row.label, max(8, avail))
                line = f" {chk}{row.prefix}{lbl}{badge_str}{age_str}"
                if is_cur:
                    attr = curses.A_REVERSE | curses.A_BOLD
                elif is_sel:
                    attr = curses.A_BOLD | curses.color_pair(pairs["cyan"])
                elif row.dim:
                    attr = curses.A_DIM
                elif row.accent:
                    attr = _color_attr(row.accent, pairs) | (curses.A_BOLD if row.kind == "repo" else 0)
                else:
                    attr = 0
                _safe_addnstr(stdscr, body_top + i, 0, line.ljust(left_w), left_w, attr)

        # --- Right Pane: Live Inspector ---
        insp = state.inspector_lines()
        for i, (txt, tag) in enumerate(insp[:body_h]):
            _safe_addnstr(stdscr, body_top + i, right_x + 1, txt, right_w - 2, _color_attr(tag, pairs))

        # --- Bottom Status & Keybind Bar ---
        _safe_addnstr(stdscr, h - 3, 0, "─" * w, w, curses.A_DIM)
        _safe_addnstr(stdscr, h - 2, 0, f" {state.status_msg}", w, curses.color_pair(pairs["cyan"]))
        tab_k = state.current_tab()[0]
        if tab_k == "profiles":
            keys_line = (
                " ↑↓ Nav · n New Profile · e Link/Unlink · y Sync · u Unshare · x Remove · "
                "Tab Sessions · d Doctor · w WebUI · ? Help · q Quit"
            )
        elif tab_k == "bridge":
            keys_line = (
                " ↑↓ Nav · b Assemble RC · f Repair/Reset · N NewProf · P Profiles · Tab View · d Doctor · w WebUI · ? Help · q Quit"
            )
        else:
            keys_line = (
                " ↑↓ Nav · Tab View · N NewProf · Space Sel · m Move · c Copy · l Reloc · "
                "b AssembleRC · g Res · p Reparent · y Sync · ? Help · q Quit"
            )
        _safe_addnstr(stdscr, h - 1, 0, keys_line, w, curses.A_DIM)
        stdscr.refresh()

        ch = stdscr.getch()
        if ch in (ord("q"), ord("Q")):
            return None

        if ch in (curses.KEY_DOWN, ord("j")):
            if state.rows:
                state.cursor = min(len(state.rows) - 1, state.cursor + 1)
        elif ch in (curses.KEY_UP, ord("k")):
            if state.rows:
                state.cursor = max(0, state.cursor - 1)
        elif ch == curses.KEY_NPAGE:
            if state.rows:
                state.cursor = min(len(state.rows) - 1, state.cursor + max(1, body_h - 2))
        elif ch == curses.KEY_PPAGE:
            if state.rows:
                state.cursor = max(0, state.cursor - max(1, body_h - 2))
        elif ch in (curses.KEY_LEFT, curses.KEY_RIGHT, 10, 13, curses.KEY_ENTER):
            cur_r = state.current_row()
            if cur_r and cur_r.kind == "profile_new" and ch in (10, 13, curses.KEY_ENTER):
                ch = ord("N")  # handled below by New Profile flow
            else:
                state.toggle_collapse()
        elif ch == ord("P"):
            for ti, (tk, _, _) in enumerate(state.tabs):
                if tk == "profiles":
                    state.tab_idx = ti
                    state.cursor = 0
                    state.scroll = 0
                    state.rebuild_rows()
                    state.status_msg = "Profiles view: press 'n' New, 'e' Link/Unlink, 'y' Sync, 'x' Remove."
                    break
        elif ch == 9:  # Tab
            state.tab_idx = (state.tab_idx + 1) % len(state.tabs)
            state.cursor = 0
            state.scroll = 0
            state.rebuild_rows()
        elif ch == curses.KEY_BTAB:  # Shift-Tab
            state.tab_idx = (state.tab_idx - 1) % len(state.tabs)
            state.cursor = 0
            state.scroll = 0
            state.rebuild_rows()
        elif ch == 27:  # Esc clears selection or search
            if state.selected_keys:
                state.selected_keys.clear()
                state.status_msg = "Cleared selection."
            elif state.search:
                state.search = ""
                state.rebuild_rows()
                state.status_msg = "Cleared filter."
        elif ch == ord(" "):
            state.toggle_select_current()
            if state.rows and state.cursor < len(state.rows) - 1:
                state.cursor += 1
        elif ch == ord("S"):
            state.select_subtree_current()
        elif ch == ord("/"):
            res = _modal_input(stdscr, "Filter sessions", "Search title, repo, CWD, or ID (empty to clear):", pairs, state.search)
            if res is not None:
                state.search = res
                state.cursor = 0
                state.scroll = 0
                state.rebuild_rows()
                state.status_msg = f"Filter: '{res}'" if res else "Cleared filter."
        elif ch == ord("a"):
            state.show_archived = not state.show_archived
            state.reload()
            state.status_msg = "Showing archived sessions." if state.show_archived else "Hiding archived sessions."
        elif ch == ord("u") and state.current_tab()[0] == "cli":
            state.only_unlinked_cli = not state.only_unlinked_cli
            state.rebuild_rows()
            state.status_msg = "Showing unlinked CLI-only sessions." if state.only_unlinked_cli else "Showing all CLI sessions."
        elif ch == ord("R"):
            state.reload()
            state.status_msg = "Refreshed from disk."
        elif ch == ord("w"):
            return ("ui", None)
        elif ch == ord("?"):
            _modal_info(
                stdscr,
                "claudiply TUI Keybinds",
                [
                    "Navigation",
                    "  ↑/↓ or j/k       Move cursor",
                    "  PgUp / PgDn      Jump one page",
                    "  ←/→ or Enter     Collapse / expand repo or parent subtree",
                    "  Tab / Shift-Tab  Switch between Profiles, Desktop profiles, CLI, and Remote Control",
                    "  /                Filter sessions (keeps parent-child context intact)",
                    "  Space            Toggle select session for batch actions",
                    "  S                Select entire parent + descendants subtree (or whole repo)",
                    "  Esc              Clear selection or active filter",
                    "  a                Toggle archived Desktop sessions",
                    "  u                In CLI tab, toggle unlinked CLI-only filter",
                    "  R                Refresh all profiles and sessions from disk",
                    "",
                    "Actions (always preview plan before applying)",
                    "  m                Move session(s) / subtree to another Desktop or CLI profile",
                    "  c                Copy (clone) session(s) / subtree (remaps internal parent-child IDs)",
                    "  l                Relocate working directory (CWD) of session(s) / subtree",
                    "  i                Import CLI session(s) into a Claude Desktop profile",
                    "  g                Resume Desktop or CLI session in Claude Code CLI",
                    "  b                Assemble session(s) / subtree / listener into Remote Control (`bridge assemble`)",
                    "  p                Reparent a Desktop session under a new parent or detach to root",
                    "  P                Jump straight to the Profiles tab (manage families & links)",
                    "  n / N            Create a new Claude profile (CLI + Desktop or CLI-only, mapped or standalone)",
                    "  e / E            Link a secondary profile onto a base profile (or Unlink -> standalone)",
                    "  x / X            Safely remove a secondary Claude profile (keeps shared base data)",
                    "  f                Repair / restore or reset a broken Remote Control pointer",
                    "  y                Two-way sync two Desktop profiles",
                    "  d                Show `claudiply doctor` health report",
                    "  w                Switch to graphical Web Workbench (`claudiply ui`)",
                    "  q                Quit",
                ],
                pairs,
            )

        # --- Doctor overlay ---
        elif ch == ord("d"):
            checks = core.run_doctor_checks(state.desk_profiles, desk_root=state.desk_root)
            lines = []
            for ck in checks:
                lvl = (ck["level"] or "").upper()
                lines.append(f"[{lvl:<4}] {ck['check']}: {ck['message']}")
                if ck.get("fix"):
                    lines.append(f"       Fix: {ck['fix']}")
            _modal_info(stdscr, "claudiply doctor", lines or ["No checks ran."], pairs)

        # --- Move ('m') / Copy ('c') ---
        elif ch in (ord("m"), ord("c")):
            mode = "move" if ch == ord("m") else "copy"
            tab_kind, _, prof_name = state.current_tab()
            try:
                if tab_kind == "desk" and prof_name:
                    targets = state.get_target_desk_sessions()
                    if not targets:
                        state.status_msg = "Highlight or select at least one Desktop session first."
                        continue
                    # Ask whether to expand children if any selected node has descendants
                    all_s = state.sessions_by_prof.get(prof_name, [])
                    expanded = core.collect_subtree(all_s, [s.session_id for s in targets])
                    if len(expanded) > len(targets):
                        inc = _modal_pick(
                            stdscr,
                            f"{mode.title()} includes child sessions?",
                            [
                                (f"Include all descendants ({len(expanded)} total sessions — preserves tree)", True),
                                (f"Selected session(s) only ({len(targets)} session(s))", False),
                            ],
                            pairs,
                        )
                        if inc is None:
                            continue
                        if inc:
                            targets = expanded

                    dst_opts: List[Tuple[str, Tuple[core.ProfileHandle, str]]] = []
                    for h in state.all_profiles:
                        if h.has_desktop and not (mode == "move" and h.name == prof_name):
                            dst_opts.append((f"{h.label()}  [Desktop]", (h, "desktop")))
                        dst_opts.append((f"{h.label()}  [CLI only]", (h, "cli")))
                    picked_dst = _modal_pick(stdscr, f"{mode.title()} {len(targets)} session(s) to:", dst_opts, pairs)
                    if not picked_dst:
                        continue
                    dst_h, dst_kind = picked_dst

                    if dst_kind == "desktop":
                        assert dst_h.desk is not None
                        plans = [core.build_plan(mode, s, dst_h.desk) for s in targets]
                        id_map = {p.session.session_id: p.new_session_id for p in plans} if (mode == "copy" and len(plans) > 1) else None
                        preview = [
                            f"Action : {mode.upper()} {len(plans)} Desktop session(s)",
                            f"From   : {prof_name} (Desktop)",
                            f"To     : {dst_h.desk.label()} (Desktop)",
                            "",
                        ]
                        for p in plans[:12]:
                            preview.append(f"  • {p.session.title}  ({p.session.session_id[:14]})")
                        if len(plans) > 12:
                            preview.append(f"  … +{len(plans) - 12} more")
                        if id_map:
                            preview.append("")
                            preview.append("Parent-child & peer session IDs will be remapped to the cloned IDs.")
                        if state.dry_run:
                            preview.append("")
                            preview.append("[DRY-RUN] No files will be modified.")
                            _modal_info(stdscr, "Dry-Run Preview", preview, pairs)
                            continue
                        if _modal_confirm(stdscr, f"Confirm {mode}", preview, pairs):
                            for p in plans:
                                core.execute_plan(p, force=False, id_map=id_map)
                            state.selected_keys.clear()
                            state.reload()
                            state.status_msg = f"{'Moved' if mode == 'move' else 'Copied'} {len(plans)} session(s) -> {dst_h.name} Desktop."
                    else:
                        d2c_plans = [core.build_desk_to_cli_plan(mode, s, dst_h) for s in targets]
                        preview = [
                            f"Action : {mode.upper()} {len(d2c_plans)} Desktop session(s) -> CLI",
                            f"To     : {dst_h.label()} (CLI projects/)",
                            "",
                        ] + [f"  • {p.session.title} ({p.new_cli_session_id[:8]})" for p in d2c_plans[:12]]
                        if state.dry_run:
                            _modal_info(stdscr, "Dry-Run Preview", preview + ["", "[DRY-RUN]"], pairs)
                            continue
                        if _modal_confirm(stdscr, f"Confirm {mode} -> CLI", preview, pairs):
                            for p in d2c_plans:
                                core.execute_desk_to_cli_plan(p, force=False)
                            state.selected_keys.clear()
                            state.reload()
                            state.status_msg = f"{'Moved' if mode == 'move' else 'Copied'} {len(d2c_plans)} session(s) -> {dst_h.name} CLI."

                elif tab_kind == "cli":
                    c_targets = state.get_target_cli_sessions()
                    if not c_targets:
                        state.status_msg = "Highlight or select at least one CLI session first."
                        continue
                    dst_opts2: List[Tuple[str, Tuple[core.ProfileHandle, str]]] = []
                    for h in state.all_profiles:
                        if h.has_desktop:
                            dst_opts2.append((f"{h.label()}  [Desktop]", (h, "desktop")))
                        dst_opts2.append((f"{h.label()}  [CLI]", (h, "cli")))
                    picked_dst2 = _modal_pick(stdscr, f"{mode.title()} {len(c_targets)} CLI session(s) to:", dst_opts2, pairs)
                    if not picked_dst2:
                        continue
                    dst_h, dst_kind = picked_dst2
                    src_h = next((h for h in state.all_profiles if h.name == c_targets[0].profile_name), state.all_profiles[0])
                    if dst_kind == "desktop":
                        assert dst_h.desk is not None
                        c2d = [core.build_cli_to_desk_plan(mode, s, src_h, dst_h.desk) for s in c_targets]
                        preview = [
                            f"Action : {mode.upper()} {len(c2d)} CLI session(s) -> Desktop",
                            f"To     : {dst_h.desk.label()}",
                            "",
                        ] + [f"  • {p.session.title} ({p.new_cli_session_id[:8]})" for p in c2d[:12]]
                        if state.dry_run:
                            _modal_info(stdscr, "Dry-Run Preview", preview + ["", "[DRY-RUN]"], pairs)
                            continue
                        if _modal_confirm(stdscr, f"Confirm CLI -> Desktop ({mode})", preview, pairs):
                            for p in c2d:
                                core.execute_cli_to_desk_plan(p, force=False)
                            state.selected_keys.clear()
                            state.reload()
                            state.status_msg = f"{'Moved' if mode == 'move' else 'Copied'} {len(c2d)} CLI session(s) -> {dst_h.name} Desktop."
                    else:
                        c2c = [core.build_cli_to_cli_plan(mode, s, src_h, dst_h) for s in c_targets]
                        preview = [
                            f"Action : {mode.upper()} {len(c2c)} CLI session(s) -> CLI",
                            f"To     : {dst_h.label()}",
                            "",
                        ] + [f"  • {p.session.title} ({p.new_cli_session_id[:8]})" for p in c2c[:12]]
                        if state.dry_run:
                            _modal_info(stdscr, "Dry-Run Preview", preview + ["", "[DRY-RUN]"], pairs)
                            continue
                        if _modal_confirm(stdscr, f"Confirm CLI -> CLI ({mode})", preview, pairs):
                            for p in c2c:
                                core.execute_cli_to_cli_plan(p, force=False)
                            state.selected_keys.clear()
                            state.reload()
                            state.status_msg = f"{'Moved' if mode == 'move' else 'Copied'} {len(c2c)} CLI session(s) -> {dst_h.name} CLI."
            except SystemExit as exc:
                _modal_info(stdscr, "Action Blocked", str(exc).splitlines(), pairs)
            except Exception as exc:
                _modal_info(stdscr, "Error", [str(exc)], pairs)

        # --- Import CLI -> Desktop ('i') ---
        elif ch == ord("i"):
            if state.current_tab()[0] != "cli":
                state.status_msg = "Switch to the CLI tab (Tab) to import CLI sessions into Desktop."
                continue
            c_targets = state.get_target_cli_sessions()
            if not c_targets:
                continue
            desk_opts = [(p.label(), p) for p in state.desk_profiles if p.account_uuid]
            dst_desk = _modal_pick(stdscr, f"Import {len(c_targets)} CLI session(s) into Desktop profile:", desk_opts, pairs)
            if not dst_desk:
                continue
            src_h = next((h for h in state.all_profiles if h.name == c_targets[0].profile_name), state.all_profiles[0])
            try:
                c2d = [core.build_cli_to_desk_plan("link", s, src_h, dst_desk) for s in c_targets]
                preview = [f"Import {len(c2d)} CLI session(s) -> {dst_desk.label()}", ""] + [
                    f"  • {p.session.title} ({'link in place' if p.shared_projects_dir else 'copy transcript'})"
                    for p in c2d[:12]
                ]
                if state.dry_run:
                    _modal_info(stdscr, "Dry-Run Preview", preview + ["", "[DRY-RUN]"], pairs)
                    continue
                if _modal_confirm(stdscr, "Confirm Import CLI -> Desktop", preview, pairs):
                    for p in c2d:
                        core.execute_cli_to_desk_plan(p, force=False)
                    state.selected_keys.clear()
                    state.reload()
                    state.status_msg = f"Imported {len(c2d)} CLI session(s) into {dst_desk.name} Desktop."
            except SystemExit as exc:
                _modal_info(stdscr, "Import Blocked", str(exc).splitlines(), pairs)

        # --- Relocate CWD ('l') ---
        elif ch == ord("l"):
            tab_kind, _, prof_name = state.current_tab()
            try:
                desk_t = state.get_target_desk_sessions() if tab_kind == "desk" else []
                cli_t = state.get_target_cli_sessions() if tab_kind == "cli" else []
                if not desk_t and not cli_t:
                    state.status_msg = "Highlight or select a session to relocate its working directory."
                    continue
                if desk_t and prof_name:
                    all_s = state.sessions_by_prof.get(prof_name, [])
                    expanded = core.collect_subtree(all_s, [s.session_id for s in desk_t])
                    if len(expanded) > len(desk_t):
                        inc = _modal_pick(
                            stdscr,
                            "Relocate child sessions too?",
                            [
                                (f"Relocate entire subtree ({len(expanded)} sessions)", True),
                                (f"Selected session(s) only ({len(desk_t)} session(s))", False),
                            ],
                            pairs,
                        )
                        if inc is None:
                            continue
                        if inc:
                            desk_t = expanded
                cur_cwd = desk_t[0].cwd if desk_t else cli_t[0].cwd
                new_raw = _modal_input(stdscr, "Relocate Working Directory", "New directory path:", pairs, cur_cwd)
                if not new_raw:
                    continue
                new_path = Path(os.path.normpath(os.path.abspath(os.path.expanduser(new_raw))))
                if not new_path.is_dir():
                    _modal_info(stdscr, "Directory Not Found", [f"Does not exist: {new_path}"], pairs)
                    continue
                new_cwd = str(new_path)
                r_plans: List[core.RelocatePlan] = []
                if desk_t and prof_name:
                    src_h = next((h for h in state.all_profiles if h.name == prof_name), state.all_profiles[0])
                    for ds in desk_t:
                        r_plans.append(core.build_relocate_plan(new_cwd, src_h, state.desk_profiles, desk_session=ds))
                else:
                    for cs in cli_t:
                        src_h = next((h for h in state.all_profiles if h.name == cs.profile_name), state.all_profiles[0])
                        r_plans.append(core.build_relocate_plan(new_cwd, src_h, state.desk_profiles, cli_session=cs))
                preview = [f"Relocate {len(r_plans)} session(s) -> {core.short_path(new_cwd)}", ""] + [
                    f"  • {rp.title}  ({core.short_path(rp.old_cwd)} -> {rp.new_slug})" for rp in r_plans[:12]
                ]
                if state.dry_run:
                    _modal_info(stdscr, "Dry-Run Preview", preview + ["", "[DRY-RUN]"], pairs)
                    continue
                if _modal_confirm(stdscr, "Confirm Relocate CWD", preview, pairs):
                    for rp in r_plans:
                        core.execute_relocate_plan(rp, force=False)
                    state.selected_keys.clear()
                    state.reload()
                    state.status_msg = f"Relocated {len(r_plans)} session(s) -> {core.short_path(new_cwd)}."
            except SystemExit as exc:
                _modal_info(stdscr, "Relocate Blocked", str(exc).splitlines(), pairs)

        # --- Reparent / Detach ('p') ---
        elif ch == ord("p"):
            tab_kind, _, prof_name = state.current_tab()
            r = state.current_row()
            if tab_kind != "desk" or not prof_name or not r or r.kind != "desk":
                state.status_msg = "Highlight a Desktop session to reparent or detach."
                continue
            child: core.DeskSession = r.payload
            all_s = state.sessions_by_prof.get(prof_name, [])
            graph = state.graphs_by_prof[prof_name]
            opts_s: List[Tuple[str, Tuple[str, Optional[str]]]] = [("(Detach -> make standalone root)", ("detach", None))]
            for cand in all_s:
                if cand.session_id == child.session_id or core.is_descendant(graph, child.session_id, cand.session_id):
                    continue
                opts_s.append((f"{cand.title}  ({cand.repo_name}, {cand.session_id.removeprefix('local_')[:8]})", ("parent", cand.session_id)))
            res_p = _modal_pick(stdscr, f"Reparent '{child.title[:32]}' under:", opts_s, pairs)
            if not res_p:
                continue
            act_k, new_pid = res_p
            preview = [
                f"Child      : {child.title} ({child.session_id})",
                f"New Parent : {'(standalone root)' if act_k == 'detach' else new_pid}",
            ]
            if state.dry_run:
                _modal_info(stdscr, "Dry-Run Preview", preview + ["", "[DRY-RUN]"], pairs)
                continue
            if _modal_confirm(stdscr, "Confirm Reparent", preview, pairs):
                core.execute_reparent(child, new_pid, kind="spawned")
                state.reload()
                state.status_msg = "Detached session into root." if act_k == "detach" else "Updated parent-child linkage."

        # --- Resume in CLI ('g') ---
        elif ch == ord("g"):
            r = state.current_row()
            if not r or r.kind not in ("desk", "cli"):
                state.status_msg = "Highlight a Desktop or CLI session to resume."
                continue
            if r.kind == "desk":
                ds_r: core.DeskSession = r.payload
                cli_sid, cwd, prof_n = ds_r.cli_session_id, ds_r.cwd, ds_r.profile.name
            else:
                cs_r: core.CliSession = r.payload
                cli_sid, cwd, prof_n = cs_r.cli_session_id, cs_r.cwd, cs_r.profile_name
            if not cli_sid:
                state.status_msg = "Session has no local CLI transcript ID."
                continue
            target_h = next((h for h in state.all_profiles if h.name == prof_n), state.all_profiles[0])
            cmd_str, argv, env_ov = core._format_cli_resume_command(cli_sid, cwd, target_h, core.detect_os_name())
            choice = _modal_pick(
                stdscr,
                f"Resume {cli_sid[:8]} as {target_h.name}",
                [
                    ("Launch Claude Code CLI right here (replaces TUI)", "exec"),
                    ("Show copy-paste command", "show"),
                ],
                pairs,
            )
            if choice == "show":
                _modal_info(stdscr, "CLI Resume Command", [cmd_str], pairs)
            elif choice == "exec":
                if not cwd or not Path(cwd).is_dir():
                    _modal_info(stdscr, "Cannot Launch", [f"Directory does not exist: {cwd or '(unknown)'}"], pairs)
                else:
                    return ("exec", (cwd, argv, env_ov))

        # --- Sync ('y') ---
        elif ch == ord("y"):
            signed = [p for p in state.desk_profiles if p.account_uuid]
            if len(signed) < 2:
                state.status_msg = "Need at least 2 signed-in Desktop profiles to sync."
                continue
            p_a = _modal_pick(stdscr, "Sync Desktop Profile A:", [(p.label(), p) for p in signed], pairs)
            if not p_a:
                continue
            p_b = _modal_pick(stdscr, f"Sync '{p_a.name}' with Profile B:", [(p.label(), p) for p in signed if p.name != p_a.name], pairs)
            if not p_b:
                continue
            if _modal_confirm(stdscr, "Confirm Two-Way Sync", [f"Two-way sync Desktop sessions between {p_a.name} and {p_b.name}?"], pairs):
                try:
                    a2b, b2a, _ = core._sync_sessions_once(p_a, p_b, dry_run=state.dry_run)
                    state.reload()
                    state.status_msg = f"Synced {p_a.name} <-> {p_b.name} ({len(a2b)} / {len(b2a)} updated)."
                except Exception as exc:
                    _modal_info(stdscr, "Sync Error", [str(exc)], pairs)

        # --- Assemble Remote Control Server Fleet ('b') ---
        elif ch == ord("b"):
            tab_k, _, prof_name = state.current_tab()
            r = state.current_row()
            sess_ids: List[str] = []
            from_p: Optional[str] = prof_name
            cli_only = False
            cwd_hint: Optional[str] = None
            reconstruct = False
            if tab_k == "desk" and prof_name:
                sel_d = [
                    s for s in state.sessions_by_prof.get(prof_name, [])
                    if f"desk:{prof_name}:{s.session_id}" in state.selected_keys
                ]
                if not sel_d and r and r.kind == "desk":
                    sel_d = [r.payload]
                sess_ids = [s.session_id for s in sel_d if s.cli_session_id]
                if sel_d:
                    cwd_hint = sel_d[0].cwd
            elif tab_k == "cli":
                sel_c = [
                    c for c in state.cli_sessions
                    if f"cli:{c.profile_name}:{c.cli_session_id}" in state.selected_keys
                ]
                if not sel_c and r and r.kind == "cli":
                    sel_c = [r.payload]
                sess_ids = [c.cli_session_id for c in sel_c]
                cli_only = True
                if sel_c:
                    from_p = sel_c[0].profile_name
                    cwd_hint = sel_c[0].cwd
            elif tab_k == "bridge":
                reconstruct = True
                if r and r.kind == "bridge":
                    ptr_b = r.payload.get("pointer")
                    brk_b = r.payload.get("broken")
                    cwd_hint = (ptr_b.cwd if ptr_b else (brk_b.inferred_cwd if brk_b else None)) or None
                    from_p = (ptr_b.primary_profile if ptr_b else (brk_b.primary_profile if brk_b else None)) or None

            if not sess_ids and not reconstruct:
                state.status_msg = "Highlight/select session(s) (or switch to RC tab) and press 'b' to assemble Remote Control."
                continue

            as_opts = [(f"Host under '{h.name}' ({h.email or h.cli_dir})", h.name) for h in state.all_profiles]
            as_prof = _modal_pick(stdscr, "Assemble Remote Control — Target Profile:", as_opts, pairs)
            if not as_prof:
                continue
            mode_opts: List[Tuple[str, Tuple[bool, str]]] = [
                ("Show copy-paste commands / script", (False, "commands")),
                ("Show commands + persistent spawn=worktree listener", (True, "commands")),
            ]
            if core.detect_os_name() != "windows" and shutil.which("tmux"):
                mode_opts.append(("Launch detached tmux fleet (claudiply-rc)", (False, "tmux")))
                mode_opts.append(("Launch tmux fleet + persistent spawn=worktree listener", (True, "tmux")))
            mode_opts.append(("Launch as Claude background agents (`claude --bg`)", (False, "bg")))
            if len(sess_ids) == 1 and not reconstruct:
                mode_opts.append(("Launch right here in this terminal (--exec)", (False, "exec")))
            picked_m = _modal_pick(stdscr, "How to host assembled Remote Control fleet?", mode_opts, pairs)
            if not picked_m:
                continue
            with_lst, lmode = picked_m
            try:
                plan = core.build_assemble_plan(
                    desk_profiles=state.desk_profiles,
                    session_queries=sess_ids,
                    from_profile=from_p,
                    as_profile=as_prof,
                    cli_only_search=cli_only,
                    with_children=(tab_k == "desk"),
                    reconstruct=reconstruct,
                    reattach=reconstruct,
                    with_listener=with_lst,
                    listener_dir=cwd_hint,
                    launch_mode=lmode,
                )
            except SystemExit as exc:
                _modal_info(stdscr, "Assemble Blocked", str(exc).splitlines(), pairs)
                continue

            preview = [f"Mode: {plan.launch_mode} · {len(plan.units)} unit(s)"]
            for u in plan.units[:8]:
                preview.append(f"  [{u.kind}] {u.title} ({u.target_profile})")
            preview.extend(f"WARN: {w}" for w in plan.warnings[:4])
            if state.dry_run or lmode == "commands":
                _modal_info(stdscr, "Assembled Remote Control Plan", preview + [""] + plan.script_text.splitlines(), pairs)
                continue
            if lmode == "exec" and len(plan.units) == 1:
                u0 = plan.units[0]
                if not u0.cwd or not Path(u0.cwd).is_dir():
                    _modal_info(stdscr, "Cannot Launch", [f"Directory does not exist: {u0.cwd or '(unknown)'}"], pairs)
                elif _modal_confirm(stdscr, "Launch Remote Control Session?", preview, pairs):
                    if u0.needs_transfer or plan.reconstruct_plans:
                        prep_plan = core.AssemblePlan(**{**plan.__dict__, "launch_mode": "commands"})
                        core.execute_assemble_plan(prep_plan, force=False)
                    return ("exec", (u0.cwd, u0.argv, u0.env))
            elif _modal_confirm(stdscr, "Confirm Assemble Remote Control Fleet", preview, pairs):
                try:
                    res = core.execute_assemble_plan(plan, force=False)
                    state.reload()
                    state.status_msg = " · ".join(res.get("notes") or []) or "Assembled Remote Control fleet."
                except SystemExit as exc:
                    _modal_info(stdscr, "Assemble Error", str(exc).splitlines(), pairs)

        # --- Repair / Reset Remote Control ('f') ---
        elif ch == ord("f"):
            if state.current_tab()[0] != "bridge":
                state.status_msg = "Switch to the RC tab (Tab) to repair or reset Remote Control pointers."
                continue
            r = state.current_row()
            if not r or r.kind != "bridge":
                continue
            ptr_f: Optional[core.BridgePointer] = r.payload["pointer"]
            brk_f: Optional[core.BrokenBridgeItem] = r.payload["broken"]
            tgt = (ptr_f.session_id or ptr_f.slug) if ptr_f else (brk_f.slug if brk_f else "")
            act_rc = _modal_pick(
                stdscr,
                f"Remote Control action for {r.label}",
                [
                    ("Repair / restore pointer (recover .bak, clear stale PID, refresh >4h cutoff)", "repair"),
                    ("Reset expired pointer (archive to .bak & clear for fresh server)", "reset"),
                ],
                pairs,
            )
            if not act_rc:
                continue
            if _modal_confirm(stdscr, f"Confirm Remote Control {act_rc}", [f"Target: {r.label}", f"Action: {act_rc}"], pairs):
                import argparse
                import contextlib
                import io
                ns = argparse.Namespace(
                    target=tgt, profile=None, dir=None, session_id=None, env_id=None,
                    update_account=True, all_broken=False, reset=(act_rc == "reset"),
                    rescue_to_desktop=None, reattach=False, tmux=None, exec=False,
                    dry_run=state.dry_run, yes=True, force=False, json=False,
                )
                buf = io.StringIO()
                try:
                    with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
                        core.cmd_bridge_repair(ns, desk_profiles=state.desk_profiles)
                    state.reload()
                    state.status_msg = f"Completed Remote Control {act_rc} for {r.label}."
                except SystemExit as exc:
                    _modal_info(stdscr, "Repair Notice", str(exc).splitlines(), pairs)

        # --- Create New Profile ('n' or 'N' from any tab) ---
        if ch in (ord("n"), ord("N")):
            import argparse
            import contextlib
            import io

            new_name = _modal_input(stdscr, "Create New Claude Profile", "New profile name (e.g. work2, personal):", pairs)
            if not new_name:
                continue
            cur_r = state.current_row()
            cur_prof = cur_r.payload["handle"].name if (cur_r and cur_r.kind == "profile") else None
            ordered_handles = sorted(state.all_profiles, key=lambda h: (0 if h.name == cur_prof else 1, h.name))
            base_opts: List[Tuple[str, Optional[str]]] = [
                (f"Map onto '{h.name}' ({h.email or h.cli_dir})", h.name)
                for h in ordered_handles
            ]
            base_opts.append(("Standalone (completely isolated — no shared links)", "__standalone__"))
            picked_base = _modal_pick(stdscr, f"Config & projects mapping for '{new_name}':", base_opts, pairs)
            if not picked_base:
                continue
            standalone = picked_base == "__standalone__"
            kind_pick = _modal_pick(
                stdscr,
                f"Profile type for '{new_name}':",
                [
                    ("CLI + Claude Desktop (recommended)", False),
                    ("Claude Code CLI only (skip Desktop)", True),
                ],
                pairs,
            )
            if kind_pick is None:
                continue
            ns = argparse.Namespace(
                name=new_name,
                base_profile=None if standalone else picked_base,
                standalone=standalone,
                desk=(not kind_pick),
                cli_only=bool(kind_pick),
                desk_base=None,
                no_desk_config=False,
                bin_dir=None,
                no_bin=False,
                os_override=None,
                desk_root=state.desk_root,
                dry_run=True,
                yes=True,
                force=False,
            )
            buf = io.StringIO()
            try:
                with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
                    core.cmd_new_profile(ns, state.desk_profiles)
            except SystemExit as exc:
                _modal_info(stdscr, "Create Profile Blocked", str(exc).splitlines(), pairs)
                continue
            preview = [re.sub(r"\x1b\[[0-9;]*m", "", ln) for ln in buf.getvalue().splitlines() if ln.strip()]
            if state.dry_run:
                _modal_info(stdscr, "Dry-Run Preview", preview, pairs)
                continue
            if _modal_confirm(stdscr, f"Confirm Create Profile '{new_name}'", preview, pairs):
                ns.dry_run = False
                buf2 = io.StringIO()
                try:
                    with contextlib.redirect_stdout(buf2), contextlib.redirect_stderr(buf2):
                        core.cmd_new_profile(ns, state.desk_profiles)
                    state.reload()
                    state.status_msg = f"Created profile '{new_name}'."
                except SystemExit as exc:
                    _modal_info(stdscr, "Create Profile Error", str(exc).splitlines(), pairs)

        # --- Link / Unlink Secondary Profile ('e' on Profiles tab or 'E' anywhere) ---
        elif ch == ord("E") or (ch == ord("e") and state.current_tab()[0] == "profiles"):
            import argparse
            import contextlib
            import io

            linkable = [h for h in state.all_profiles if h.name != "default"]
            if not linkable:
                state.status_msg = "Create a secondary profile first — 'default' is always the root base."
                continue
            cur_r = state.current_row()
            if cur_r and cur_r.kind == "profile" and cur_r.payload["handle"].name != "default":
                tgt_prof = cur_r.payload["handle"].name
            else:
                tgt_prof = _modal_pick(stdscr, "Link or unlink which secondary profile?", [(h.label(), h.name) for h in linkable], pairs)
            if not tgt_prof:
                continue
            base_choices: List[Tuple[str, str]] = [
                (f"Link onto '{h.name}' ({h.email or h.cli_dir})", h.name)
                for h in state.all_profiles if h.name != tgt_prof
            ]
            base_choices.append(("Unlink -> make standalone (copy current files locally)", "__unlink_copy__"))
            base_choices.append(("Unlink -> make standalone (clean empty folders)", "__unlink_empty__"))
            picked_tgt = _modal_pick(stdscr, f"Target linkage for '{tgt_prof}':", base_choices, pairs)
            if not picked_tgt:
                continue
            is_unlink = picked_tgt.startswith("__unlink_")
            ns = argparse.Namespace(
                profile=tgt_prof,
                base_profile=None if is_unlink else picked_tgt,
                unlink=is_unlink,
                copy_data=(picked_tgt == "__unlink_copy__"),
                bin_dir=None,
                no_bin=False,
                os_override=None,
                dry_run=True,
                yes=True,
                force=True,
            )
            buf = io.StringIO()
            try:
                with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
                    core.cmd_link_profile(ns, state.desk_profiles)
            except SystemExit as exc:
                _modal_info(stdscr, "Link Profile Blocked", str(exc).splitlines(), pairs)
                continue
            preview = [re.sub(r"\x1b\[[0-9;]*m", "", ln) for ln in buf.getvalue().splitlines() if ln.strip()]
            if state.dry_run:
                _modal_info(stdscr, "Dry-Run Preview", preview, pairs)
                continue
            if _modal_confirm(stdscr, f"Confirm {'Unlink' if is_unlink else 'Link'} Profile '{tgt_prof}'", preview, pairs):
                ns.dry_run = False
                buf2 = io.StringIO()
                try:
                    with contextlib.redirect_stdout(buf2), contextlib.redirect_stderr(buf2):
                        core.cmd_link_profile(ns, state.desk_profiles)
                    state.reload()
                    state.status_msg = f"Updated linkage for profile '{tgt_prof}'."
                except SystemExit as exc:
                    _modal_info(stdscr, "Link Profile Error", str(exc).splitlines(), pairs)

        # --- Unshare symlinked Desktop session directory ('u' on Profiles tab) ---
        elif ch == ord("u") and state.current_tab()[0] == "profiles":
            import argparse
            import contextlib
            import io

            linked = [p for p in state.desk_profiles if p.sessions_dir and core.is_dir_link(p.sessions_dir)]
            if not linked:
                state.status_msg = "No Desktop profiles have a symlinked session folder (all good!)."
                continue
            target_p = linked[0] if len(linked) == 1 else _modal_pick(stdscr, "Unshare which Desktop profile?", [(p.label(), p) for p in linked], pairs)
            if not target_p:
                continue
            if _modal_confirm(stdscr, f"Confirm Unshare '{target_p.name}'", [f"Convert symlinked Desktop sessions dir for '{target_p.name}' to a real directory (copying sessions)?"], pairs):
                ns = argparse.Namespace(profile=target_p.name, copy_sessions=True, dry_run=state.dry_run, yes=True, force=False)
                buf = io.StringIO()
                try:
                    with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
                        core.cmd_unshare(ns, state.desk_profiles)
                    state.reload()
                    state.status_msg = f"Converted '{target_p.name}' sessions folder to a real directory."
                except SystemExit as exc:
                    _modal_info(stdscr, "Unshare Error", str(exc).splitlines(), pairs)

        # --- Remove Secondary Profile ('X', or 'x' on Profiles tab) ---
        elif ch == ord("X") or (ch == ord("x") and state.current_tab()[0] == "profiles"):
            import argparse
            import contextlib
            import io

            removable = [h for h in state.all_profiles if h.name != "default"]
            if not removable:
                state.status_msg = "No removable secondary profiles found ('default' cannot be removed)."
                continue
            rm_prof = _modal_pick(
                stdscr,
                "Remove which secondary profile?",
                [(h.label(), h.name) for h in removable],
                pairs,
            )
            if not rm_prof:
                continue
            scope = _modal_pick(
                stdscr,
                f"Remove scope for '{rm_prof}' (shared base data is never touched):",
                [
                    ("CLI + Desktop directories and launchers", "all"),
                    ("CLI directory and CLI launcher only", "cli-only"),
                    ("Desktop directory and Desktop launcher only", "desk-only"),
                    ("Launcher scripts only (keep directories)", "keep-data"),
                ],
                pairs,
            )
            if not scope:
                continue
            ns = argparse.Namespace(
                name=rm_prof,
                cli_only=(scope == "cli-only"),
                desk_only=(scope == "desk-only"),
                keep_data=(scope == "keep-data"),
                bin_dir=None,
                os_override=None,
                desk_root=state.desk_root,
                dry_run=True,
                yes=True,
                force=False,
            )
            buf = io.StringIO()
            try:
                with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
                    core.cmd_remove_profile(ns, state.desk_profiles)
            except SystemExit as exc:
                _modal_info(stdscr, "Remove Profile Blocked", str(exc).splitlines(), pairs)
                continue
            preview = [re.sub(r"\x1b\[[0-9;]*m", "", ln) for ln in buf.getvalue().splitlines() if ln.strip()]
            if state.dry_run:
                _modal_info(stdscr, "Dry-Run Preview", preview, pairs)
                continue
            if _modal_confirm(stdscr, f"Confirm Remove Profile '{rm_prof}'", preview, pairs):
                ns.dry_run = False
                buf2 = io.StringIO()
                try:
                    with contextlib.redirect_stdout(buf2), contextlib.redirect_stderr(buf2):
                        core.cmd_remove_profile(ns, state.desk_profiles)
                    state.reload()
                    state.status_msg = f"Removed profile '{rm_prof}'."
                except SystemExit as exc:
                    _modal_info(stdscr, "Remove Profile Error", str(exc).splitlines(), pairs)


def run_tui(
    profiles: Sequence[core.DeskProfile],
    desk_root: Optional[Path] = None,
    dry_run: bool = False,
) -> int:
    if curses is None:
        print(core.ST.yellow("Full-screen curses TUI is not available in this Python environment (e.g. Windows without windows-curses)."))
        print(core.ST.dim("Tip: run 'claudiply ui' for the cross-platform graphical Web Workbench, or 'claudiply' for the numbered menu."))
        return core.run_wizard(profiles, dry_run=dry_run, desk_root=desk_root)

    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        raise SystemExit("error: 'claudiply tui' requires an interactive terminal (TTY).")

    state = TuiState(desk_root=desk_root, dry_run=dry_run)
    handoff = curses.wrapper(_tui_main_loop, state)

    if handoff is None:
        return 0
    kind, data = handoff
    if kind == "exec":
        cwd, argv, env_ov = data
        claude_bin = shutil.which("claude")
        if not claude_bin:
            raise SystemExit("error: 'claude' executable not found on PATH.")
        env = {**os.environ, **env_ov}
        return core.exec_replace(claude_bin, argv, env, cwd)
    if kind == "ui":
        mod = core._import_sibling_module("ui_server")
        return int(mod.run_ui_server(desk_root=desk_root, host="127.0.0.1", port=0, open_browser=True))
    return 0
