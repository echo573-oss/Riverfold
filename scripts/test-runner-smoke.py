"""在临时小仓库中验收测试入口，不启动主服务或调用真设备。"""

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest


SCRIPTS = Path(__file__).resolve().parent
POWERSHELL = shutil.which("powershell")
PYTHON = Path(sys.executable)


@unittest.skipUnless(POWERSHELL and shutil.which("node"), "需要 Windows PowerShell 和 Node")
class RunnerSmokeTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="aionshome-runner-smoke-")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.scripts = self.root / "scripts"
        self.scripts.mkdir()
        for filename in ("run-tests.ps1", "test-runner-python.py", "test-runner-node.cjs"):
            shutil.copy2(SCRIPTS / filename, self.scripts / filename)
        self.server = self.root / "aion-chat"
        self.server.mkdir()

    def attach_python_venv(self):
        """在临时小仓库里准备最小可运行的 Python 与隔离 stub（config / database）。"""
        venv_scripts = self.root / ".venv" / "Scripts"
        venv_scripts.mkdir(parents=True, exist_ok=True)
        # 用轻薄包装 .exe 会较复杂，直接复制 venv 同目录链接或使用系统/当前 venv 根目录联接。
        real_venv = SCRIPTS.parent / ".venv"
        if real_venv.exists():
            shutil.rmtree(self.root / ".venv")
            subprocess.run(
                ["cmd", "/c", "mklink", "/J", str(self.root / ".venv"), str(real_venv)],
                check=True, capture_output=True, timeout=15,
            )
            self.addCleanup(lambda: subprocess.run(
                ["cmd", "/c", "rmdir", str(self.root / ".venv")],
                capture_output=True, check=False, timeout=15,
            ))
        else:
            self.skipTest("需要仓库 .venv")
        (self.server / "config.py").write_text(
            "import os\nfrom pathlib import Path\n"
            "DATA_DIR = Path(os.environ['AIONSHOME_DATA_DIR'])\n"
            "DB_PATH = DATA_DIR / 'chat.db'\n",
            encoding="utf-8",
        )
        (self.server / "database.py").write_text(
            "import config\nDB_PATH = config.DB_PATH\n",
            encoding="utf-8",
        )

    def invoke(self, *args, env=None, timeout=60):
        return subprocess.run(
            [POWERSHELL, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File",
             str(self.scripts / "run-tests.ps1"), *args],
            cwd=self.root,
            env=env,
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )

    def test_required_module_and_fresh_junit_report(self):
        (self.server / "test_unit.js").write_text("require('node:test')('unit', () => {});\n")
        (self.server / "test_ui.js").write_text("// playwright\nthrow Error('wrong profile');\n")
        (self.scripts / "test-profiles.json").write_text(json.dumps({
            "mainUnittest": ["test_main.py"], "mainPytest": ["test_main.py"],
            "mainJs": ["test_unit.js"], "loungePytest": ["test_lounge.py"],
        }))
        android = self.root / "AionApp"
        wrapper = android / "gradle" / "wrapper"
        wrapper.mkdir(parents=True)
        (wrapper / "gradle-wrapper.jar").touch()
        (wrapper / "gradle-wrapper.properties").touch()
        (android / "local.properties").touch()
        (android / "gradlew.bat").write_text("@exit /b 0\n")
        old = android / "app" / "build" / "test-results" / "testDebugUnitTest"
        old.mkdir(parents=True)
        (old / "TEST-stale.xml").write_text('<testsuite><testcase name="stale"/></testsuite>')
        jdk = self.root / "fake-jdk"
        (jdk / "bin").mkdir(parents=True)
        for tool in ("java.exe", "javac.exe"):
            (jdk / "bin" / tool).touch()

        result = self.invoke("-Profile", "fast", env={**os.environ, "JAVA_HOME": str(jdk)})
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("找不到会客室 Python", result.stdout)
        self.assertIn("未生成本次测试报告（退出码 0）", result.stdout)
        self.assertRegex(result.stdout, r"node:test\s+1\s+0\s+0\s+")
        self.assertNotIn("wrong profile", result.stdout)

    def test_all_skipped_and_no_matching_files_are_not_passes(self):
        (self.server / "test_skipped.js").write_text("require('node:test').skip('skipped', () => {});\n")
        for pattern, expected in (
            ("test_skipped", "全部跳过"),
            ("test_not_here", "没有匹配的测试文件"),
        ):
            with self.subTest(pattern=pattern):
                result = self.invoke("-Suite", "js", "-Filter", pattern)
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertIn(expected, result.stdout)

    def test_python_timeout_dumps_stack_and_counts_as_failure(self):
        self.attach_python_venv()
        (self.server / "test_hang.py").write_text(
            "import time, unittest\n"
            "class HangTests(unittest.TestCase):\n"
            "    def test_never_returns(self):\n"
            "        time.sleep(30)\n",
            encoding="utf-8",
        )
        result = self.invoke("-Name", "test_hang", "-TestTimeoutSeconds", "2", "-SuiteTimeoutSeconds", "15")
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("TIMEOUT:", result.stdout)
        self.assertIn("test_never_returns", result.stdout)
        self.assertIn("超时", result.stdout)
        self.assertIn("RESULT: FAIL", result.stdout)

    def test_python_leaked_non_daemon_thread_counts_as_failure(self):
        self.attach_python_venv()
        (self.server / "test_leak.py").write_text(
            "import threading, time, unittest\n"
            "class LeakTests(unittest.TestCase):\n"
            "    def test_leaks_thread(self):\n"
            "        t = threading.Thread(target=time.sleep, args=(30,), daemon=False, name='leaked-worker')\n"
            "        t.start()\n",
            encoding="utf-8",
        )
        result = self.invoke("-Name", "test_leak", "-TestTimeoutSeconds", "5", "-SuiteTimeoutSeconds", "15")
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("leaked-worker", result.stdout)
        self.assertIn("资源泄漏", result.stdout)
        self.assertIn("RESULT: FAIL", result.stdout)

    def test_node_lingering_timer_times_out_and_cleans_up_as_failure(self):
        (self.server / "test_lingering.js").write_text(
            "const test = require('node:test');\n"
            "test('keeps event loop alive', () => { setInterval(() => {}, 1000); });\n",
            encoding="utf-8",
        )
        result = self.invoke(
            "-Suite", "js", "-Filter", "test_lingering",
            "-TestTimeoutSeconds", "2", "-SuiteTimeoutSeconds", "4",
        )
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("超时", result.stdout)
        self.assertIn("RESULT: FAIL", result.stdout)

    def test_git_config_env_isolation_and_checkpoint_resume_fault_isolation(self):
        self.attach_python_venv()
        marker = self.root / "a_runs.txt"
        (self.server / "test_a_ok.py").write_text(
            "import os, pathlib, unittest\n"
            "class OkTests(unittest.TestCase):\n"
            "    def test_clean_git_env_and_record(self):\n"
            "        assert 'GIT_CONFIG_COUNT' not in os.environ\n"
            "        assert 'GIT_CONFIG_VALUE_0' not in os.environ\n"
            f"        p = pathlib.Path({str(marker)!r})\n"
            "        p.write_text((p.read_text() if p.exists() else '') + 'run\\n', encoding='utf-8')\n",
            encoding="utf-8",
        )
        (self.server / "test_b_hang.py").write_text(
            "import time, unittest\n"
            "class HangTests(unittest.TestCase):\n"
            "    def test_timeout(self):\n"
            "        time.sleep(30)\n",
            encoding="utf-8",
        )
        (self.server / "test_c_ok.py").write_text(
            "import unittest\n"
            "class ThirdTests(unittest.TestCase):\n"
            "    def test_still_runs_after_timeout(self):\n"
            "        self.assertTrue(True)\n",
            encoding="utf-8",
        )
        ckpt = self.root / "ckpt"
        polluted_env = {
            **os.environ,
            "GIT_CONFIG_COUNT": "1",
            "GIT_CONFIG_KEY_0": "core.sshCommand",
            "GIT_CONFIG_VALUE_0": "",
        }
        first = self.invoke(
            "-Suite", "python", "-ChunkSize", "1", "-CheckpointDir", str(ckpt),
            "-TestTimeoutSeconds", "2", "-SuiteTimeoutSeconds", "15",
            env=polluted_env,
        )
        self.assertEqual(first.returncode, 1, first.stdout + first.stderr)
        summary = json.loads((ckpt / "summary.json").read_text(encoding="utf-8"))
        # chunk 0 passed, chunk 1 timed out (fault isolated), chunk 2 STILL ran and passed!
        self.assertEqual(summary["totals"]["passed"], 2)
        self.assertEqual(summary["totals"]["failed"], 1)
        self.assertEqual(summary["totals"]["timedOutUnits"], 1)
        self.assertEqual(len(marker.read_text(encoding="utf-8").splitlines()), 1)

        # 删除失败分片 checkpoint 后用 -Resume 续跑，验证已通过分片不会被重复执行。
        (ckpt / "suite-00-chunk-01.json").unlink()
        (self.server / "test_b_hang.py").write_text(
            "import unittest\nclass HangTests(unittest.TestCase):\n    def test_fixed(self): self.assertTrue(True)\n",
            encoding="utf-8",
        )
        resumed = self.invoke(
            "-Suite", "python", "-ChunkSize", "1", "-CheckpointDir", str(ckpt), "-Resume",
            "-TestTimeoutSeconds", "5", "-SuiteTimeoutSeconds", "15",
            env=polluted_env,
        )
        self.assertEqual(resumed.returncode, 0, resumed.stdout + resumed.stderr)
        self.assertEqual(len(marker.read_text(encoding="utf-8").splitlines()), 1)
        summary2 = json.loads((ckpt / "summary.json").read_text(encoding="utf-8"))
        self.assertEqual(summary2["totals"]["passed"], 3)
        self.assertEqual(summary2["totals"]["failed"], 0)


if __name__ == "__main__":
    unittest.main()
