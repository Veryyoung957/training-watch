#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""train_watch.py -- 通用训练看门狗（模型 / 框架无关，靠配置适配）。

采样 进程 / 日志 / GPU -> 判故障 -> 推送（自带日志尾部）-> 落盘 -> 退出。
与具体训练代码解耦：只认 pidfile、日志文件、退出码文件三样东西。

用法：
  train_watch.py --config watch.conf [--once] [--keep-running] [--dry-run]
  train_watch.py --config watch.conf --topic dimp-xxx    # 覆盖配置里的 topic

退出码：0=无故障(--once)或故障已上报；3=参数/配置错误
配置项见同目录 watch.conf.example。核心思想：脚本提供机制，项目只提供配置文件。

只用标准库：远端只要有 python3（>=3.8），不需要 jq / curl / GNU coreutils。
"""

import glob
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request

USAGE_EXIT = 3
MAX_MESSAGE_BYTES = 4000      # ntfy 单条消息上限 4096B，留余量；超出的部分由附件承载
MAX_TAIL_BYTES = 8 * 1024 * 1024  # 反读日志的兜底：单行超长时不无限往前找
DETAIL_LIMIT = 2000           # alert.json / status.jsonl 里 detail 的上限

DEFAULTS = {
    "name": "train",
    "pidfile": "",
    "child_pidfile": "",
    "exit_code_file": "",
    "log": "",
    "log_glob": "",
    "interval": "30",
    "stall_sec": "900",
    "heartbeat_sec": "300",
    "topic": "",
    "ntfy_url": "https://ntfy.sh",
    "gpu": "auto",            # auto | on | off
    "pgid_check": "auto",     # auto | on | off
    "no_progress": "0",       # >0：连续 N 次采样无进展即告警
    "no_progress_sec": "0",   # >0：无进展持续秒数（优先于 no_progress）
    "fault_cooldown": "1800",
    "state_dir": "",
    "pattern_oom": (r"CUDA out of memory|OutOfMemoryError|OOM when allocating"
                    r"|RESOURCE_EXHAUSTED|out of memory"),
    "pattern_nan": r"(loss|metric|acc|ppl)[=: ]+.*(nan|inf)",
    "pattern_traceback": (r"Traceback \(most recent call last\)|RuntimeError"
                          r"|Segmentation fault|core dumped"),
    "extra_pattern": "",
}


class ConfigError(Exception):
    pass


# ---------------------------------------------------------------- 基础工具


def timestamp() -> str:
    """与 `date '+%Y-%m-%dT%H:%M:%S%z'` 一致的本地时间戳。"""
    return time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime())


def node_name() -> str:
    try:
        name = socket.gethostname()
    except OSError:
        return "remote"
    return name.split(".")[0] or "remote"


def append_line(path: str, text: str) -> None:
    try:
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(text if text.endswith("\n") else text + "\n")
    except OSError as exc:
        print(f"[watch] 写状态失败 {path}: {exc}", file=sys.stderr)


def read_pid(path: str) -> str:
    """读 pidfile：只留数字，最多 12 位（容忍 '12345\\n' 之类）。"""
    if not path:
        return ""
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as handle:
            raw = handle.read(4096)
    except OSError:
        return ""
    return "".join(ch for ch in raw if ch.isdigit())[:12]


def pid_alive(pid: str) -> bool:
    if not pid:
        return False
    try:
        os.kill(int(pid), 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        # 进程存在但不属于当前用户：算活，避免误报 PROCESS_GONE
        return True
    except (ValueError, OSError):
        return False
    return True


def tail_lines(path: str, count: int):
    """读文件最后 count 行。从文件尾反向分块读，不把整个日志读进内存。

    没有换行的超长单行（被 \r 覆盖写的进度条）会一直往前找，这里用 8 MiB 兜底。
    """
    if not path or count <= 0:
        return []
    try:
        with open(path, "rb") as handle:
            handle.seek(0, os.SEEK_END)
            size = handle.tell()
            block = 8192
            data = b""
            # 多读一行：末尾换行会让 splitlines 少算一条
            while size > 0 and data.count(b"\n") <= count:
                if len(data) >= MAX_TAIL_BYTES:
                    break
                step = min(block, size)
                size -= step
                handle.seek(size)
                data = handle.read(step) + data
    except OSError:
        return []
    lines = data.splitlines()
    return [line.decode("utf-8", "replace") for line in lines[-count:]]


def to_int(raw: str, key: str, default: int) -> int:
    if raw is None or str(raw).strip() == "":
        return default
    try:
        return int(str(raw).strip())
    except ValueError:
        try:
            return int(float(str(raw).strip()))
        except ValueError:
            raise ConfigError(f"{key} 必须是整数，得到: {raw!r}")


def to_float(raw: str, key: str, default: float) -> float:
    if raw is None or str(raw).strip() == "":
        return default
    try:
        return float(str(raw).strip())
    except ValueError:
        raise ConfigError(f"{key} 必须是数字，得到: {raw!r}")


# ---------------------------------------------------------------- 配置


class Config:
    """key=value 配置。不做 shell 求值（不会被 source，安全）。"""

    def __init__(self, path: str):
        self.path = os.path.abspath(os.path.expanduser(path))
        self.dir = os.path.dirname(self.path) or "."
        raw = dict(DEFAULTS)
        extra_patterns = []

        try:
            with open(self.path, "r", encoding="utf-8", errors="replace") as handle:
                for line in handle:
                    line = line.split("#", 1)[0]           # 行内注释；值里别用 #
                    if not line.strip() or "=" not in line:
                        continue
                    key, value = line.split("=", 1)
                    key, value = key.strip(), value.strip()
                    if key == "extra_pattern":
                        if value:
                            extra_patterns.append(value)
                        raw["extra_pattern"] = "|".join(extra_patterns)
                    elif key in raw:
                        raw[key] = value
                    else:
                        print(f"[watch] 忽略未知配置项: {key}", file=sys.stderr)
        except OSError as exc:
            raise ConfigError(f"配置读取失败 {self.path}: {exc}")

        self.name = raw["name"] or "train"
        self.pidfile = self._abs(raw["pidfile"])
        self.child_pidfile = self._abs(raw["child_pidfile"])
        self.exit_code_file = self._abs(raw["exit_code_file"])
        self.log = self._abs(raw["log"])
        self.log_glob = self._abs(raw["log_glob"])

        self.interval = to_int(raw["interval"], "interval", 30)
        self.stall_sec = to_int(raw["stall_sec"], "stall_sec", 900)
        self.heartbeat_sec = to_int(raw["heartbeat_sec"], "heartbeat_sec", 300)
        self.no_progress = to_int(raw["no_progress"], "no_progress", 0)
        self.no_progress_sec = to_float(raw["no_progress_sec"], "no_progress_sec", 0.0)
        self.fault_cooldown = to_int(raw["fault_cooldown"], "fault_cooldown", 1800)

        self.topic = raw["topic"]
        self.ntfy_url = (raw["ntfy_url"] or "https://ntfy.sh").rstrip("/")
        self.gpu = raw["gpu"] or "auto"
        self.pgid_check = raw["pgid_check"] or "auto"

        state_dir = raw["state_dir"] or os.environ.get(
            "TRAIN_WATCH_STATE", os.path.join(os.path.expanduser("~"), ".train-watch"))
        self.state_dir = self._abs(state_dir)

        self.pattern_oom = raw["pattern_oom"]
        self.pattern_nan = raw["pattern_nan"]
        self.pattern_traceback = raw["pattern_traceback"]
        self.extra_pattern = raw["extra_pattern"]

        if not self.pidfile:
            raise ConfigError("配置缺少 pidfile")
        if not self.log and not self.log_glob:
            raise ConfigError("配置缺少 log 或 log_glob")
        if self.interval <= 0:
            raise ConfigError(f"interval 必须 > 0，得到: {self.interval}")

    def _abs(self, path: str) -> str:
        """相对路径按配置文件所在目录解析；支持 ~（旧版 bash 不支持 ~）。"""
        if not path:
            return ""
        path = os.path.expanduser(path)
        if os.path.isabs(path):
            return path
        return os.path.normpath(os.path.join(self.dir, path))


# ---------------------------------------------------------------- 推送


class Notifier:
    """ntfy 推送。topic 为空或 --dry-run 时只打印，不发请求。

    文本走 JSON 发布（PUT /）：标题含中文也不会因 HTTP 头编码而失败。
    附件走二进制上传（PUT /{topic} + Filename 头），与旧版 wire 格式兼容。
    """

    def __init__(self, base_url: str, topic: str, dry_run: bool):
        self.base_url = base_url.rstrip("/")
        self.topic = topic
        self.dry_run = dry_run

    @property
    def enabled(self) -> bool:
        return bool(self.topic) and not self.dry_run

    def publish_text(self, title: str, body: str, priority: int, tags: str) -> None:
        if not self.enabled:
            print(f"[push:dry] prio={priority} title={title}", flush=True)
            for line in body.rstrip("\n").splitlines():
                print(f"    {line}", flush=True)
            return

        payload = {
            "topic": self.topic,
            "title": title,
            "message": self._fit(body),
            "priority": priority,
            "tags": [tag for tag in tags.split(",") if tag],
        }
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        status, detail = self._request(
            "PUT", f"{self.base_url}/", data,
            {"Content-Type": "application/json; charset=utf-8"}, 20)
        if status is None or status >= 400:
            print(f"[watch] 文本推送失败 status={status} {detail}", file=sys.stderr)

    def publish_file(self, name: str, body: str, priority: int = 3,
                     title: str = "log tail", tags: str = "") -> None:
        """发布附件本身作为 ntfy 消息；故障附件可用 priority/title 触发叫醒器。"""
        if not self.enabled:
            print(f"[push:dry] prio={priority} title={title}", flush=True)
            for line in body.rstrip("\n").splitlines():
                print(f"    {line}", flush=True)
            return
        headers = {
            "Filename": name,
            "Title": title,
            "Priority": str(priority),
        }
        if tags:
            headers["Tags"] = tags
        status, detail = self._request(
            "PUT", f"{self.base_url}/{self.topic}", body.encode("utf-8"),
            headers, 30)
        if status is None or status >= 400:
            print(f"[watch] 附件上传失败 status={status} {detail}", file=sys.stderr)

    @staticmethod
    def _fit(body: str) -> str:
        """把消息体压到 ntfy 允许的大小内；完整内容仍随附件上传。"""
        raw = body.encode("utf-8")
        if len(raw) <= MAX_MESSAGE_BYTES:
            return body
        keep = raw[:MAX_MESSAGE_BYTES - 120].decode("utf-8", "ignore")
        return keep + "\n...(已截断，完整内容见附件 fault_*.txt)"

    @staticmethod
    def _request(method, url, data, headers, timeout):
        request = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                return response.status, response.read(512).decode("utf-8", "replace")
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read(512).decode("utf-8", "replace")
        except (urllib.error.URLError, OSError, ValueError) as exc:
            return None, str(exc)


# ---------------------------------------------------------------- 看门狗


class Watchdog:
    def __init__(self, cfg: Config, notifier: Notifier):
        self.cfg = cfg
        self.notifier = notifier
        self.node = node_name()
        self.alert_file = os.path.join(cfg.state_dir, "alert.json")
        self.status_file = os.path.join(cfg.state_dir, "status.jsonl")
        self.rx_oom = self._compile(cfg.pattern_oom, "pattern_oom")
        self.rx_nan = self._compile(cfg.pattern_nan, "pattern_nan")
        self.rx_traceback = self._compile(cfg.pattern_traceback, "pattern_traceback")
        self.rx_extra = self._compile(cfg.extra_pattern, "extra_pattern")
        self.has_nvidia_smi = shutil.which("nvidia-smi") is not None
        self.gpu_summary = "n/a"
        self.gpu_util_max = -1

        self.last_hb = 0
        self.last_fault_ts = 0
        self.last_fault_code = ""
        self.no_progress_samples = 0
        self.no_progress_since = 0

        try:
            os.makedirs(cfg.state_dir, exist_ok=True)
        except OSError as exc:
            # 落盘不可写不该让监控本身挂掉：推送照常，只是没有本地证据
            print(f"[watch] 无法创建 state_dir {cfg.state_dir}: {exc}", file=sys.stderr)

    @staticmethod
    def _compile(pattern: str, key: str):
        """空模式 = 关闭该判据（旧版把空正则当'匹配一切'，反而必然误报）。"""
        if not pattern or not pattern.strip():
            return None
        try:
            return re.compile(pattern, re.IGNORECASE)
        except re.error as exc:
            print(f"[watch] {key} 不是合法正则，已忽略: {exc}", file=sys.stderr)
            return None

    # ---------------- 采样 ----------------

    def log_files(self):
        if self.cfg.log_glob:
            return sorted(glob.glob(self.cfg.log_glob))
        if self.cfg.log:
            return [self.cfg.log]
        return []

    def newest_log(self) -> str:
        best, best_mtime = "", None
        for path in self.log_files():
            try:
                mtime = os.stat(path).st_mtime
            except OSError:
                continue
            if best_mtime is None or mtime > best_mtime:
                best, best_mtime = path, mtime
        return best

    def log_newest_age(self) -> int:
        """最近被写过的那个日志距现在多少秒；没有任何文件返回 -1。"""
        newest = -1
        now = time.time()
        for path in self.log_files():
            try:
                mtime = os.stat(path).st_mtime
            except OSError:
                continue
            age = int(now - mtime)
            if newest < 0 or age < newest:
                newest = age
        return newest

    def tail(self, count: int):
        path = self.newest_log()
        if not path:
            return ["(no log)"]
        lines = tail_lines(path, count)
        return lines if lines else ["(no log)"]

    def sample_gpu(self):
        self.gpu_summary, self.gpu_util_max = "n/a", -1
        if self.cfg.gpu == "off":
            return
        if self.cfg.gpu != "on" and not self.has_nvidia_smi:
            return
        try:
            done = subprocess.run(
                ["nvidia-smi",
                 "--query-gpu=utilization.gpu,memory.used,memory.total",
                 "--format=csv,noheader,nounits"],
                capture_output=True, text=True, timeout=15, check=False)
        except (OSError, subprocess.SubprocessError):
            return
        rows = [row for row in done.stdout.splitlines() if row.strip()]
        if done.returncode != 0 or not rows:
            return

        utils, used, total = [], 0, 0
        for row in rows:
            parts = [part.strip() for part in row.split(",")]
            if len(parts) < 3:
                continue
            utils.append(_num(parts[0]))
            used += _num(parts[1])
            total += _num(parts[2])
        if not utils:
            return
        count = len(utils)
        self.gpu_summary = (f"util~{sum(utils) // count}% mem={used}/{total}MiB "
                            f"gpus={count}")
        self.gpu_util_max = max(utils)

    def pgid_alive(self) -> bool:
        """进程组存活：覆盖 launcher 已死、worker 成孤儿的场景。"""
        if self.cfg.pgid_check == "off":
            return False
        pid = read_pid(self.cfg.pidfile)
        if not pid_alive(pid):
            return False
        try:
            pgid = os.getpgid(int(pid))
        except OSError:
            return False
        try:
            os.killpg(pgid, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        except OSError:
            return False
        return True

    # ---------------- 判故障 ----------------

    @staticmethod
    def _last_hit(lines, regex):
        if regex is None:
            return ""
        hit = ""
        for line in lines:
            if regex.search(line):
                hit = line
        return hit

    def decide_fault(self, alive: bool, pid: str, age: int, tail300):
        """故障优先级与旧版一致：进程 > 无日志 > 停更 > OOM > NAN > TRACEBACK > 自定义。"""
        if not alive:
            code = read_exit_code(self.cfg.exit_code_file)
            label = classify_exit(code)
            return "PROCESS_GONE", f"pid={pid or 'none'} exit={code or 'n/a'} -> {label}"
        if age < 0:
            return "NO_LOG", "日志文件不存在"
        if age > self.cfg.stall_sec:
            return "LOG_STALL", f"age={age}s > {self.cfg.stall_sec}s"
        for name, regex in (("OOM", self.rx_oom), ("NAN", self.rx_nan),
                            ("TRACEBACK", self.rx_traceback), ("PATTERN", self.rx_extra)):
            hit = self._last_hit(tail300, regex)
            if hit:
                return name, hit
        return "", ""

    def decide_no_progress(self, age: int, now: int):
        """GPU 一直 0% 且日志不动：两个条件同时成立才算，避免误判数据加载阶段。"""
        if self.cfg.no_progress <= 0 and self.cfg.no_progress_sec <= 0:
            return "", ""
        if self.gpu_util_max < 0:
            return "", ""           # 没有 GPU 采样，该判据不可用
        stalled = self.gpu_util_max == 0 and age > self.cfg.interval * 2
        if not stalled:
            self.no_progress_samples = 0
            self.no_progress_since = 0
            return "", ""

        self.no_progress_samples += 1
        if self.no_progress_since == 0:
            self.no_progress_since = now
        if self.cfg.no_progress_sec > 0:
            elapsed = now - self.no_progress_since
            if elapsed >= self.cfg.no_progress_sec:
                return "NO_PROGRESS", f"连续 {int(elapsed)}s GPU 0% 且日志不动"
        elif self.no_progress_samples >= self.cfg.no_progress:
            return "NO_PROGRESS", f"连续 {self.no_progress_samples} 次采样 GPU 0% 且日志不动"
        return "", ""

    # ---------------- 上报 ----------------

    def emit_fault(self, code: str, detail: str, age: int) -> None:
        files = self.log_files()
        # 结构化落盘只留摘要：命中行可能是几 MB 的单行 dump，全文在附件里
        summary = detail if len(detail) <= DETAIL_LIMIT else detail[:DETAIL_LIMIT] + "…"
        when = timestamp()      # 同一次告警只取一次时间，正文与 alert.json 保持一致
        body = "\n".join([
            f"run:    {self.cfg.name}",
            f"node:   {self.node}",
            f"code:   {code}",
            f"time:   {when}",
            f"detail: {detail}",
            f"log:    {age} s ago  ({' '.join(files)}{' ' if files else ''})",
            f"gpu:    {self.gpu_summary}",
            "------ tail 40 ------",
            *self.tail(40),
        ]) + "\n"

        # 把故障内容作为同一条高优先级附件消息发布：叫醒器可从这个事件下载完整正文。
        fault_title = f"[FAULT] {self.cfg.name}: {code} @ {self.node}"
        # HTTP headers cannot carry arbitrary Unicode through urllib; keep the event title ASCII.
        fault_title = fault_title.encode("ascii", "replace").decode("ascii")
        filename = f"fault_{time.strftime('%Y%m%d_%H%M%S')}.txt"
        self.notifier.publish_file(
            filename, body, priority=5, title=fault_title,
            tags="rotating_light,warning")

        alert = {
            "run": self.cfg.name,
            "code": code,
            "node": self.node,
            "time": when,
            "log_age_s": age,
            "detail": summary,
        }
        try:
            with open(self.alert_file, "w", encoding="utf-8") as handle:
                handle.write(json.dumps(alert, indent=2, ensure_ascii=False) + "\n")
        except OSError as exc:
            print(f"[watch] 写 alert.json 失败: {exc}", file=sys.stderr)

        append_line(self.status_file, f"{timestamp()} FAULT {code} {summary}")
        print(f"[watch] FAULT {code} — {summary}", flush=True)

    def heartbeat(self) -> None:
        body = "\n".join([
            f"{self.cfg.name} alive",
            self.gpu_summary,
            *self.tail(3),
        ]) + "\n"
        self.notifier.publish_text(
            f"[HB] {self.cfg.name} alive @ {self.node}", body, 2, "heartbeat")

    # ---------------- 主循环 ----------------

    def run(self, once: bool, keep: bool) -> int:
        while True:
            now = int(time.time())
            age = self.log_newest_age()
            self.sample_gpu()

            pid = read_pid(self.cfg.pidfile)
            child = read_pid(self.cfg.child_pidfile)
            alive = pid_alive(pid) or pid_alive(child) or self.pgid_alive()

            line = f"alive={1 if alive else 0} age={age}s gpu={self.gpu_summary}"
            append_line(self.status_file, f"{timestamp()} {line}")
            if once:
                print(f"[watch] {line}", flush=True)

            tail300 = self.tail(300) if (alive and age >= 0) else []
            code, detail = self.decide_fault(alive, pid, age, tail300)
            if not code:
                code, detail = self.decide_no_progress(age, now)

            if code:
                fresh = not (keep and code == self.last_fault_code
                             and now - self.last_fault_ts < self.cfg.fault_cooldown)
                if fresh:
                    self.emit_fault(code, detail, age)
                    self.last_fault_ts, self.last_fault_code = now, code
                if not keep:
                    return 0
                time.sleep(self.cfg.interval)
                continue

            if self.cfg.heartbeat_sec > 0 and now - self.last_hb >= self.cfg.heartbeat_sec:
                self.heartbeat()
                self.last_hb = now

            if once:
                return 0
            time.sleep(self.cfg.interval)


def _num(text: str) -> int:
    try:
        return int(float(text))
    except (TypeError, ValueError):
        return 0


def read_exit_code(path: str) -> str:
    if not path:
        return ""
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as handle:
            raw = handle.read(64)
    except OSError:
        return ""
    return "".join(ch for ch in raw if ch.isdigit())[:3]


def classify_exit(code: str) -> str:
    table = {"0": "EXIT_0", "1": "ERROR", "130": "SIGINT", "137": "OOMKILLED",
             "139": "SEGFAULT", "143": "SIGTERM"}
    if code in table:
        return table[code]
    if not code:
        return "UNKNOWN"
    return f"EXIT_{code}"


# ---------------------------------------------------------------- 入口


def parse_args(argv):
    config = topic = ""
    once = keep = dry = False
    i = 0
    while i < len(argv):
        arg = argv[i]
        if arg in ("--config", "--topic"):
            if i + 1 >= len(argv):
                raise ConfigError(f"{arg} 缺少参数值")
            if arg == "--config":
                config = argv[i + 1]
            else:
                topic = argv[i + 1]
            i += 2
        elif arg == "--once":
            once, i = True, i + 1
        elif arg == "--keep-running":
            keep, i = True, i + 1
        elif arg == "--dry-run":
            dry, i = True, i + 1
        elif arg in ("-h", "--help"):
            print(__doc__)
            sys.exit(USAGE_EXIT)
        else:
            raise ConfigError(f"未知参数: {arg}")
    return config, topic, once, keep, dry


def main(argv) -> int:
    try:
        config_path, topic, once, keep, dry = parse_args(argv)
    except ConfigError as exc:
        print(f"[watch] {exc}", file=sys.stderr)
        print(__doc__, file=sys.stderr)
        return USAGE_EXIT

    if not config_path:
        print("[watch] 缺少 --config", file=sys.stderr)
        print(__doc__, file=sys.stderr)
        return USAGE_EXIT

    config_path = os.path.expanduser(config_path)
    if not os.path.isfile(config_path):
        print(f"[watch] 配置不存在: {config_path}", file=sys.stderr)
        return USAGE_EXIT

    try:
        cfg = Config(config_path)
    except ConfigError as exc:
        print(f"[watch] {exc}", file=sys.stderr)
        return USAGE_EXIT

    if topic:
        cfg.topic = topic

    notifier = Notifier(cfg.ntfy_url, cfg.topic, dry)
    try:
        return Watchdog(cfg, notifier).run(once, keep)
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))