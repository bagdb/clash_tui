import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

import panel


class ShellIntegrationTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)
        self.rc = self.home / ".bashrc"
        self.env = {"HOME": temp.name, "PATH": os.environ["PATH"]}

    def install(self, name="project", check=True):
        project = self.home / name
        project.mkdir(exist_ok=True)
        shutil.copy(Path(__file__).resolve().parents[1] / "setup.sh", project)
        return subprocess.run(["bash", "setup.sh", "--shell-only"], cwd=project,
                              env=self.env, check=check, capture_output=True)

    def test_update_path_and_preserve_proxy(self):
        self.rc.write_bytes(b"# user settings")
        panel.set_system_proxy(True, self.home)
        original = self.rc.read_bytes()
        self.install()
        first = self.rc.read_bytes()
        self.install()
        self.assertEqual(self.rc.read_bytes(), first)
        name = "new 'dir $HOME"
        self.install(name)
        data = self.rc.read_bytes()
        self.assertTrue(data.startswith(original))
        self.assertEqual(data.count(b"# >>> clash_tui shell integration >>>"), 1)
        self.assertNotIn(b"/project/tui.sh", data)
        script = self.home / name / "tui.sh"
        script.write_text('#!/bin/bash\nprintf "%s\\n" "$@"\nexit 23\n')
        script.chmod(0o700)
        result = self.bash('clash-tui --help "two words" ""')
        self.assertEqual(result.stdout, "--help\ntwo words\n\n")
        self.assertEqual(result.returncode, 23)

    def bash(self, command):
        return subprocess.run(["bash", "-c", "source ~/.bashrc || exit 99\n" + command],
                              env=self.env, cwd=self.home, capture_output=True, text=True)

    def test_toggle_in_same_shell(self):
        self.install()
        original = self.rc.read_bytes()
        panel.set_system_proxy(True, self.home)
        (self.home / "on").write_bytes(self.rc.read_bytes())
        panel.set_system_proxy(False, self.home)
        self.assertEqual(self.rc.read_bytes(), original)
        (self.home / "off").write_bytes(original)
        script = self.home / "project/tui.sh"
        script.write_text('#!/bin/bash\ncp "$HOME/$1" "$HOME/.bashrc"\n')
        script.chmod(0o700)
        values = panel.proxy_environment(panel.MIXED_PORT)
        self.env.update(dict.fromkeys(values, "stale"))
        command = ["clash-tui on || exit 1"]
        command.extend(f'[[ ${key} == "{value}" ]] || exit 2' for key, value in values.items())
        command.append("clash-tui off || exit 3")
        command.extend(f'[[ ! -v {key} ]] || exit 4' for key in values)
        result = self.bash("\n".join(command))
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_reload_failure_status(self):
        self.install()
        script = self.home / "project/tui.sh"
        script.write_text('#!/bin/bash\necho "return 17" >> ~/.bashrc\nexit "$1"\n')
        script.chmod(0o700)
        result = self.bash('clash-tui 0\necho $?\nclash-tui 42')
        self.assertEqual(result.stdout, "17\n")
        self.assertEqual(result.returncode, 42)

    def test_incomplete_marker(self):
        original = b"# >>> clash_tui shell integration >>>\n# user settings"
        self.rc.write_bytes(original)
        self.assertNotEqual(self.install(check=False).returncode, 0)
        self.assertEqual(self.rc.read_bytes(), original)

    def test_source_shell_only(self):
        shutil.copy(Path(__file__).resolve().parents[1] / "setup.sh", self.home)
        self.rc.write_text("return 17\n")
        result = subprocess.run(["bash", "-c", """
            before=$SHELLOPTS
            source ./setup.sh --shell-only || exit 1
            [[ $before == "$SHELLOPTS" ]] || exit 2
            declare -F clash-tui || exit 3
            echo active
        """], env=self.env, cwd=self.home, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(result.stdout.endswith("active\n"))
        self.assertIn("clash-tui()", self.rc.read_text())

    def test_source_failure_returns(self):
        shutil.copy(Path(__file__).resolve().parents[1] / "setup.sh", self.home)
        self.rc.write_text("# >>> clash_tui shell integration >>>\n")
        result = self.bash("""
            before=$SHELLOPTS
            source ./setup.sh --shell-only
            [[ $? != 0 && $before == "$SHELLOPTS" ]] || exit 2
            echo survived
        """)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "survived\n")
