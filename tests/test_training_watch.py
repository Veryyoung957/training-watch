#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""training-watch 脚本测试（纯标准库，不联网，不需要 GPU）。

跑法：
    python3 -m unittest discover -s tests -v
"""

import io
import json
import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stderr
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
SCRIPTS = REPO / "skills" / "training-watch" / "scripts"
RUN_TRAIN = SCRIPTS / "run_train.py"
TRAIN_WATCH = SCRIPTS / "train_watch.py"
WATCH_WAKE = SCRIPTS / "watch_wake.py"

sys.path.insert(0, str(SCRIPTS))
import train_watch  # noqa: E402


# ------------------------------------------------------------------ 工具


def dead_pid() -> int:
    """取一个刚退出、几乎不可能被复用的 pid。"""
    proc = subprocess.Popen([sys.executable, "-c", "pass"])
    proc.wait()
    return proc.pid


def write(path, text: str) -> None:
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    Path(path).write_text(text, encoding="utf-8")


def touch_old(path, seconds_ago: float) -> None:
    write(path, "old\n")
    stamp = time.time() - seconds_ago
    os.utime(path, (stamp, stamp))


class TempDirCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)


# ------------------------------------------------------------------ 单元


class TestConfig(TempDirCase):
    def make(self, text: str) -> train_watch.Config:
        path = self.dir / "watch.conf"
        write(path, text)
        stderr = io.StringIO()
        with redirect_stderr(stderr):
            cfg = train_watch.Config(str(path))
        cfg.stderr_text = stderr.getvalue()
        return cfg

    def test_defaults_and_types(self):
        cfg = self.make("pidfile=run.pid\nlog=train.log\n")
        self.assertEqual(cfg.name, "train")
        self.assertEqual(cfg.interval, 30)
        self.assertEqual(cfg.stall_sec, 900)
        self.assertEqual(cfg.heartbeat_sec, 300)
        self.assertEqual(cfg.ntfy_url, "https://ntfy.sh")
        self.assertEqual(cfg.topic, "")

    def test_comments_and_blank_lines(self):
        cfg = self.make(
            "# 注释\n\n"
            "pidfile=run.pid     # 行内注释\n"
            "log=demo.log\n"
            "interval=5\n")
        self.assertTrue(cfg.pidfile.endswith("run.pid"))
        self.assertNotIn("#", cfg.pidfile)
        self.assertEqual(cfg.interval, 5)

    def test_relative_paths_resolve_against_config_dir(self):
        cfg = self.make("pidfile=run/train.pid\nlog=log/train.log\n")
        self.assertEqual(Path(cfg.pidfile), self.dir / "run/train.pid")
        self.assertEqual(Path(cfg.log), self.dir / "log/train.log")

    def test_tilde_expands(self):
        cfg = self.make("pidfile=~/run/train.pid\nlog=~/run/train.log\n")
        home = os.path.expanduser("~")
        self.assertEqual(cfg.pidfile, os.path.join(home, "run/train.pid"))
        self.assertNotIn("~", cfg.pidfile)

    def test_unknown_key_warns(self):
        cfg = self.make("pidfile=run.pid\nlog=a.log\nnonsense=1\n")
        self.assertIn("nonsense", cfg.stderr_text)

    def test_extra_pattern_accumulates(self):
        cfg = self.make(
            "pidfile=run.pid\nlog=a.log\n"
            "extra_pattern=FOO\nextra_pattern=BAR\n")
        self.assertEqual(cfg.extra_pattern, "FOO|BAR")

    def test_missing_pidfile_rejected(self):
        with self.assertRaises(train_watch.ConfigError):
            self.make("log=a.log\n")

    def test_missing_log_rejected(self):
        with self.assertRaises(train_watch.ConfigError):
            self.make("pidfile=run.pid\n")

    def test_bad_integer_rejected(self):
        with self.assertRaises(train_watch.ConfigError):
            self.make("pidfile=run.pid\nlog=a.log\ninterval=abc\n")
        with self.assertRaises(train_watch.ConfigError):
            self.make("pidfile=run.pid\nlog=a.log\nstall_sec=1.2.3\n")

    def test_state_dir_defaults_under_home(self):
        cfg = self.make("pidfile=run.pid\nlog=a.log\n")
        self.assertIn(".train-watch", cfg.state_dir)

    def test_state_dir_relative_is_resolved(self):
        cfg = self.make("pidfile=run.pid\nlog=a.log\nstate_dir=state\n")
        self.assertEqual(Path(cfg.state_dir), self.dir / "state")


class TestProbes(TempDirCase):
    def test_read_pid_keeps_digits_only(self):
        path = self.dir / "x.pid"
        write(path, "  pid=4321\n")
        self.assertEqual(train_watch.read_pid(str(path)), "4321")
        write(path, "123456789012345\n")
        self.assertEqual(len(train_watch.read_pid(str(path))), 12)

    def test_read_pid_missing_file(self):
        self.assertEqual(train_watch.read_pid(str(self.dir / "nope.pid")), "")
        self.assertEqual(train_watch.read_pid(""), "")

    def test_pid_alive(self):
        self.assertTrue(train_watch.pid_alive(str(os.getpid())))
        self.assertFalse(train_watch.pid_alive(str(dead_pid())))
        self.assertFalse(train_watch.pid_alive(""))

    def test_tail_lines(self):
        path = self.dir / "big.log"
        with open(path, "w", encoding="utf-8") as handle:
            for i in range(5000):
                handle.write(f"line {i}\n")
        tail = train_watch.tail_lines(str(path), 3)
        self.assertEqual(tail, ["line 4997", "line 4998", "line 4999"])

    def test_tail_lines_shorter_than_request(self):
        path = self.dir / "small.log"
        write(path, "a\nb\n")
        self.assertEqual(train_watch.tail_lines(str(path), 40), ["a", "b"])

    def test_tail_lines_missing(self):
        self.assertEqual(train_watch.tail_lines(str(self.dir / "none.log"), 5), [])

    def test_tail_lines_no_trailing_newline(self):
        path = self.dir / "nonl.log"
        write(path, "a\nb")
        self.assertEqual(train_watch.tail_lines(str(path), 5), ["a", "b"])


class TestClassify(TempDirCase):
    def test_exit_codes(self):
        cases = {"0": "EXIT_0", "1": "ERROR", "130": "SIGINT", "137": "OOMKILLED",
                 "139": "SEGFAULT", "143": "SIGTERM", "": "UNKNOWN", "3": "EXIT_3"}
        for raw, expected in cases.items():
            self.assertEqual(train_watch.classify_exit(raw), expected, raw)

    def test_read_exit_code(self):
        path = self.dir / "e.exit"
        write(path, "137\n")
        self.assertEqual(train_watch.read_exit_code(str(path)), "137")
        write(path, "12abc34\n")
        self.assertEqual(train_watch.read_exit_code(str(path)), "123")
        self.assertEqual(train_watch.read_exit_code(str(self.dir / "no")), "")


class TestNotifier(TempDirCase):
    def test_fit_keeps_small_body(self):
        self.assertEqual(train_watch.Notifier._fit("abc"), "abc")

    def test_fit_truncates_big_body(self):
        fitted = train_watch.Notifier._fit("x" * 20000)
        self.assertLessEqual(len(fitted.encode("utf-8")),
                             train_watch.MAX_MESSAGE_BYTES)
        self.assertIn("已截断", fitted)

    def test_fit_respects_multibyte_boundary(self):
        fitted = train_watch.Notifier._fit("汉" * 5000)
        fitted.encode("utf-8")          # 不能抛 UnicodeEncodeError
        self.assertLessEqual(len(fitted.encode("utf-8")),
                             train_watch.MAX_MESSAGE_BYTES)


class TestPatterns(TempDirCase):
    def watchdog(self, conf_extra: str = "") -> train_watch.Watchdog:
        write(self.dir / "train.log", "step 1\n")
        write(self.dir / "watch.conf",
              "pidfile=run.pid\nlog=train.log\ngpu=off\nheartbeat_sec=0\n"
              "state_dir=state\n" + conf_extra)
        cfg = train_watch.Config(str(self.dir / "watch.conf"))
        return train_watch.Watchdog(cfg, train_watch.Notifier("", "", True))

    def test_empty_pattern_is_disabled(self):
        dog = self.watchdog("pattern_nan=\n")
        self.assertIsNone(dog.rx_nan)
        code, _ = dog.decide_fault(True, "1", 0, ["step 3 loss=nan"])
        self.assertEqual(code, "")       # 旧版这里必然误报 NAN

    def test_invalid_regex_is_disabled(self):
        stderr = io.StringIO()
        with redirect_stderr(stderr):
            dog = self.watchdog("pattern_oom=([unclosed\n")
        self.assertIsNone(dog.rx_oom)
        self.assertIn("pattern_oom", stderr.getvalue())

    def test_patterns_are_case_insensitive(self):
        dog = self.watchdog()
        code, detail = dog.decide_fault(True, "1", 0, ["cuda out of memory"])
        self.assertEqual(code, "OOM")
        self.assertEqual(detail, "cuda out of memory")


class TestDecide(TempDirCase):
    def setUp(self):
        super().setUp()
        write(self.dir / "train.log", "step 1\n")
        write(self.dir / "watch.conf",
              "name=t\npidfile=run.pid\nchild_pidfile=run.pid.child\n"
              "exit_code_file=run.exit\nlog=train.log\ngpu=off\nheartbeat_sec=0\n"
              "state_dir=state\n")
        self.cfg = train_watch.Config(str(self.dir / "watch.conf"))
        self.dog = train_watch.Watchdog(
            self.cfg, train_watch.Notifier("", "", True))

    def test_process_gone_has_priority(self):
        write(self.dir / "run.exit", "137\n")
        code, detail = self.dog.decide_fault(
            False, "4242", 999, ["CUDA out of memory"])
        self.assertEqual(code, "PROCESS_GONE")
        self.assertEqual(detail, "pid=4242 exit=137 -> OOMKILLED")

    def test_process_gone_without_exit_code(self):
        code, detail = self.dog.decide_fault(False, "", -1, [])
        self.assertEqual(code, "PROCESS_GONE")
        self.assertIn("exit=n/a -> UNKNOWN", detail)

    def test_no_log(self):
        self.assertEqual(self.dog.decide_fault(True, "1", -1, [])[0], "NO_LOG")

    def test_stall(self):
        self.assertEqual(self.dog.decide_fault(True, "1", 901, [])[0], "LOG_STALL")

    def test_pattern_priority_order(self):
        self.assertEqual(
            self.dog.decide_fault(True, "1", 1, ["CUDA out of memory", "loss=nan"])[0],
            "OOM")
        self.assertEqual(
            self.dog.decide_fault(True, "1", 1, ["loss=nan", "RuntimeError: x"])[0],
            "NAN")
        self.assertEqual(
            self.dog.decide_fault(True, "1", 1, ["RuntimeError: x", "MYERR: y"])[0],
            "TRACEBACK")

    def test_no_fault_when_clean(self):
        self.assertEqual(self.dog.decide_fault(True, "1", 5, ["step 1 loss=0.2"]),
                         ("", ""))

    def test_no_progress_needs_both_conditions(self):
        self.cfg.no_progress = 2
        self.cfg.interval = 10
        self.dog.gpu_util_max = 0
        self.assertEqual(self.dog.decide_no_progress(5, 1000)[0], "")
        self.assertEqual(self.dog.decide_no_progress(100, 1030)[0], "")
        code, detail = self.dog.decide_no_progress(100, 1060)
        self.assertEqual(code, "NO_PROGRESS")
        self.assertIn("2 次采样", detail)

    def test_no_progress_resets_when_gpu_busy(self):
        self.cfg.no_progress = 1
        self.cfg.interval = 10
        self.dog.gpu_util_max = 0
        self.dog.decide_no_progress(100, 1000)
        self.dog.gpu_util_max = 80
        self.assertEqual(self.dog.decide_no_progress(100, 1010)[0], "")
        self.assertEqual(self.dog.no_progress_samples, 0)

    def test_no_progress_seconds_mode(self):
        self.cfg.no_progress = 0
        self.cfg.no_progress_sec = 30
        self.cfg.interval = 10
        self.dog.gpu_util_max = 0
        self.assertEqual(self.dog.decide_no_progress(100, 1000)[0], "")
        code, _ = self.dog.decide_no_progress(100, 1035)
        self.assertEqual(code, "NO_PROGRESS")

    def test_no_progress_unavailable_without_gpu(self):
        self.cfg.no_progress = 1
        self.dog.gpu_util_max = -1
        self.assertEqual(self.dog.decide_no_progress(9999, 1000)[0], "")


class TestParseArgs(unittest.TestCase):
    def test_defaults(self):
        config, topic, once, keep, dry = train_watch.parse_args(["--config", "a"])
        self.assertEqual((config, topic, once, keep, dry), ("a", "", False, False, False))

    def test_all_flags(self):
        config, topic, once, keep, dry = train_watch.parse_args(
            ["--once", "--dry-run", "--keep-running", "--topic", "t", "--config", "c"])
        self.assertEqual((config, topic, once, keep, dry), ("c", "t", True, True, True))

    def test_unknown_flag(self):
        with self.assertRaises(train_watch.ConfigError):
            train_watch.parse_args(["--nope"])

    def test_missing_value(self):
        with self.assertRaises(train_watch.ConfigError):
            train_watch.parse_args(["--config"])


# ------------------------------------------------------------------ 离线 HTTP


class FakeNtfy:
    """极简 ntfy 替身：记录 PUT，GET 返回预置的 NDJSON。"""

    def __init__(self, get_payload: bytes = b"", file_payload: bytes = b"attached tail\n"):
        records = []
        payloads = {"events": get_payload, "file": file_payload}
        get_paths = []

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_PUT(self):
                length = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(length)
                records.append({
                    "path": self.path,
                    "headers": {k.lower(): v for k, v in self.headers.items()},
                    "body": body,
                })
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(b'{"ok":true}')

            def do_GET(self):
                get_paths.append(self.path)
                if self.path == "/file/redirect":
                    self.send_response(302)
                    self.send_header(
                        "Location",
                        f"http://localhost:{self.server.server_address[1]}/file/abc.txt")
                    self.end_headers()
                    return
                if self.path.startswith("/file/"):
                    payload = payloads["file"]
                    content_type = "text/plain; charset=utf-8"
                else:
                    payload = payloads["events"]
                    content_type = "application/x-ndjson"
                self.send_response(200)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.records = records
        self.payloads = payloads
        self.get_paths = get_paths
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"

    def close(self):
        self.server.shutdown()
        self.server.server_close()


class TestNotifierOverHttp(TempDirCase):
    def test_publish_text_sends_json(self):
        ntfy = FakeNtfy()
        self.addCleanup(ntfy.close)
        notifier = train_watch.Notifier(ntfy.url, "topic1", False)
        notifier.publish_text("[FAULT] 中文: OOM", "正文行", 5, "rotating_light,warning")

        self.assertEqual(len(ntfy.records), 1)
        record = ntfy.records[0]
        self.assertEqual(record["path"], "/")
        payload = json.loads(record["body"].decode("utf-8"))
        self.assertEqual(payload["topic"], "topic1")
        self.assertEqual(payload["priority"], 5)
        self.assertEqual(payload["title"], "[FAULT] 中文: OOM")
        self.assertEqual(payload["message"], "正文行")
        self.assertEqual(payload["tags"], ["rotating_light", "warning"])

    def test_publish_file_uses_put_with_filename(self):
        ntfy = FakeNtfy()
        self.addCleanup(ntfy.close)
        notifier = train_watch.Notifier(ntfy.url, "topic2", False)
        notifier.publish_file(
            "fault_20260101_000000.txt", "tail\n", priority=5,
            title="[FAULT] run: OOM", tags="rotating_light,warning")

        record = ntfy.records[0]
        self.assertEqual(record["path"], "/topic2")
        self.assertEqual(record["headers"]["filename"], "fault_20260101_000000.txt")
        self.assertEqual(record["headers"]["title"], "[FAULT] run: OOM")
        self.assertEqual(record["headers"]["priority"], "5")
        self.assertEqual(record["headers"]["tags"], "rotating_light,warning")
        self.assertEqual(record["body"], b"tail\n")

    def test_dry_run_sends_nothing(self):
        ntfy = FakeNtfy()
        self.addCleanup(ntfy.close)
        notifier = train_watch.Notifier(ntfy.url, "topic3", True)
        self.assertFalse(notifier.enabled)
        notifier.publish_text("t", "b", 5, "x")
        notifier.publish_file("a.txt", "b")
        self.assertEqual(ntfy.records, [])


# ------------------------------------------------------------------ 进程级


class TestRunTrain(TempDirCase):
    def run_wrapper(self, *args, **kwargs):
        return subprocess.run([sys.executable, str(RUN_TRAIN), *args],
                              capture_output=True, text=True, cwd=self.dir,
                              timeout=60, **kwargs)

    def test_records_pid_child_and_exit_code(self):
        done = self.run_wrapper(
            "--pidfile", "run/train.pid", "--log", "run/train.log",
            "--exit-code-file", "run/train.exit",
            "--", sys.executable, "-c",
            "print('ep 1 loss=0.5'); raise SystemExit(3)")
        self.assertEqual(done.returncode, 3)
        self.assertEqual((self.dir / "run/train.exit").read_text().strip(), "3")
        self.assertTrue((self.dir / "run/train.pid").read_text().strip().isdigit())
        self.assertTrue((self.dir / "run/train.pid.child").read_text().strip().isdigit())
        self.assertIn("ep 1 loss=0.5", (self.dir / "run/train.log").read_text())
        self.assertIn("raise SystemExit(3)", (self.dir / "run/train.cmd").read_text())

    def test_sigkill_is_attributed_as_137(self):
        proc = subprocess.Popen(
            [sys.executable, str(RUN_TRAIN), "--pidfile", "k/train.pid",
             "--log", "k/train.log", "--exit-code-file", "k/train.exit",
             "--", "sleep", "30"],
            cwd=self.dir)
        child_file = self.dir / "k/train.pid.child"
        for _ in range(100):
            if child_file.exists() and child_file.read_text().strip():
                break
            time.sleep(0.05)
        child = int(child_file.read_text().strip())
        os.kill(child, signal.SIGKILL)
        self.assertEqual(proc.wait(timeout=30), 137)
        self.assertEqual((self.dir / "k/train.exit").read_text().strip(), "137")

    def test_missing_command_clears_stale_child_and_records_127(self):
        stale_child = subprocess.Popen(["sleep", "30"])
        self.addCleanup(lambda: (stale_child.kill(), stale_child.wait()))
        child_file = self.dir / "m/train.pid.child"
        write(child_file, f"{stale_child.pid}\n")
        write(self.dir / "m/train.exit", "0\n")

        done = self.run_wrapper(
            "--pidfile", "m/train.pid", "--log", "m/train.log",
            "--exit-code-file", "m/train.exit", "--", "definitely-not-a-command-xyz")
        self.assertEqual(done.returncode, 127)
        self.assertEqual((self.dir / "m/train.exit").read_text().strip(), "127")
        self.assertFalse(child_file.exists())

    def test_usage_errors_exit_3(self):
        self.assertEqual(self.run_wrapper("--pidfile", "x").returncode, 3)
        self.assertEqual(self.run_wrapper("--pidfile", "p", "--log", "l",
                                          "--exit-code-file", "e").returncode, 3)
        self.assertEqual(self.run_wrapper("--bogus").returncode, 3)


class TestTrainWatchCli(TempDirCase):
    def make_case(self, exit_code="3", pid="999999", extra=""):
        write(self.dir / "train.log", "ep 1 loss=0.5\n")
        write(self.dir / "train.pid", f"{pid}\n")
        write(self.dir / "train.exit", f"{exit_code}\n")
        write(self.dir / "watch.conf",
              "name=clitest\npidfile=train.pid\nchild_pidfile=train.pid.child\n"
              "exit_code_file=train.exit\nlog=train.log\ninterval=2\n"
              "heartbeat_sec=0\ntopic=\nstate_dir=state\ngpu=off\n" + extra)

    def run_watch(self, *extra, dry=True):
        args = [sys.executable, str(TRAIN_WATCH), "--config", "watch.conf", "--once"]
        if dry:
            args.append("--dry-run")
        return subprocess.run(args + list(extra), capture_output=True, text=True,
                              cwd=self.dir, timeout=60)

    def test_process_gone_dry_run(self):
        self.make_case()
        done = self.run_watch()
        self.assertEqual(done.returncode, 0)
        self.assertIn("alive=0", done.stdout)
        self.assertIn("PROCESS_GONE", done.stdout)
        self.assertIn("exit=3 -> EXIT_3", done.stdout)
        self.assertIn("[push:dry] prio=5", done.stdout)

        alert = json.loads((self.dir / "state/alert.json").read_text())
        self.assertEqual(alert["code"], "PROCESS_GONE")
        self.assertEqual(alert["run"], "clitest")
        self.assertIn("exit=3", alert["detail"])

        status = (self.dir / "state/status.jsonl").read_text()
        self.assertIn("alive=0", status)
        self.assertIn("FAULT PROCESS_GONE", status)

    def test_alive_run_reports_1(self):
        live = subprocess.Popen(["sleep", "30"])
        self.addCleanup(lambda: (live.kill(), live.wait()))
        self.make_case(pid=str(live.pid))
        done = self.run_watch()
        self.assertIn("alive=1", done.stdout)
        self.assertNotIn("FAULT", done.stdout)

    def test_heartbeat_fires_on_first_sample(self):
        live = subprocess.Popen(["sleep", "30"])
        self.addCleanup(lambda: (live.kill(), live.wait()))
        self.make_case(pid=str(live.pid), extra="heartbeat_sec=1\n")
        done = self.run_watch()
        self.assertIn("[HB] clitest alive", done.stdout)

    def test_missing_config_exits_3(self):
        done = subprocess.run([sys.executable, str(TRAIN_WATCH), "--config", "nope.conf"],
                              capture_output=True, text=True, cwd=self.dir)
        self.assertEqual(done.returncode, 3)

    def test_bad_config_exits_3(self):
        write(self.dir / "watch.conf", "log=only.log\n")
        done = self.run_watch()
        self.assertEqual(done.returncode, 3)
        self.assertIn("pidfile", done.stderr)

    def test_topic_override_wins_over_config(self):
        self.make_case()
        ntfy = FakeNtfy()
        self.addCleanup(ntfy.close)
        write(self.dir / "watch.conf",
              (self.dir / "watch.conf").read_text().replace(
                  "name=clitest", "name=训练实验").replace(
                  "topic=\n", f"topic=from-config\nntfy_url={ntfy.url}\n", 1))
        done = self.run_watch("--topic", "from-cli", dry=False)
        self.assertEqual(done.returncode, 0)
        self.assertEqual(len(ntfy.records), 1)
        record = ntfy.records[0]
        self.assertEqual(record["path"], "/from-cli")
        self.assertIn("[FAULT]", record["headers"]["title"])
        self.assertIn("PROCESS_GONE", record["headers"]["title"])
        self.assertEqual(record["headers"]["priority"], "5")


class TestWatchWakeCli(TempDirCase):
    def fault_payload(self, title="[FAULT] demo: OOM @ node1", priority=5,
                      message="tail line", extra=None):
        record = {"id": "x1", "time": int(time.time()) - 5, "event": "message",
                  "topic": "t", "title": title, "message": message,
                  "priority": priority}
        record.update(extra or {})
        return (json.dumps(record) + "\n").encode()

    def run_wake(self, url, *extra):
        return subprocess.run(
            [sys.executable, str(WATCH_WAKE), "--topic", "t", "--dir", "alerts",
             "--ntfy-url", url, "--once", *extra],
            capture_output=True, text=True, cwd=self.dir, timeout=60)

    def test_detects_fault(self):
        ntfy = FakeNtfy(self.fault_payload())
        self.addCleanup(ntfy.close)
        done = self.run_wake(ntfy.url)
        self.assertEqual(done.returncode, 0)
        self.assertIn("########## ALERT ##########", done.stdout)
        self.assertIn("tail line", done.stdout)
        saved = list((self.dir / "alerts").glob("*.txt"))
        self.assertEqual(len(saved), 1)
        self.assertIn("tail line", saved[0].read_text())

    def test_high_priority_without_fault_title(self):
        ntfy = FakeNtfy(self.fault_payload(title="something", priority=5))
        self.addCleanup(ntfy.close)
        self.assertEqual(self.run_wake(ntfy.url).returncode, 0)

    def test_ignores_heartbeat(self):
        ntfy = FakeNtfy(self.fault_payload(title="[HB] alive @ n", priority=2))
        self.addCleanup(ntfy.close)
        done = self.run_wake(ntfy.url)
        self.assertEqual(done.returncode, 2)
        self.assertEqual(list((self.dir / "alerts").glob("*.txt")), [])

    def test_records_and_downloads_attachment(self):
        ntfy = FakeNtfy(file_payload=b"attached tail\n")
        self.addCleanup(ntfy.close)
        ntfy.payloads["events"] = self.fault_payload(
            message="You received a file: fault.txt",
            extra={"attachment": {"name": "fault.txt",
                                  "url": f"{ntfy.url}/file/abc.txt"}})
        done = self.run_wake(ntfy.url)
        self.assertEqual(done.returncode, 0)
        saved = list((self.dir / "alerts").glob("*.txt"))[0]
        self.assertIn("/file/abc.txt", saved.read_text())
        self.assertIn("attached tail", saved.read_text())
        self.assertIn("attached tail", done.stdout)

    def test_rejects_cross_origin_attachment(self):
        ntfy = FakeNtfy(self.fault_payload(
            message="You received a file: fault.txt",
            extra={"attachment": {"name": "fault.txt",
                                  "url": "http://example.invalid/secret"}}))
        self.addCleanup(ntfy.close)
        done = self.run_wake(ntfy.url)
        saved = list((self.dir / "alerts").glob("*.txt"))[0]
        self.assertEqual(done.returncode, 0)
        self.assertIn("不同源", done.stderr)
        self.assertIn("http://example.invalid/secret", saved.read_text())
        self.assertNotIn("attached tail", saved.read_text())

    def test_rejects_cross_origin_redirect(self):
        ntfy = FakeNtfy()
        self.addCleanup(ntfy.close)
        ntfy.payloads["events"] = self.fault_payload(
            message="You received a file: fault.txt",
            extra={"attachment": {"name": "fault.txt",
                                  "url": f"{ntfy.url}/file/redirect"}})
        done = self.run_wake(ntfy.url)
        saved = list((self.dir / "alerts").glob("*.txt"))[0]
        self.assertEqual(done.returncode, 0)
        self.assertIn("cross-origin", done.stderr)
        self.assertIn("/file/redirect", saved.read_text())
        self.assertNotIn("attached tail", saved.read_text())
        self.assertNotIn("/file/abc.txt", ntfy.get_paths)

    def test_usage_errors(self):
        done = subprocess.run([sys.executable, str(WATCH_WAKE), "--once"],
                              capture_output=True, text=True, cwd=self.dir)
        self.assertEqual(done.returncode, 1)


class TestDocsAndLayout(unittest.TestCase):
    """防止文档/配置漂移到还在引用 .sh 的旧写法。"""

    def test_scripts_are_python(self):
        for name in ("run_train.py", "train_watch.py", "watch_wake.py"):
            path = SCRIPTS / name
            self.assertTrue(path.is_file(), name)
            self.assertTrue(os.access(path, os.X_OK), f"{name} 缺少可执行位")
            self.assertTrue(path.read_text(encoding="utf-8").startswith("#!"))

    def test_example_config_parses(self):
        cfg = train_watch.Config(str(SCRIPTS / "watch.conf.example"))
        self.assertTrue(cfg.pidfile)
        self.assertTrue(cfg.log or cfg.log_glob)

    def test_no_leftover_shell_references_in_docs(self):
        docs = [REPO / "README.md", REPO / "README.zh-CN.md",
                REPO / "skills/training-watch/SKILL.md"]
        docs += list((REPO / "skills/training-watch/references").glob("*.md"))
        offenders = []
        for doc in docs:
            text = doc.read_text(encoding="utf-8")
            for legacy in ("train_watch.sh", "run_train.sh", "watch_wake.sh"):
                if legacy in text:
                    offenders.append(f"{doc.name}: {legacy}")
        self.assertEqual(offenders, [], f"文档仍在引用旧脚本: {offenders}")


if __name__ == "__main__":
    unittest.main(verbosity=2)