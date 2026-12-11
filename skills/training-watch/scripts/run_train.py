#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""run_train.py -- 启动训练并登记运行状态，供 train_watch.py 判活与归因。

它解决三件事：
  1) 写 pidfile（wrapper 自己的 pid，用于存活检测）
  2) 写子进程 pid 到 <pidfile>.child（防止 wrapper 活着但训练已死）
  3) 记录真实退出码（137=被 OOM killer 杀、139=段错误、1=异常……差别很大）

用法：
  run_train.py --pidfile runs/x/train.pid --log runs/x/train.log \
               --exit-code-file runs/x/exit_code -- <命令> [参数...]

例：
  run_train.py --pidfile run/train.pid --log run/train.log \
               --exit-code-file run/exit_code -- .venv/bin/python -u train.py --epochs 10

退出码：训练进程的退出码原样透传（被信号杀死时按 shell 惯例记为 128+信号值，如 137/139）。
"""

import os
import signal
import subprocess
import sys

USAGE_EXIT = 3


def die(msg: str, code: int = USAGE_EXIT) -> "None":
    print(f"[run] {msg}", file=sys.stderr)
    if code == USAGE_EXIT:
        print(usage_text(), file=sys.stderr)
    sys.exit(code)


def usage_text() -> str:
    return __doc__ or ""


def parse_args(argv):
    """手写解析：-- 之后的参数（可能含 -x/--yy）必须原样透传给训练命令。"""
    pidfile = log = exit_code_file = ""
    i = 0
    while i < len(argv):
        arg = argv[i]
        if arg in ("--pidfile", "--log", "--exit-code-file"):
            if i + 1 >= len(argv):
                die(f"{arg} 缺少参数值")
            value = argv[i + 1]
            if arg == "--pidfile":
                pidfile = value
            elif arg == "--log":
                log = value
            else:
                exit_code_file = value
            i += 2
        elif arg == "--":
            return pidfile, log, exit_code_file, argv[i + 1:]
        elif arg in ("-h", "--help"):
            print(usage_text())
            sys.exit(USAGE_EXIT)
        else:
            die(f"未知参数: {arg}")
    return pidfile, log, exit_code_file, []


def ensure_parent(path: str) -> None:
    parent = os.path.dirname(os.path.abspath(path))
    if parent:
        os.makedirs(parent, exist_ok=True)


def write_text(path: str, text: str) -> None:
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(text)


def main(argv) -> int:
    pidfile, log, exit_code_file, cmd = parse_args(argv)

    if not (pidfile and log and exit_code_file):
        die("必须同时给出 --pidfile、--log、--exit-code-file")
    if not cmd:
        die("缺少 -- 之后的命令")

    for path in (pidfile, log, exit_code_file):
        ensure_parent(path)

    # 同一路径重跑时，旧 child pid / 退出码不能冒充本次运行的状态。
    for stale_path in (f"{pidfile}.child", exit_code_file):
        try:
            os.unlink(stale_path)
        except FileNotFoundError:
            pass
        except OSError as exc:
            print(f"[run] 无法清除旧状态文件 {stale_path}: {exc}", file=sys.stderr)
            return USAGE_EXIT

    # 1) wrapper 自己的 pid
    write_text(pidfile, f"{os.getpid()}\n")
    # 记录命令行，便于事后核对这次跑的到底是什么（run/train.cmd）
    cmd_note = pidfile[:-4] + ".cmd" if pidfile.endswith(".pid") else pidfile + ".cmd"
    write_text(cmd_note, " ".join(cmd) + "\n")

    # 每次启动清空日志：watchdog 靠 mtime 判活，旧内容会造成误判
    with open(log, "wb") as handle:
        handle.truncate(0)

    log_handle = open(log, "ab", buffering=0)

    try:
        child = subprocess.Popen(cmd, stdout=log_handle, stderr=subprocess.STDOUT)
    except OSError as exc:
        # 与 shell 一致：命令跑不起来按 127 记
        log_handle.write(f"[run] 无法启动命令: {exc}\n".encode("utf-8", "replace"))
        log_handle.close()
        write_text(exit_code_file, "127\n")
        print(f"[run] 无法启动命令: {exc}", file=sys.stderr)
        return 127

    # 2) 真实训练进程 pid
    write_text(f"{pidfile}.child", f"{child.pid}\n")

    def forward(signum, _frame):
        print(f"[run] 收到信号，转发给训练进程 {child.pid}", file=sys.stderr)
        try:
            child.send_signal(signal.SIGTERM)
        except OSError:
            pass

    signal.signal(signal.SIGINT, forward)
    signal.signal(signal.SIGTERM, forward)

    # 3) 真实退出码。Popen 用 -N 表示被信号 N 杀死，这里换成 shell 的 128+N
    rc = child.wait()
    if rc < 0:
        rc = 128 + (-rc)

    write_text(exit_code_file, f"{rc}\n")
    line = f"[run] 训练退出 rc={rc}\n"
    log_handle.write(line.encode("utf-8"))
    log_handle.close()
    sys.stderr.write(line)
    sys.stderr.flush()
    return rc


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    except KeyboardInterrupt:
        sys.exit(130)