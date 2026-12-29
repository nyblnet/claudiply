from __future__ import annotations

import contextlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from typing import Iterator

REPO_ROOT = Path(__file__).resolve().parent.parent
CLI_PATH = REPO_ROOT / "src" / "claudiply" / "cli.py"
README_PATH = REPO_ROOT / "README.md"


class ClaudiplyTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(os.path.realpath(tempfile.mkdtemp(prefix="claudiply-test-")))
        self.desk_root = self.tmp / "Library" / "Application Support"
        self.bin_dir = self.tmp / "bin"
        self.bin_dir.mkdir(parents=True)
        # Put a dummy `claude` binary on a clean PATH so doctor doesn't depend on host PATH
        self.fake_claude = self.bin_dir / "claude"
        self.fake_claude.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        try:
            self.fake_claude.chmod(0o755)
        except OSError:
            pass
        if os.name == "nt":
            (self.bin_dir / "claude.cmd").write_text("@echo off\r\nexit /b 0\r\n", encoding="utf-8")
            base_path = os.environ.get("PATH", "")
            test_path = f"{self.bin_dir}{os.pathsep}{base_path}"
        else:
            test_path = f"{self.bin_dir}{os.pathsep}/usr/bin{os.pathsep}/bin"
        self.env = {
            **os.environ,
            "HOME": str(self.tmp),
            "USERPROFILE": str(self.tmp),
            "APPDATA": str(self.desk_root),
            "PATH": test_path,
            "NO_COLOR": "1",
        }
        self.env.pop("XDG_CONFIG_HOME", None)

    @contextlib.contextmanager
    def _override_home(self) -> Iterator[None]:
        keys = ("HOME", "USERPROFILE", "APPDATA")
        old = {k: os.environ.get(k) for k in keys}
        os.environ["HOME"] = str(self.tmp)
        os.environ["USERPROFILE"] = str(self.tmp)
        os.environ["APPDATA"] = str(self.desk_root)
        try:
            yield
        finally:
            for k, v in old.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v

    def _symlink(self, src: Path, dst: Path, is_dir: bool = False) -> None:
        if os.name == "nt":
            if is_dir and src.exists():
                subprocess.run(
                    ["cmd.exe", "/c", "mklink", "/J", str(dst), str(src)],
                    check=True,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.PIPE,
                    text=True,
                )
                return
            os.symlink(str(src), str(dst), target_is_directory=is_dir)
        else:
            os.symlink(str(src), str(dst))

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def run_cli(self, *args: str, check: bool = True, desk_root: bool = True) -> subprocess.CompletedProcess:
        cmd = [sys.executable, str(CLI_PATH)]
        if desk_root:
            cmd.extend(["--desk-root", str(self.desk_root)])
        cmd.extend(args)
        proc = subprocess.run(cmd, env=self.env, text=True, capture_output=True)
        if check and proc.returncode != 0:
            raise AssertionError(
                f"Command {cmd} failed with {proc.returncode}:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
            )
        return proc

    def _seed_base_cli(self, name: str = "default") -> Path:
        cdir = self.tmp / (".claude" if name == "default" else f".claude-{name}")
        (cdir / "projects").mkdir(parents=True, exist_ok=True)
        (cdir / "plugins").mkdir(parents=True, exist_ok=True)
        (cdir / "skills").mkdir(parents=True, exist_ok=True)
        (cdir / "settings.json").write_text('{"theme":"dark"}\n', encoding="utf-8")
        (cdir / "history.jsonl").write_text('{"display":"hi"}\n', encoding="utf-8")
        return cdir

    def _seed_desk_profile(
        self,
        name: str,
        acc: str,
        org: str,
        email: str,
        cli_dir: Path,
        write_launcher: bool = True,
        with_env: bool = True,
    ) -> Tuple_Desk:
        desk_name = "Claude" if name == "default" else f"Claude-{name.capitalize()}"
        dd = self.desk_root / desk_name
        sdir = dd / "claude-code-sessions" / acc / org
        sdir.mkdir(parents=True, exist_ok=True)
        (dd / "config.json").write_text(json.dumps({"lastKnownAccountUuid": acc}), encoding="utf-8")

        cj = (self.tmp / ".claude.json") if name == "default" else (cli_dir / ".claude.json")
        cj.parent.mkdir(parents=True, exist_ok=True)
        cj.write_text(
            json.dumps({"oauthAccount": {"accountUuid": acc, "organizationUuid": org, "emailAddress": email}}),
            encoding="utf-8",
        )

        if write_launcher and name != "default":
            launcher = self.bin_dir / f"claude-desk-{name}"
            if with_env:
                launcher.write_text(
                    f'#!/bin/zsh\nopen -n -a "Claude" --env "CLAUDE_CONFIG_DIR={cli_dir}" --args "--user-data-dir={dd}"\n',
                    encoding="utf-8",
                )
            else:
                launcher.write_text(
                    f'#!/bin/zsh\nopen -n -a "Claude" --args "--user-data-dir={dd}"\n',
                    encoding="utf-8",
                )
            launcher.chmod(0o755)
        return Tuple_Desk(dd, sdir)

    def test_version_and_no_personal_strings_in_help_or_source(self) -> None:
        for flag in ("--version", "-V"):
            res = self.run_cli(flag, desk_root=False)
            self.assertEqual(res.stdout.strip(), "claudiply 0.4.2")

        pkg_dir = REPO_ROOT / "src" / "claudiply"
        texts = [
            CLI_PATH.read_text(encoding="utf-8"),
            (pkg_dir / "tui.py").read_text(encoding="utf-8"),
            (pkg_dir / "ui_server.py").read_text(encoding="utf-8"),
            (pkg_dir / "ui_app.html").read_text(encoding="utf-8"),
            (pkg_dir / "demo.py").read_text(encoding="utf-8"),
            (pkg_dir / "interop.py").read_text(encoding="utf-8"),
            README_PATH.read_text(encoding="utf-8"),
            Path(__file__).read_text(encoding="utf-8"),
            self.run_cli("--help", desk_root=False).stdout,
        ]
        for sub in (
            "new-profile", "remove-profile", "link-profile", "install-icon", "open", "run",
            "export", "import",
            "profiles", "list", "show",
            "move", "copy", "import-cli", "resume", "relocate",
            "tree", "reparent", "tui", "ui",
            "sync", "unshare", "bridge", "doctor",
        ):
            texts.append(self.run_cli(sub, "--help", desk_root=False).stdout)
        for bsub in ("list", "rewrite", "reattach", "repair", "assemble"):
            texts.append(self.run_cli("bridge", bsub, "--help", desk_root=False).stdout)

        # Generic hygiene checks (always run, safe to publish)
        abs_home_re = re.compile(r"(/Users/[A-Za-z0-9._-]+|/home/[A-Za-z0-9._-]+|C:\\Users\\[A-Za-z0-9._-]+)")
        email_re = re.compile(r"[A-Za-z0-9._%+-]+@([A-Za-z0-9.-]+\.[A-Za-z]{2,})")
        for text in texts:
            m_path = abs_home_re.search(text)
            self.assertIsNone(m_path, f"Found hardcoded home path: {m_path.group(0) if m_path else ''}")
            for m_email in email_re.finditer(text):
                domain = m_email.group(1).lower()
                self.assertEqual(domain, "example.com", f"Found non-example email domain: {domain}")

        # Optional private denylist (gitignored local/forbidden-terms.txt or env var)
        extra_patterns = []
        env_re = os.environ.get("CLAUDIPLY_FORBIDDEN_REGEX", "").strip()
        if env_re:
            extra_patterns.append(re.compile(env_re, re.IGNORECASE))
        local_terms_file = REPO_ROOT / "local" / "forbidden-terms.txt"
        if local_terms_file.is_file():
            terms = [
                line.strip()
                for line in local_terms_file.read_text(encoding="utf-8").splitlines()
                if line.strip() and not line.lstrip().startswith("#")
            ]
            if terms:
                joined = "|".join(re.escape(t) for t in terms)
                extra_patterns.append(re.compile(rf"\b({joined})\b", re.IGNORECASE))

        for pat in extra_patterns:
            for text in texts:
                m = pat.search(text)
                self.assertIsNone(m, f"Found forbidden local term: {m.group(0) if m else ''}")

    def test_profiles_lists_desktop_and_cli_only_profiles(self) -> None:
        base_cli = self._seed_base_cli("default")
        personal_cli = self._seed_base_cli("personal")
        cli_only = self.tmp / ".claude-cli2"
        cli_only.mkdir()
        self._symlink(personal_cli / "projects", cli_only / "projects", is_dir=True)
        self._symlink(personal_cli / "settings.json", cli_only / "settings.json", is_dir=False)

        self._seed_desk_profile(
            "default",
            "11111111-1111-1111-1111-111111111111",
            "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa",
            "work@example.com",
            base_cli,
        )
        self._seed_desk_profile(
            "personal",
            "22222222-2222-2222-2222-222222222222",
            "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb",
            "me@example.com",
            personal_cli,
        )

        human = self.run_cli("profiles").stdout
        self.assertIn("CLI + Desktop", human)
        self.assertIn("CLI only", human)
        self.assertIn("cli2", human)
        self.assertIn("personal", human)

        data = json.loads(self.run_cli("profiles", "--json").stdout)
        by_name = {d["name"]: d for d in data}
        self.assertTrue(by_name["default"]["hasDesktop"])
        self.assertFalse(by_name["cli2"]["hasDesktop"])
        self.assertTrue(by_name["cli2"]["hasCli"])

    def test_new_profile_and_dry_run_before_or_after_subcommand(self) -> None:
        base_cli = self._seed_base_cli("default")
        work_cli = self.tmp / ".claude-work"
        work_cli.mkdir()
        for item, is_d in (
            ("CLAUDE.md", False),
            ("history.jsonl", False),
            ("plugins", True),
            ("projects", True),
            ("settings.json", False),
            ("skills", True),
        ):
            self._symlink(base_cli / item, work_cli / item, is_dir=is_d)
        self._seed_desk_profile(
            "work",
            "11111111-1111-1111-1111-111111111111",
            "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa",
            "work@example.com",
            work_cli,
        )
        (self.desk_root / "Claude-Work" / "claude_desktop_config.json").write_text(
            json.dumps({"preferences": {"sidebarMode": "code"}}), encoding="utf-8"
        )

        # --dry-run BEFORE subcommand must NOT mutate anything
        pre = self.run_cli("--dry-run", "new-profile", "work2", "work", "--os", "macos")
        self.assertIn("[dry-run]", pre.stdout)
        self.assertFalse((self.tmp / ".claude-work2").exists())

        # --dry-run AFTER subcommand
        post = self.run_cli("new-profile", "work2", "work", "--os", "macos", "--dry-run")
        self.assertIn("[dry-run]", post.stdout)
        self.assertFalse((self.tmp / ".claude-work2").exists())

        # Create for real (unrolls symlinks to ~/.claude)
        self.run_cli("new-profile", "work2", "work", "--os", "macos", "--yes")
        w2_cli = self.tmp / ".claude-work2"
        self.assertTrue((w2_cli / "projects").is_symlink())
        raw_link = os.readlink(w2_cli / "projects")
        if raw_link.startswith("\\\\?\\"):
            raw_link = raw_link[4:]
        self.assertEqual(os.path.normcase(raw_link), os.path.normcase(str(base_cli / "projects")))
        self.assertTrue((self.desk_root / "Claude-Work2" / "claude_desktop_config.json").is_file())
        self.assertTrue((self.bin_dir / "claude-work2").is_file())
        self.assertTrue((self.bin_dir / "claude-desk-work2").is_file())
        # CLI launcher stays isolated on ~/.claude-work2; Desktop launcher uses real base ~/.claude
        self.assertIn("CLAUDE_CONFIG_DIR=~/.claude-work2", (self.bin_dir / "claude-work2").read_text(encoding="utf-8"))
        self.assertIn('CLAUDE_CONFIG_DIR=$HOME/.claude"', (self.bin_dir / "claude-desk-work2").read_text(encoding="utf-8"))

        # Standalone + Desktop launcher uses its own real ~/.claude-<name>
        self.run_cli("new-profile", "solo_desk", "--standalone", "--desk", "--os", "macos", "--yes")
        self.assertIn(
            'CLAUDE_CONFIG_DIR=$HOME/.claude-solo_desk"',
            (self.bin_dir / "claude-desk-solo_desk").read_text(encoding="utf-8"),
        )

        # Standalone + Linux + Windows launcher checks
        # Note: setUp created ~/bin for fake `claude`, so default_bin_dir('linux') picks ~/bin
        # unless ~/.local/bin already exists (test --bin-dir explicitly as well).
        self.run_cli("new-profile", "solo", "--standalone", "--cli-only", "--os", "linux", "--yes")
        self.assertTrue((self.tmp / ".claude-solo").is_dir())
        self.assertEqual(list((self.tmp / ".claude-solo").iterdir()), [])
        self.assertTrue((self.bin_dir / "claude-solo").is_file())

        (self.tmp / ".local" / "bin").mkdir(parents=True)
        self.run_cli("new-profile", "solo2", "--standalone", "--cli-only", "--os", "linux", "--yes")
        self.assertTrue((self.tmp / ".local" / "bin" / "claude-solo2").is_file())

        win_dry = self.run_cli("new-profile", "win1", "work", "--os", "windows", "--desk", "--dry-run")
        self.assertIn("claude-win1.cmd", win_dry.stdout)
        self.assertIn("claude-desk-win1.cmd", win_dry.stdout)

    def test_remove_profile_safely_preserves_base_and_refuses_default(self) -> None:
        base_cli = self._seed_base_cli("default")
        (base_cli / "projects" / "keep.txt").write_text("precious", encoding="utf-8")
        self.run_cli("new-profile", "temp1", "default", "--os", "macos", "--yes")

        # Refuses removing default
        bad = self.run_cli("remove-profile", "default", "--yes", check=False)
        self.assertNotEqual(bad.returncode, 0)

        # Dry-run before subcommand leaves temp1 intact
        self.run_cli("--dry-run", "remove-profile", "temp1", "--os", "macos")
        self.assertTrue((self.tmp / ".claude-temp1").exists())

        # --keep-data removes launchers only
        self.run_cli("remove-profile", "temp1", "--keep-data", "--os", "macos", "--yes")
        self.assertFalse((self.bin_dir / "claude-temp1").exists())
        self.assertFalse((self.bin_dir / "claude-desk-temp1").exists())
        self.assertTrue((self.tmp / ".claude-temp1").exists())

        # Full removal unlinks symlinks without touching base ~/.claude/projects/keep.txt
        self.run_cli("remove-profile", "temp1", "--os", "macos", "--yes")
        self.assertFalse((self.tmp / ".claude-temp1").exists())
        self.assertFalse((self.desk_root / "Claude-Temp1").exists())
        self.assertEqual((base_cli / "projects" / "keep.txt").read_text(encoding="utf-8"), "precious")

    def test_move_copy_and_sync_workflows(self) -> None:
        work_proj = self._seed_base_cli("default") / "projects"
        (work_proj / "-tmp-repo").mkdir(parents=True)
        work_cli = self.tmp / ".claude-work"
        work2_cli = self.tmp / ".claude-work2"
        for cdir in (work_cli, work2_cli):
            cdir.mkdir()
            self._symlink(work_proj, cdir / "projects", is_dir=True)
        pers_cli = self._seed_base_cli("personal")

        acc_w, org_w = "11111111-1111-1111-1111-111111111111", "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
        acc_w2 = "22222222-2222-2222-2222-222222222222"
        acc_p, org_p = "33333333-3333-3333-3333-333333333333", "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"

        w_desk = self._seed_desk_profile("work", acc_w, org_w, "w@example.com", work_cli)
        w2_desk = self._seed_desk_profile("work2", acc_w2, org_w, "w2@example.com", work2_cli)
        p_desk = self._seed_desk_profile("personal", acc_p, org_p, "p@example.com", pers_cli)

        sid = "local_aaaaaaaa-1111-2222-3333-444444444444"
        cli_sid = "cccccccc-1111-2222-3333-444444444444"
        notes_dir = w_desk.desk_dir / "side-session-notes" / sid
        notes_dir.mkdir(parents=True)
        (notes_dir / "note.md").write_text("notes", encoding="utf-8")
        (w_desk.desk_dir / "git-worktrees.json").write_text(
            json.dumps({"schemaVersion": 2, "worktrees": {"wt-1": {"name": "wt-1", "leasedBy": sid}}}),
            encoding="utf-8",
        )
        (w2_desk.sdir / f"deleted_{sid[6:]}").write_text("", encoding="utf-8")
        (w_desk.sdir / f"{sid}.json").write_text(
            json.dumps({
                "sessionId": sid,
                "cliSessionId": cli_sid,
                "lastAssistantCliSessionId": cli_sid,
                "title": "Auth Refactor",
                "cwd": "/tmp/repo",
                "originCwd": "/tmp/repo",
                "lastActivityAt": 1000,
                "completedTurns": 2,
                "bridgeSessionIds": ["b1"],
                "remoteMcpServersConfig": [{"name": "Slack"}],
                "startedFromEnvironmentId": "env_work",
                "sessionPermissionUpdates": [{"directories": [str(notes_dir)]}],
            }),
            encoding="utf-8",
        )
        jsonl = work_proj / "-tmp-repo" / f"{cli_sid}.jsonl"
        jsonl.write_text(json.dumps({"type": "user", "sessionId": cli_sid}) + "\n", encoding="utf-8")
        sub = work_proj / "-tmp-repo" / cli_sid / "subagents"
        sub.mkdir(parents=True)
        (sub / "a1.jsonl").write_text(json.dumps({"type": "user", "sessionId": cli_sid}) + "\n", encoding="utf-8")

        # Move same-family (work -> work2)
        self.run_cli("--dry-run", "move", "aaaaaaaa", "work2")
        self.assertTrue((w_desk.sdir / f"{sid}.json").exists())
        self.run_cli("move", "aaaaaaaa", "work2", "--yes")
        self.assertFalse((w_desk.sdir / f"{sid}.json").exists())
        self.assertTrue((w2_desk.sdir / f"{sid}.json").exists())
        self.assertFalse((w2_desk.sdir / f"deleted_{sid[6:]}").exists())
        w2_meta = json.loads((w2_desk.sdir / f"{sid}.json").read_text(encoding="utf-8"))
        self.assertNotIn("bridgeSessionIds", w2_meta)
        self.assertEqual(w2_meta.get("startedFromEnvironmentId"), "env_work")
        self.assertTrue(jsonl.exists())

        # Move cross-family (work2 -> personal)
        self.run_cli("move", "Auth Refactor", "personal", "--yes")
        self.assertFalse(jsonl.exists())
        self.assertTrue((pers_cli / "projects" / "-tmp-repo" / f"{cli_sid}.jsonl").exists())
        p_meta = json.loads((p_desk.sdir / f"{sid}.json").read_text(encoding="utf-8"))
        self.assertNotIn("startedFromEnvironmentId", p_meta)

        # Copy (personal -> work) generates fresh UUIDs and rewrites JSONL sessionId
        self.run_cli("copy", "Auth Refactor", "work", "--yes")
        copied = list(w_desk.sdir.glob("local_*.json"))
        self.assertEqual(len(copied), 1)
        c_meta = json.loads(copied[0].read_text(encoding="utf-8"))
        self.assertNotEqual(c_meta["sessionId"], sid)
        self.assertNotEqual(c_meta["cliSessionId"], cli_sid)
        c_jsonl = work_proj / "-tmp-repo" / f"{c_meta['cliSessionId']}.jsonl"
        self.assertEqual(json.loads(c_jsonl.read_text(encoding="utf-8").strip())["sessionId"], c_meta["cliSessionId"])

        # Sync (work <-> work2) converts legacy symlink & syncs two-way without ping-pong
        shutil.rmtree(w2_desk.sdir)
        self._symlink(w_desk.sdir, w2_desk.sdir, is_dir=True)
        r1 = self.run_cli("sync", "work", "work2", "--yes")
        self.assertFalse(w2_desk.sdir.is_symlink())
        self.assertTrue(w2_desk.sdir.is_dir())
        r2 = self.run_cli("sync", "work", "work2", "--yes")
        self.assertIn("work -> work2: 0, work2 -> work: 0", r2.stdout)

    def test_doctor_detects_symlink_trap_missing_env_and_broken_cli_links(self) -> None:
        base_cli = self._seed_base_cli("default")
        work_cli = self.tmp / ".claude-work"
        work2_cli = self.tmp / ".claude-work2"
        for cdir in (work_cli, work2_cli):
            cdir.mkdir()
            for item, is_d in (
                ("plugins", True),
                ("projects", True),
                ("settings.json", False),
                ("skills", True),
                ("history.jsonl", False),
            ):
                self._symlink(base_cli / item, cdir / item, is_dir=is_d)
            # Optional CLAUDE.md symlink to nonexistent base CLAUDE.md should NOT trigger an error
            self._symlink(base_cli / "CLAUDE.md", cdir / "CLAUDE.md", is_dir=False)

        acc_w, org = "11111111-1111-1111-1111-111111111111", "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
        acc_w2 = "22222222-2222-2222-2222-222222222222"
        w_desk = self._seed_desk_profile("work", acc_w, org, "w@example.com", work_cli, with_env=True)
        w2_desk = self._seed_desk_profile("work2", acc_w2, org, "w2@example.com", work2_cli, with_env=False)

        # Test Desktop launcher pointing CLAUDE_CONFIG_DIR at symlinked projects -> error
        (self.bin_dir / "claude-desk-work").write_text(
            f'#!/bin/zsh\nopen -n -a "Claude" --env "CLAUDE_CONFIG_DIR={work_cli}" --args "--user-data-dir={w_desk.desk_dir}"\n',
            encoding="utf-8",
        )
        doc_sym = self.run_cli("doctor", "--json", check=False)
        self.assertEqual(doc_sym.returncode, 1)
        checks_sym = {r["check"]: r for r in json.loads(doc_sym.stdout)}
        self.assertEqual(checks_sym["desk-launcher-symlink-projects"]["level"], "error")
        self.assertIn(str(base_cli.name), checks_sym["desk-launcher-symlink-projects"]["fix"] or "")

        # Pointing Desktop launcher at real base_cli clears desk-launcher-symlink-projects
        (self.bin_dir / "claude-desk-work").write_text(
            f'#!/bin/zsh\nopen -n -a "Claude" --env "CLAUDE_CONFIG_DIR={base_cli}" --args "--user-data-dir={w_desk.desk_dir}"\n',
            encoding="utf-8",
        )

        # Clean state (except work2 launcher missing CLAUDE_CONFIG_DIR -> warn)
        doc1 = self.run_cli("doctor", "--json")
        checks1 = {r["check"]: r for r in json.loads(doc1.stdout)}
        self.assertEqual(checks1["desk-launcher-env"]["level"], "warn")
        self.assertEqual(checks1["cli-links"]["level"], "ok")
        self.assertNotIn("broken-cli-link", checks1)
        self.assertNotIn("desk-launcher-symlink-projects", checks1)

        # Introduce symlinked Desktop session dir (ENOTDIR trap) + broken skills link
        shutil.rmtree(w2_desk.sdir)
        self._symlink(w_desk.sdir, w2_desk.sdir, is_dir=True)
        if (work2_cli / "skills").is_symlink():
            (work2_cli / "skills").unlink()
        else:
            os.rmdir(work2_cli / "skills")
        self._symlink(self.tmp / "does-not-exist", work2_cli / "skills", is_dir=True)

        doc2 = self.run_cli("doctor", "--json", check=False)
        self.assertEqual(doc2.returncode, 1)
        checks2 = {r["check"]: r for r in json.loads(doc2.stdout)}
        self.assertEqual(checks2["desk-sessions-link"]["level"], "error")
        self.assertEqual(checks2["broken-cli-link"]["level"], "error")

    def test_bridge_list_rewrite_and_reattach(self) -> None:
        base_cli = self._seed_base_cli("default")
        work_cli = self.tmp / ".claude-work"
        work_cli.mkdir()
        self._symlink(base_cli / "projects", work_cli / "projects", is_dir=True)
        personal_cli = self._seed_base_cli("personal")

        acc_w, org_w = "11111111-1111-1111-1111-111111111111", "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
        acc_p, org_p = "22222222-2222-2222-2222-222222222222", "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"
        (self.tmp / ".claude.json").write_text(
            json.dumps({
                "remoteControlMachineId": "44444444-4444-4444-4444-444444444444",
                "oauthAccount": {"accountUuid": acc_w, "organizationUuid": org_w, "emailAddress": "work@example.com"},
            }),
            encoding="utf-8",
        )
        (work_cli / ".claude.json").write_text(
            json.dumps({
                "remoteControlMachineId": "55555555-5555-5555-5555-555555555555",
                "oauthAccount": {"accountUuid": acc_w, "organizationUuid": org_w, "emailAddress": "work@example.com"},
            }),
            encoding="utf-8",
        )
        (personal_cli / ".claude.json").write_text(
            json.dumps({
                "remoteControlMachineId": "66666666-6666-6666-6666-666666666666",
                "oauthAccount": {"accountUuid": acc_p, "organizationUuid": org_p, "emailAddress": "me@example.com"},
            }),
            encoding="utf-8",
        )

        # Create real repo checkout + sibling bridge worktree checkout
        repo_dir = self.tmp / "repos" / "webapp"
        wt_dir = repo_dir / ".claude" / "worktrees" / "bridge-cse_01ABCDEF"
        wt_dir.mkdir(parents=True)
        slug_base = re.sub(r"[^A-Za-z0-9-]", "-", str(repo_dir))
        slug_wt = f"{slug_base}--claude-worktrees-bridge-cse-01ABCDEF"

        bp_main = base_cli / "projects" / slug_base / "bridge-pointer.json"
        bp_wt = base_cli / "projects" / slug_wt / "bridge-pointer.json"
        bp_main.parent.mkdir(parents=True)
        bp_wt.parent.mkdir(parents=True)

        orig_main = {
            "sessionId": "session_01OLDMAIN",
            "environmentId": "env_01OLD",
            "source": "standalone",
            "pid": 999999,
            "procStart": "Tue Dec  8 22:20:05 2020",
            "dir": str(repo_dir),
            "machineId": "55555555-5555-5555-5555-555555555555",
            "accountUuid": acc_w,
            "organizationUuid": org_w,
        }
        orig_wt = {
            "sessionId": "session_01WT",
            "environmentId": "env_01OLD",
            "source": "standalone",
            "pid": 999998,
            "procStart": "Tue Dec  8 22:20:05 2020",
        }
        bp_main.write_text(json.dumps(orig_main), encoding="utf-8")
        bp_wt.write_text(json.dumps(orig_wt), encoding="utf-8")

        # 1. bridge list deduplicates shared projects/ and reconstructs worktree CWD
        lst = json.loads(self.run_cli("bridge", "list", "--json").stdout)
        self.assertEqual(len(lst), 2)
        by_sid = {r["sessionId"]: r for r in lst}
        self.assertEqual(by_sid["session_01OLDMAIN"]["primaryProfile"], "work")
        self.assertEqual(set(by_sid["session_01OLDMAIN"]["cliProfiles"]), {"default", "work"})
        self.assertTrue(by_sid["session_01OLDMAIN"]["staleForContinue"])
        self.assertEqual(by_sid["session_01WT"]["cwd"], str(wt_dir))
        self.assertTrue(by_sid["session_01WT"]["isWorktree"])

        # 2. bridge rewrite --dry-run does not modify file or create backup
        dry = self.run_cli(
            "--dry-run", "bridge", "rewrite", "webapp",
            "--session-id", "session_01NEWMAIN", "--env-id", "env_01NEW",
        )
        self.assertIn("[dry-run]", dry.stdout)
        self.assertIn("Shared", dry.stdout)
        self.assertEqual(json.loads(bp_main.read_text(encoding="utf-8"))["sessionId"], "session_01OLDMAIN")
        self.assertEqual(list(bp_main.parent.glob("bridge-pointer.json.bak-*")), [])

        # 3. bridge rewrite updates fields, creates .bak, clears stale pid/procStart
        self.run_cli(
            "bridge", "rewrite", "webapp",
            "--profile", "default",
            "--session-id", "session_01NEWMAIN",
            "--env-id", "env_01NEW",
            "--update-account",
            "--yes",
        )
        baks = list(bp_main.parent.glob("bridge-pointer.json.bak-*"))
        self.assertEqual(len(baks), 1)
        new_main = json.loads(bp_main.read_text(encoding="utf-8"))
        self.assertEqual(new_main["sessionId"], "session_01NEWMAIN")
        self.assertEqual(new_main["environmentId"], "env_01NEW")
        self.assertNotIn("pid", new_main)
        self.assertNotIn("procStart", new_main)
        self.assertEqual(new_main["machineId"], "44444444-4444-4444-4444-444444444444")
        self.assertEqual(new_main["accountUuid"], acc_w)

        # Worktree rewrite keeps minimal schema intact
        self.run_cli("bridge", "rewrite", "session_01WT", "--env-id", "env_01NEW", "--yes")
        new_wt = json.loads(bp_wt.read_text(encoding="utf-8"))
        self.assertEqual(new_wt["environmentId"], "env_01NEW")
        self.assertNotIn("accountUuid", new_wt)

        # 4. bridge reattach --dry-run --include-worktrees emits both shell commands
        rea = self.run_cli("bridge", "reattach", "webapp", "--include-worktrees", "--dry-run")
        self.assertIn("claude remote-control --session-id session_01NEWMAIN", rea.stdout)
        self.assertIn("claude remote-control --session-id session_01WT", rea.stdout)
        self.assertIn(str(wt_dir), rea.stdout)

        # 5. Account mismatch warning when overriding to a different account profile
        mis = self.run_cli("bridge", "reattach", "session_01NEWMAIN", "--profile", "personal", "--dry-run")
        self.assertIn("accountUuid mismatch", mis.stdout)

        # 6. --mode continue warns on >4h old pointer
        cont = self.run_cli("bridge", "reattach", "session_01WT", "--mode", "continue", "--dry-run")
        self.assertIn("claude remote-control --continue", cont.stdout)
        self.assertIn(">4h old", cont.stdout)

    @unittest.skipIf(os.name == "nt", "POSIX PTY interactive bridge test")
    def test_bridge_interactive_tui(self) -> None:
        import pty
        import select

        base_cli = self._seed_base_cli("default")
        repo_dir = self.tmp / "repos" / "app"
        repo_dir.mkdir(parents=True)
        slug = re.sub(r"[^A-Za-z0-9-]", "-", str(repo_dir))
        bp = base_cli / "projects" / slug / "bridge-pointer.json"
        bp.parent.mkdir(parents=True)
        bp.write_text(
            json.dumps({
                "sessionId": "session_01INITIAL",
                "environmentId": "env_01INITIAL",
                "source": "standalone",
                "pid": 999997,
                "procStart": "Tue Dec  8 22:20:05 2020",
                "dir": str(repo_dir),
            }),
            encoding="utf-8",
        )

        # Drive `claudiply bridge`: 1 (rewrite) -> 1 (pick item) -> new sid -> new env -> Enter dir -> y (confirm) -> q (quit)
        scripted = [
            "1\n",
            "1\n",
            "session_01TUINEW\n",
            "env_01TUINEW\n",
            "\n",
            "y\n",
            "q\n",
        ]
        master, slave = pty.openpty()
        proc = subprocess.Popen(
            [sys.executable, str(CLI_PATH), "--desk-root", str(self.desk_root), "bridge"],
            stdin=slave, stdout=slave, stderr=slave, env=self.env, close_fds=True,
        )
        os.close(slave)
        out = b""
        buf = b""
        idx = 0
        deadline = time.time() + 10
        while time.time() < deadline:
            r, _, _ = select.select([master], [], [], 0.08)
            if r:
                try:
                    chunk = os.read(master, 4096)
                except OSError:
                    break
                if not chunk:
                    break
                out += chunk
                buf += chunk
                if idx < len(scripted) and (b"]: " in buf or b"Choose: " in buf):
                    time.sleep(0.03)
                    os.write(master, scripted[idx].encode())
                    idx += 1
                    buf = b""
            elif proc.poll() is not None:
                break
        os.close(master)
        rc = proc.wait(timeout=5)
        text = out.decode("utf-8", errors="replace")
        self.assertEqual(rc, 0, f"Interactive bridge failed:\n{text}")
        self.assertIn("Remote Control actions", text)
        updated = json.loads(bp.read_text(encoding="utf-8"))
        self.assertEqual(updated["sessionId"], "session_01TUINEW")
        self.assertEqual(updated["environmentId"], "env_01TUINEW")
        self.assertNotIn("pid", updated)
        self.assertEqual(len(list(bp.parent.glob("bridge-pointer.json.bak-*"))), 1)

    def test_cli_desktop_bidirectional_transfers_import_and_resume(self) -> None:
        base_cli = self._seed_base_cli("default")
        self.run_cli("new-profile", "work", "default", "--bin-dir", str(self.bin_dir), "--yes")
        self.run_cli("new-profile", "work2", "work", "--bin-dir", str(self.bin_dir), "--yes")
        self.run_cli("new-profile", "sandbox", "--standalone", "--cli-only", "--bin-dir", str(self.bin_dir), "--yes")

        acc_w = "11111111-1111-1111-1111-111111111111"
        acc_w2 = "22222222-2222-2222-2222-222222222222"
        acc_sb = "33333333-3333-3333-3333-333333333333"
        org_w = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
        org_sb = "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"

        work_desk = self._seed_desk_profile("work", acc_w, org_w, "work@example.com", base_cli)
        self._seed_desk_profile("work2", acc_w2, org_w, "work2@example.com", base_cli)
        # Seed sandbox CLI account
        sb_cli = self.tmp / ".claude-sandbox"
        (sb_cli / ".claude.json").write_text(
            json.dumps({"oauthAccount": {"accountUuid": acc_sb, "organizationUuid": org_sb, "emailAddress": "sb@example.com"}}),
            encoding="utf-8",
        )

        repo_dir = self.tmp / "demo_repo"
        repo_dir.mkdir(parents=True)
        slug = re.sub(r"[^A-Za-z0-9-]", "-", str(repo_dir))

        # 1. Seed a bare CLI session in `work` (shared projects/) and one in isolated `sandbox`
        cli_w_id = "aaaaaaaa-0000-0000-0000-000000000001"
        cli_sb_id = "bbbbbbbb-0000-0000-0000-000000000002"
        w_jsonl = base_cli / "projects" / slug / f"{cli_w_id}.jsonl"
        w_jsonl.parent.mkdir(parents=True, exist_ok=True)
        w_jsonl.write_text(
            "\n".join([
                json.dumps({"type": "custom-title", "sessionId": cli_w_id, "customTitle": "CLI Auth Audit"}),
                json.dumps({"type": "user", "sessionId": cli_w_id, "cwd": str(repo_dir), "gitBranch": "main", "timestamp": "2026-12-20T10:00:00Z", "message": {"role": "user", "content": "audit auth"}}),
                json.dumps({"type": "assistant", "sessionId": cli_w_id, "uuid": "a1111111-1111-1111-1111-111111111111", "effort": "high", "timestamp": "2026-12-20T10:01:00Z", "message": {"model": "claude-opus-4-6"}}),
            ]) + "\n",
            encoding="utf-8",
        )

        sb_jsonl = sb_cli / "projects" / slug / f"{cli_sb_id}.jsonl"
        sb_jsonl.parent.mkdir(parents=True, exist_ok=True)
        sb_jsonl.write_text(
            "\n".join([
                json.dumps({"type": "user", "sessionId": cli_sb_id, "cwd": str(repo_dir), "timestamp": "2026-12-20T11:00:00Z", "message": {"role": "user", "content": "Fix isolated cache bug"}}),
                json.dumps({"type": "bridge-session", "sessionId": cli_sb_id, "bridgeSessionId": "cse_01OLD", "ownerAccountUuid": acc_sb, "ownerOrganizationUuid": org_sb}),
                json.dumps({"type": "assistant", "sessionId": cli_sb_id, "uuid": "b2222222-2222-2222-2222-222222222222", "timestamp": "2026-12-20T11:02:00Z", "message": {"model": "claude-sonnet-4-6"}}),
            ]) + "\n",
            encoding="utf-8",
        )
        sb_sub = sb_cli / "projects" / slug / cli_sb_id / "subagents" / "agent-1.jsonl"
        sb_sub.parent.mkdir(parents=True, exist_ok=True)
        sb_sub.write_text(json.dumps({"type": "user", "sessionId": cli_sb_id}) + "\n", encoding="utf-8")

        # 2. list --cli --unlinked & auto-list CLI-only profile `sandbox` & show CLI session
        unlinked = json.loads(self.run_cli("list", "--cli", "--unlinked", "--json").stdout)
        self.assertEqual({x["cliSessionId"] for x in unlinked}, {cli_w_id, cli_sb_id})
        sb_list = json.loads(self.run_cli("list", "sandbox", "--json").stdout)
        self.assertEqual(len(sb_list), 1)
        self.assertEqual(sb_list[0]["cliSessionId"], cli_sb_id)
        shown = json.loads(self.run_cli("show", cli_sb_id[:8], "--json").stdout)
        self.assertEqual(shown["kind"], "cli")
        self.assertEqual(shown["title"], "Fix isolated cache bug")

        # 3. import-cli same family (links in place)
        self.run_cli("import-cli", cli_w_id[:8], "work", "--yes")
        work_jsons = list(work_desk.sdir.glob("local_*.json"))
        self.assertEqual(len(work_jsons), 1)
        meta1 = json.loads(work_jsons[0].read_text(encoding="utf-8"))
        self.assertEqual(meta1["recordKind"], "ccd")
        self.assertEqual(meta1["cliSessionId"], cli_w_id)
        self.assertEqual(meta1["title"], "CLI Auth Audit")
        self.assertEqual(meta1["cwd"], str(repo_dir))
        self.assertEqual(meta1["folderPlace"]["cwd"], str(repo_dir))
        self.assertEqual(meta1["completedTurns"], 1)

        # 4. import-cli cross-family with --copy (clones with fresh UUID & strips bridge-session!)
        self.run_cli("import-cli", cli_sb_id[:8], "work", "--copy", "--title", "Imported Cache Bug", "--yes")
        work_jsons = list(work_desk.sdir.glob("local_*.json"))
        self.assertEqual(len(work_jsons), 2)
        imported_meta = next(
            json.loads(p.read_text(encoding="utf-8"))
            for p in work_jsons
            if json.loads(p.read_text(encoding="utf-8"))["title"] == "Imported Cache Bug"
        )
        new_cli_id = imported_meta["cliSessionId"]
        self.assertNotEqual(new_cli_id, cli_sb_id)
        cloned_jsonl = base_cli / "projects" / slug / f"{new_cli_id}.jsonl"
        self.assertTrue(cloned_jsonl.is_file())
        cloned_lines = [json.loads(l) for l in cloned_jsonl.read_text(encoding="utf-8").splitlines() if l.strip()]
        self.assertFalse(any(r.get("type") == "bridge-session" for r in cloned_lines))
        self.assertTrue(all(r.get("sessionId") == new_cli_id for r in cloned_lines))
        cloned_sub = base_cli / "projects" / slug / new_cli_id / "subagents" / "agent-1.jsonl"
        self.assertEqual(json.loads(cloned_sub.read_text(encoding="utf-8").strip())["sessionId"], new_cli_id)

        # 5. Desktop -> CLI-only `sandbox` (copy leaves Desktop intact; move removes Desktop wrapper + moves transcript)
        self.run_cli("copy", meta1["sessionId"], "sandbox", "--yes")
        sb_after_copy = list((sb_cli / "projects" / slug).glob("*.jsonl"))
        self.assertEqual(len(sb_after_copy), 2)
        self.assertTrue(work_jsons[0].exists())

        self.run_cli("move", imported_meta["sessionId"], "sandbox", "--yes")
        self.assertFalse((work_desk.sdir / f"{imported_meta['sessionId']}.json").exists())
        self.assertTrue((sb_cli / "projects" / slug / f"{new_cli_id}.jsonl").is_file())
        self.assertFalse(cloned_jsonl.exists())

        # 6. CLI -> CLI move (isolated sandbox -> work --to-cli)
        self.run_cli("move", "--cli", cli_sb_id[:8], "work", "--from", "sandbox", "--to-cli", "--yes")
        moved_cli_jsonl = base_cli / "projects" / slug / f"{cli_sb_id}.jsonl"
        self.assertTrue(moved_cli_jsonl.is_file())
        self.assertFalse(sb_jsonl.exists())
        # Cross-account move stripped bridge-session record!
        moved_lines = [json.loads(l) for l in moved_cli_jsonl.read_text(encoding="utf-8").splitlines() if l.strip()]
        self.assertFalse(any(r.get("type") == "bridge-session" for r in moved_lines))

        # 7. resume (Desktop -> CLI under shared work2, AND Desktop -> isolated sandbox with --transfer copy)
        res_shared = self.run_cli("resume", meta1["sessionId"], "--as", "work2", "--dry-run")
        self.assertIn(f"--resume {cli_w_id}", res_shared.stdout)
        self.assertIn("claude-work2", res_shared.stdout)

        res_iso = self.run_cli("resume", meta1["sessionId"], "--as", "sandbox", "--transfer", "copy", "--yes")
        self.assertIn("claude-sandbox --resume", res_iso.stdout)

    def test_relocate_changes_working_directory_cli_and_desktop(self) -> None:
        base_cli = self._seed_base_cli("default")
        self.run_cli("new-profile", "work", "default", "--bin-dir", str(self.bin_dir), "--yes")
        self.run_cli("new-profile", "work2", "work", "--bin-dir", str(self.bin_dir), "--yes")

        acc_w = "11111111-1111-1111-1111-111111111111"
        acc_w2 = "22222222-2222-2222-2222-222222222222"
        org_w = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
        work_desk = self._seed_desk_profile("work", acc_w, org_w, "work@example.com", base_cli)
        work2_desk = self._seed_desk_profile("work2", acc_w2, org_w, "work2@example.com", base_cli)

        old_dir = self.tmp / "old_repo"
        new_dir = self.tmp / "new_repo"
        old_dir.mkdir(parents=True)
        new_dir.mkdir(parents=True)
        old_slug = re.sub(r"[^A-Za-z0-9-]", "-", str(old_dir))
        new_slug = re.sub(r"[^A-Za-z0-9-]", "-", str(new_dir))

        cli_sid = "cccccccc-0000-0000-0000-000000000003"
        desk_sid = "local_dddddddd-0000-0000-0000-000000000004"

        old_jsonl = base_cli / "projects" / old_slug / f"{cli_sid}.jsonl"
        old_jsonl.parent.mkdir(parents=True, exist_ok=True)
        old_jsonl.write_text(
            json.dumps({"type": "user", "sessionId": cli_sid, "cwd": str(old_dir), "message": {"role": "user", "content": "move me"}}) + "\n",
            encoding="utf-8",
        )
        old_sub = base_cli / "projects" / old_slug / cli_sid / "subagents" / "sub.jsonl"
        old_sub.parent.mkdir(parents=True, exist_ok=True)
        old_sub.write_text(json.dumps({"type": "user", "sessionId": cli_sid}) + "\n", encoding="utf-8")

        desk_payload = {
            "recordKind": "ccd",
            "sessionId": desk_sid,
            "cliSessionId": cli_sid,
            "title": "Relocate Me",
            "cwd": str(old_dir),
            "originCwd": str(old_dir),
            "worktreePath": str(old_dir / ".claude" / "worktrees" / "wt1"),
            "gitAnchors": [{"gitRoot": str(old_dir), "commonDir": str(old_dir / ".git"), "trustedAt": 1}],
            "createdAt": 1700000000000,
            "lastActivityAt": 1700000005000,
            "isArchived": False,
        }
        (work_desk.sdir / f"{desk_sid}.json").write_text(json.dumps(desk_payload), encoding="utf-8")
        (work2_desk.sdir / f"{desk_sid}.json").write_text(json.dumps(desk_payload), encoding="utf-8")

        # Dry-run modifies nothing
        dry = self.run_cli("relocate", desk_sid, str(new_dir), "--dry-run")
        self.assertIn("[dry-run]", dry.stdout)
        self.assertTrue(old_jsonl.is_file())

        # Execute relocate
        self.run_cli("relocate", desk_sid, str(new_dir), "--yes")
        new_jsonl = base_cli / "projects" / new_slug / f"{cli_sid}.jsonl"
        self.assertTrue(new_jsonl.is_file())
        self.assertFalse(old_jsonl.exists())
        self.assertTrue((base_cli / "projects" / new_slug / cli_sid / "subagents" / "sub.jsonl").is_file())

        # Native `relocated` record appended
        recs = [json.loads(l) for l in new_jsonl.read_text(encoding="utf-8").splitlines() if l.strip()]
        self.assertEqual(recs[-1], {"type": "relocated", "sessionId": cli_sid, "relocatedCwd": str(new_dir)})

        # Both synced Desktop profiles updated and stale gitAnchors/worktreePath cleared
        for sdir in (work_desk.sdir, work2_desk.sdir):
            updated = json.loads((sdir / f"{desk_sid}.json").read_text(encoding="utf-8"))
            self.assertEqual(updated["cwd"], str(new_dir))
            self.assertEqual(updated["originCwd"], str(new_dir))
            self.assertEqual(updated["folderPlace"]["cwd"], str(new_dir))
            self.assertEqual(updated["cwdMoves"][-1]["directory"], str(new_dir))
            self.assertNotIn("gitAnchors", updated)
            self.assertNotIn("worktreePath", updated)

    def test_bridge_repair_corrupt_missing_stale_and_reset_rescue(self) -> None:
        base_cli = self._seed_base_cli("default")
        self.run_cli("new-profile", "work", "default", "--bin-dir", str(self.bin_dir), "--yes")
        acc_w = "11111111-1111-1111-1111-111111111111"
        org_w = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
        work_desk = self._seed_desk_profile("work", acc_w, org_w, "work@example.com", base_cli)
        (self.tmp / ".claude-work" / ".claude.json").write_text(
            json.dumps({
                "remoteControlMachineId": "55555555-5555-5555-5555-555555555555",
                "oauthAccount": {"accountUuid": acc_w, "organizationUuid": org_w, "emailAddress": "work@example.com"},
            }),
            encoding="utf-8",
        )

        # Case A: corrupt bridge-pointer.json with valid .bak
        repo_a = self.tmp / "repo_corrupt"
        repo_a.mkdir()
        slug_a = re.sub(r"[^A-Za-z0-9-]", "-", str(repo_a))
        dir_a = base_cli / "projects" / slug_a
        dir_a.mkdir(parents=True)
        (dir_a / "bridge-pointer.json").write_text("{corrupt truncated json", encoding="utf-8")
        (dir_a / "bridge-pointer.json.bak-20261220-100000").write_text(
            json.dumps({
                "sessionId": "session_01RECOVERA",
                "environmentId": "env_01RECOVERA",
                "dir": str(repo_a),
                "pid": 999991,
                "procStart": "Mon Dec 20 01:00:00 2026",
            }),
            encoding="utf-8",
        )

        # Case B: missing bridge-pointer.json with valid .bak
        repo_b = self.tmp / "repo_missing"
        repo_b.mkdir()
        slug_b = re.sub(r"[^A-Za-z0-9-]", "-", str(repo_b))
        dir_b = base_cli / "projects" / slug_b
        dir_b.mkdir(parents=True)
        (dir_b / "bridge-pointer.json.bak-20261220-110000").write_text(
            json.dumps({
                "sessionId": "session_01RECOVERB",
                "environmentId": "env_01RECOVERB",
                "dir": str(repo_b),
                "pid": 999992,
            }),
            encoding="utf-8",
        )

        # Case C: stale worktree pointer missing `dir`, >5h old mtime, + local transcript to rescue
        wt_c = repo_a / ".claude" / "worktrees" / "bridge-cse_01RESCUE"
        wt_c.mkdir(parents=True)
        slug_c = f"{slug_a}--claude-worktrees-bridge-cse-01RESCUE"
        dir_c = base_cli / "projects" / slug_c
        dir_c.mkdir(parents=True)
        bp_c = dir_c / "bridge-pointer.json"
        bp_c.write_text(
            json.dumps({
                "sessionId": "session_01EXPIRED",
                "environmentId": "env_01EXPIRED",
                "source": "standalone",
                "pid": 999993,
                "procStart": "Sun Dec 19 01:00:00 2026",
            }),
            encoding="utf-8",
        )
        old_ts = time.time() - 6 * 3600
        os.utime(bp_c, (old_ts, old_ts))
        rescue_cli_id = "eeeeeeee-0000-0000-0000-000000000005"
        (dir_c / f"{rescue_cli_id}.jsonl").write_text(
            json.dumps({"type": "user", "sessionId": rescue_cli_id, "cwd": str(wt_c), "message": {"role": "user", "content": "Rescue this worktree task"}}) + "\n",
            encoding="utf-8",
        )

        # 1. JSON diagnostics detects all 3 broken items
        diag = json.loads(self.run_cli("bridge", "repair", "--json").stdout)
        by_slug = {d["slug"]: d for d in diag}
        self.assertIn("corrupt_json", by_slug[slug_a]["issues"])
        self.assertIn("missing_with_backup", by_slug[slug_b]["issues"])
        self.assertIn("stale_pid", by_slug[slug_c]["issues"])
        self.assertIn("stale_continue", by_slug[slug_c]["issues"])

        # 2. Repair all restores A & B, backfills C's dir, clears stale PIDs, syncs account, refreshes mtime
        self.run_cli("bridge", "repair", "--all", "--profile", "work", "--update-account", "--yes")
        repaired_a = json.loads((dir_a / "bridge-pointer.json").read_text(encoding="utf-8"))
        self.assertEqual(repaired_a["sessionId"], "session_01RECOVERA")
        self.assertNotIn("pid", repaired_a)
        self.assertEqual(repaired_a["accountUuid"], acc_w)

        repaired_b = json.loads((dir_b / "bridge-pointer.json").read_text(encoding="utf-8"))
        self.assertEqual(repaired_b["sessionId"], "session_01RECOVERB")
        self.assertNotIn("pid", repaired_b)

        repaired_c = json.loads(bp_c.read_text(encoding="utf-8"))
        self.assertEqual(repaired_c["dir"], str(wt_c))
        self.assertNotIn("pid", repaired_c)
        self.assertLess(time.time() - bp_c.stat().st_mtime, 60)

        # 3. Reset expired pointer C & rescue its local transcript directly into `work` Desktop!
        self.run_cli("bridge", "repair", "session_01EXPIRED", "--reset", "--rescue-to-desktop", "work", "--yes")
        self.assertFalse(bp_c.exists())
        self.assertTrue(any(dir_c.glob("bridge-pointer.json.bak-*")))
        desk_rescued = [json.loads(p.read_text(encoding="utf-8")) for p in work_desk.sdir.glob("local_*.json")]
        self.assertTrue(any(d.get("cliSessionId") == rescue_cli_id and d.get("title") == "Rescue this worktree task" for d in desk_rescued))

    def test_tree_reparent_and_subtree_move_copy_relocate(self) -> None:
        acc_w = "11111111-1111-1111-1111-111111111111"
        acc_w2 = "22222222-2222-2222-2222-222222222222"
        org_w = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"

        base_cli = self._seed_base_cli("default")
        work = self._seed_desk_profile("work", acc_w, org_w, "a@example.com", base_cli)
        work2 = self._seed_desk_profile("work2", acc_w2, org_w, "b@example.com", base_cli)

        repo_old = self.tmp / "repo_old"
        repo_new = self.tmp / "repo_new"
        repo_old.mkdir()
        repo_new.mkdir()
        slug_old = re.sub(r"[^A-Za-z0-9-]", "-", str(repo_old))
        slug_new = re.sub(r"[^A-Za-z0-9-]", "-", str(repo_new))

        p_sid = "local_aaaa1111-1111-1111-1111-111111111111"
        c_sid = "local_bbbb2222-2222-2222-2222-222222222222"
        g_sid = "local_cccc3333-3333-3333-3333-333333333333"
        o_sid = "local_dddd4444-4444-4444-4444-444444444444"

        p_cli = "1111aaaa-1111-1111-1111-111111111111"
        c_cli = "2222bbbb-2222-2222-2222-222222222222"
        g_cli = "3333cccc-3333-3333-3333-333333333333"

        def _write_sess(sdir: Path, sid: str, cid: str, title: str, extra: dict) -> None:
            meta = {
                "recordKind": "ccd",
                "sessionId": sid,
                "cliSessionId": cid,
                "title": title,
                "cwd": str(repo_old),
                "originCwd": str(repo_old),
                "lastActivityAt": 1790000000000,
                **extra,
            }
            (sdir / f"{sid}.json").write_text(json.dumps(meta), encoding="utf-8")
            if cid:
                jf = base_cli / "projects" / slug_old / f"{cid}.jsonl"
                jf.parent.mkdir(parents=True, exist_ok=True)
                jf.write_text(
                    json.dumps({"type": "user", "sessionId": cid, "cwd": str(repo_old), "message": {"role": "user", "content": title}}) + "\n",
                    encoding="utf-8",
                )

        _write_sess(work.sdir, p_sid, p_cli, "Parent Orchestrator", {"peerReceipts": [{"targetSessionId": c_sid}]})
        _write_sess(work.sdir, c_sid, c_cli, "Child Side Task", {"spawnedFrom": {"sessionId": p_sid, "sideSession": True}, "startChain": {"firstSessionId": p_sid, "depth": 1}})
        _write_sess(work.sdir, g_sid, g_cli, "Grandchild Fork", {"forkedFromSessionId": c_sid, "startChain": {"firstSessionId": p_sid, "depth": 2}})
        _write_sess(work.sdir, o_sid, "", "Orphan Session", {"spawnedFrom": {"sessionId": "local_deadbeef-0000-0000-0000-000000000000", "sideSession": True}})

        # 1. claudiply tree --json detects hierarchy, peers, and orphan
        tree_json = json.loads(self.run_cli("tree", "work", "--peers", "--json").stdout)
        self.assertEqual(len(tree_json), 1)
        nodes = {n["sessionId"]: n for n in tree_json[0]["nodes"]}
        self.assertEqual(nodes[p_sid]["children"], [c_sid])
        self.assertEqual(nodes[c_sid]["parentId"], p_sid)
        self.assertEqual(nodes[c_sid]["parentKind"], "side")
        self.assertEqual(nodes[g_sid]["parentId"], c_sid)
        self.assertEqual(nodes[g_sid]["parentKind"], "fork")
        self.assertEqual(nodes[p_sid]["peers"], [c_sid])
        self.assertTrue(nodes[o_sid]["isOrphan"])

        # 2. Subtree COPY remaps internal spawnedFrom / forkedFromSessionId / startChain / peerReceipts!
        self.run_cli("copy", p_sid, "work2", "--from", "work", "--with-children", "--yes")
        w2_docs = [json.loads(p.read_text(encoding="utf-8")) for p in work2.sdir.glob("local_*.json")]
        self.assertEqual(len(w2_docs), 3)
        by_title = {d["title"]: d for d in w2_docs}
        new_p = by_title["Parent Orchestrator"]["sessionId"]
        new_c = by_title["Child Side Task"]["sessionId"]
        new_g = by_title["Grandchild Fork"]["sessionId"]
        self.assertNotIn(new_p, {p_sid, c_sid, g_sid})
        self.assertEqual(by_title["Child Side Task"]["spawnedFrom"]["sessionId"], new_p)
        self.assertEqual(by_title["Child Side Task"]["startChain"]["firstSessionId"], new_p)
        self.assertEqual(by_title["Grandchild Fork"]["forkedFromSessionId"], new_c)
        self.assertEqual(by_title["Grandchild Fork"]["startChain"]["firstSessionId"], new_p)
        self.assertEqual(by_title["Parent Orchestrator"]["peerReceipts"][0]["targetSessionId"], new_c)

        # 3. Reparent refuses cycles, supports re-linking orphan, and supports --detach
        cyc = self.run_cli("reparent", p_sid, g_sid, "--from", "work", "--yes", check=False)
        self.assertNotEqual(cyc.returncode, 0)
        self.run_cli("reparent", o_sid, p_sid, "--from", "work", "--yes")
        o_upd = json.loads((work.sdir / f"{o_sid}.json").read_text(encoding="utf-8"))
        self.assertEqual(o_upd["spawnedFrom"]["sessionId"], p_sid)
        self.run_cli("reparent", o_sid, "--from", "work", "--detach", "--yes")
        o_det = json.loads((work.sdir / f"{o_sid}.json").read_text(encoding="utf-8"))
        self.assertNotIn("spawnedFrom", o_det)

        # 4. Relocate --with-children moves ALL 3 transcripts to repo_new slug and updates Desktop CWDs
        self.run_cli("relocate", p_sid, str(repo_new), "--from", "work", "--with-children", "--yes")
        for cid in (p_cli, c_cli, g_cli):
            self.assertFalse((base_cli / "projects" / slug_old / f"{cid}.jsonl").exists())
            self.assertTrue((base_cli / "projects" / slug_new / f"{cid}.jsonl").is_file())
        for sid in (p_sid, c_sid, g_sid):
            d = json.loads((work.sdir / f"{sid}.json").read_text(encoding="utf-8"))
            self.assertEqual(d["cwd"], str(repo_new))

        # 5. Move --with-children moves entire 3-node subtree to work2 preserving original parent-child IDs
        self.run_cli("move", p_sid, "work2", "--from", "work", "--with-children", "--yes")
        for sid in (p_sid, c_sid, g_sid):
            self.assertFalse((work.sdir / f"{sid}.json").exists())
            self.assertTrue((work2.sdir / f"{sid}.json").is_file())

    def test_tui_state_and_live_curses_smoke(self) -> None:
        acc_w = "11111111-1111-1111-1111-111111111111"
        org_w = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
        base_cli = self._seed_base_cli("default")
        work = self._seed_desk_profile("work", acc_w, org_w, "a@example.com", base_cli)

        repo_dir = self.tmp / "tui_repo"
        repo_dir.mkdir()
        slug = re.sub(r"[^A-Za-z0-9-]", "-", str(repo_dir))
        p_sid = "local_11110000-0000-0000-0000-000000000001"
        c_sid = "local_22220000-0000-0000-0000-000000000002"
        p_cli = "99990000-0000-0000-0000-000000000001"
        (work.sdir / f"{p_sid}.json").write_text(json.dumps({
            "recordKind": "ccd", "sessionId": p_sid, "cliSessionId": p_cli,
            "title": "TUI Root", "cwd": str(repo_dir), "lastActivityAt": 1790000000000,
        }), encoding="utf-8")
        (work.sdir / f"{c_sid}.json").write_text(json.dumps({
            "recordKind": "ccd", "sessionId": c_sid, "cliSessionId": "",
            "title": "TUI Child", "cwd": str(repo_dir), "lastActivityAt": 1790000001000,
            "spawnedFrom": {"sessionId": p_sid, "sideSession": True},
        }), encoding="utf-8")
        jf = base_cli / "projects" / slug / f"{p_cli}.jsonl"
        jf.parent.mkdir(parents=True, exist_ok=True)
        jf.write_text(json.dumps({"type": "user", "sessionId": p_cli, "cwd": str(repo_dir), "message": {"role": "user", "content": "TUI Root"}}) + "\n", encoding="utf-8")

        # 1. Headless TuiState verification
        src_dir = str(REPO_ROOT / "src")
        if src_dir not in sys.path:
            sys.path.insert(0, src_dir)
        from claudiply import tui as tui_mod

        with self._override_home():
            st = tui_mod.TuiState(desk_root=self.desk_root)
            self.assertGreaterEqual(len(st.tabs), 4)  # Profiles, Desk:work, CLI, RC
            # Default tab is Profiles
            self.assertEqual(st.current_tab()[0], "profiles")
            self.assertTrue(any(r.kind == "profile" for r in st.rows))
            self.assertTrue(any(r.kind == "profile_new" for r in st.rows))
            st.cursor = next(i for i, r in enumerate(st.rows) if r.kind == "profile")
            p_insp = "\n".join(t for t, _ in st.inspector_lines())
            self.assertIn("Shared Config Items", p_insp)
            self.assertIn("Profile Actions", p_insp)
            # Switch to Desk tab and verify tree/subtree/collapse
            desk_tab_i = next(i for i, (tk, _, _) in enumerate(st.tabs) if tk == "desk")
            st.tab_idx = desk_tab_i
            st.cursor = 0
            st.rebuild_rows()
            self.assertEqual([r.kind for r in st.rows], ["repo", "desk", "desk"])
            st.cursor = 1  # TUI Root
            cnt = st.select_subtree_current()
            self.assertEqual(cnt, 2)
            st.toggle_collapse()
            self.assertEqual(len(st.rows), 2)  # child folded
            insp_txt = "\n".join(t for t, _ in st.inspector_lines())
            self.assertIn("TUI Root", insp_txt)
            self.assertIn("TUI Child", insp_txt)

        # 2. Live PTY curses smoke test (POSIX): open TUI, switch tab, open help '?', close, quit 'q'
        if os.name != "nt":
            import pty
            import select

            master, slave = pty.openpty()
            env = {**self.env, "TERM": "xterm-256color", "LINES": "30", "COLUMNS": "110"}
            proc = subprocess.Popen(
                [sys.executable, str(CLI_PATH), "--desk-root", str(self.desk_root), "tui"],
                stdin=slave, stdout=slave, stderr=slave, env=env, close_fds=True,
            )
            os.close(slave)
            time.sleep(0.35)
            for key in (b"\t", b"?", b"q", b"q"):
                os.write(master, key)
                time.sleep(0.12)
            out = b""
            deadline = time.time() + 4.0
            while time.time() < deadline:
                r, _, _ = select.select([master], [], [], 0.1)
                if r:
                    try:
                        chunk = os.read(master, 4096)
                        if not chunk:
                            break
                        out += chunk
                    except OSError:
                        break
                elif proc.poll() is not None:
                    break
            os.close(master)
            rc = proc.wait(timeout=5)
            self.assertEqual(rc, 0, f"TUI exited with {rc}")
            self.assertIn(b"claudiply", out)
            self.assertIn(b"New Profile", out)
            self.assertIn(b"NewProf", out)

    def test_web_ui_server_api_auth_and_end_to_end_actions(self) -> None:
        import threading
        import urllib.error
        import urllib.request

        acc_w = "11111111-1111-1111-1111-111111111111"
        acc_w2 = "22222222-2222-2222-2222-222222222222"
        org_w = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"

        base_cli = self._seed_base_cli("default")
        work = self._seed_desk_profile("work", acc_w, org_w, "a@example.com", base_cli)
        work2 = self._seed_desk_profile("work2", acc_w2, org_w, "b@example.com", base_cli)

        repo1 = self.tmp / "web_repo1"
        repo2 = self.tmp / "web_repo2"
        repo1.mkdir()
        repo2.mkdir()
        slug1 = re.sub(r"[^A-Za-z0-9-]", "-", str(repo1))
        slug2 = re.sub(r"[^A-Za-z0-9-]", "-", str(repo2))

        p_sid = "local_77770000-0000-0000-0000-000000000001"
        c_sid = "local_77770000-0000-0000-0000-000000000002"
        p_cli = "77771111-0000-0000-0000-000000000001"
        c_cli = "77772222-0000-0000-0000-000000000002"
        solo_cli_id = "88883333-0000-0000-0000-000000000003"

        (work.sdir / f"{p_sid}.json").write_text(json.dumps({
            "recordKind": "ccd", "sessionId": p_sid, "cliSessionId": p_cli,
            "title": "Web Parent", "cwd": str(repo1), "lastActivityAt": 1790000000000,
        }), encoding="utf-8")
        (work.sdir / f"{c_sid}.json").write_text(json.dumps({
            "recordKind": "ccd", "sessionId": c_sid, "cliSessionId": c_cli,
            "title": "Web Child", "cwd": str(repo1), "lastActivityAt": 1790000001000,
            "spawnedFrom": {"sessionId": p_sid, "sideSession": True},
        }), encoding="utf-8")
        for cid, txt in ((p_cli, "Web Parent"), (c_cli, "Web Child"), (solo_cli_id, "CLI Only Task")):
            jf = base_cli / "projects" / slug1 / f"{cid}.jsonl"
            jf.parent.mkdir(parents=True, exist_ok=True)
            jf.write_text(json.dumps({"type": "user", "sessionId": cid, "cwd": str(repo1), "message": {"role": "user", "content": txt}}) + "\n", encoding="utf-8")

        src_dir = str(REPO_ROOT / "src")
        if src_dir not in sys.path:
            sys.path.insert(0, src_dir)
        from claudiply import cli as cli_mod
        from claudiply import ui_server

        with self._override_home():
            srv, url, tok = ui_server.create_ui_server(desk_root=self.desk_root, host="127.0.0.1", port=0)
            base_url = url.split("?")[0].rstrip("/")
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            try:
                # 1. Auth enforcement: GET / without token -> 403; GET /api/state without header -> 401
                with self.assertRaises(urllib.error.HTTPError) as ctx403:
                    urllib.request.urlopen(f"{base_url}/")
                self.assertEqual(ctx403.exception.code, 403)
                ctx403.exception.close()

                with self.assertRaises(urllib.error.HTTPError) as ctx401:
                    urllib.request.urlopen(f"{base_url}/api/state")
                self.assertEqual(ctx401.exception.code, 401)
                ctx401.exception.close()

                # 2. Tokenized index serves HTML workbench with token injected
                with urllib.request.urlopen(url) as resp:
                    html = resp.read().decode("utf-8")
                self.assertIn("claudiply", html)
                self.assertIn(tok, html)
                self.assertIn('let VIEW = "profiles";', html)

                def _req(method: str, path: str, body: dict | None = None) -> tuple[int, dict]:
                    data = json.dumps(body).encode("utf-8") if body is not None else None
                    req = urllib.request.Request(
                        f"{base_url}{path}",
                        data=data,
                        method=method,
                        headers={"X-Claudiply-Token": tok, "Content-Type": "application/json"},
                    )
                    try:
                        with urllib.request.urlopen(req) as resp:
                            return resp.status, json.loads(resp.read().decode("utf-8"))
                    except urllib.error.HTTPError as e:
                        code = e.code
                        payload = json.loads(e.read().decode("utf-8"))
                        e.close()
                        return code, payload

                # 3. GET /api/state exposes Desktop trees, CLI sessions, repos, and doctor
                st_code, st_data = _req("GET", "/api/state")
                self.assertEqual(st_code, 200)
                self.assertIn("work", st_data["desktopTrees"])
                self.assertEqual(len(st_data["desktopTrees"]["work"]["nodes"]), 2)
                self.assertTrue(any(c["cliSessionId"] == solo_cli_id for c in st_data["cliSessions"]))

                # 4. Plan + Execute subtree Copy (work -> work2) with parent-child ID remapping
                tr_body = {
                    "action": "transfer", "mode": "copy", "srcKind": "desktop",
                    "srcProfile": "work", "sessionIds": [p_sid], "withChildren": True,
                    "dstProfile": "work2", "dstKind": "desktop",
                }
                c_plan, d_plan = _req("POST", "/api/plan", tr_body)
                self.assertEqual(c_plan, 200)
                self.assertEqual(d_plan["count"], 2)
                c_exec, d_exec = _req("POST", "/api/execute", tr_body)
                self.assertEqual(c_exec, 200)
                self.assertTrue(d_exec["ok"])
                w2_docs = {json.loads(p.read_text(encoding="utf-8"))["title"]: json.loads(p.read_text(encoding="utf-8")) for p in work2.sdir.glob("local_*.json")}
                self.assertEqual(w2_docs["Web Child"]["spawnedFrom"]["sessionId"], w2_docs["Web Parent"]["sessionId"])

                # 5. CLI -> Desktop import via Web API
                c_imp, d_imp = _req("POST", "/api/execute", {
                    "action": "transfer", "mode": "move", "importMode": "link",
                    "srcKind": "cli", "srcProfile": "default", "sessionIds": [solo_cli_id],
                    "dstProfile": "work2", "dstKind": "desktop",
                })
                self.assertEqual(c_imp, 200)
                self.assertTrue(d_imp["ok"])
                self.assertEqual(len(list(work2.sdir.glob("local_*.json"))), 3)

                # 6. Subtree Relocate CWD via Web API
                c_rel, d_rel = _req("POST", "/api/execute", {
                    "action": "relocate", "srcKind": "desktop", "srcProfile": "work",
                    "sessionIds": [p_sid], "withChildren": True, "newDir": str(repo2),
                })
                self.assertEqual(c_rel, 200)
                self.assertTrue((base_cli / "projects" / slug2 / f"{p_cli}.jsonl").is_file())
                self.assertTrue((base_cli / "projects" / slug2 / f"{c_cli}.jsonl").is_file())

                # 7. Reparent cycle rejected (400), detach succeeds (200)
                c_cyc, d_cyc = _req("POST", "/api/execute", {
                    "action": "reparent", "profile": "work", "childId": p_sid, "newParentId": c_sid,
                })
                self.assertEqual(c_cyc, 400)
                self.assertFalse(d_cyc["ok"])

                c_det, d_det = _req("POST", "/api/execute", {
                    "action": "reparent", "profile": "work", "childId": c_sid, "newParentId": None,
                })
                self.assertEqual(c_det, 200)
                self.assertNotIn("spawnedFrom", json.loads((work.sdir / f"{c_sid}.json").read_text(encoding="utf-8")))

                # 8. Profile lifecycle via Web API: new-profile (standalone) -> link-profile -> unlink -> remove-profile
                (base_cli / "projects" / "precious.txt").write_text("safe", encoding="utf-8")
                c_np, d_np = _req("POST", "/api/execute", {
                    "action": "new-profile",
                    "name": "webprof",
                    "standalone": True,
                    "cliOnly": False,
                    "binDir": str(self.bin_dir),
                })
                self.assertEqual(c_np, 200, f"new-profile failed: {d_np}")
                self.assertTrue((self.tmp / ".claude-webprof").is_dir())
                self.assertFalse(cli_mod.is_dir_link(self.tmp / ".claude-webprof" / "projects"))
                self.assertTrue((self.bin_dir / "claude-webprof").is_file())
                self.assertTrue((self.bin_dir / "claude-desk-webprof").is_file())

                # Link standalone profile onto default via Web API
                c_lk, d_lk = _req("POST", "/api/execute", {
                    "action": "link-profile",
                    "profile": "webprof",
                    "baseProfile": "default",
                    "binDir": str(self.bin_dir),
                    "force": True,
                })
                self.assertEqual(c_lk, 200, f"link-profile failed: {d_lk}")
                self.assertTrue(cli_mod.is_dir_link(self.tmp / ".claude-webprof" / "projects"))

                # Verify /api/state exposes link matrix & linkedBase (and base owner isn't falsely marked linked)
                st_c2, st_d2 = _req("GET", "/api/state")
                self.assertEqual(st_c2, 200)
                wp_state = next(p for p in st_d2["profiles"] if p["name"] == "webprof")
                def_state = next(p for p in st_d2["profiles"] if p["name"] == "default")
                self.assertEqual(wp_state["linkedBase"], "default")
                self.assertIsNone(def_state["linkedBase"])
                self.assertTrue(any(x["item"] == "projects" and x["state"] == "linked" for x in wp_state["links"]))

                # Verify Web API two-way sync dry-run plan unpacks cleanly
                c_sync, d_sync = _req("POST", "/api/plan", {"action": "sync", "profileA": "work", "profileB": "work2"})
                self.assertEqual(c_sync, 200, f"sync plan failed: {d_sync}")
                self.assertTrue(d_sync["ok"])

                # Verify Web API bridge-assemble (plan + execute commands mode with listener)
                c_asm_p, d_asm_p = _req("POST", "/api/plan", {
                    "action": "bridge-assemble",
                    "sessionIds": [p_sid],
                    "fromProfile": "work",
                    "asProfile": "work2",
                    "withChildren": False,
                    "withListener": True,
                    "spawn": "worktree",
                    "launchMode": "commands",
                })
                self.assertEqual(c_asm_p, 200, f"bridge-assemble plan failed: {d_asm_p}")
                self.assertEqual(d_asm_p["count"], 2)
                self.assertIn("--remote-control", d_asm_p["script"])
                self.assertIn("remote-control --spawn worktree", d_asm_p["script"])
                c_asm_e, d_asm_e = _req("POST", "/api/execute", {
                    "action": "bridge-assemble",
                    "sessionIds": [p_sid],
                    "fromProfile": "work",
                    "asProfile": "work2",
                    "withListener": True,
                    "launchMode": "commands",
                })
                self.assertEqual(c_asm_e, 200, f"bridge-assemble execute failed: {d_asm_e}")
                self.assertTrue(d_asm_e["ok"])

                # Verify Web API install-icon and launch-profile dry-run + execute
                self.assertIn("pathStatus", st_d2)
                self.assertIn("badgeColors", st_d2)
                app_dir = self.tmp / "web_apps"
                c_ico, d_ico = _req("POST", "/api/execute", {
                    "action": "install-icon",
                    "profile": "webprof",
                    "color": "emerald",
                    "appDir": str(app_dir),
                    "binDir": str(self.bin_dir),
                })
                self.assertEqual(c_ico, 200, f"install-icon failed: {d_ico}")
                self.assertTrue(any(app_dir.iterdir()))

                c_lch, d_lch = _req("POST", "/api/plan", {"action": "launch-profile", "profile": "work"})
                self.assertEqual(c_lch, 200, f"launch-profile plan failed: {d_lch}")
                self.assertTrue(d_lch["ok"])

                # Unlink back to standalone
                c_ul, d_ul = _req("POST", "/api/execute", {
                    "action": "link-profile",
                    "profile": "webprof",
                    "unlink": True,
                    "copyData": False,
                    "binDir": str(self.bin_dir),
                })
                self.assertEqual(c_ul, 200, f"unlink failed: {d_ul}")
                self.assertFalse(cli_mod.is_dir_link(self.tmp / ".claude-webprof" / "projects"))

                # Refuses removing default profile
                c_rmdef, d_rmdef = _req("POST", "/api/execute", {"action": "remove-profile", "name": "default"})
                self.assertEqual(c_rmdef, 400)
                self.assertFalse(d_rmdef["ok"])

                # Safely removes secondary profile without touching base projects/
                c_rm, d_rm = _req("POST", "/api/execute", {
                    "action": "remove-profile",
                    "name": "webprof",
                    "binDir": str(self.bin_dir),
                })
                self.assertEqual(c_rm, 200, f"remove-profile failed: {d_rm}")
                self.assertFalse((self.tmp / ".claude-webprof").exists())
                self.assertEqual((base_cli / "projects" / "precious.txt").read_text(encoding="utf-8"), "safe")
            finally:
                srv.shutdown()
                srv.server_close()

    def test_bridge_assemble_subtree_reconstruct_cross_profile_and_listener(self) -> None:
        base_cli = self._seed_base_cli("default")
        self.run_cli("new-profile", "work", "default", "--bin-dir", str(self.bin_dir), "--yes")
        self.run_cli("new-profile", "sandbox", "--standalone", "--cli-only", "--bin-dir", str(self.bin_dir), "--yes")

        acc_w = "11111111-1111-1111-1111-111111111111"
        acc_sb = "33333333-3333-3333-3333-333333333333"
        org_w = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
        org_sb = "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"
        work_desk = self._seed_desk_profile("work", acc_w, org_w, "work@example.com", base_cli)
        (self.tmp / ".claude-work" / ".claude.json").write_text(
            json.dumps({
                "remoteControlMachineId": "55555555-5555-5555-5555-555555555555",
                "oauthAccount": {"accountUuid": acc_w, "organizationUuid": org_w, "emailAddress": "work@example.com"},
            }),
            encoding="utf-8",
        )
        sb_cli = self.tmp / ".claude-sandbox"
        (sb_cli / ".claude.json").write_text(
            json.dumps({"oauthAccount": {"accountUuid": acc_sb, "organizationUuid": org_sb, "emailAddress": "sb@example.com"}}),
            encoding="utf-8",
        )

        repo_dir = self.tmp / "assemble_repo"
        repo_dir.mkdir(parents=True)
        slug = re.sub(r"[^A-Za-z0-9-]", "-", str(repo_dir))

        p_sid = "local_91000001-1111-1111-1111-111111111111"
        c_sid = "local_91000002-1111-1111-1111-111111111111"
        p_cli = "9100aaaa-1111-1111-1111-111111111111"
        c_cli = "9100bbbb-1111-1111-1111-111111111111"

        (work_desk.sdir / f"{p_sid}.json").write_text(json.dumps({
            "recordKind": "ccd", "sessionId": p_sid, "cliSessionId": p_cli,
            "title": "API Gateway Refactor", "cwd": str(repo_dir), "lastActivityAt": 1790000000000,
        }), encoding="utf-8")
        (work_desk.sdir / f"{c_sid}.json").write_text(json.dumps({
            "recordKind": "ccd", "sessionId": c_sid, "cliSessionId": c_cli,
            "title": "Rate Limiter Side Task", "cwd": str(repo_dir), "lastActivityAt": 1790000001000,
            "spawnedFrom": {"sessionId": p_sid, "sideSession": True},
            "bridgeSessionIds": ["session_01DESKBRIDGE"],
            "startedFromEnvironmentId": "env_01DESK",
        }), encoding="utf-8")

        proj_dir = base_cli / "projects" / slug
        proj_dir.mkdir(parents=True, exist_ok=True)
        # Seed parent JSONL with an embedded bridge-session record (NO bridge-pointer.json on disk!)
        (proj_dir / f"{p_cli}.jsonl").write_text(
            "\n".join([
                json.dumps({"type": "user", "sessionId": p_cli, "cwd": str(repo_dir), "message": {"role": "user", "content": "API Gateway Refactor"}}),
                json.dumps({"type": "bridge-session", "sessionId": p_cli, "bridgeSessionId": "session_01HINTED", "environmentId": "env_01HINTED", "ownerAccountUuid": acc_w, "ownerOrganizationUuid": org_w}),
            ]) + "\n",
            encoding="utf-8",
        )
        (proj_dir / f"{c_cli}.jsonl").write_text(
            json.dumps({"type": "user", "sessionId": c_cli, "cwd": str(repo_dir), "message": {"role": "user", "content": "Rate Limiter Side Task"}}) + "\n",
            encoding="utf-8",
        )

        # 1. Dry-run JSON: subtree + reconstruct + reattach + hybrid spawn=worktree listener
        dry = json.loads(
            self.run_cli(
                "bridge", "assemble", "API Gateway",
                "--from", "work", "--with-children",
                "--reconstruct", "--reattach",
                "--with-listener", "--spawn", "worktree", "--capacity", "16",
                "--permission-mode", "acceptEdits",
                "--dry-run", "--json",
            ).stdout
        )
        self.assertEqual(len(dry["reconstruct"]), 1)
        self.assertEqual(dry["reconstruct"][0]["sourceHint"], "jsonl:bridge-session")
        self.assertEqual(dry["reconstruct"][0]["payload"]["sessionId"], "session_01HINTED")
        kinds = [u["kind"] for u in dry["units"]]
        self.assertEqual(kinds.count("resume-rc"), 2)
        self.assertEqual(kinds.count("reattach-rc"), 1)
        self.assertEqual(kinds.count("listener-rc"), 1)
        self.assertIn("--remote-control", dry["script"])
        self.assertIn("--permission-mode acceptEdits", dry["script"])
        self.assertIn("--spawn worktree --capacity 16", dry["script"])
        # Dry-run must NOT have written bridge-pointer.json
        self.assertFalse((proj_dir / "bridge-pointer.json").exists())

        # 2. Execute reconstruction (commands mode) writes bridge-pointer.json cleanly
        self.run_cli("bridge", "assemble", "--reconstruct", "--reattach", "--yes")
        bp = proj_dir / "bridge-pointer.json"
        self.assertTrue(bp.is_file())
        bp_data = json.loads(bp.read_text(encoding="utf-8"))
        self.assertEqual(bp_data["sessionId"], "session_01HINTED")
        self.assertEqual(bp_data["environmentId"], "env_01HINTED")
        self.assertEqual(bp_data["dir"], str(repo_dir))

        # 3. Cross-profile reassembly (--as sandbox, isolated projects/) + --bg against fake `claude`
        # Make fake claude log its argv to a file so we verify exact --bg --resume --remote-control flags
        log_file = self.tmp / "claude_argv.log"
        if os.name == "nt":
            (self.bin_dir / "claude.cmd").write_text(f'@echo off\r\necho %* >> "{log_file}"\r\nexit /b 0\r\n', encoding="utf-8")
        else:
            self.fake_claude.write_text(f'#!/bin/sh\necho "$@" >> "{log_file}"\necho "bg-agent-1"\n', encoding="utf-8")
            self.fake_claude.chmod(0o755)

        res_bg = json.loads(
            self.run_cli(
                "bridge", "assemble", p_sid,
                "--from", "work", "--as", "sandbox",
                "--bg", "--yes", "--json",
            ).stdout
        )
        self.assertEqual(res_bg["exitCode"], 0)
        self.assertEqual(len(res_bg["transferred"]), 1)
        self.assertEqual(len(res_bg["launched"]), 1)
        # Transferred transcript in sandbox has a fresh cloned UUID and stripped cross-account bridge-session!
        sb_jsonls = list((sb_cli / "projects" / slug).glob("*.jsonl"))
        self.assertEqual(len(sb_jsonls), 1)
        new_id = sb_jsonls[0].stem
        self.assertNotEqual(new_id, p_cli)
        sb_recs = [json.loads(ln) for ln in sb_jsonls[0].read_text(encoding="utf-8").splitlines() if ln.strip()]
        self.assertFalse(any(r.get("type") == "bridge-session" for r in sb_recs))
        self.assertTrue(all(r.get("sessionId") == new_id for r in sb_recs))
        logged_args = log_file.read_text(encoding="utf-8")
        self.assertIn("--bg", logged_args)
        self.assertIn(f"--resume {new_id}", logged_args)
        self.assertIn("--remote-control", logged_args)

    def test_app_icons_macos_linux_windows_open_and_run(self) -> None:
        self._seed_base_cli("default")
        mac_apps = self.tmp / "mac_apps"
        lin_apps = self.tmp / "lin_apps" / "applications"
        win_apps = self.tmp / "win_apps"

        # 1. macOS: new-profile creates valid .app bundle + icns PNG icon + badge metadata
        self.run_cli(
            "new-profile", "studio", "default",
            "--os", "macos", "--color", "violet",
            "--bin-dir", str(self.bin_dir), "--app-dir", str(mac_apps), "--yes",
        )
        app_bundle = mac_apps / "Claude (Studio).app"
        self.assertTrue((app_bundle / "Contents" / "Info.plist").is_file())
        self.assertTrue((app_bundle / "Contents" / "MacOS" / "launch").is_file())
        icns_bytes = (app_bundle / "Contents" / "Resources" / "AppIcon.icns").read_bytes()
        self.assertTrue(icns_bytes.startswith(b"icns"))
        self.assertIn(b"ic08", icns_bytes[:20])
        self.assertIn(b"\x89PNG\r\n\x1a\n", icns_bytes)
        meta = json.loads((self.desk_root / "Claude-Studio" / ".claudiply-meta.json").read_text(encoding="utf-8"))
        self.assertEqual(meta["badgeColor"], "violet")

        # 2. install-icon supports updating color + Linux .desktop/SVG + Windows .lnk/.ico
        self.run_cli(
            "install-icon", "studio", "--os", "linux", "--color", "emerald",
            "--bin-dir", str(self.bin_dir), "--app-dir", str(lin_apps), "--yes",
        )
        desktop_file = lin_apps / "claudiply-claude-studio.desktop"
        self.assertTrue(desktop_file.is_file())
        self.assertIn("Name=Claude (Studio)", desktop_file.read_text(encoding="utf-8"))
        svg_file = lin_apps.parent / "icons" / "hicolor" / "scalable" / "apps" / "claudiply-claude-studio.svg"
        self.assertTrue(svg_file.is_file())
        self.assertIn("#3ecf8e", svg_file.read_text(encoding="utf-8"))

        self.run_cli(
            "install-icon", "studio", "--os", "windows", "--color", "amber",
            "--bin-dir", str(self.bin_dir), "--app-dir", str(win_apps), "--yes",
        )
        ico_bytes = (self.desk_root / "Claude-Studio" / "claudiply-icon.ico").read_bytes()
        self.assertTrue(ico_bytes.startswith(b"\x00\x00\x01\x00"))
        self.assertIn(b"\x89PNG\r\n\x1a\n", ico_bytes)

        # 3. `claudiply open` and `claudiply run` dry-run work without PATH wrappers
        op = self.run_cli("open", "studio", "--dry-run")
        self.assertIn("Opening Claude Desktop (studio)", op.stdout)
        rn = self.run_cli("run", "studio", "--dry-run", "--", "--version")
        self.assertIn(".claude-studio", rn.stdout)
        self.assertIn("--version", rn.stdout)

        # 4. remove-profile also cleans up the installed macOS .app bundle
        self.run_cli(
            "remove-profile", "studio", "--os", "macos",
            "--bin-dir", str(self.bin_dir), "--app-dir", str(mac_apps), "--yes",
        )
        self.assertFalse(app_bundle.exists())

    def test_demo_sandbox_isolated_seeded_and_cleaned_up(self) -> None:
        # Run `--demo` against an empty HOME and verify zero files are created in real HOME
        profs = json.loads(self.run_cli("--demo", "profiles", "--json", desk_root=False).stdout)
        names = {p["name"] for p in profs}
        self.assertTrue({"default", "work", "work2", "personal", "sandbox", "staging"}.issubset(names))
        self.assertFalse((self.tmp / ".claude").exists())

        trees = json.loads(self.run_cli("--demo", "tree", "work", "--peers", "--json", desk_root=False).stdout)
        self.assertEqual(len(trees), 1)
        self.assertGreaterEqual(len(trees[0]["nodes"]), 6)

        # Launch `claudiply ui --demo --no-open` in a subprocess, check /api/state demoMode & safe launch, then shutdown
        import urllib.request

        proc = subprocess.Popen(
            [sys.executable, "-u", str(CLI_PATH), "ui", "--demo", "--no-open", "--port", "0"],
            env=self.env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        url = ""
        deadline = time.time() + 10.0
        assert proc.stdout is not None
        while time.time() < deadline:
            line = proc.stdout.readline()
            if not line:
                break
            m = re.search(r"http://127\.0\.0\.1:\d+/\?token=\S+", line)
            if m:
                url = m.group(0)
                break
        self.assertTrue(url, "claudiply ui --demo did not print a tokenized URL")
        base_url, tok = url.split("/?token=", 1)
        try:
            req = urllib.request.Request(f"{base_url}/api/state", headers={"X-Claudiply-Token": tok})
            with urllib.request.urlopen(req) as resp:
                st = json.loads(resp.read().decode("utf-8"))
            self.assertTrue(st["ok"])
            self.assertTrue(st["demoMode"])
            self.assertGreaterEqual(len(st["profiles"]), 6)
            self.assertGreaterEqual(len(st["reconstructableBridges"]), 1)

            # Launch action is safely simulated in demo mode
            lreq = urllib.request.Request(
                f"{base_url}/api/execute",
                data=json.dumps({"action": "launch-profile", "profile": "work"}).encode("utf-8"),
                method="POST",
                headers={"X-Claudiply-Token": tok, "Content-Type": "application/json"},
            )
            with urllib.request.urlopen(lreq) as resp:
                lres = json.loads(resp.read().decode("utf-8"))
            self.assertTrue(lres["ok"])
            self.assertIn("Demo", lres["message"])

            # Verify /api/external discovers seeded demo Codex & AGY sessions and Web API export/import work
            for ext_src in ("codex", "agy"):
                ereq = urllib.request.Request(f"{base_url}/api/external?source={ext_src}", headers={"X-Claudiply-Token": tok})
                with urllib.request.urlopen(ereq) as resp:
                    edata = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(edata["ok"])
                self.assertGreaterEqual(len(edata["sessions"]), 1)

            # Clean shutdown via /api/shutdown
            sreq = urllib.request.Request(
                f"{base_url}/api/shutdown",
                data=b"{}",
                method="POST",
                headers={"X-Claudiply-Token": tok, "Content-Type": "application/json"},
            )
            with urllib.request.urlopen(sreq) as resp:
                self.assertEqual(resp.status, 200)
            self.assertEqual(proc.wait(timeout=8), 0)
        finally:
            if proc.poll() is None:
                proc.terminate()
                proc.wait(timeout=5)
            if proc.stdout:
                proc.stdout.close()
            if proc.stderr:
                proc.stderr.close()
        self.assertFalse((self.tmp / ".claude").exists())

    def test_cross_harness_codex_and_agy_import_export_roundtrip(self) -> None:
        base_cli = self._seed_base_cli("default")
        self.run_cli("new-profile", "work", "default", "--no-app-icon", "--bin-dir", str(self.bin_dir), "--yes")
        acc_w = "11111111-1111-1111-1111-111111111111"
        org_w = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
        work_desk = self._seed_desk_profile("work", acc_w, org_w, "work@example.com", base_cli)

        repo_dir = self.tmp / "interop_repo"
        repo_dir.mkdir(parents=True)
        slug = re.sub(r"[^A-Za-z0-9-]", "-", str(repo_dir))
        d_sid = "local_99000001-1111-1111-1111-111111111111"
        c_sid = "9900aaaa-1111-1111-1111-111111111111"
        (work_desk.sdir / f"{d_sid}.json").write_text(json.dumps({
            "recordKind": "ccd", "sessionId": d_sid, "cliSessionId": c_sid,
            "title": "JWT Key Rotation", "cwd": str(repo_dir), "lastActivityAt": 1790000000000,
        }), encoding="utf-8")
        jf = base_cli / "projects" / slug / f"{c_sid}.jsonl"
        jf.parent.mkdir(parents=True, exist_ok=True)
        jf.write_text(
            "\n".join([
                json.dumps({"type": "custom-title", "sessionId": c_sid, "customTitle": "JWT Key Rotation"}),
                json.dumps({"type": "user", "sessionId": c_sid, "cwd": str(repo_dir), "gitBranch": "feat/jwt", "timestamp": "2026-12-28T10:00:00Z", "message": {"role": "user", "content": "Implement zero-downtime JWT key rotation"}}),
                json.dumps({"type": "assistant", "sessionId": c_sid, "timestamp": "2026-12-28T10:01:00Z", "message": {"model": "claude-opus-4-6", "content": [{"type": "tool_use", "name": "Edit", "input": {"file_path": "src/jwt.py"}}, {"type": "text", "text": "Added dual-key JWKS verification window in src/jwt.py."}]}}),
            ]) + "\n",
            encoding="utf-8",
        )

        # 1. Export Claude -> Codex CLI rollout
        codex_home = self.tmp / ".codex"
        exp_cx = json.loads(
            self.run_cli("export", "JWT Key Rotation", "--to", "codex", "--codex-home", str(codex_home), "--json").stdout
        )
        self.assertEqual(exp_cx["harness"], "codex")
        self.assertEqual(exp_cx["turns"], 2)
        self.assertIn("codex resume", exp_cx["resumeCommand"])
        cx_path = Path(exp_cx["path"])
        self.assertTrue(cx_path.is_file())
        cx_text = cx_path.read_text(encoding="utf-8")
        self.assertIn("Edit(src/jwt.py)", cx_text)
        self.assertIn("dual-key JWKS verification", cx_text)

        # 2. List & Import Codex CLI -> Claude (`work` Desktop + CLI)
        cx_list = json.loads(self.run_cli("import", "--from", "codex", "--list", "--codex-home", str(codex_home), "--json").stdout)
        self.assertEqual(len(cx_list), 1)
        self.assertEqual(cx_list[0]["sessionId"], exp_cx["sessionId"])

        imp_cx = json.loads(
            self.run_cli("import", "--from", "codex", exp_cx["sessionId"][:8], "work", "--codex-home", str(codex_home), "--json").stdout
        )
        self.assertTrue(Path(imp_cx["jsonlPath"]).is_file())
        self.assertTrue(Path(imp_cx["deskJsonPath"]).is_file())
        self.assertEqual(imp_cx["turns"], 2)

        # 3. Export Claude -> Antigravity handoff Markdown
        agy_out = self.tmp / "handoff-agy.md"
        exp_agy = json.loads(
            self.run_cli("export", d_sid, "--from", "work", "--to", "agy", "--out", str(agy_out), "--json").stdout
        )
        self.assertEqual(exp_agy["harness"], "agy")
        self.assertTrue(agy_out.is_file())
        self.assertIn("Session Handoff: JWT Key Rotation", agy_out.read_text(encoding="utf-8"))

        # 4. List & Import Antigravity (agy) transcript -> Claude (`work` Desktop + CLI)
        agy_root = self.tmp / ".gemini" / "antigravity"
        agy_conv = agy_root / "brain" / "abcdef12-3333-4444-5555-666666666666" / ".system_generated" / "logs"
        agy_conv.mkdir(parents=True, exist_ok=True)
        (agy_conv / "transcript.jsonl").write_text(
            "\n".join([
                json.dumps({"step_index": 0, "type": "USER_INPUT", "created_at": "2026-12-28T12:00:00Z", "content": "<USER_REQUEST>\nOptimize cache invalidation\n</USER_REQUEST>"}),
                json.dumps({"step_index": 1, "type": "PLANNER_RESPONSE", "created_at": "2026-12-28T12:00:09Z", "model": "gemini-3-pro", "tool_calls": [{"name": "edit_file", "args": {"Path": str(repo_dir / "cache.py")}}], "content": "Replaced full-bucket flush with tag-indexed invalidation."}),
            ]) + "\n",
            encoding="utf-8",
        )
        agy_list = json.loads(self.run_cli("import", "--from", "agy", "--list", "--agy-dir", str(agy_root), "--json").stdout)
        self.assertEqual(len(agy_list), 1)
        self.assertIn("Optimize cache invalidation", agy_list[0]["title"])

        imp_agy = json.loads(
            self.run_cli("import", "--from", "agy", "abcdef12", "work", "--agy-dir", str(agy_root), "--json").stdout
        )
        self.assertEqual(imp_agy["turns"], 2)
        self.assertTrue(Path(imp_agy["jsonlPath"]).is_file())
        self.assertTrue(Path(imp_agy["deskJsonPath"]).is_file())
        imported_txt = Path(imp_agy["jsonlPath"]).read_text(encoding="utf-8")
        self.assertIn("tag-indexed invalidation", imported_txt)
        self.assertIn("edit_file(", imported_txt)


class Tuple_Desk:
    def __init__(self, desk_dir: Path, sdir: Path) -> None:
        self.desk_dir = desk_dir
        self.sdir = sdir


if __name__ == "__main__":
    unittest.main()
