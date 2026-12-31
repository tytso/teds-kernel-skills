#!/usr/bin/env python3
"""Tests verifying common-plugins/scripts/*.sh work from any directory."""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

try:
    import pty
except ImportError:  # pragma: no cover - Windows
    pty = None  # type: ignore[assignment]

REPO_ROOT = Path(__file__).resolve().parents[3]
SCRIPTS_DIR = REPO_ROOT / "common-plugins" / "scripts"


def _make_stub_bin(bin_dir: Path, names: tuple[str, ...], log_path: Path | None = None) -> None:
    bin_dir.mkdir(parents=True, exist_ok=True)
    for name in names:
        tool = bin_dir / name
        log_line = f'echo "{name} $*" >> "{log_path}"\n' if log_path is not None else ""
        if name == "claude":
            tool.write_text(
                f'#!/bin/sh\n{log_line}'
                'if [ "$1 $2 $3" = "plugin list --json" ]; then\n'
                '    printf "[]\\n"\n'
                '    exit 0\n'
                'fi\n'
                f'echo "{name} $*"\n',
                encoding="utf-8",
            )
        else:
            tool.write_text(
                f'#!/bin/sh\n{log_line}echo "{name} $*"\n',
                encoding="utf-8",
            )
        tool.chmod(0o755)


def _make_fake_pwd_site(site_dir: Path) -> None:
    site_dir.mkdir(parents=True, exist_ok=True)
    (site_dir / "sitecustomize.py").write_text(
        """import os
import pwd
import types

_orig = pwd.getpwuid

def _stub_getpwuid(uid):
    if os.environ.get("TEST_PWD_FAIL") == "1":
        raise KeyError(f"stubbed lookup failure for {uid}")
    fake = os.environ.get("TEST_FAKE_REAL_HOME")
    if fake:
        return types.SimpleNamespace(pw_dir=fake)
    return _orig(uid)

pwd.getpwuid = _stub_getpwuid
""",
        encoding="utf-8",
    )


def _make_recording_admin(path: Path, log_path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        f"""#!/usr/bin/env python3
import sys
from pathlib import Path
with open({str(log_path)!r}, "a", encoding="utf-8") as fh:
    fh.write("admin " + " ".join(sys.argv[1:]) + "\\n")
print("ADMIN " + " ".join(sys.argv[1:]))
""",
        encoding="utf-8",
    )


def _run_with_pty(
    cmd: list[str],
    *,
    cwd: Path,
    env: dict[str, str],
    input_bytes: bytes,
) -> tuple[int, str]:
    assert pty is not None
    master_fd, slave_fd = pty.openpty()
    try:
        proc = subprocess.Popen(
            cmd,
            cwd=cwd,
            env=env,
            stdin=slave_fd,
            stdout=slave_fd,
            stderr=slave_fd,
            close_fds=True,
        )
    finally:
        os.close(slave_fd)
    chunks: list[bytes] = []
    sent = False
    try:
        while True:
            if not sent:
                os.write(master_fd, input_bytes)
                sent = True
            try:
                data = os.read(master_fd, 4096)
            except OSError:
                break
            if not data:
                break
            chunks.append(data)
    finally:
        os.close(master_fd)
    rc = proc.wait(timeout=20)
    return rc, b"".join(chunks).decode("utf-8", errors="replace")


def _make_fake_repo(root: Path) -> Path:
    for rel in (
        "common-plugins/scripts",
        "agy-plugins/token-usage",
        "claude-plugins/token-usage",
        "codex-plugins/token-usage",
    ):
        (root / rel).mkdir(parents=True, exist_ok=True)
    subprocess.run(
        ["git", "init", "-q"],
        cwd=root,
        check=True,
        capture_output=True,
        text=True,
    )
    return root


class TestInstallScriptsDirectoryIndependence(unittest.TestCase):
    INSTALL_SCRIPTS = (
        ("install-agy-token-usage.sh", "agy", "agy-plugins/token-usage"),
        ("install-claude-token-usage.sh", "claude", "claude-plugins/token-usage"),
        ("install-codex-token-usage.sh", "codex", "codex-plugins/token-usage"),
    )

    def _run_install_dev(
        self,
        script_path: Path,
        tool_name: str,
        cwd: Path,
        extra_env: dict[str, str] | None = None,
    ) -> subprocess.CompletedProcess[str]:
        with tempfile.TemporaryDirectory() as tmp:
            bin_dir = Path(tmp) / "bin"
            _make_stub_bin(bin_dir, (tool_name,))
            env = {
                "HOME": tmp,
                "PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}",
            }
            if extra_env:
                env.update(extra_env)
            return subprocess.run(
                [str(script_path), "install-dev"],
                cwd=cwd,
                env=env,
                capture_output=True,
                text=True,
                timeout=20,
                check=False,
            )

    @unittest.skipIf(os.name == "nt", "POSIX shell scripts require sh/bash")
    def test_install_dev_from_repo_subdirectories_and_outside_repo(self) -> None:
        with tempfile.TemporaryDirectory() as outside_tmp:
            outside = Path(outside_tmp).resolve()
            cwds = (
                REPO_ROOT,
                REPO_ROOT / "common-plugins" / "scripts",
                REPO_ROOT / "agy-plugins" / "token-usage" / "scripts",
                outside,
            )
            for script_name, tool_name, rel_plugin in self.INSTALL_SCRIPTS:
                script_path = SCRIPTS_DIR / script_name
                expected = str(REPO_ROOT / rel_plugin)
                for cwd in cwds:
                    with self.subTest(script=script_name, cwd=str(cwd)):
                        res = self._run_install_dev(
                            script_path,
                            tool_name,
                            cwd,
                            extra_env={"CDPATH": f".:{outside}"},
                        )
                        self.assertEqual(res.returncode, 0, res.stderr)
                        self.assertIn(expected, res.stdout)

    @unittest.skipIf(os.name == "nt", "POSIX shell scripts require sh/bash")
    def test_symlinked_script_prefers_current_working_tree_and_falls_back(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp).resolve()
            fake_repo = _make_fake_repo(tmp_path / "other-worktree")
            fake_sub = fake_repo / "agy-plugins" / "token-usage"
            outside = tmp_path / "outside"
            outside.mkdir()
            link_dir = tmp_path / "links"
            link_dir.mkdir()

            for script_name, tool_name, rel_plugin in self.INSTALL_SCRIPTS:
                link = link_dir / script_name
                link.symlink_to(SCRIPTS_DIR / script_name)

                with self.subTest(script=script_name, mode="working-tree"):
                    res = self._run_install_dev(link, tool_name, fake_sub)
                    self.assertEqual(res.returncode, 0, res.stderr)
                    self.assertIn(str(fake_repo / rel_plugin), res.stdout)

                with self.subTest(script=script_name, mode="outside-fallback"):
                    res = self._run_install_dev(link, tool_name, outside)
                    self.assertEqual(res.returncode, 0, res.stderr)
                    self.assertIn(str(REPO_ROOT / rel_plugin), res.stdout)

    @unittest.skipIf(os.name == "nt", "POSIX shell scripts require sh/bash")
    def test_copied_script_outside_repo_errors_cleanly_on_install_dev(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp).resolve()
            for script_name, tool_name, _ in self.INSTALL_SCRIPTS:
                copied = tmp_path / script_name
                shutil.copy2(SCRIPTS_DIR / script_name, copied)
                with self.subTest(script=script_name):
                    res = self._run_install_dev(copied, tool_name, tmp_path)
                    self.assertNotEqual(res.returncode, 0)
                    self.assertIn("repository root", res.stderr)

    @unittest.skipIf(os.name == "nt", "POSIX shell scripts require sh/bash")
    def test_uninstall_preserves_data_and_guards_purge_targets(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp).resolve()
            calls_log = tmp_path / "calls.log"
            bin_dir = tmp_path / "bin"
            _make_stub_bin(bin_dir, ("agy", "claude", "codex"), log_path=calls_log)
            site_dir = tmp_path / "stub_site"
            _make_fake_pwd_site(site_dir)

            # Completely disposable fake account home (never touch real user home).
            fake_real_home = tmp_path / "fake_real_home"
            iso_home = tmp_path / "iso_home"
            iso_rollups = tmp_path / "iso_rollups"
            iso_claude = tmp_path / "iso_claude"
            iso_codex = tmp_path / "iso_codex"
            iso_agy = tmp_path / "iso_agy"
            for d in (fake_real_home, iso_home, iso_rollups, iso_claude, iso_codex, iso_agy):
                d.mkdir(parents=True)

            # Seed canaries & recording admin doubles in fake_real_home.
            canaries: dict[Path, str] = {}
            for rel, content in (
                ("Library/Application Support/token-usage/rollups/keep.sqlite3", "mac-rollup"),
                (".local/share/token-usage/rollups/keep.sqlite3", "xdg-rollup"),
                (".gemini/antigravity/canary.txt", "agy-state"),
                (".claude/plugins/data/token-usage-teds-token-usage/history_index.sqlite3", "claude-history"),
                (".claude/plugins/data/token-usage-teds-token-usage/preferences.json", '{"statusline": true}'),
                (".codex/plugins/data/token-usage/history_index.sqlite3", "codex-history"),
            ):
                p = fake_real_home / rel
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text(content, encoding="utf-8")
                canaries[p] = content

            _make_recording_admin(
                fake_real_home / ".gemini" / "config" / "plugins" / "token-usage" / "scripts" / "token_usage_admin.py",
                calls_log,
            )
            _make_recording_admin(
                fake_real_home / ".claude" / "plugins" / "local-marketplaces" / "teds-token-usage" / "releases" / "1" / "scripts" / "token_usage_admin.py",
                calls_log,
            )
            _make_recording_admin(
                fake_real_home / ".codex" / "plugins" / "local-marketplaces" / "teds-token-usage" / "scripts" / "token_usage_admin.py",
                calls_log,
            )

            # Isolated recording admin doubles for the success case.
            _make_recording_admin(
                iso_home / ".gemini" / "config" / "plugins" / "token-usage" / "scripts" / "token_usage_admin.py",
                calls_log,
            )
            _make_recording_admin(
                iso_claude / "plugins" / "local-marketplaces" / "teds-token-usage" / "releases" / "1" / "scripts" / "token_usage_admin.py",
                calls_log,
            )
            _make_recording_admin(
                iso_codex / "plugins" / "local-marketplaces" / "teds-token-usage" / "scripts" / "token_usage_admin.py",
                calls_log,
            )

            base_env = {
                "PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}",
                "PYTHONPATH": str(site_dir),
                "TEST_FAKE_REAL_HOME": str(fake_real_home),
            }

            def assert_canaries_intact() -> None:
                for p, expected in canaries.items():
                    self.assertTrue(p.exists(), f"canary deleted: {p}")
                    self.assertEqual(p.read_text(encoding="utf-8"), expected, f"canary modified: {p}")

            def read_calls() -> str:
                return calls_log.read_text(encoding="utf-8") if calls_log.exists() else ""

            def reset_calls() -> None:
                if calls_log.exists():
                    calls_log.unlink()

            # 1. Default uninstall preserves data and passes --keep-data on Claude.
            iso_env = {
                **base_env,
                "HOME": str(iso_home),
                "TOKEN_USAGE_ROLLUP_DIR": str(iso_rollups),
                "CLAUDE_CONFIG_DIR": str(iso_claude),
                "CODEX_HOME": str(iso_codex),
                "ANTIGRAVITY_APP_DATA_DIR": str(iso_agy),
            }
            reset_calls()
            res_cl = subprocess.run(
                [str(SCRIPTS_DIR / "install-claude-token-usage.sh"), "uninstall"],
                cwd=tmp_path,
                env=iso_env,
                capture_output=True,
                text=True,
                timeout=20,
                check=False,
            )
            self.assertEqual(res_cl.returncode, 0, res_cl.stderr)
            self.assertIn("claude plugin uninstall --keep-data token-usage@teds-token-usage", res_cl.stdout)
            self.assertNotIn("admin ", read_calls())
            assert_canaries_intact()

            for script_name in ("install-agy-token-usage.sh", "install-codex-token-usage.sh"):
                reset_calls()
                res = subprocess.run(
                    [str(SCRIPTS_DIR / script_name), "uninstall"],
                    cwd=tmp_path,
                    env=iso_env,
                    capture_output=True,
                    text=True,
                    timeout=20,
                    check=False,
                )
                self.assertEqual(res.returncode, 0, res.stderr)
                self.assertNotIn("admin ", read_calls())
                assert_canaries_intact()

            # 2. Non-TTY --purge-data must refuse whenever ANY target is live or lookup fails.
            refused_cases: list[tuple[str, str, dict[str, str]]] = [
                ("agy-unisolated", "install-agy-token-usage.sh", {"HOME": str(fake_real_home)}),
                ("claude-unisolated", "install-claude-token-usage.sh", {"HOME": str(fake_real_home)}),
                ("codex-unisolated", "install-codex-token-usage.sh", {"HOME": str(fake_real_home)}),
                ("agy-rollup-only", "install-agy-token-usage.sh", {"HOME": str(fake_real_home), "TOKEN_USAGE_ROLLUP_DIR": str(iso_rollups)}),
                ("agy-appdata-no-home-iso", "install-agy-token-usage.sh", {"HOME": str(fake_real_home), "TOKEN_USAGE_ROLLUP_DIR": str(iso_rollups), "ANTIGRAVITY_APP_DATA_DIR": str(iso_agy)}),
                ("claude-rollup-only", "install-claude-token-usage.sh", {"HOME": str(fake_real_home), "TOKEN_USAGE_ROLLUP_DIR": str(iso_rollups)}),
                ("claude-config-only", "install-claude-token-usage.sh", {"HOME": str(fake_real_home), "CLAUDE_CONFIG_DIR": str(iso_claude)}),
                ("claude-explicit-live-default", "install-claude-token-usage.sh", {"HOME": str(fake_real_home), "TOKEN_USAGE_ROLLUP_DIR": str(iso_rollups), "CLAUDE_CONFIG_DIR": str(fake_real_home / ".claude")}),
                ("claude-live-plugin-data", "install-claude-token-usage.sh", {**iso_env, "CLAUDE_PLUGIN_DATA": str(fake_real_home / ".claude" / "plugins" / "data" / "token-usage-teds-token-usage")}),
                ("claude-live-rollup-override", "install-claude-token-usage.sh", {**iso_env, "TOKEN_USAGE_ROLLUP_DIR": str(fake_real_home / ".local" / "share" / "token-usage" / "rollups")}),
                ("codex-rollup-only", "install-codex-token-usage.sh", {"HOME": str(fake_real_home), "TOKEN_USAGE_ROLLUP_DIR": str(iso_rollups)}),
                ("codex-home-only", "install-codex-token-usage.sh", {"HOME": str(fake_real_home), "CODEX_HOME": str(iso_codex)}),
                ("codex-explicit-live-default", "install-codex-token-usage.sh", {"HOME": str(fake_real_home), "TOKEN_USAGE_ROLLUP_DIR": str(iso_rollups), "CODEX_HOME": str(fake_real_home / ".codex")}),
                ("codex-live-plugin-data", "install-codex-token-usage.sh", {**iso_env, "TOKEN_USAGE_PLUGIN_DATA": str(fake_real_home / ".codex" / "plugins" / "data" / "token-usage")}),
                ("agy-pwd-fail", "install-agy-token-usage.sh", {**iso_env, "TEST_PWD_FAIL": "1"}),
                ("claude-pwd-fail", "install-claude-token-usage.sh", {**iso_env, "TEST_PWD_FAIL": "1"}),
                ("codex-pwd-fail", "install-codex-token-usage.sh", {**iso_env, "TEST_PWD_FAIL": "1"}),
            ]
            for label, script_name, extra in refused_cases:
                with self.subTest(refused=label):
                    reset_calls()
                    env = {**base_env, **extra}
                    res_p = subprocess.run(
                        [str(SCRIPTS_DIR / script_name), "uninstall", "--purge-data"],
                        cwd=tmp_path,
                        env=env,
                        stdin=subprocess.DEVNULL,
                        capture_output=True,
                        text=True,
                        timeout=20,
                        check=False,
                    )
                    self.assertNotEqual(res_p.returncode, 0, f"{label} unexpectedly succeeded")
                    self.assertIn("refusing --purge-data", res_p.stderr)
                    self.assertEqual(read_calls(), "", f"{label} invoked destructive commands: {read_calls()}")
                    assert_canaries_intact()

            # 3. Declined interactive confirmation via PTY must abort with zero destructive calls.
            if pty is not None:
                for script_name, _, _ in self.INSTALL_SCRIPTS:
                    with self.subTest(declined_tty=script_name):
                        reset_calls()
                        env = {**base_env, "HOME": str(fake_real_home)}
                        rc, out = _run_with_pty(
                            [str(SCRIPTS_DIR / script_name), "uninstall", "--purge-data"],
                            cwd=tmp_path,
                            env=env,
                            input_bytes=b"n\n",
                        )
                        self.assertEqual(rc, 2, out)
                        self.assertIn("Aborted.", out)
                        self.assertEqual(read_calls(), "", f"declined TTY invoked commands: {read_calls()}")
                        assert_canaries_intact()

            # 4. Fully isolated --purge-data succeeds against recording doubles only.
            for script_name, tool_name, _ in self.INSTALL_SCRIPTS:
                with self.subTest(isolated_purge=script_name):
                    reset_calls()
                    res_ok = subprocess.run(
                        [str(SCRIPTS_DIR / script_name), "uninstall", "--purge-data"],
                        cwd=tmp_path,
                        env=iso_env,
                        stdin=subprocess.DEVNULL,
                        capture_output=True,
                        text=True,
                        timeout=20,
                        check=False,
                    )
                    self.assertEqual(res_ok.returncode, 0, res_ok.stderr)
                    logged = read_calls()
                    self.assertIn("admin prepare-uninstall --yes --remove-state", logged)
                    self.assertIn(f"{tool_name} plugin ", logged)
                    assert_canaries_intact()

    def test_user_docs_and_skills_never_reference_dev_install_scripts(self) -> None:
        for variant in ("agy-plugins/token-usage", "claude-plugins/token-usage", "codex-plugins/token-usage"):
            for rel in ("README.md", "skills/token-usage/SKILL.md"):
                p = REPO_ROOT / variant / rel
                txt = p.read_text(encoding="utf-8")
                self.assertNotIn("common-plugins/scripts/", txt, str(p))
                self.assertNotIn("install-agy-token-usage.sh", txt, str(p))
                self.assertNotIn("install-claude-token-usage.sh", txt, str(p))
                self.assertNotIn("install-codex-token-usage.sh", txt, str(p))


class TestRunAllTestsAndSyncEnvDirectoryIndependence(unittest.TestCase):
    @unittest.skipIf(os.name == "nt", "POSIX shell scripts require sh/bash")
    def test_run_all_tests_help_from_subdirectory(self) -> None:
        res = subprocess.run(
            [str(SCRIPTS_DIR / "run_all_tests.sh"), "--help"],
            cwd=REPO_ROOT / "agy-plugins" / "token-usage",
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("Usage: common-plugins/scripts/run_all_tests.sh", res.stdout)

    @unittest.skipIf(os.name == "nt", "POSIX shell scripts require sh/bash")
    def test_copied_run_all_tests_outside_repo_errors_cleanly(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp).resolve()
            copied = tmp_path / "run_all_tests.sh"
            shutil.copy2(SCRIPTS_DIR / "run_all_tests.sh", copied)
            res = subprocess.run(
                [str(copied)],
                cwd=tmp_path,
                capture_output=True,
                text=True,
                timeout=20,
                check=False,
            )
            self.assertNotEqual(res.returncode, 0)
            self.assertIn("repository root", res.stderr)

    @unittest.skipIf(os.name == "nt", "POSIX shell scripts require sh/bash")
    def test_sync_rollup_env_from_subdirectory_and_outside_repo(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp).resolve()
            rollup_dir = tmp_path / "rollups"
            for cwd in (
                REPO_ROOT / "agy-plugins" / "token-usage" / "scripts",
                tmp_path,
            ):
                with self.subTest(cwd=str(cwd)):
                    res = subprocess.run(
                        [
                            str(SCRIPTS_DIR / "sync-rollup-env.sh"),
                            "--dir",
                            str(rollup_dir),
                            "--target",
                            "shell",
                        ],
                        cwd=cwd,
                        capture_output=True,
                        text=True,
                        timeout=20,
                        check=False,
                    )
                    self.assertEqual(res.returncode, 0, res.stderr)
                    self.assertEqual(
                        res.stdout.strip(),
                        f"export TOKEN_USAGE_ROLLUP_DIR='{rollup_dir}'",
                    )

    @unittest.skipIf(os.name == "nt", "POSIX shell scripts require sh/bash")
    def test_claude_install_script_stops_on_uninstall_or_marketplace_errors(self) -> None:
        script = SCRIPTS_DIR / "install-claude-token-usage.sh"
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp).resolve()
            bin_dir = tmp_path / "bin"
            bin_dir.mkdir()
            log_path = tmp_path / "calls.log"
            claude_bin = bin_dir / "claude"
            claude_bin.write_text(
                '#!/bin/sh\n'
                f'echo "claude $*" >> "{log_path}"\n'
                'if [ "$1 $2 $3" = "plugin marketplace add" ] && [ "${FAIL_MP_ADD:-0}" = "1" ]; then\n'
                '    echo "add boom" >&2; exit 1\n'
                'fi\n'
                'if [ "$1 $2" = "plugin uninstall" ] && [ "${FAIL_UNINSTALL:-0}" = "1" ]; then\n'
                '    echo "uninstall boom" >&2; exit 1\n'
                'fi\n'
                'if [ "$1 $2 $3" = "plugin list --json" ]; then\n'
                '    printf "%s\\n" "${LIST_JSON:-[]}"\n'
                '    exit 0\n'
                'fi\n'
                'echo "claude $*"\n',
                encoding="utf-8",
            )
            claude_bin.chmod(0o755)
            base_env = {
                "HOME": str(tmp_path / "home"),
                "CLAUDE_CONFIG_DIR": str(tmp_path / "claude"),
                "PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}",
            }

            # marketplace add failure must NOT trigger marketplace remove
            for action in ("install", "install-dev"):
                log_path.write_text("", encoding="utf-8")
                res = subprocess.run(
                    [str(script), action],
                    cwd=REPO_ROOT,
                    env={**base_env, "FAIL_MP_ADD": "1"},
                    capture_output=True,
                    text=True,
                    timeout=20,
                    check=False,
                )
                self.assertNotEqual(res.returncode, 0)
                self.assertNotIn("marketplace remove", log_path.read_text(encoding="utf-8"))

            # uninstall failure must NOT trigger marketplace remove
            log_path.write_text("", encoding="utf-8")
            res = subprocess.run(
                [str(script), "uninstall"],
                cwd=tmp_path,
                env={**base_env, "FAIL_UNINSTALL": "1"},
                capture_output=True,
                text=True,
                timeout=20,
                check=False,
            )
            self.assertNotEqual(res.returncode, 0)
            self.assertNotIn("marketplace remove", log_path.read_text(encoding="utf-8"))

            # remaining registration in teds-token-usage must block marketplace remove
            log_path.write_text("", encoding="utf-8")
            res = subprocess.run(
                [str(script), "uninstall"],
                cwd=tmp_path,
                env={
                    **base_env,
                    "LIST_JSON": '[{"id":"token-usage@teds-token-usage","scope":"local"}]',
                },
                capture_output=True,
                text=True,
                timeout=20,
                check=False,
            )
            self.assertNotEqual(res.returncode, 0)
            self.assertIn("remaining registration", res.stderr)
            self.assertNotIn("marketplace remove", log_path.read_text(encoding="utf-8"))

            # non-JSON list output must block marketplace remove
            log_path.write_text("", encoding="utf-8")
            res = subprocess.run(
                [str(script), "uninstall"],
                cwd=tmp_path,
                env={**base_env, "LIST_JSON": "not-json"},
                capture_output=True,
                text=True,
                timeout=20,
                check=False,
            )
            self.assertNotEqual(res.returncode, 0)
            self.assertNotIn("marketplace remove", log_path.read_text(encoding="utf-8"))

    def test_plugin_readmes_have_balanced_code_fences(self) -> None:
        for variant in ("agy-plugins", "claude-plugins", "codex-plugins"):
            readme = REPO_ROOT / variant / "token-usage" / "README.md"
            text = readme.read_text(encoding="utf-8")
            in_fence = False
            for lineno, line in enumerate(text.splitlines(), 1):
                stripped = line.lstrip()
                if stripped.startswith("```"):
                    if in_fence:
                        self.assertEqual(
                            stripped.strip(),
                            "```",
                            f"{readme}:{lineno}: closing fence has trailing prose: {line!r}",
                        )
                        in_fence = False
                    else:
                        in_fence = True
            self.assertFalse(in_fence, f"{readme}: unclosed code fence at end of file")


if __name__ == "__main__":
    unittest.main()
