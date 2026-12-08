"""Qt-aware unittest bootstrap.

The CI/build gate runs many UI test modules inside a *single* ``unittest``
process. Each UI module guards its setup with
``QApplication.instance() or QApplication([])`` in ``setUpClass``, which is fine
as long as a live application always exists. In practice, batch ordering plus
the interpreter's cyclic-GC of otherwise-unreferenced application objects can
leave ``QApplication.instance()`` returning ``None`` for a later module. The Qt
C++ layer then aborts the whole process (``QWidget: Cannot create a QWidget
without QApplication`` -> STATUS_STACK_BUFFER_OVERRUN) the moment that module
constructs a widget, killing the entire batch and the build gate with it.

This bootstrap creates one persistent ``QApplication`` *before* any test module
is imported and holds a strong reference to it for the process lifetime, so
``QApplication.instance()`` is never ``None`` during the run. UI modules
gracefully reuse the shared instance via their ``instance() or []`` guard.
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import unittest
from collections.abc import Iterator
from importlib.util import find_spec
from pathlib import Path

from PySide6.QtWidgets import QApplication

# Ensure the repository root (parent of scripts/) is importable so the
# ``tests.*`` modules passed on the command line can be loaded.
ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def _pin_stdio_to_utf8() -> None:
    """固定本引导脚本自身输出为 UTF-8（TS-20261027-01）。

    门禁把本脚本的输出当子进程管道读取。不固定编码时 Python 按调用方 locale 的
    首选编码写出——本机 CP936/GBK、CI 常是 UTF-8——读取侧却按 UTF-8 解码，于是
    「零用例熔断」这类中文提示变成解不开的字节：父进程解码线程抛
    UnicodeDecodeError、stdout/stderr 退化成 None，门禁以一次与代码无关的
    TypeError 失败，看起来像偶发。写死 UTF-8 才是根治；
    ``errors="backslashreplace"`` 保证连无法编码的字符也只转义、不抛异常。

    Qt C++ 层仍会按 ANSI 代码页往同一个 fd 写原生告警，因此读取侧的
    ``errors="replace"`` 兜底必须保留，两侧各管一头。
    """

    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is None:
            continue
        # 被替换成非 TextIOWrapper（测试打桩、重定向到自定义流）时保持原样。
        with contextlib.suppress(ValueError, OSError):
            reconfigure(encoding="utf-8", errors="backslashreplace")


_pin_stdio_to_utf8()


def _build_unittest_argv(arguments: list[str]) -> list[str]:
    argv = list(arguments)
    if not any(arg in ("-v", "-q", "--verbose", "--quiet") for arg in argv):
        argv = (
            ["discover", "-v", *argv[1:]]
            if argv and argv[0] == "discover"
            else ["-v", *argv]
        )
    # unittest.main expects argv[0] to be a program label. Keeping it separate
    # is essential for the ``discover -s tests`` subcommand; otherwise
    # ``discover`` is consumed as argv[0] and ``-s`` is parsed by the wrong
    # command parser.
    return ["run_unittest_qt.py", *argv]


def _shard_context(manifest: Path, count: int, registered_temp: Path | None) -> dict:
    # 普通具名和全量 discover 仍可独立于审查记录校验工具启动。
    from scripts.check_review_workflow import verify_worktree_manifest

    if registered_temp is not None:
        if not registered_temp.is_absolute():
            raise ValueError("分片登记临时目录须使用绝对路径。")
        registered_temp = registered_temp.resolve(strict=True)
        if registered_temp.is_relative_to(ROOT) or not registered_temp.is_dir():
            raise ValueError(f"分片登记临时目录必须是验证仓库外的现有目录：{registered_temp}")
        # 先在指定目录试写，避免目录不可用时 tempfile 自动尝试未登记的默认目录。
        with tempfile.TemporaryFile(dir=registered_temp):
            pass
        for name in ("TMPDIR", "TEMP", "TMP"):
            os.environ[name] = str(registered_temp)
        # 导入依赖可能已让 tempfile 缓存了父进程提供的目录。
        tempfile.tempdir = None
    temp = Path(tempfile.gettempdir()).resolve()
    if registered_temp is not None and temp != registered_temp:
        raise ValueError(f"分片实际临时目录与登记不一致：{temp}，登记={registered_temp}")
    if temp.is_relative_to(ROOT):
        raise ValueError(f"分片临时目录必须在验证仓库外：{temp}")
    source = verify_worktree_manifest(ROOT, manifest, "分片")

    private_inputs = {}
    for name in ("docs/validation/main_window-7ee4f994.py", "fukua_rpa_core.dll"):
        path = ROOT / name
        private_inputs[name] = hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else None
    context = {
        **source,
        "cwd": str(ROOT),
        "count": count, "tempfile": str(temp), "private_inputs": private_inputs,
        "python": str(Path(sys.executable).resolve()), "python_version": sys.version,
        "pycache_prefix": sys.pycache_prefix, "bytecode_disabled": sys.dont_write_bytecode,
        "environment": {key: os.environ.get(key) for key in (
            "TMPDIR", "TEMP", "TMP", "QT_QPA_PLATFORM", "PYTHONPATH", "PYTHONIOENCODING"
        )},
    }
    if registered_temp is not None:
        context["registered_temp"] = str(registered_temp)
    return context


def _bind_shard_series(series: Path, context: dict) -> None:
    try:
        with series.open("x", encoding="utf-8") as handle:
            json.dump(context, handle, ensure_ascii=False, indent=2)
    except FileExistsError:
        current = json.loads(series.read_bytes())
        if current != context:
            raise ValueError("分片系列的对象或运行条件已变化，请创建新系列。") from None


def _parse_shard(arguments: list[str]) -> tuple[int | None, int]:
    parser = argparse.ArgumentParser(prog="run_unittest_qt.py")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--shard", nargs=2, type=int, metavar=("INDEX", "COUNT"))
    mode.add_argument("--preflight-shards", type=int, metavar="COUNT")
    parser.add_argument("--require-private-inputs", action="store_true")
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--series", type=Path, required=True)
    parser.add_argument("--temp-dir", type=Path, help="本轮已登记的临时目录绝对路径")
    options = parser.parse_args(arguments)
    index, count = options.shard or (None, options.preflight_shards)
    if count < 1 or (index is not None and not 0 <= index < count):
        parser.error("分片需要满足 COUNT >= 1，0 <= INDEX < COUNT。")
    cwd = Path.cwd().resolve()
    if cwd != ROOT:
        parser.error(f"分片工作目录与脚本根目录不一致：cwd={cwd}，root={ROOT}")
    if any(
        directory.name.casefold() == "archive" and directory.parent.name.casefold() == ".scratch"
        for directory in (ROOT, *ROOT.parents)
    ):
        parser.error("分片不能从冻结归档运行，请从已登记的隔离验证副本启动。")
    for package in ("tests", "fukua_rpa"):
        spec = find_spec(package)
        expected = ROOT / package / "__init__.py"
        if spec is None or spec.origin is None or Path(spec.origin).resolve() != expected:
            parser.error(f"分片导入位置不属于脚本根目录：{package} 来源为 {getattr(spec, 'origin', None)}")
    if not options.series.is_absolute():
        parser.error("分片系列记录需使用绝对路径。")
    try:
        series = options.series.resolve()
        context = _shard_context(options.manifest, count, options.temp_dir)
        if options.require_private_inputs:
            missing = [name for name, digest in context["private_inputs"].items() if digest is None]
            if missing:
                parser.error("分片所需私有输入缺失：" + "、".join(missing))
        _bind_shard_series(series, context)
        print(f"SERIES {series} sha256={hashlib.sha256(series.read_bytes()).hexdigest()}", flush=True)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        parser.error(str(exc))
    return index, count


def _iter_cases(suite: unittest.TestSuite) -> Iterator[unittest.TestCase]:
    for entry in suite:
        if isinstance(entry, unittest.TestSuite):
            yield from _iter_cases(entry)
        else:
            yield entry


def _run_shard(index: int, count: int) -> int:
    loader = unittest.TestLoader()
    suite = loader.discover(start_dir=str(ROOT / "tests"), top_level_dir=str(ROOT))
    # 完整发现失败时不得让没有分到 _FailedTest 的片得到通过。
    if loader.errors:
        print("\n".join(loader.errors), file=sys.stderr)
        return 1
    cases = list(_iter_cases(suite))
    total = len(cases)
    if count > total:
        print(f"分片数 {count} 超过实际发现的用例数 {total}。", file=sys.stderr)
        return 1
    start, end = total * index // count, total * (index + 1) // count
    print(
        f"SLICE {index + 1}/{count}: root={ROOT} discovered={total} "
        f"range=[{start},{end}) selected={end - start}",
        flush=True,
    )
    result = unittest.TextTestRunner(verbosity=2).run(unittest.TestSuite(cases[start:end]))
    return 0 if result.testsRun > 0 and result.wasSuccessful() else 1


def main() -> int:
    arguments = sys.argv[1:]
    shard = (
        _parse_shard(arguments)
        if arguments[:1] in (["--shard"], ["--preflight-shards"])
        else None
    )
    if shard is not None and shard[0] is None:
        return 0
    app = QApplication.instance() or QApplication([])
    # Strong reference so the application outlives every test module and is
    # never collected/replaced mid-batch.
    _keep_alive = app
    if shard is not None and shard[0] is not None:
        return _run_shard(*shard)

    # module=None mirrors ``python -m unittest``: argv entries are treated as
    # importable module/TestClass.method paths rather than attributes of
    # __main__ (the bootstrap itself).
    program = unittest.main(argv=_build_unittest_argv(arguments), module=None, exit=False)
    result = program.result
    # 零用例熔断。unittest 收集到 0 个用例时 wasSuccessful() 仍返回 True，
    # 于是「一个测试都没跑」会以退出码 0 通过门禁——本仓库曾因此让 15 个模块、
    # 近百个测试函数长期零执行（它们用顶层 def test_* 写法，标准 unittest 只
    # 收集 TestCase 子类，根本看不见）。把"没跑到任何东西"直接判为失败，
    # 是让这类静默漏测无处藏身的最后一道闸。
    #
    # 分流本身在 scripts/test_impact.py::split_modules_by_runner 完成：顶层函
    # 数模块会走 pytest 通道，不会送到这里。因此这里一旦触发，说明分流判断与
    # 模块实际写法脱节，或该模块的用例被某个条件分支整体跳过——两种都必须让人
    # 看见，而不是继续变绿。
    if result.testsRun == 0:
        target = " ".join(sys.argv[1:]) or "(discover)"
        print(
            f"\n[FAIL] 零用例熔断：{target} 一个测试都没有被收集到。\n"
            "  * 若该模块使用顶层 def test_* 写法，应由 pytest 通道执行——"
            "检查 scripts/test_impact.py::classify_test_module 的判定；\n"
            "  * 若该模块的 TestCase 定义在条件分支内（如缺少可选依赖），"
            "请补一个始终可收集的 skip 占位用例，让跳过是可见的。\n"
            "  退出码置为 1：不允许「什么都没跑」通过门禁。",
            file=sys.stderr,
        )
        return 1
    return 0 if result.wasSuccessful() else 1


if __name__ == "__main__":
    sys.exit(main())
