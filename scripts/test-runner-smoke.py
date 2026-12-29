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
        aar = android / "app" / "libs" / "sherpa-onnx-1.13.8.aar"
        aar.parent.mkdir(parents=True)
        aar.write_bytes(b"fake-aar")
        (android / "gradlew.bat").write_text('@echo %* > "%~dp0gradle-args.txt"\n@exit /b 0\n')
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
        # 快测的 Gradle 不留常驻进程，否则之后的构建会沿用已删除的本轮临时目录。
        gradle_args = (android / "gradle-args.txt").read_text(errors="replace").split()
        self.assertIn("--no-daemon", gradle_args)
        self.assertIn(":app:testDebugUnitTest", gradle_args)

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

        # 不手动删失败分片缓存，只修复失败测试文件并用相同参数 -Resume 续跑：
        # 失败分片自动重跑通过，未改动的已通过分片按有效指纹复用（不被重复执行）。
        (self.server / "test_b_hang.py").write_text(
            "import unittest\nclass HangTests(unittest.TestCase):\n    def test_fixed(self): self.assertTrue(True)\n",
            encoding="utf-8",
        )
        resumed = self.invoke(
            "-Suite", "python", "-ChunkSize", "1", "-CheckpointDir", str(ckpt), "-Resume",
            "-TestTimeoutSeconds", "2", "-SuiteTimeoutSeconds", "15",
            env=polluted_env,
        )
        self.assertEqual(resumed.returncode, 0, resumed.stdout + resumed.stderr)
        self.assertEqual(len(marker.read_text(encoding="utf-8").splitlines()), 1)
        summary2 = json.loads((ckpt / "summary.json").read_text(encoding="utf-8"))
        self.assertEqual(summary2["totals"]["passed"], 3)
        self.assertEqual(summary2["totals"]["failed"], 0)
        self.assertEqual(set(summary2["reusedUnits"]), {"suite-00-chunk-00", "suite-00-chunk-02"})
        self.assertEqual(summary2["rerunUnits"], ["suite-00-chunk-01"])

    def test_r1_resume_never_reuses_stale_pass_when_code_config_or_params_change(self):
        self.attach_python_venv()
        (self.root / "requirements.txt").write_text("pytest==9.2.0\n", encoding="utf-8")
        (self.server / "app_mod.py").write_text("VALUE = 42\n", encoding="utf-8")
        counter = self.root / "runs.txt"
        for idx, name in enumerate(("test_one.py", "test_two.py")):
            (self.server / name).write_text(
                "import pathlib, unittest, app_mod\n"
                "class AppTests(unittest.TestCase):\n"
                "    def test_val(self):\n"
                f"        p = pathlib.Path({str(counter)!r})\n"
                f"        p.write_text((p.read_text() if p.exists() else '') + '{idx}\\n', encoding='utf-8')\n"
                "        self.assertEqual(app_mod.VALUE, 42)\n",
                encoding="utf-8",
            )
        ckpt = self.root / "ckpt-r1"
        base_args = ("-Suite", "python", "-ChunkSize", "1", "-CheckpointDir", str(ckpt), "-SuiteTimeoutSeconds", "20")
        ok_run = self.invoke(*base_args, "-TestTimeoutSeconds", "5")
        self.assertEqual(ok_run.returncode, 0, ok_run.stdout + ok_run.stderr)
        self.assertEqual(len(counter.read_text(encoding="utf-8").splitlines()), 2)

        # 反例 1：改坏被测生产代码后 -Resume，必须全部失效重跑并返回 FAIL，绝不能假通过。
        (self.server / "app_mod.py").write_text("VALUE = 0\n", encoding="utf-8")
        broken_resume = self.invoke(*base_args, "-TestTimeoutSeconds", "5", "-Resume")
        self.assertEqual(broken_resume.returncode, 1, broken_resume.stdout + broken_resume.stderr)
        broken_summary = json.loads((ckpt / "summary.json").read_text(encoding="utf-8"))
        self.assertEqual(broken_summary["reusedUnits"], [])
        self.assertEqual(broken_summary["totals"]["failed"], 2)

        # 恢复生产代码并重跑通过，再验证运行参数、依赖声明和缺失指纹都会使缓存失效。
        (self.server / "app_mod.py").write_text("VALUE = 42\n", encoding="utf-8")
        recovered = self.invoke(*base_args, "-TestTimeoutSeconds", "5", "-Resume")
        self.assertEqual(recovered.returncode, 0, recovered.stdout + recovered.stderr)
        runs_before = len(counter.read_text(encoding="utf-8").splitlines())

        # 反例 2：修改运行参数（-TestTimeoutSeconds）必须重跑。
        param_changed = self.invoke(*base_args, "-TestTimeoutSeconds", "8", "-Resume")
        self.assertEqual(param_changed.returncode, 0, param_changed.stdout + param_changed.stderr)
        self.assertEqual(len(counter.read_text(encoding="utf-8").splitlines()), runs_before + 2)
        runs_before += 2

        # 反例 3：修改依赖声明（requirements.txt）必须重跑。
        (self.root / "requirements.txt").write_text("pytest==9.2.0\npsutil==7.2.2\n", encoding="utf-8")
        dep_changed = self.invoke(*base_args, "-TestTimeoutSeconds", "8", "-Resume")
        self.assertEqual(dep_changed.returncode, 0, dep_changed.stdout + dep_changed.stderr)
        self.assertEqual(len(counter.read_text(encoding="utf-8").splitlines()), runs_before + 2)
        runs_before += 2

        # 反例 4：删除缓存指纹字段后无法确认有效，必须重跑。
        unit0 = ckpt / "suite-00-chunk-00.json"
        data = json.loads(unit0.read_text(encoding="utf-8"))
        data.pop("fingerprint", None)
        unit0.write_text(json.dumps(data), encoding="utf-8")
        missing_fp = self.invoke(*base_args, "-TestTimeoutSeconds", "8", "-Resume")
        self.assertEqual(missing_fp.returncode, 0, missing_fp.stdout + missing_fp.stderr)
        self.assertEqual(len(counter.read_text(encoding="utf-8").splitlines()), runs_before + 1)

    def test_r2_large_suite_auto_chunks_by_default(self):
        for i in range(26):
            (self.server / f"test_auto_{i:02d}.js").write_text(
                f"require('node:test')('auto-{i}', () => {{}});\n",
                encoding="utf-8",
            )
        result = self.invoke("-Suite", "js", "-TestTimeoutSeconds", "10", "-SuiteTimeoutSeconds", "30")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("[1/3]", result.stdout)
        self.assertIn("[2/3]", result.stdout)
        self.assertIn("[3/3]", result.stdout)

    def test_r3_python_case_timeout_terminates_spawned_child_process(self):
        self.attach_python_venv()
        pid_file = self.root / "child.pid"
        (self.server / "test_spawn_hang.py").write_text(
            "import pathlib, subprocess, sys, time, unittest\n"
            "class SpawnHangTests(unittest.TestCase):\n"
            "    def test_spawns_and_hangs(self):\n"
            "        p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
            f"        pathlib.Path({str(pid_file)!r}).write_text(str(p.pid), encoding='utf-8')\n"
            "        time.sleep(60)\n",
            encoding="utf-8",
        )
        result = self.invoke("-Name", "test_spawn_hang", "-TestTimeoutSeconds", "2", "-SuiteTimeoutSeconds", "15")
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("TIMEOUT:", result.stdout)
        self.assertTrue(pid_file.exists(), "子进程 PID 未写入")
        child_pid = int(pid_file.read_text(encoding="utf-8").strip())
        try:
            import psutil
            self.assertFalse(psutil.pid_exists(child_pid), f"超时后子进程 {child_pid} 仍存活")
        except ImportError:
            pass

    def test_require_each_target_catches_silent_zero_case_files(self):
        self.attach_python_venv()
        # unittest：1 个正常 + 1 个空文件
        (self.server / "test_ut_ok.py").write_text(
            "import unittest\nclass Ok(unittest.TestCase):\n    def test_ok(self): self.assertTrue(True)\n",
            encoding="utf-8",
        )
        (self.server / "test_ut_empty.py").write_text("# 无用例\n", encoding="utf-8")
        ut_res = self.invoke("-Suite", "python", "-Filter", "test_ut_*")
        self.assertEqual(ut_res.returncode, 1, ut_res.stdout + ut_res.stderr)
        self.assertIn("test_ut_empty.py", ut_res.stdout)
        self.assertIn("含空文件", ut_res.stdout)

        # pytest：1 个正常 + 1 个空文件
        (self.server / "test_pt_ok.py").write_text("def test_ok():\n    assert True\n", encoding="utf-8")
        (self.server / "test_pt_empty.py").write_text("# 无用例\n", encoding="utf-8")
        pt_res = self.invoke("-Suite", "pytest", "-Filter", "test_pt_*")
        self.assertEqual(pt_res.returncode, 1, pt_res.stdout + pt_res.stderr)
        self.assertIn("test_pt_empty.py", pt_res.stdout)
        self.assertIn("含空文件", pt_res.stdout)

        # node:test：1 个正常 + 1 个空文件（Node 24 默认会对空文件伪造一条 pass）
        (self.server / "test_js_ok.js").write_text("require('node:test')('ok', () => {});\n", encoding="utf-8")
        (self.server / "test_js_empty.js").write_text("// 空测试文件\n", encoding="utf-8")
        js_res = self.invoke("-Suite", "js", "-Filter", "test_js_*")
        self.assertEqual(js_res.returncode, 1, js_res.stdout + js_res.stderr)
        self.assertIn("test_js_empty.js", js_res.stdout)
        self.assertIn("含空文件", js_res.stdout)

    def test_android_preflight_requires_sherpa_aar(self):
        (self.scripts / "test-profiles.json").write_text(json.dumps({
            "mainUnittest": [], "mainPytest": [], "mainJs": [], "loungePytest": [],
        }))
        android = self.root / "AionApp"
        wrapper = android / "gradle" / "wrapper"
        wrapper.mkdir(parents=True)
        (wrapper / "gradle-wrapper.jar").touch()
        (wrapper / "gradle-wrapper.properties").touch()
        (android / "local.properties").touch()
        (android / "gradlew.bat").write_text("@exit /b 0\n")
        jdk = self.root / "fake-jdk"
        (jdk / "bin").mkdir(parents=True)
        for tool in ("java.exe", "javac.exe"):
            (jdk / "bin" / tool).touch()

        missing_res = self.invoke("-Profile", "fast", "-PreflightOnly", env={**os.environ, "JAVA_HOME": str(jdk)})
        self.assertEqual(missing_res.returncode, 1, missing_res.stdout + missing_res.stderr)
        self.assertIn("sherpa-onnx-1.13.8.aar", missing_res.stdout)

        aar = android / "app" / "libs" / "sherpa-onnx-1.13.8.aar"
        aar.parent.mkdir(parents=True)
        aar.write_bytes(b"fake-aar")
        ok_res = self.invoke("-Profile", "fast", "-PreflightOnly", env={**os.environ, "JAVA_HOME": str(jdk)})
        self.assertIn("PREFLIGHT OK [Android / JVM JUnit]", ok_res.stdout)

    def test_summary_records_meta_and_cleans_active_heartbeat(self):
        (self.server / "test_meta.js").write_text("require('node:test')('meta', () => {});\n", encoding="utf-8")
        ckpt = self.root / "ckpt-meta"
        res = self.invoke("-Suite", "js", "-Filter", "test_meta", "-CheckpointDir", str(ckpt))
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertIn("META: commit=", res.stdout)
        self.assertFalse((ckpt / "active.json").exists(), "运行结束后 active.json 应已清理")
        summary = json.loads((ckpt / "summary.json").read_text(encoding="utf-8"))
        for key in ("startedAt", "finishedAt", "exitCode", "command", "gitCommit", "gitDirty", "workspace"):
            self.assertIn(key, summary)
        self.assertEqual(summary["exitCode"], 0)
        self.assertIn("test_meta", summary["command"])

    def test_read_process_text_decodes_utf16le_bom(self):
        # 从真实 run-tests.ps1 抽取 Read-ProcessText 函数本体执行，校验 UTF-16LE/BE/UTF-8 BOM 无乱码
        runner_src = (self.scripts / "run-tests.ps1").read_text(encoding="utf-8")
        start = runner_src.index("function Read-ProcessText(")
        end = runner_src.index("function Invoke-Native(", start)
        func_def = runner_src[start:end]
        for name, data in (
            ("u16le.txt", b"\xff\xfe" + "中文报错诊断".encode("utf-16-le")),
            ("u16be.txt", b"\xfe\xff" + "中文报错诊断".encode("utf-16-be")),
            ("u8bom.txt", b"\xef\xbb\xbf" + "中文报错诊断".encode("utf-8")),
        ):
            with self.subTest(name=name):
                sample = self.root / name
                sample.write_bytes(data)
                script = f"[Console]::OutputEncoding=[Text.UTF8Encoding]::new($false); {func_def}; Read-ProcessText '{sample}'"
                res = subprocess.run(
                    [POWERSHELL, "-NoProfile", "-Command", script],
                    capture_output=True, encoding="utf-8", errors="replace", timeout=15,
                )
                self.assertEqual(res.returncode, 0, res.stderr)
                self.assertIn("中文报错诊断", res.stdout)


if __name__ == "__main__":
    unittest.main()
