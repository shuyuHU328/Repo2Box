"""Command-line entry point for the same build and upgrade operations as the SDK."""

import argparse
import asyncio
import getpass
import json
import math
import os
import re
import shlex
import sys
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from .artifacts import Baseline, Redactor
from .engine import Engine
from .models import Result, TargetProposal
from .settings import ConfigError


class InputError(ValueError):
    """A CLI error safe to display without echoing input values."""


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="repo2box",
        description="构建、复用和升级项目沙箱",
        epilog="退出码  0 完成，1 失败，2 参数错误，3 需补充输入，4 升级未获通过，130 中断。",
    )
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("configure-model", help="交互配置 OpenAI 兼容接口", allow_abbrev=False)
    inspect = commands.add_parser("inspect", help="查看本地任务时间线", allow_abbrev=False)
    inspect.add_argument("run", type=Path, metavar="RUN", help="运行中或已结束的任务目录")
    build = commands.add_parser("build", help="构建环境或复用基线", allow_abbrev=False)
    build.add_argument("repo", metavar="REPO", help="本地 Git 仓库根目录或 HTTPS 地址")
    build.add_argument("--rev", default="HEAD", help="提交、分支或标签，默认 HEAD")
    build.add_argument(
        "--prebuild",
        action="store_true",
        help="首次构建时由智能体将可共享的安装步骤移入 Dockerfile",
    )
    goal = build.add_mutually_exclusive_group()
    goal.add_argument("--goal", help="需要验证的开发目标")
    goal.add_argument("--targets", type=Path, help="固定验收操作的 JSON 数组文件，跳过目标发现")
    upgrade = commands.add_parser(
        "upgrade",
        help="在基线提交上验证环境升级",
        description="至少提供 --instruction 或 --spec 之一。",
        allow_abbrev=False,
    )
    upgrade.add_argument("--instruction", default="", help="自然语言升级要求")
    upgrade.add_argument("--spec", type=Path, help="包含版本检查和附加目标的 JSON 文件")
    for command in (build, upgrade):
        command.add_argument(
            "--baseline", type=Path, required=command is upgrade, help="已验证的任务目录"
        )
        command.add_argument("--out", type=Path, help="存放结果的新目录，必须在仓库外")
        inputs = command.add_mutually_exclusive_group()
        inputs.add_argument(
            "--input-env",
            action="append",
            default=[],
            metavar="NAME",
            help="按名传入环境变量，可重复",
        )
        inputs.add_argument(
            "--env-file",
            type=Path,
            action="append",
            help="仓库外的输入文件，每行 NAME=VALUE，值按原文读取",
        )
        command.add_argument(
            "--timeout",
            type=float,
            help="任务总时限（秒），未指定时使用运行配置",
        )
        command.add_argument("--json", action="store_true", help="向标准输出写入 JSON 结果")
        command.add_argument("--no-agent", action="store_true", help="仅执行已有配置，不使用智能体")
    return parser


def _inputs(args: argparse.Namespace) -> dict[str, str]:
    name = re.compile(r"[A-Za-z_][A-Za-z_0-9]*")
    if not args.env_file:
        if any(not name.fullmatch(key) for key in args.input_env):
            raise InputError("--input-env 只能提供变量名")
        # Let the plan decide which missing inputs are required for this run.
        return {key: os.environ[key] for key in args.input_env if key in os.environ}

    if len(args.env_file) != 1:
        raise InputError("--env-file 只能指定一次")
    path = args.env_file[0].expanduser()
    entry = path.parent.resolve() / path.name
    resolved = path.resolve(strict=True)
    repo = args.repo if args.command == "build" else Baseline(args.baseline).plan.repo
    for location in (repo, args.baseline, args.out):
        if location is None or "://" in str(location):
            continue
        root = Path(location).expanduser().resolve()
        if resolved.is_relative_to(root) or entry.is_relative_to(root):
            raise InputError("--env-file 必须位于仓库、基线和任务目录之外")

    values = {}
    for number, line in enumerate(_read(resolved).split("\n"), start=1):
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        key, sep, value = line.partition("=")
        if not sep or not name.fullmatch(key) or key in values or "\0" in value:
            raise InputError(f"--env-file 第 {number} 行格式无效或变量重复")
        values[key] = value
    return values


def _read(path: Path) -> str:
    path = path.expanduser()
    if not path.is_file():
        raise InputError("输入路径必须指向普通文件")
    return path.read_text(encoding="utf-8")


class _Event(BaseModel):
    # Only render known columns, never free-form errors, commands or terminal escapes.
    model_config = ConfigDict(strict=True, allow_inf_nan=False)

    event: Literal["start", "end"]
    id: int
    stage: str = Field(pattern=r"^[a-z][a-z0-9_.-]{0,47}$")
    mode: str | None = Field(default=None, pattern=r"^[a-z][a-z0-9_.-]{0,31}$")
    status: Literal["running", "completed", "failed", "needs_input", "cancelled", "timeout"]
    elapsed_seconds: float = Field(ge=0)
    seconds: float | None = Field(default=None, ge=0)
    exit_code: int | None = None
    log_path: str | None = Field(
        default=None, pattern=r"^(logs|reports)(/[a-zA-Z0-9_][a-zA-Z0-9_.-]*)+$"
    )


def _inspect(run: Path) -> int:
    rows: dict[int, tuple[_Event, _Event]] = {}
    try:
        path = run.expanduser() / "events.jsonl"
        if path.is_symlink() or not path.is_file():
            raise InputError("未找到任务时间线，请确认任务目录中有 events.jsonl")
        with path.open("rb") as stream:
            for line in stream:
                try:
                    event = _Event.model_validate_json(line)
                except ValidationError:
                    if not line.endswith(b"\n"):  # A live writer may still be appending it.
                        break
                    raise InputError("events.jsonl 中有无法解析的任务事件") from None
                first, _ = rows.get(event.id, (event, event))
                rows[event.id] = first, event
        if not rows:
            raise InputError("任务暂无完整事件，请稍后重试")
    except InputError as exc:
        print(exc, file=sys.stderr)
        return 1
    except (OSError, RuntimeError):
        print("无法读取任务时间线，请检查目录和读取权限", file=sys.stderr)
        return 1

    print(" 开始偏移       耗时  状态         阶段                    退出码  日志")
    for first, last in rows.values():
        mode = last.mode or first.mode
        stage = f"{mode}.{last.stage}" if mode else last.stage
        duration = "-" if last.seconds is None else f"{last.seconds:.3f}s"
        code = "-" if last.exit_code is None else str(last.exit_code)
        print(
            f"{first.elapsed_seconds:8.3f}s  {duration:>9}  {last.status:<11}  "
            f"{stage:<22}  {code:>6}  {last.log_path or first.log_path or '-'}"
        )
    return 0


def _show(result: Result, as_json: bool, redactor: Redactor) -> int:
    if as_json:
        data = redactor.clean(result)
        # An input such as "pass" may overlap a fixed enum used by CI.
        data.update(status=result.status, recommendation=result.recommendation)
        print(json.dumps(data, ensure_ascii=False))
    else:
        status = {"completed": "已完成", "needs_input": "需补充信息", "failed": "失败"}
        print(f"[{status[result.status]}] {redactor.mask(result.summary)}")
        if result.missing:
            print(redactor.mask("待补充  " + "、".join(result.missing)))
        print("可复用  " + ("是" if result.reusable else "否"))
        if result.recommendation:
            advice = {"pass": "通过", "block": "暂缓升级", "unknown": "证据不足"}
            print(f"升级建议  {advice[result.recommendation]}")
        print(f"总耗时  {result.elapsed_seconds:.3f} 秒")
        directory = redactor.mask(result.output_dir)
        print(f"任务目录  {directory}")
        print(f"时间线  repo2box inspect {shlex.quote(directory)}")
    if result.status == "needs_input":
        return 3
    if result.status == "failed":
        return 1
    # A completed assessment can still advise against releasing an upgrade.
    return 4 if result.recommendation in {"block", "unknown"} else 0


def main(argv: list[str] | None = None) -> int:
    parser = _parser()
    args, extra = parser.parse_known_args(argv)
    if extra:
        parser.error("存在未识别的参数，请通过 --help 查看用法")
    if args.command == "inspect":
        return _inspect(args.run)
    if args.command == "configure-model":
        from .agent.model_config import save_model

        if not sys.stdin.isatty():
            parser.error("请在交互式终端中配置模型")
        try:
            url = input("Base URL（例如 https://gateway.example/v1）> ").strip()
            model = input("服务商提供的模型 ID > ").strip()
            key = getpass.getpass("API Key（输入不回显）> ").strip()
            path = save_model(model, key, url)
        except (KeyboardInterrupt, EOFError):
            print("已取消配置", file=sys.stderr)
            return 130
        except OSError:
            parser.error("无法写入用户模型配置，请检查目录权限")
        except ValueError as exc:
            parser.error(str(exc))
        print(f"已保存到 {path}（权限 600），下次任务生效。尚未请求模型。")
        return 0
    if args.timeout is not None and (not math.isfinite(args.timeout) or args.timeout <= 0):
        parser.error("--timeout 必须是有限正数")
    spec = None
    targets = {}
    try:
        if args.command == "upgrade":
            if not args.instruction.strip() and not args.spec:
                parser.error("升级需要 --instruction 或 --spec")
            if args.spec:
                spec = json.loads(_read(args.spec))
                if not isinstance(spec, dict):
                    parser.error("--spec 必须是 JSON 对象")
        elif args.targets:
            checks = TargetProposal(targets=json.loads(_read(args.targets))).targets
            targets = {"targets": checks}
        inputs = _inputs(args)
    except InputError as exc:
        parser.error(str(exc))
    except (OSError, ValueError, RuntimeError, KeyError):
        parser.error("请检查基线、验收操作、输入文件的格式与位置，以及环境变量名")

    redactor = Redactor(inputs)

    def progress(message: str) -> None:
        print(redactor.mask(message), file=sys.stderr, flush=True)

    try:
        prebuild = getattr(args, "prebuild", False)
        if prebuild and (args.no_agent or args.baseline):
            parser.error(
                "--prebuild 用于启用智能体的首次构建，不能与 --no-agent 或 --baseline 同用"
            )
        engine = Engine(
            timeout=args.timeout,
            use_agent=not args.no_agent,
            on_progress=progress,
            prebuild=prebuild,
        )
        common = {"baseline": args.baseline, "output_dir": args.out, "inputs": inputs}
        if args.command == "build":
            task = engine.build(repo=args.repo, rev=args.rev, goal=args.goal, **targets, **common)
        else:
            task = engine.upgrade(instruction=args.instruction, spec=spec, **common)
        return _show(asyncio.run(task), args.json, redactor)
    except ConfigError as exc:
        parser.error(redactor.mask(str(exc)))
    except KeyboardInterrupt:
        print("任务已中断", file=sys.stderr)
        return 130
    except Exception as exc:  # noqa: BLE001
        # Raw exception messages may include credentials or private file contents.
        print(
            f"任务异常终止（{type(exc).__name__}），请检查基线、输出目录与运行环境", file=sys.stderr
        )
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
