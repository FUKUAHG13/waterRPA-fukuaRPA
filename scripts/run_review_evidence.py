"""直接保留同一子进程的命令、工作目录、退出值和两路原始输出。"""

from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import subprocess
import sys
import time
from datetime import UTC, datetime
from pathlib import Path


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cwd", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path, help="新增的证据目录")
    parser.add_argument("--gate-plan", type=Path)
    parser.add_argument("--gate-baseline", type=Path)
    parser.add_argument("--gate-approval", type=Path)
    parser.add_argument("--gate-ledger", type=Path)
    parser.add_argument("command", nargs=argparse.REMAINDER)
    args = parser.parse_args(argv)
    command = args.command[1:] if args.command[:1] == ["--"] else args.command
    if not command or not args.cwd.is_absolute() or not args.cwd.is_dir():
        parser.error("需要实际命令及存在的绝对工作目录。")
    cwd = args.cwd.resolve()
    binding = None
    gate_inputs = (args.gate_plan, args.gate_approval, args.gate_baseline)
    if (any(gate_inputs) or args.gate_ledger) and not all(gate_inputs):
        parser.error("前置门禁需要同时提供 --gate-plan、--gate-approval 和 --gate-baseline。")
    if args.gate_plan:
        # 普通命令留证仍可独立运行，只有门禁模式需要仓库的审查依赖。
        root = Path(__file__).resolve().parents[1]
        if str(root) not in sys.path:
            sys.path.insert(0, str(root))
        from scripts.check_review_workflow import preimplementation_binding

        binding = preimplementation_binding
        try:
            before = binding(cwd, args.gate_plan, args.gate_approval, args.gate_baseline, args.gate_ledger)
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            parser.error(str(exc))
    output = args.output.resolve()
    try:
        output.mkdir()
    except OSError as exc:
        parser.error(f"无法建立新证据目录：{exc}")

    program = command[0]
    executable = (cwd / program).resolve() if "/" in program or "\\" in program else shutil.which(program)
    if executable is not None:
        command[0] = str(Path(executable).resolve())
    record = {
        "schema": "review-command-v1",
        "argv": command,
        "cwd": str(cwd),
        "exit_code": None,
    }
    if binding is not None:
        record["preimplementation_before"] = before
        record["started_at_utc"] = datetime.now(UTC).isoformat()
    started = time.monotonic()
    out_path, err_path = output / "stdout.log", output / "stderr.log"
    result = 1
    with out_path.open("xb") as out, err_path.open("xb") as err:
        try:
            if executable is None:
                raise FileNotFoundError(program)
            result = subprocess.run(command, cwd=cwd, stdout=out, stderr=err, check=False).returncode
            record["exit_code"] = result
        except OSError as exc:
            record["launch_error"] = str(exc)
        except KeyboardInterrupt:
            record["interrupted"] = True
            result = 130
    record["elapsed_seconds"] = round(time.monotonic() - started, 3)
    if binding is not None:
        try:
            record["preimplementation_after"] = binding(cwd, args.gate_plan, args.gate_approval, args.gate_baseline, args.gate_ledger)
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            record["preimplementation_error"] = str(exc)
            result = result or 1
        if record.get("preimplementation_after") != before:
            result = result or 1
    for stream, path in (("stdout", out_path), ("stderr", err_path)):
        with path.open("rb") as f:
            record[stream] = {
                "path": str(path), "size": path.stat().st_size,
                "sha256": hashlib.file_digest(f, "sha256").hexdigest(),
            }
    receipt = output / "run.json"
    with receipt.open("x", encoding="utf-8") as f:
        json.dump(record, f, ensure_ascii=False, indent=2)
    print(f"exit={record['exit_code']} evidence={receipt}")
    return result


if __name__ == "__main__":
    raise SystemExit(main())
