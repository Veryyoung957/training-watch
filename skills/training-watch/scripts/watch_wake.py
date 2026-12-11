#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""watch_wake.py -- 本机叫醒器：轮询推送 topic，读到故障就退出（作业结束 = 唤醒 agent）。

与具体训练无关：只要有人往 topic 发 priority>=5 或标题含 [FAULT] 的消息就触发。

退出码（关键语义）：
  0 = 收到故障，证据已落盘 -> 后台作业结束 -> 运行时唤醒 agent
  2 = 超时，什么都没发生   -> 不该叫醒人
  1 = 参数错误

用法：
  watch_wake.py --topic <t> [--interval 10] [--timeout 3600] [--dir <告警目录>]
  watch_wake.py --topic <t> --once          # 调试：只看一次

必须用 run_in_background 起，否则退出码没有接收方。
只用标准库：不需要 jq / curl。
"""

import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

EXIT_FAULT = 0
EXIT_USAGE = 1
EXIT_NOTHING = 2
MAX_ATTACHMENT_BYTES = 16 * 1024 * 1024


def _origin(url: str):
    parts = urllib.parse.urlsplit(url)
    scheme = parts.scheme.lower()
    default_port = 443 if scheme == "https" else 80
    return scheme, (parts.hostname or "").lower(), parts.port or default_port


class SameOriginRedirectHandler(urllib.request.HTTPRedirectHandler):
    def __init__(self, base_url: str):
        super().__init__()
        self.base_origin = _origin(base_url)

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if _origin(newurl) != self.base_origin:
            raise urllib.error.HTTPError(
                newurl, code, "cross-origin attachment redirect refused", headers, fp)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def usage_text() -> str:
    return __doc__ or ""


def parse_args(argv):
    topic = ""
    interval = 10
    timeout = 3600
    out_dir = os.environ.get("TRAIN_WATCH_ALERTS") or os.path.join(
        os.getcwd(), ".train-watch", "alerts")
    ntfy_url = "https://ntfy.sh"
    once = False

    i = 0
    while i < len(argv):
        arg = argv[i]
        if arg in ("--topic", "--interval", "--timeout", "--dir", "--ntfy-url"):
            if i + 1 >= len(argv):
                print(f"[wake] {arg} 缺少参数值", file=sys.stderr)
                sys.exit(EXIT_USAGE)
            value = argv[i + 1]
            if arg == "--topic":
                topic = value
            elif arg == "--interval":
                interval = _positive_int(value, "--interval")
            elif arg == "--timeout":
                timeout = _positive_int(value, "--timeout", allow_zero=True)
            elif arg == "--dir":
                out_dir = value
            else:
                ntfy_url = value
            i += 2
        elif arg == "--once":
            once, i = True, i + 1
        elif arg in ("-h", "--help"):
            print(usage_text())
            sys.exit(EXIT_USAGE)
        else:
            print(f"[wake] 未知参数: {arg}", file=sys.stderr)
            print(usage_text(), file=sys.stderr)
            sys.exit(EXIT_USAGE)

    if not topic:
        print("[wake] 缺少 --topic", file=sys.stderr)
        print(usage_text(), file=sys.stderr)
        sys.exit(EXIT_USAGE)
    if "/" in topic or "\\" in topic or topic in (".", ".."):
        print(f"[wake] topic 含路径分隔符，拒绝: {topic!r}", file=sys.stderr)
        sys.exit(EXIT_USAGE)

    return topic, interval, timeout, out_dir, ntfy_url.rstrip("/"), once


def _positive_int(raw: str, key: str, allow_zero: bool = False) -> int:
    try:
        value = int(raw)
    except (TypeError, ValueError):
        print(f"[wake] {key} 必须是整数，得到: {raw!r}", file=sys.stderr)
        sys.exit(EXIT_USAGE)
    if value < 0 or (value == 0 and not allow_zero):
        print(f"[wake] {key} 必须 > 0，得到: {value}", file=sys.stderr)
        sys.exit(EXIT_USAGE)
    return value


def poll(ntfy_url: str, topic: str, since: str):
    """拉一次缓存消息，返回 (消息列表, 错误信息)。"""
    url = f"{ntfy_url}/{topic}/json?poll=1&since={since}"
    request = urllib.request.Request(url, method="GET")
    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            raw = response.read(4 * 1024 * 1024)
    except urllib.error.HTTPError as exc:
        return [], f"HTTP {exc.code}"
    except (urllib.error.URLError, OSError, ValueError) as exc:
        return [], str(exc)

    messages = []
    for line in raw.decode("utf-8", "replace").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            item = json.loads(line)
        except ValueError:
            continue
        if isinstance(item, dict) and item.get("event") == "message":
            messages.append(item)
    return messages, ""


def download_attachment(url: str, ntfy_url: str) -> str:
    """下载同源 ntfy 附件，避免把任意消息中的 URL 当作代理请求。"""
    target = urllib.parse.urlsplit(url)

    if target.scheme not in ("http", "https") or _origin(url) != _origin(ntfy_url):
        raise ValueError("附件 URL 与 ntfy 服务不同源，未自动下载")

    request = urllib.request.Request(url, method="GET")
    opener = urllib.request.build_opener(SameOriginRedirectHandler(ntfy_url))
    with opener.open(request, timeout=30) as response:
        length = response.headers.get("Content-Length")
        if length and int(length) > MAX_ATTACHMENT_BYTES:
            raise ValueError(f"附件超过 {MAX_ATTACHMENT_BYTES // (1024 * 1024)} MiB 下载上限")
        raw = response.read(MAX_ATTACHMENT_BYTES + 1)
    if len(raw) > MAX_ATTACHMENT_BYTES:
        raise ValueError(f"附件超过 {MAX_ATTACHMENT_BYTES // (1024 * 1024)} MiB 下载上限")
    return raw.decode("utf-8", "replace")


def local_time(epoch) -> str:
    try:
        return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(int(epoch)))
    except (ValueError, OSError, OverflowError):
        return f"@{epoch}"


def stamp(epoch) -> str:
    try:
        return time.strftime("%Y%m%d_%H%M%S", time.localtime(int(epoch)))
    except (ValueError, OSError, OverflowError):
        return ""


def main(argv) -> int:
    topic, interval, timeout, out_dir, ntfy_url, once = parse_args(argv)
    out_dir = os.path.abspath(os.path.expanduser(out_dir))
    os.makedirs(out_dir, exist_ok=True)

    state_file = os.path.join(out_dir, f".since_{topic}")
    # 首次从"现在"开始，避免重放历史消息
    if not os.path.isfile(state_file):
        with open(state_file, "w", encoding="utf-8") as handle:
            handle.write(f"{int(time.time())}\n")
    try:
        with open(state_file, "r", encoding="utf-8") as handle:
            last_ts = handle.read().strip() or f"{int(time.time())}"
    except OSError:
        last_ts = f"{int(time.time())}"

    deadline = time.time() + timeout
    print(f"[wake] 监听 topic={topic} 间隔={interval}s 超时={timeout}s 输出={out_dir}",
          flush=True)

    while True:
        messages, error = poll(ntfy_url, topic, last_ts)
        if error:
            print(f"[wake] 网络错误 ({error})，继续重试", file=sys.stderr, flush=True)

        for item in messages:
            epoch = item.get("time", 0)
            try:
                epoch_int = int(epoch)
            except (TypeError, ValueError):
                epoch_int = 0
            priority = item.get("priority") or 3
            try:
                priority = int(priority)
            except (TypeError, ValueError):
                priority = 3
            title = item.get("title") or ""
            message = item.get("message") or ""

            try:
                if epoch_int > int(last_ts):
                    last_ts = str(epoch_int)
                    with open(state_file, "w", encoding="utf-8") as handle:
                        handle.write(f"{last_ts}\n")
            except ValueError:
                pass

            if priority >= 5 or "[FAULT]" in title:
                when = local_time(epoch_int)
                name = f"{stamp(epoch_int) or f'alert_{epoch_int}'}.txt"
                path = os.path.join(out_dir, name)
                attachment = item.get("attachment") or {}
                attachment_url = (attachment.get("url")
                                  if isinstance(attachment, dict) else None)
                attachment_text = None
                if attachment_url:
                    try:
                        attachment_text = download_attachment(attachment_url, ntfy_url)
                    except (urllib.error.URLError, OSError, ValueError) as exc:
                        print(f"[wake] 无法下载附件 ({exc})，保留 URL", file=sys.stderr)

                lines = [f"time:   {when}", f"title:  {title}",
                         f"prio:   {priority}", "---", str(message)]
                if attachment_url:
                    lines.append(f"attach: {attachment_url}")
                if attachment_text is not None:
                    lines.extend(["------ attachment contents ------", attachment_text])
                with open(path, "w", encoding="utf-8") as handle:
                    handle.write("\n".join(lines) + "\n")

                print()
                print("########## ALERT ##########")
                print(f"time:  {when}")
                print(f"title: {title}")
                print(f"prio:  {priority}")
                print(f"saved: {path}")
                print("---------------------------")
                print(message)
                if attachment_text is not None:
                    print("------ attachment contents ------")
                    print(attachment_text)
                elif attachment_url:
                    print(f"attach: {attachment_url}")
                print("########## /ALERT ########")
                print("[wake] 收到故障，退出 -> 作业结束 -> 唤醒 agent", flush=True)
                return EXIT_FAULT

        if once:
            print("[wake] 单次模式，未发现故障", flush=True)
            return EXIT_NOTHING
        if time.time() >= deadline:
            print(f"[wake] 超时 {timeout}s，未收到故障", flush=True)
            return EXIT_NOTHING
        time.sleep(interval)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))