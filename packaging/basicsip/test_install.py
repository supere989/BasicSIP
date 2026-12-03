"""Exercise real install paths with a small offline stand-in for the compiler."""

import argparse
from pathlib import Path
import os
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import install


class InstallTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="BasicSIP install tests ")
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name) / "home"
        self.data = Path(self.tmp.name) / "data"
        env = patch.dict(os.environ, HOME=str(self.home), XDG_DATA_HOME=str(self.data))
        self.addCleanup(env.stop)
        env.start()
        self.root = self.data / "basicsip/install"
        self.cli = self.home / ".local/bin/basicsip"
        self.desktop = self.data / "applications" / install.DESKTOP
        self.fingerprint = b"first revision"
        self.builds = []
        self.fail = False
        for name, effect in (("build_environment", lambda *_: ({}, [])),
                             ("output", self.git_result), ("build_bundle", self.build)):
            mock = patch.object(install, name, side_effect=effect)
            self.addCleanup(mock.stop)
            mock.start()

    def git_result(self, command, **kwargs):
        if command[1] == "rev-parse":
            return b"ab00112233445566778899acfdefab0011223344\n"
        return self.fingerprint

    def build(self, work, release, launcher, captions, env, ssl):
        self.builds.append((release, captions))
        if self.fail:
            raise install.InstallError("Build failed.")
        release.mkdir()
        (release / "basicsip").write_text("generated CLI")
        (release / install.DESKTOP).write_text(f'Exec="{launcher}"\n')
        if captions:
            (release / "models").mkdir()
            (release / "models/ggml-base.en.bin").touch()

    def run_install(self, captions=False):
        install.install(argparse.Namespace(install_deps=False, with_captions=captions))

    def test_repeat_and_upgrade_leave_original_release_and_profile(self):
        profile = self.home / ".basicsip/config"
        profile.parent.mkdir(parents=True)
        profile.write_text("settings to preserve")
        self.run_install()
        first = self.cli.resolve().parent
        self.assertEqual(first, self.desktop.resolve().parent)
        desktop_entry = self.desktop.read_text()
        self.assertEqual(desktop_entry, f'Exec="{self.root / "current/basicsip"}"\n')
        self.run_install()
        self.assertEqual(len(self.builds), 1)
        self.fingerprint = b"updated source"
        self.run_install()
        self.assertEqual(len(self.builds), 2)
        self.assertNotEqual(first, self.cli.resolve().parent)
        self.assertTrue((first / "basicsip").is_file())
        self.assertEqual(self.desktop.read_text(), desktop_entry)
        self.assertEqual(profile.read_text(), "settings to preserve")

    def test_foreign_launcher_cannot_be_taken_over(self):
        self.desktop.parent.mkdir(parents=True)
        self.desktop.symlink_to("/nonexistent/other-phone")
        with self.assertRaisesRegex(install.InstallError, "another installation"):
            self.run_install()
        self.assertEqual(self.desktop.readlink(), Path("/nonexistent/other-phone"))
        self.assertFalse(self.root.exists())
        self.assertEqual(self.builds, [])

    def test_failed_upgrade_leaves_both_launchers_active(self):
        self.run_install()
        installed = self.cli.resolve().parent
        self.fingerprint = b"broken source"
        self.fail = True
        with self.assertRaisesRegex(install.InstallError, "Build failed"):
            self.run_install()
        self.assertEqual(self.cli.resolve().parent, installed)
        self.assertEqual(self.desktop.resolve().parent, installed)

    def test_captions_are_opt_in_and_persist_on_upgrade(self):
        self.run_install()
        self.run_install(captions=True)
        self.run_install()
        self.fingerprint = b"new revision"
        self.run_install()
        self.assertEqual([captions for _, captions in self.builds], [False, True, True])
        self.assertTrue((self.cli.resolve().parent / "models/ggml-base.en.bin").is_file())

    def test_unowned_install_root_is_rejected(self):
        self.root.mkdir(parents=True)
        (self.root / "owner").write_text("other project")
        with self.assertRaisesRegex(install.InstallError, "not managed"):
            self.run_install()
        self.assertEqual(self.builds, [])

    def test_another_install_holds_lock(self):
        self.root.parent.mkdir(parents=True)
        with install.install_lock(self.root):
            with self.assertRaisesRegex(install.InstallError, "Another BasicSIP install"):
                self.run_install()
        self.assertEqual(self.builds, [])


class DependenciesTest(unittest.TestCase):
    def test_apt_keeps_an_installed_wallet(self):
        def package_status(cmd, **options):
            if cmd[-1] == "libkf5wallet-bin":
                return subprocess.CompletedProcess(cmd, 0, stdout=b"install ok installed")
            return subprocess.CompletedProcess(cmd, 1, stdout=b"")

        with patch.object(install.subprocess, "run", side_effect=package_status) as probe:
            self.assertEqual(install.apt_wallet_packages(), [])
        self.assertTrue(all(call.args[0][0] == "dpkg-query" for call in probe.call_args_list))

    def test_arch_keeps_an_installed_zlib_provider(self):
        with (patch.object(install.platform, "freedesktop_os_release", return_value={"ID": "arch"}),
              patch.object(install.subprocess, "run",
                           return_value=subprocess.CompletedProcess(["pacman", "-T", "zlib"], 0)),
              patch.object(install, "run") as package_manager):
            install.install_dependencies(captions=False)
        command, = package_manager.call_args.args
        self.assertEqual(command[:4], ["sudo", "pacman", "-S", "--needed"])
        self.assertIn("kwallet", command)
        self.assertNotIn("zlib", command)


if __name__ == "__main__":
    unittest.main()
