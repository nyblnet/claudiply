"""Disposable isolated sandbox seeder for `claudiply --demo` / `claudiply ui --demo`.

Populates a rich, realistic temporary workspace (shared config family, isolated
profiles, CLI-only and unsigned Desktop profiles, multi-level parent-child
session trees, peer links, orphan session, unlinked CLI transcripts, and
healthy/corrupt/recoverable Remote Control pointers) without ever touching the
user's real `~/.claude` or Claude Desktop data.
"""

from __future__ import annotations

import atexit
import contextlib
import json
import os
import re
import shutil
import tempfile
import time
from pathlib import Path
from typing import Any, Dict, Iterator, Optional, Tuple

if __package__:
    from . import cli as core
else:
    import cli as core  # type: ignore


def _seed_demo_workspace(root: Path, os_name: str) -> Tuple[Path, Path]:
    """Populate `root` as a self-contained HOME + Desktop root and return (desk_root, bin_dir)."""
    if os_name == "macos":
        desk_root = root / "Library" / "Application Support"
    elif os_name == "windows":
        desk_root = root / "AppData" / "Roaming"
    else:
        desk_root = root / ".config"

    desk_root.mkdir(parents=True, exist_ok=True)
    bin_dir = root / "bin"
    bin_dir.mkdir(parents=True, exist_ok=True)

    # Put a harmless dummy `claude` stub on sandbox PATH so doctor is green & launches never affect real tools
    fake_claude = bin_dir / "claude"
    fake_claude.write_text("#!/bin/sh\necho 'claudiply demo stub'\nexit 0\n", encoding="utf-8")
    try:
        fake_claude.chmod(0o755)
    except OSError:
        pass
    if os_name == "windows" or os.name == "nt":
        (bin_dir / "claude.cmd").write_text("@echo off\r\necho claudiply demo stub\r\nexit /b 0\r\n", encoding="utf-8")

    def _seed_cli(name: str) -> Path:
        cdir = root / (".claude" if name == "default" else f".claude-{name}")
        for sub in ("projects", "plugins", "skills"):
            (cdir / sub).mkdir(parents=True, exist_ok=True)
        (cdir / "CLAUDE.md").write_text("# Workspace Guidelines\n\nFollow repository conventions.\n", encoding="utf-8")
        (cdir / "settings.json").write_text('{"theme":"dark","alwaysThinkingEnabled":true}\n', encoding="utf-8")
        (cdir / "history.jsonl").write_text('{"display":"audit oauth2 token rotation"}\n', encoding="utf-8")
        return cdir

    def _seed_desk(
        name: str,
        acc: str,
        org: str,
        email: str,
        cli_dir: Path,
        real_base: Path,
        badge_color: str,
    ) -> Path:
        dname = "Claude" if name == "default" else f"Claude-{core.title_case_hyphenated(name)}"
        dd = desk_root / dname
        sdir = dd / "claude-code-sessions" / acc / org
        sdir.mkdir(parents=True, exist_ok=True)
        (dd / "config.json").write_text(json.dumps({"lastKnownAccountUuid": acc}), encoding="utf-8")
        (dd / "claude_desktop_config.json").write_text(json.dumps({"preferences": {"sidebarMode": "code"}}), encoding="utf-8")
        core.save_profile_badge_color(dd, badge_color)

        cj = (root / ".claude.json") if name == "default" else (cli_dir / ".claude.json")
        cj.parent.mkdir(parents=True, exist_ok=True)
        cj.write_text(
            json.dumps({
                "remoteControlMachineId": "44444444-4444-4444-4444-444444444444",
                "oauthAccount": {
                    "accountUuid": acc,
                    "organizationUuid": org,
                    "emailAddress": email,
                },
            }),
            encoding="utf-8",
        )
        if name != "default":
            for lp, content, exe in core._launcher_scripts_for_profile(
                os_name, name, cli_dir, dd, True, bin_dir, desk_cli_dir=real_base
            ):
                lp.parent.mkdir(parents=True, exist_ok=True)
                lp.write_text(content, encoding="utf-8")
                if exe:
                    try:
                        lp.chmod(0o755)
                    except OSError:
                        pass
        return sdir

    # 1. Shared Config Family: default (base owner) + work + work2
    base_cli = _seed_cli("default")
    work_cli = root / ".claude-work"
    work2_cli = root / ".claude-work2"
    for cdir in (work_cli, work2_cli):
        cdir.mkdir(parents=True, exist_ok=True)
        for item, kind in core.SHARED_CLI_ITEMS:
            core._create_platform_link(base_cli / item, cdir / item, kind, os_name)

    # 2. Standalone Desktop (`personal`), CLI-only (`sandbox`), and Unsigned Desktop (`staging`)
    pers_cli = _seed_cli("personal")
    sb_cli = _seed_cli("sandbox")
    (sb_cli / ".claude.json").write_text(
        json.dumps({
            "oauthAccount": {
                "accountUuid": "55555555-5555-5555-5555-555555555555",
                "organizationUuid": "eeeeeeee-eeee-eeee-eeee-eeeeeeeeeeee",
                "emailAddress": "sandbox@example.com",
            }
        }),
        encoding="utf-8",
    )
    for lp, content, exe in core._launcher_scripts_for_profile(
        os_name, "sandbox", sb_cli, desk_root / "Claude-Sandbox", False, bin_dir, desk_cli_dir=sb_cli
    ):
        lp.parent.mkdir(parents=True, exist_ok=True)
        lp.write_text(content, encoding="utf-8")
        if exe:
            try:
                lp.chmod(0o755)
            except OSError:
                pass

    acc_def = "11111111-1111-1111-1111-111111111111"
    acc_wrk = "22222222-2222-2222-2222-222222222222"
    acc_wk2 = "33333333-3333-3333-3333-333333333333"
    acc_per = "44444444-4444-4444-4444-444444444444"
    org_shared = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
    org_pers = "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"

    s_def = _seed_desk("default", acc_def, org_shared, "alex@example.com", base_cli, base_cli, "terracotta")
    s_wrk = _seed_desk("work", acc_wrk, org_shared, "work@example.com", work_cli, base_cli, "cyan")
    s_wk2 = _seed_desk("work2", acc_wk2, org_shared, "work-alt@example.com", work2_cli, base_cli, "rose")
    s_per = _seed_desk("personal", acc_per, org_pers, "personal@example.com", pers_cli, pers_cli, "violet")

    # Pre-install a real clickable OS App Icon for `work` inside the sandbox
    core.install_profile_app_icon(
        "work",
        os_name,
        desk_root / "Claude-Work",
        base_cli,
        bin_dir,
        color="cyan",
        app_dir=core.default_app_icon_dir(os_name),
    )

    # Unsigned brand-new Desktop profile (`staging`) to showcase the 2-step activation flow
    stg_cli = root / ".claude-staging"
    stg_cli.mkdir(parents=True, exist_ok=True)
    stg_desk = desk_root / "Claude-Staging"
    stg_desk.mkdir(parents=True, exist_ok=True)
    core.save_profile_badge_color(stg_desk, "amber")

    # 3. Realistic repositories
    repos: Dict[str, Tuple[Path, str]] = {}
    for rname in ("api-gateway", "design-system", "ml-pipeline", "mobile-sdk"):
        rd = root / "repos" / rname
        rd.mkdir(parents=True, exist_ok=True)
        repos[rname] = (rd, re.sub(r"[^A-Za-z0-9-]", "-", str(rd)))

    now_ms = int(time.time() * 1000)

    def _write_session(
        sdir: Path,
        proj: Path,
        rkey: str,
        sid: str,
        cid: str,
        title: str,
        mins_ago: int,
        extra: Optional[Dict[str, Any]] = None,
        model: str = "claude-opus-4-6",
        turns: int = 12,
    ) -> Path:
        rd, slug = repos[rkey]
        meta: Dict[str, Any] = {
            "recordKind": "ccd",
            "sessionId": sid,
            "cliSessionId": cid,
            "title": title,
            "cwd": str(rd),
            "originCwd": str(rd),
            "model": model,
            "completedTurns": turns,
            "createdAt": now_ms - (mins_ago + 45) * 60000,
            "lastActivityAt": now_ms - mins_ago * 60000,
            **(extra or {}),
        }
        (sdir / f"{sid}.json").write_text(json.dumps(meta), encoding="utf-8")
        jf = proj / slug / f"{cid}.jsonl"
        jf.parent.mkdir(parents=True, exist_ok=True)
        jf.write_text(
            json.dumps({
                "type": "user",
                "sessionId": cid,
                "cwd": str(rd),
                "gitBranch": "main",
                "message": {"role": "user", "content": title},
            }) + "\n",
            encoding="utf-8",
        )
        return jf

    # Multi-level parent-child tree + peer link + orphan in `work`
    p1 = "local_10000001-1111-1111-1111-111111111111"
    c1 = "local_10000002-1111-1111-1111-111111111111"
    c2 = "local_10000003-1111-1111-1111-111111111111"
    g1 = "local_10000004-1111-1111-1111-111111111111"
    p2 = "local_10000005-1111-1111-1111-111111111111"
    o1 = "local_10000006-1111-1111-1111-111111111111"

    _write_session(s_wrk, base_cli / "projects", "api-gateway", p1, "aaaa0001-1111-1111-1111-111111111111", "Zero-downtime OAuth2 token rotation", 8, {"peerReceipts": [{"targetSessionId": p2}]}, turns=24)
    _write_session(s_wrk, base_cli / "projects", "api-gateway", c1, "aaaa0002-1111-1111-1111-111111111111", "Edge rate-limiter Redis Lua script", 14, {"spawnedFrom": {"sessionId": p1, "sideSession": True}, "startChain": {"firstSessionId": p1, "depth": 1}}, turns=9)
    _write_session(s_wrk, base_cli / "projects", "api-gateway", c2, "aaaa0003-1111-1111-1111-111111111111", "Benchmark JWT verify latency under load", 22, {"forkedFromSessionId": p1, "startChain": {"firstSessionId": p1, "depth": 1}}, model="claude-sonnet-4-6", turns=7)
    _write_session(s_wrk, base_cli / "projects", "api-gateway", g1, "aaaa0004-1111-1111-1111-111111111111", "Flamegraph hot-path allocation audit", 19, {"forkedFromSessionId": c1, "startChain": {"firstSessionId": p1, "depth": 2}}, turns=5)
    _write_session(s_wrk, base_cli / "projects", "design-system", p2, "aaaa0005-1111-1111-1111-111111111111", "Obsidian token architecture & contrast audit", 35, {}, turns=18)
    _write_session(s_wrk, base_cli / "projects", "design-system", o1, "aaaa0006-1111-1111-1111-111111111111", "Orphaned accessibility audit branch", 95, {"spawnedFrom": {"sessionId": "local_deadbeef-0000-0000-0000-000000000000", "sideSession": True}}, turns=3)

    # Sessions in default, work2, and personal
    ml_jsonl = _write_session(s_def, base_cli / "projects", "ml-pipeline", "local_20000001-1111-1111-1111-111111111111", "bbbb0001-1111-1111-1111-111111111111", "Streaming parquet batch compaction", 42, {}, turns=15)
    # Add embedded bridge-session hint (no bridge-pointer.json) so Recoverable Pointer card renders in RC tab
    with open(ml_jsonl, "a", encoding="utf-8") as f:
        f.write(
            json.dumps({
                "type": "bridge-session",
                "sessionId": "bbbb0001-1111-1111-1111-111111111111",
                "bridgeSessionId": "session_01MLRECOVER",
                "environmentId": "env_01MLREC",
                "ownerAccountUuid": acc_def,
                "ownerOrganizationUuid": org_shared,
            }) + "\n"
        )

    _write_session(s_wk2, base_cli / "projects", "api-gateway", "local_30000001-1111-1111-1111-111111111111", "cccc0001-1111-1111-1111-111111111111", "Failover circuit-breaker chaos suite", 60, {}, turns=11)
    _write_session(s_per, pers_cli / "projects", "mobile-sdk", "local_40000001-1111-1111-1111-111111111111", "dddd0001-1111-1111-1111-111111111111", "Offline SQLite delta sync engine", 120, {}, turns=19)

    # Bare unlinked CLI sessions (great for drag-to-Desktop import!)
    for proj, rkey, cid, title in (
        (base_cli / "projects", "ml-pipeline", "eeee0001-1111-1111-1111-111111111111", "CLI: Profile GPU dataloader throughput"),
        (sb_cli / "projects", "mobile-sdk", "ffff0001-1111-1111-1111-111111111111", "CLI: Prototype SwiftUI metal shader"),
    ):
        rd, slug = repos[rkey]
        jf = proj / slug / f"{cid}.jsonl"
        jf.parent.mkdir(parents=True, exist_ok=True)
        jf.write_text(
            json.dumps({
                "type": "user",
                "sessionId": cid,
                "cwd": str(rd),
                "gitBranch": "feat/perf",
                "message": {"role": "user", "content": title},
            }) + "\n",
            encoding="utf-8",
        )

    # 4. Remote Control bridges: 1 healthy-inactive (`api-gateway`) + 1 corrupt with `.bak` (`design-system`)
    rd_api, slug_api = repos["api-gateway"]
    (base_cli / "projects" / slug_api / "bridge-pointer.json").write_text(
        json.dumps({
            "sessionId": "session_01APIGW88",
            "environmentId": "env_01PROD99",
            "source": "standalone",
            "dir": str(rd_api),
            "machineId": "44444444-4444-4444-4444-444444444444",
            "accountUuid": acc_wrk,
            "organizationUuid": org_shared,
        }, indent=2),
        encoding="utf-8",
    )

    rd_ds, slug_ds = repos["design-system"]
    (base_cli / "projects" / slug_ds / "bridge-pointer.json").write_text("{corrupt truncated", encoding="utf-8")
    (base_cli / "projects" / slug_ds / "bridge-pointer.json.bak-20261227-100000").write_text(
        json.dumps({
            "sessionId": "session_01DESIGNSYS",
            "environmentId": "env_01PROD99",
            "dir": str(rd_ds),
        }, indent=2),
        encoding="utf-8",
    )

    # 5. Seed sample Codex CLI rollout + Antigravity transcript inside sandbox so cross-harness Import works in --demo
    codex_dir = root / ".codex" / "sessions" / "2026" / "12" / "28"
    codex_dir.mkdir(parents=True, exist_ok=True)
    cx_sid = "12345678-aaaa-bbbb-cccc-111111111111"
    (codex_dir / f"rollout-2026-12-28T10-00-00-{cx_sid}.jsonl").write_text(
        "\n".join([
            json.dumps({"timestamp": "2026-12-28T10:00:00Z", "type": "session_meta", "ordinal": 0, "payload": {"id": cx_sid, "cwd": str(rd_api), "git": {"branch": "feat/rate-limit"}}}),
            json.dumps({"timestamp": "2026-12-28T10:00:01Z", "type": "response_item", "ordinal": 1, "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "Harden Redis sliding-window rate limiter against clock skew"}]}}),
            json.dumps({"timestamp": "2026-12-28T10:00:08Z", "type": "response_item", "ordinal": 2, "payload": {"type": "function_call", "name": "shell_command", "arguments": "{\"command\":\"pytest tests/test_limiter.py\"}"}}),
            json.dumps({"timestamp": "2026-12-28T10:00:12Z", "type": "response_item", "ordinal": 3, "payload": {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "Switched the Lua script to Redis server TIME() so worker clock drift no longer skews buckets. All 18 limiter tests pass."}]}}),
        ]) + "\n",
        encoding="utf-8",
    )

    agy_logs = root / ".gemini" / "antigravity" / "brain" / "98765432-dddd-eeee-ffff-222222222222" / ".system_generated" / "logs"
    agy_logs.mkdir(parents=True, exist_ok=True)
    (agy_logs / "transcript.jsonl").write_text(
        "\n".join([
            json.dumps({"step_index": 0, "type": "USER_INPUT", "created_at": "2026-12-28T11:00:00Z", "content": "Audit Warm Alabaster contrast ratios across all cards"}),
            json.dumps({"step_index": 1, "type": "PLANNER_RESPONSE", "created_at": "2026-12-28T11:00:10Z", "model": "gemini-3-pro", "tool_calls": [{"name": "read_file", "args": {"Path": str(rd_ds)}}], "content": "Verified WCAG AA contrast across all light-mode text and badge surfaces (>= 5.8:1 on primary cards)."}),
        ]) + "\n",
        encoding="utf-8",
    )

    return desk_root, bin_dir


@contextlib.contextmanager
def demo_sandbox_context() -> Iterator[Tuple[Path, Path]]:
    """Create and activate an isolated temporary demo workspace; clean up completely on exit."""
    os_name = core.detect_os_name()
    root = Path(os.path.realpath(tempfile.mkdtemp(prefix="claudiply-demo-")))

    def _cleanup() -> None:
        shutil.rmtree(root, ignore_errors=True)

    atexit.register(_cleanup)

    env_keys = ("HOME", "USERPROFILE", "APPDATA", "XDG_CONFIG_HOME", "XDG_DATA_HOME", "PATH", "CLAUDIPLY_DEMO")
    old_env = {k: os.environ.get(k) for k in env_keys}
    try:
        os.environ["HOME"] = str(root)
        os.environ["USERPROFILE"] = str(root)
        if os_name == "macos":
            desk_root_hint = root / "Library" / "Application Support"
        elif os_name == "windows":
            desk_root_hint = root / "AppData" / "Roaming"
        else:
            desk_root_hint = root / ".config"
        os.environ["APPDATA"] = str(desk_root_hint)
        os.environ["XDG_CONFIG_HOME"] = str(root / ".config")
        os.environ["XDG_DATA_HOME"] = str(root / ".local" / "share")
        os.environ["CLAUDIPLY_DEMO"] = "1"

        desk_root, bin_dir = _seed_demo_workspace(root, os_name)
        cur_path = old_env.get("PATH") or ""
        os.environ["PATH"] = f"{bin_dir}{os.pathsep}{cur_path}" if cur_path else str(bin_dir)
        yield root, desk_root
    finally:
        for k, v in old_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        _cleanup()
