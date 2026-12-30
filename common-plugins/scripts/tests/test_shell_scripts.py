#!/usr/bin/env python3
"""Tests verifying common-plugins/scripts/*.sh work from any directory."""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]
SCRIPTS_DIR = REPO_ROOT / "common-plugins" / "scripts"


def _make_stub_bin(bin_dir: Path, names: tuple[str, ...]) -> None:
    bin_dir.mkdir(parents=True, exist_ok=True)
    for name in names:
        tool = bin_dir / name
        tool.write_text(f'#!/bin/sh\necho "{name} $*"\n', encoding="utf-8")
        tool.chmod(0o755)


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


class TestRunAllTestsAndSyncEnvDirectoryIndependence(unittest.TestCase):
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


if __name__ == "__main__":
    unittest.main()
