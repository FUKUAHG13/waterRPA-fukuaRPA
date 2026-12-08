"""Regression tests for S11: ``verify_source`` formal-release static gate.

``verify_source`` is the source gate run for a formal (stable) release. S11
hardens it so it (a) uses the project's *full* ruff configuration instead of a
minimal ``--select F,E9,E722`` subset, and (b) fails loudly with a
``RuntimeError`` when ``pyright`` is unavailable, rather than silently skipping
the strict type check.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path, PurePosixPath
from unittest import mock

import scripts.verify_release as vr
from scripts.run_unittest_qt import _build_unittest_argv


class VerifySourceFormalGateTests(unittest.TestCase):
    @mock.patch("scripts.verify_release.verify_plugin_tests")
    @mock.patch("scripts.verify_release.run")
    @mock.patch("importlib.util.find_spec", return_value=None)
    def test_formal_discovery_preserves_test_package_relative_imports(
        self, mock_find_spec, mock_run, mock_plugin_tests
    ):
        """正式入口须按 tests 包发现，不能使包内相对导入失去父包。"""
        with self.assertRaises(RuntimeError):
            vr.verify_source()
        command = mock_run.call_args_list[0].args[0]
        self.assertIn("discover", command)
        self.assertIn("-t", command)
        self.assertEqual(command[command.index("-t") + 1], ".")

    def test_qt_bootstrap_preserves_discovery_subcommand(self):
        self.assertEqual(
            _build_unittest_argv(["discover", "-s", "tests", "-q"]),
            ["run_unittest_qt.py", "discover", "-s", "tests", "-q"],
        )

    def test_qt_bootstrap_adds_default_verbosity_after_discover(self):
        self.assertEqual(
            _build_unittest_argv(["discover", "-s", "tests"]),
            ["run_unittest_qt.py", "discover", "-v", "-s", "tests"],
        )

    def test_qt_bootstrap_adds_default_verbosity_for_module_runs(self):
        self.assertEqual(
            _build_unittest_argv(["tests.test_verify_release_s11"]),
            ["run_unittest_qt.py", "-v", "tests.test_verify_release_s11"],
        )

    @mock.patch("scripts.verify_release.verify_plugin_tests")
    @mock.patch("scripts.verify_release.run")
    @mock.patch("importlib.util.find_spec", return_value=None)
    def test_full_suite_uses_persistent_qapplication_bootstrap(
        self, mock_find_spec, mock_run, mock_plugin_tests
    ):
        with self.assertRaises(RuntimeError):
            vr.verify_source()

        first_command = mock_run.call_args_list[0].args[0]
        self.assertEqual(
            first_command,
            [
                vr.sys.executable,
                str(vr.QT_UNITTEST_BOOTSTRAP),
                "discover",
                "-s",
                "tests",
                "-t",
                ".",
                "-v",
            ],
        )

    @mock.patch("scripts.verify_release.verify_plugin_tests")
    @mock.patch("scripts.verify_release.run")
    @mock.patch("importlib.util.find_spec", return_value=None)
    def test_pyright_missing_raises_for_formal(
        self, mock_find_spec, mock_run, mock_plugin_tests
    ):
        # The formal gate must fail loudly (not silently skip) when pyright is
        # unavailable, so a CI without pyright cannot pass a formal release.
        with self.assertRaises(RuntimeError):
            vr.verify_source()
        # unittest-discover and the full-config ruff check must have run first
        # (proving the gate reached the pyright stage rather than short-circuiting).
        self.assertTrue(mock_run.called)
        mock_plugin_tests.assert_called_once()

    @mock.patch("scripts.verify_release.verify_plugin_tests")
    @mock.patch("scripts.verify_release.run")
    @mock.patch("importlib.util.find_spec", return_value=mock.MagicMock())
    def test_runs_full_ruff_config_not_subset(
        self, mock_find_spec, mock_run, mock_plugin_tests
    ):
        """主 ruff 调用必须使用完整项目配置，且覆盖全部自有代码目录。

        原始形态断言"任何 ruff 调用都不得带 --select"。后来插件子树按分级策略
        补了一条 ``--select F`` 的附加检查（见 verify_source 的说明），那条断言
        会被它误伤。**不能**因此简单删掉——它防的是"有人把某个目录挪进受限
        --select 里来躲避失败"。这里改成等价但更精确的两条：
        (a) 存在恰好一条不带 --select 的完整配置调用；
        (b) 它覆盖了全部自有代码目录。
        收窄型调用只允许**新增**覆盖，由下一条用例把关。
        """
        vr.verify_source()
        ruff_calls = [c for c in mock_run.call_args_list if "ruff" in c.args[0]]
        self.assertTrue(ruff_calls, "ruff check must be invoked")
        full_config = [c for c in ruff_calls if "--select" not in c.args[0]]
        self.assertEqual(
            len(full_config),
            1,
            "S11 要求恰好一条使用完整 ruff 配置的调用，"
            f"实际 {len(full_config)} 条：{[c.args[0] for c in ruff_calls]}",
        )
        targets = set(full_config[0].args[0])
        for required in ("fukuaRPA.py", "fukua_rpa", "tests", "scripts", "plugins/tools"):
            self.assertIn(
                required,
                targets,
                f"完整配置 ruff 未覆盖 {required}——该目录会脱离 lint 门禁"
                "（审查项 P1-2 就是 plugins/tools 这样漏掉的）",
            )
        mock_plugin_tests.assert_called_once()

    @mock.patch("scripts.verify_release.verify_plugin_tests")
    @mock.patch("scripts.verify_release.run")
    @mock.patch("importlib.util.find_spec", return_value=mock.MagicMock())
    def test_every_tracked_python_file_is_lint_gated(
        self, mock_find_spec, mock_run, mock_plugin_tests
    ):
        """每一个 git 跟踪的 .py 文件都必须落在某次 ruff 调用的目标之下。

        为什么用"git 跟踪"来派生，而不是写一份目录清单：

        * 清单是人维护的，漏了就静默失效——审查项 P1-2 正是这么发生的：
          plugins/tools 从来没被写进 ruff 目标，积压了 9 项违规（含一处真实
          的异常链丢失）而门禁一路绿。换成派生，新增源码目录会**默认变红**，
          必须有人显式决定"纳入门禁"或"说明为何排除"。
        * git 跟踪这条线天然把 vendored 第三方与本地实验目录排除在外
          （opencv_src/、opencv_build/、remotion-videos/、video-intro/ 都是
          未跟踪且已 gitignore 的），不需要再维护一份排除名单。

        注意这条只管**覆盖面**，不管规则强度；强度分级由前两条用例把关。
        """
        proc = subprocess.run(
            ["git", "ls-files", "*.py"],
            cwd=vr.ROOT,
            capture_output=True,
            text=True,
        )
        if proc.returncode != 0:
            self.skipTest(f"git 不可用，无法枚举跟踪文件：{proc.stderr.strip()}")
        tracked = [line.strip() for line in proc.stdout.splitlines() if line.strip()]
        self.assertTrue(tracked, "未能列出任何被跟踪的 .py 文件，环境异常")

        vr.verify_source()
        targets: set[str] = set()
        for call in mock_run.call_args_list:
            argv = [str(part) for part in call.args[0]]
            if "ruff" not in argv:
                continue
            for part in argv[argv.index("check") + 1 :]:
                if part.startswith("-") or part == "F":
                    continue  # 跳过 --select 与它的规则实参
                targets.add(part.replace("\\", "/").rstrip("/"))

        uncovered = []
        for rel in tracked:
            path = PurePosixPath(rel)
            ancestors = {rel, *(str(parent) for parent in path.parents)}
            if not (ancestors & targets):
                uncovered.append(rel)
        # 用 bool() 而不是直接断言列表：脱管时动辄几十个文件，
        # 完整 repr 会把真正有用的提示淹掉。
        self.assertFalse(
            bool(uncovered),
            f"有 {len(uncovered)} 个被跟踪的 Python 文件不在任何 ruff 目标之下，"
            f"前 5 个：{uncovered[:5]}；请纳入门禁，或在此处说明排除理由",
        )
        mock_plugin_tests.assert_called_once()

    # ------------------------------------------------------------------
    # SCR01: --skip-source 连带跳过 verify_source 内的 UPX 检查（有意取舍）
    # ------------------------------------------------------------------
    @mock.patch("scripts.verify_release.verify_source")
    @mock.patch("scripts.verify_release.verify_dist")
    @mock.patch("scripts.verify_release.verify_onefile")
    def test_skip_source_skips_verify_source_including_upx_gate(
        self, mock_onefile, mock_dist, mock_source
    ):
        """``--skip-source`` 必须跳过 verify_source()（含其内的 UPX 禁用检查）。

        UPX 检查（fukuaRPA_onedir/onefile.spec 必须含 ``upx=False``）在
        verify_source() 内部（scripts/verify_release.py:317）。FR-20260811-D15-011
        （措辞更正）：普通构建路径**从未**跑过完整 verify_source——build_release 的
        verify_source_scope(formal_release=False) 只跑 run_impacted_tests，产物校验
        阶段再用 ``--skip-source`` 跳过 verify_source；UPX 检查仅在正式发布路径
        （不传 --skip-source）执行，普通构建依赖 spec 自带 ``upx=False`` 兜底。
        本测试锁定该语义：传 --skip-source 时 verify_source 不执行；UPX 检查
        随 verify_source 被跳过是设计行为而非缺陷（正式发布不传该参数）。
        """
        with mock.patch(
            "sys.argv",
            ["verify_release.py", "--skip-source", "--dist", "/tmp/dist"],
        ):
            vr.main()
        mock_source.assert_not_called()
        mock_dist.assert_called_once()
        mock_onefile.assert_not_called()

    @mock.patch("scripts.verify_release.verify_source")
    @mock.patch("scripts.verify_release.verify_dist")
    @mock.patch("scripts.verify_release.verify_onefile")
    def test_without_skip_source_runs_source_gate(
        self, mock_onefile, mock_dist, mock_source
    ):
        """未传 --skip-source 时 verify_source（含 UPX 检查）必须执行。"""
        with mock.patch(
            "sys.argv",
            ["verify_release.py", "--dist", "/tmp/dist"],
        ):
            vr.main()
        mock_source.assert_called_once()
        mock_dist.assert_called_once()


class QtUnittestShardTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)
        self.root = self.directory / "matching"
        self.other_root = self.directory / "foreign"
        self.manifest = self.directory / "manifest.json"
        self.series = self.directory / "series.json"
        self._make_checkout(self.root)
        self._make_checkout(self.other_root)
        self._git("init", "-q")
        self._git("config", "core.autocrlf", "false")
        self._git("add", "--", "fukua_rpa", "scripts", "tests")
        self._commit_fixture()

    def _git(self, *arguments: str, input_bytes=None) -> bytes:
        return subprocess.run(
            ["git", *arguments], cwd=self.root, input=input_bytes, capture_output=True, check=True, timeout=20
        ).stdout

    def _commit_fixture(self):
        self._git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                  "commit", "--allow-empty", "-qm", "test fixture")
        entries = []
        paths = self._git("ls-files", "-z").decode("utf-8").strip("\0").split("\0")
        for name in sorted(paths):
            data = (self.root / name).read_bytes()
            entries.append({"path": name, "size": len(data), "sha256": hashlib.sha256(data).hexdigest()})
        raw = json.dumps(entries, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
        record = {"manifest": entries, "raw_manifest_sha256": hashlib.sha256(raw).hexdigest()}
        self.manifest.write_text(json.dumps(record), encoding="utf-8")

    def _make_checkout(self, root: Path) -> None:
        (root / "scripts").mkdir(parents=True)
        launcher = root / "scripts" / "run_unittest_qt.py"
        shutil.copyfile(Path(vr.QT_UNITTEST_BOOTSTRAP), launcher)
        checker = Path(vr.QT_UNITTEST_BOOTSTRAP).with_name("check_review_workflow.py")
        shutil.copyfile(checker, launcher.with_name(checker.name))
        for package in ("tests", "fukua_rpa"):
            (root / package).mkdir()
            (root / package / "__init__.py").touch()
        (root / "tests" / "test_sample.py").write_text(
            'print("DISCOVERY_MARKER")\n'
            "import json\n"
            "import os\n"
            "import tempfile\n"
            "import unittest\n"
            "from pathlib import Path\n"
            "from PySide6.QtWidgets import QApplication\n"
            "class Sample(unittest.TestCase):\n"
            "    def test_alpha(self):\n"
            "        self.assertIsNotNone(QApplication.instance())\n"
            "        self.report_temp()\n"
            "    def test_beta(self):\n"
            "        self.assertIsNotNone(QApplication.instance())\n"
            "        self.report_temp()\n"
            "    def report_temp(self):\n"
            "        with tempfile.TemporaryDirectory() as made:\n"
            '            print("TEMP_ACTUAL " + json.dumps([tempfile.gettempdir(), str(Path(made).parent),\n'
            '                                               *[os.environ[k] for k in ("TEMP", "TMP", "TMPDIR")]]))\n',
            encoding="utf-8",
        )

    def _run(self, *arguments: str, cwd=None, root=None, pythonpath="", temp=None, tmp=None):
        launcher = (self.root if root is None else root) / "scripts" / "run_unittest_qt.py"
        if arguments[:1] in (("--shard",), ("--preflight-shards",)):
            arguments = (*arguments, "--manifest", str(self.manifest), "--series", str(self.series))
        temp = str(self.directory if temp is None else temp)
        env = {
            **os.environ,
            "PYTHONPATH": pythonpath,
            "PYTHONDONTWRITEBYTECODE": "1",
            "QT_QPA_PLATFORM": "offscreen",
            "TEMP": temp, "TMP": str(tmp) if tmp is not None else temp, "TMPDIR": temp,
        }
        return subprocess.run(
            [sys.executable, "-B", str(launcher), *arguments],
            cwd=self.root if cwd is None else cwd,
            env=env,
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
            check=False,
        )

    def test_private_input_preflight_fails_before_discovery_or_series_creation(self):
        result = self._run("--preflight-shards", "2", "--require-private-inputs")
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn("私有输入缺失", result.stderr)
        self.assertFalse(self.series.exists())
        self.assertNotIn("DISCOVERY_MARKER", result.stdout)

        result = self._run("--preflight-shards", "2")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(self.series.is_file())
        self.assertNotIn("DISCOVERY_MARKER", result.stdout)
        self.assertEqual(self._run("--shard", "0", "2").returncode, 0)

    def test_qt_shards_partition_real_cli_execution(self):
        for index, executed, excluded in [(0, "test_alpha", "test_beta"), (1, "test_beta", "test_alpha")]:
            with self.subTest(index=index):
                run = self._run("--shard", str(index), "2")
                self.assertEqual(run.returncode, 0, run.stderr)
                self.assertIn(f"discovered=2 range=[{index},{index + 1}) selected=1", run.stdout)
                self.assertIn(executed, run.stderr)
                self.assertNotIn(excluded, run.stderr)
                self.assertIn("Ran 1 test", run.stderr)

    def test_registered_directory_overrides_conflicting_env_and_is_used_by_both_shards(self):
        registered = self.directory / "registered"
        inherited = self.directory / "inherited"
        registered.mkdir()
        inherited.mkdir()
        args = ("--temp-dir", str(registered))
        preflight = self._run("--preflight-shards", "2", *args, temp=inherited, tmp=registered)
        self.assertEqual(preflight.returncode, 0, preflight.stderr)
        self.assertNotIn("DISCOVERY_MARKER", preflight.stdout)
        binding = json.loads(self.series.read_bytes())
        self.assertEqual(binding["registered_temp"], str(registered.resolve()))
        self.assertEqual(binding["tempfile"], str(registered.resolve()))
        self.assertEqual({binding["environment"][name] for name in ("TMPDIR", "TEMP", "TMP")},
                         {str(registered.resolve())})
        for index in (0, 1):
            with self.subTest(index=index):
                run = self._run("--shard", str(index), "2", *args, temp=inherited, tmp=registered)
                self.assertEqual(run.returncode, 0, run.stderr)
                line = next(line for line in run.stdout.splitlines() if line.startswith("TEMP_ACTUAL "))
                self.assertEqual(json.loads(line.removeprefix("TEMP_ACTUAL ")), [str(registered.resolve())] * 5)
        backup = self.series.read_bytes()
        for extra in ((), ("--temp-dir", str(inherited))):
            with self.subTest(extra=extra):
                run = self._run("--shard", "1", "2", *extra, temp=registered)
                self.assertEqual(run.returncode, 2, run.stderr)
                self.assertIn("分片系列的对象或运行条件已变化", run.stderr)
                self.assertNotIn("DISCOVERY_MARKER", run.stdout)
                self.assertEqual(self.series.read_bytes(), backup)

    def test_invalid_registered_dir_does_not_create_series_or_discover(self):
        for location, reason in (
            ("relative", "须使用绝对路径"),
            (self.root, "验证仓库外的现有目录"),
            (self.directory / "missing-temp", "missing-temp"),
            (self.manifest, "验证仓库外的现有目录"),
        ):
            with self.subTest(location=location):
                run = self._run("--preflight-shards", "2", "--temp-dir", str(location))
                self.assertEqual(run.returncode, 2, run.stderr)
                self.assertIn(reason, run.stderr)
                self.assertFalse(self.series.exists())
                self.assertNotIn("DISCOVERY_MARKER", run.stdout)

    def test_formal_discover_and_named_execution_still_collect(self):
        for arguments, count in [
            (("discover", "-s", "tests", "-t", ".", "-v"), 2),
            (("tests.test_sample.Sample.test_beta",), 1),
        ]:
            with self.subTest(arguments=arguments):
                run = self._run(*arguments)
                self.assertEqual(run.returncode, 0, run.stderr)
                self.assertIn(f"Ran {count} test", run.stderr)
                self.assertIn("test_beta", run.stderr)

    def test_wrong_cwd_is_rejected_before_discovery(self):
        run = self._run("--shard", "0", "2", cwd=self.other_root)
        self.assertEqual(run.returncode, 2, run.stderr)
        self.assertIn("分片工作目录与脚本根目录不一致", run.stderr)
        self.assertNotIn("DISCOVERY_MARKER", run.stdout)

    def test_foreign_import_is_rejected_before_discovery(self):
        pythonpath = os.pathsep.join(map(str, (self.other_root, self.root)))
        for package in ("tests", "fukua_rpa"):
            with self.subTest(package=package):
                run = self._run("--shard", "0", "2", pythonpath=pythonpath)
                self.assertEqual(run.returncode, 2, run.stderr)
                self.assertIn(f"分片导入位置不属于脚本根目录：{package}", run.stderr)
                self.assertNotIn("DISCOVERY_MARKER", run.stdout)
                (self.other_root / package / "__init__.py").unlink()

    def test_archive_path_is_rejected_before_discovery(self):
        archive = self.directory / ".scratch" / "archive" / "frozen"
        self._make_checkout(archive)
        run = self._run("--shard", "0", "2", cwd=archive, root=archive)
        self.assertEqual(run.returncode, 2, run.stderr)
        self.assertIn("分片不能从冻结归档运行", run.stderr)
        self.assertNotIn("DISCOVERY_MARKER", run.stdout)

    def test_temp_inside_checkout_is_rejected_before_discovery(self):
        run = self._run("--shard", "0", "2", temp=self.root)
        self.assertEqual(run.returncode, 2, run.stderr)
        self.assertIn("临时目录必须在验证仓库外", run.stderr)
        self.assertNotIn("DISCOVERY_MARKER", run.stdout)

    def test_index_extra_and_head_extra_after_unstaging_are_rejected(self):
        extra = self.root / "private_input.py"
        extra.touch()
        self._git("add", "--", extra.name)
        run = self._run("--shard", "0", "2")
        self.assertEqual(run.returncode, 2, run.stderr)
        self.assertIn("Git 索引路径集", run.stderr)
        self.assertNotIn("DISCOVERY_MARKER", run.stdout)

        self._git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "commit", "-qm", "extra")
        self._git("rm", "--cached", "--", extra.name)
        run = self._run("--shard", "0", "2")
        self.assertEqual(run.returncode, 2, run.stderr)
        self.assertIn("Git HEAD路径集", run.stderr)
        self.assertNotIn("DISCOVERY_MARKER", run.stdout)

    def test_single_unmerged_index_entry_is_rejected_before_discovery(self):
        name = "tests/test_sample.py"
        oid = self._git("rev-parse", f"HEAD:{name}").decode("ascii").strip()
        staged = f"0 {'0' * len(oid)}\t{name}\n100644 {oid} 3\t{name}\n".encode("ascii")
        self._git("update-index", "--index-info", input_bytes=staged)
        self.assertIn(b" 3\t", self._git("ls-files", "-u", "--", name))

        run = self._run("--shard", "0", "2")
        self.assertEqual(run.returncode, 2, run.stderr)
        self.assertIn("Git 索引存在未合并路径", run.stderr)
        self.assertNotIn("DISCOVERY_MARKER", run.stdout)

    def test_file_drift_or_untracked_test_is_rejected_before_discovery(self):
        sample = self.root / "tests" / "test_sample.py"
        original = sample.read_bytes()
        sample.write_bytes(original + b"\n")
        run = self._run("--shard", "0", "2")
        self.assertEqual(run.returncode, 2, run.stderr)
        self.assertIn("原始字节不一致", run.stderr)
        self.assertNotIn("DISCOVERY_MARKER", run.stdout)

        sample.write_bytes(original)
        (sample.parent / "test_untracked.py").touch()
        run = self._run("--shard", "0", "2")
        self.assertEqual(run.returncode, 2, run.stderr)
        self.assertIn("未绑定的 Python 文件", run.stderr)
        self.assertNotIn("DISCOVERY_MARKER", run.stdout)

    def test_same_manifest_cannot_be_combined_across_changed_git_context(self):
        first = self._run("--shard", "0", "2")
        self.assertEqual(first.returncode, 0, first.stderr)
        series = self.series.read_bytes()
        self._commit_fixture()
        second = self._run("--shard", "1", "2")
        self.assertEqual(second.returncode, 2, second.stderr)
        self.assertIn("分片系列的对象或运行条件已变化", second.stderr)
        self.assertNotIn("DISCOVERY_MARKER", second.stdout)
        self.assertEqual(self.series.read_bytes(), series)

    def test_import_error_fails_even_when_failed_module_is_outside_slice(self):
        (self.root / "tests" / "test_zbroken.py").write_text(
            'raise RuntimeError("BROKEN_DISCOVERY")\n', encoding="utf-8"
        )
        self._git("add", "--", "tests/test_zbroken.py")
        self._commit_fixture()
        run = self._run("--shard", "0", "2")
        self.assertEqual(run.returncode, 1, run.stderr)
        self.assertIn("BROKEN_DISCOVERY", run.stderr)
        self.assertNotIn("Ran ", run.stderr)

    def test_more_shards_than_cases_is_rejected(self):
        run = self._run("--shard", "0", "3")
        self.assertEqual(run.returncode, 1, run.stderr)
        self.assertIn("分片数 3 超过实际发现的用例数 2", run.stderr)
        self.assertNotIn("Ran ", run.stderr)


if __name__ == "__main__":
    unittest.main()
