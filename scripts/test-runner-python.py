"""供 run-tests.ps1 使用：用测试框架的结果对象生成计数，不解析控制台文本。"""

import argparse
from contextlib import contextmanager
import faulthandler
import json
import os
from pathlib import Path
import sys
import threading
import time
import unittest


DEFAULT_TEST_TIMEOUT = 120


@contextmanager
def unittest_output(verbose):
    if verbose:
        yield sys.stderr
        return

    # 连同导入、logging 和继承输出的子进程一起静音；保留独立的失败报告流。
    with os.fdopen(os.dup(1), "w", encoding="utf-8", errors="backslashreplace") as report:
        with open(os.devnull, "wb") as sink:
            os.dup2(sink.fileno(), 1)
            os.dup2(sink.fileno(), 2)
        yield report


def write_report(
    path,
    passed,
    failed,
    skipped,
    *,
    timed_out=False,
    failed_test=None,
    leaked_threads=None,
    empty_targets=None,
):
    payload = {
        "passed": int(passed),
        "failed": int(failed),
        "skipped": int(skipped),
        "timed_out": bool(timed_out),
    }
    if failed_test:
        payload["failed_test"] = str(failed_test)
    if leaked_threads:
        payload["leaked_threads"] = list(leaked_threads)
    if empty_targets:
        payload["empty_targets"] = list(empty_targets)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, path)


def terminate_child_processes():
    """尽力清理当前测试进程派生的子进程树（如 node / 浏览器 / 辅助脚本）。"""
    try:
        import psutil
    except Exception:
        return
    try:
        children = psutil.Process(os.getpid()).children(recursive=True)
    except Exception:
        return
    for child in children:
        try:
            child.kill()
        except Exception:
            pass
    if children:
        try:
            psutil.wait_procs(children, timeout=2.0)
        except Exception:
            pass


class CaseWatchdog:
    """为单个用例设置硬超时；超时时输出全线程堆栈、落盘失败报告并立即退出。"""

    def __init__(self, timeout_seconds, report_path, stream, counts_getter):
        self.timeout_seconds = max(1, int(timeout_seconds))
        self.report_path = report_path
        self.stream = stream
        self.counts_getter = counts_getter
        self._lock = threading.Lock()
        self._timer = None
        self._current = None

    def start(self, test_id):
        with self._lock:
            self._cancel_locked()
            self._current = str(test_id)
            timer = threading.Timer(self.timeout_seconds, self._on_timeout, args=(self._current,))
            timer.daemon = True
            timer.name = "aionshome-test-watchdog"
            self._timer = timer
            timer.start()

    def stop(self):
        with self._lock:
            self._cancel_locked()
            self._current = None

    def _cancel_locked(self):
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None

    def _on_timeout(self, test_id):
        with self._lock:
            if self._current != test_id:
                return
        passed, failed, skipped = self.counts_getter()
        try:
            self.stream.write(f"\nTIMEOUT: {test_id} exceeded {self.timeout_seconds}s\n")
            self.stream.flush()
            faulthandler.dump_traceback(file=self.stream, all_threads=True)
            self.stream.flush()
        except Exception:
            pass
        try:
            write_report(
                self.report_path,
                passed,
                max(1, failed + 1),
                skipped,
                timed_out=True,
                failed_test=test_id,
            )
        except Exception:
            pass
        terminate_child_processes()
        os._exit(124)


def detect_leaked_threads(grace_seconds=2.0):
    deadline = time.monotonic() + grace_seconds
    while True:
        leaked = [
            t.name for t in threading.enumerate()
            if t.is_alive() and not t.daemon and t is not threading.main_thread()
        ]
        if not leaked or time.monotonic() >= deadline:
            return leaked
        time.sleep(0.05)


class CountedResult(unittest.TextTestResult):
    success_count = 0
    watchdog = None

    def startTest(self, test):
        if self.watchdog is not None:
            self.watchdog.start(test.id())
        super().startTest(test)

    def stopTest(self, test):
        try:
            super().stopTest(test)
        finally:
            if self.watchdog is not None:
                self.watchdog.stop()

    def addSuccess(self, test):
        super().addSuccess(test)
        self.success_count += 1


class CompactResult(CountedResult):
    def _exc_info_to_string(self, err, test):
        lines = super()._exc_info_to_string(err, test).splitlines()
        return "\n".join(lines[-20:]) + "\n"


def verify_main_isolation():
    root = Path(os.environ["AIONSHOME_DATA_DIR"]).resolve()
    source = Path.cwd().resolve()
    if root.is_relative_to(source) or not root.is_dir():
        raise RuntimeError("主服务测试必须使用源码树外的临时数据目录")
    import config
    import database

    if not all(
        Path(value).resolve().is_relative_to(root)
        for value in (config.DATA_DIR, config.DB_PATH, database.DB_PATH)
    ):
        raise RuntimeError("主服务测试数据或数据库没有隔离")


def run_unittest(args):
    result_holder = {}
    with unittest_output(args.verbose) as report:
        def current_counts():
            res = result_holder.get("result")
            if res is None:
                return (0, 0, 0)
            return (
                res.success_count,
                len(res.failures) + len(res.errors) + len(res.unexpectedSuccesses),
                len(res.skipped) + len(res.expectedFailures),
            )

        watchdog = CaseWatchdog(args.test_timeout, args.report, report, current_counts)

        base_cls = CountedResult if args.verbose else CompactResult

        class WatchedResult(base_cls):
            def __init__(self, *r_args, **r_kwargs):
                super().__init__(*r_args, **r_kwargs)
                self.watchdog = watchdog
                result_holder["result"] = self

        empty_targets = []
        try:
            verify_main_isolation()
            watchdog.start("<unittest-discovery>")
            loader = unittest.TestLoader()
            modules = [name.removesuffix(".py") for name in args.targets]
            suite = unittest.TestSuite()
            for raw_name, mod_name in zip(args.targets, modules):
                loaded = loader.loadTestsFromName(mod_name)
                if args.require_each_target and loaded.countTestCases() == 0:
                    empty_targets.append(raw_name)
                suite.addTest(loaded)
            watchdog.stop()
            result = unittest.TextTestRunner(
                stream=report,
                verbosity=2 if args.verbose else 0,
                resultclass=WatchedResult,
                failfast=args.fail_fast,
            ).run(suite)
        except Exception as exc:
            watchdog.stop()
            print(f"unittest 初始化失败：{type(exc).__name__}: {exc}", file=report)
            report.flush()
            write_report(args.report, 0, 1, 0, failed_test="<unittest-init>")
            return 1
        finally:
            watchdog.stop()

        failed = len(result.failures) + len(result.errors) + len(result.unexpectedSuccesses)
        skipped = len(result.skipped) + len(result.expectedFailures)
        if empty_targets:
            for item in empty_targets:
                print(f"EMPTY: {item} 未收集到任何用例", file=report)
            report.flush()
        leaked = detect_leaked_threads()
        if leaked:
            print(f"LEAK: 存在未退出的非守护线程：{', '.join(leaked)}", file=report)
            report.flush()
            try:
                sys.stdout.flush()
                sys.stderr.flush()
            except Exception:
                pass
            write_report(
                args.report,
                result.success_count,
                max(1, failed + 1),
                skipped,
                leaked_threads=leaked,
                empty_targets=empty_targets or None,
            )
            terminate_child_processes()
            os._exit(125)

    # 子测试或类级 fixture 错误不一定与 testsRun 一一对应，成功数由框架回调计数。
    write_report(
        args.report,
        result.success_count,
        failed,
        skipped,
        empty_targets=empty_targets or None,
    )
    if empty_targets:
        return 1
    return 0 if result.wasSuccessful() else 1


def run_pytest(args):
    import pytest

    if args.mode == "pytest":
        verify_main_isolation()

    live_counts = {"passed": 0, "failed": 0, "skipped": 0}
    collected_files = set()
    empty_targets = []
    target_paths = {
        raw: os.path.normcase(str((Path.cwd() / raw).resolve()))
        for raw in args.targets
    }
    watchdog = CaseWatchdog(
        args.test_timeout,
        args.report,
        sys.stderr,
        lambda: (live_counts["passed"], live_counts["failed"], live_counts["skipped"]),
    )

    class Report:
        @pytest.hookimpl(tryfirst=True)
        def pytest_pycollect_makeitem(self, name, obj):
            if args.mode == "pytest" and isinstance(obj, type) and issubclass(obj, unittest.TestCase):
                return []

        def pytest_collection_modifyitems(self, session, config, items):
            for item in items:
                item_path = getattr(item, "path", None)
                if item_path is not None:
                    collected_files.add(os.path.normcase(str(Path(item_path).resolve())))

        @pytest.hookimpl(wrapper=True)
        def pytest_report_teststatus(self):
            category, letter, word = yield
            return (category, letter, word) if args.verbose else (category, "", "")

        def pytest_runtest_logstart(self, nodeid, location):
            watchdog.start(nodeid)

        def pytest_runtest_logfinish(self, nodeid, location):
            watchdog.stop()

        def pytest_runtest_logreport(self, report):
            if report.when == "call":
                if report.passed:
                    live_counts["passed"] += 1
                elif report.failed:
                    live_counts["failed"] += 1
                elif report.skipped:
                    live_counts["skipped"] += 1
            elif report.failed:
                live_counts["failed"] += 1
            elif report.skipped and report.when == "setup":
                live_counts["skipped"] += 1

        @pytest.hookimpl(trylast=True)
        def pytest_sessionfinish(self, session):
            watchdog.stop()
            terminal = session.config.pluginmanager.get_plugin("terminalreporter")
            stats = terminal.stats
            passed = len(stats.get("passed", ()))
            failed = sum(len(stats.get(key, ())) for key in ("failed", "error"))
            skipped = sum(len(stats.get(key, ())) for key in ("skipped", "xfailed", "xpassed"))
            if args.require_each_target:
                for raw, resolved in target_paths.items():
                    if resolved not in collected_files:
                        empty_targets.append(raw)
                for raw in empty_targets:
                    print(f"EMPTY: {raw} 未收集到任何用例", file=sys.stderr, flush=True)
            live_counts.update(passed=passed, failed=failed, skipped=skipped)
            write_report(args.report, passed, failed, skipped, empty_targets=empty_targets or None)

    options = ["-p", "no:cacheprovider", "--basetemp", str(args.report.with_suffix(".tmp"))]
    if args.verbose:
        options += ["-vv", "-s", "--tb=long"]
    else:
        options += ["-q", "--tb=short", "--disable-warnings", "--show-capture=no"]
    if args.fail_fast:
        options.append("-x")
    watchdog.start("<pytest-collection>")
    try:
        code = pytest.main([*options, *args.targets], plugins=[Report()])
    finally:
        watchdog.stop()

    leaked = detect_leaked_threads()
    if leaked:
        print(f"LEAK: 存在未退出的非守护线程：{', '.join(leaked)}", file=sys.stderr, flush=True)
        try:
            sys.stdout.flush()
            sys.stderr.flush()
        except Exception:
            pass
        write_report(
            args.report,
            live_counts["passed"],
            max(1, live_counts["failed"] + 1),
            live_counts["skipped"],
            leaked_threads=leaked,
            empty_targets=empty_targets or None,
        )
        terminate_child_processes()
        os._exit(125)
    if empty_targets:
        return 1
    return code


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("mode", choices=["unittest", "pytest", "lounge"])
    parser.add_argument("report", type=Path)
    parser.add_argument("--verbose", action="store_true")
    parser.add_argument("--fail-fast", action="store_true")
    parser.add_argument("--require-each-target", action="store_true")
    parser.add_argument(
        "--test-timeout",
        type=int,
        default=int(os.environ.get("AIONSHOME_TEST_CASE_TIMEOUT", DEFAULT_TEST_TIMEOUT)),
    )
    parser.add_argument("targets", nargs="+")
    args = parser.parse_intermixed_args()
    if args.test_timeout < 1:
        parser.error("--test-timeout 必须为正整数")
    # 脚本在 scripts/，被测模块从调用方指定的工作目录导入。
    sys.path.insert(0, str(Path.cwd()))
    return run_unittest(args) if args.mode == "unittest" else run_pytest(args)


if __name__ == "__main__":
    sys.exit(main())
