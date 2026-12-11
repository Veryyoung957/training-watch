# training-watch

[![License: MIT](https://img.shields.io/github/license/Veryyoung957/training-watch)](LICENSE)
[![Python 3.8+](https://img.shields.io/badge/python-3.8%2B-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![Framework agnostic](https://img.shields.io/badge/framework-agnostic-5B8C5A)](#supported-training-setups)

**A lightweight watchdog for remote model training.** Detect process death, stalled logs, OOMs, NaNs and tracebacks; send the log tail through [ntfy](https://ntfy.sh); and wake your AI agent so it can respond.

[简体中文](README.zh-CN.md) · [Quick start](#quick-start) · [Configuration](#configuration) · [Troubleshooting](skills/training-watch/references/troubleshooting.md)

```text
Remote watchdog ── fault + log tail ──▶ ntfy ──▶ local waker ──▶ agent wakes up
```

## Why training-watch?

Long-running jobs often fail while nobody is watching. A notification alone may go unnoticed, and an AI agent will not resume work after its turn ends. training-watch runs independently on the remote host, sends evidence to ntfy, then uses the local waker's exit status to trigger a new agent turn.

- **Framework agnostic:** supervise any job that writes a pid, exit-code file and log.
- **Useful failure evidence:** distinguish exit codes such as `137` (SIGKILL/OOM) and `139` (segfault), and include recent log output.
- **Python standard library only:** Python 3.8+ on both sides; no `jq`, `curl` or GNU coreutils runtime dependency.
- **No automatic restart:** alerts provide evidence; a person or agent decides whether and how to resume.

## Quick start

### 1. Get the scripts and choose an ntfy topic

```bash
git clone https://github.com/Veryyoung957/training-watch.git
cd training-watch

# Treat the topic as a password; keep it private.
TOPIC="train-$(head -c8 /dev/urandom | od -An -tx1 | tr -d ' \n')"
```

### 2. Copy the skill to the remote host

```bash
scp -r skills/training-watch user@host:~/
```

### 3. Start training through the wrapper

Run this on the remote host. The wrapper records its PID, the child PID and the training exit code.

```bash
cd ~/training-watch
nohup python3 scripts/run_train.py \
  --pidfile ~/run/train.pid \
  --log ~/run/train.log \
  --exit-code-file ~/run/train.exit \
  -- .venv/bin/python -u train.py > /dev/null 2>&1 &
```

### 4. Configure and start the remote watchdog

```bash
cat > ~/run/watch.conf <<EOF
name=my-exp
pidfile=~/run/train.pid
child_pidfile=~/run/train.pid.child
exit_code_file=~/run/train.exit
log=~/run/train.log
interval=30
stall_sec=900
gpu=auto
topic=$TOPIC
EOF

nohup python3 scripts/train_watch.py \
  --config ~/run/watch.conf > ~/run/watch.log 2>&1 &
```

### 5. Start the local waker

Run this as a background job in your agent runtime so its completion can wake the session. Install [ntfy](https://ntfy.sh) on your phone and subscribe to the same topic for mobile alerts.

```bash
python3 scripts/watch_wake.py --topic "$TOPIC" --interval 10 --timeout 86400
```

> [!IMPORTANT]
> Keep the topic private: anyone who knows it can read its messages. `ntfy.sh` is a public relay; use a self-hosted ntfy server for sensitive logs. The agent runtime must remain alive for the waker to trigger a new turn.

## Smoke test

Before using a real training run, verify the wrapper with a short process that exits with code `3`:

```bash
python3 scripts/run_train.py \
  --pidfile /tmp/t/run/train.pid \
  --log /tmp/t/run/train.log \
  --exit-code-file /tmp/t/run/train.exit \
  -- python3 -c 'import sys,time
for i in range(3):
    print(f"ep {i} loss=0.5"); time.sleep(2)
sys.exit(3)' &
```

With a temporary watchdog config using `interval=2`, expect `PROCESS_GONE` and `exit=3 -> EXIT_3`. The end-to-end success signal is the agent session waking without further user input.

## How it works

Training-watch relies on three small file-based probes:

| Probe | What it tells the watchdog | Written by |
|---|---|---|
| `pidfile` and `<pidfile>.child` | Whether the wrapper or training process is alive | `run_train.py` |
| `exit_code_file` | How the process exited (`137` = SIGKILL/OOM, `139` = segfault, `1` = error) | `run_train.py` |
| `log` or `log_glob` | Whether output is progressing and whether it contains a known fault pattern | Training job |

The exit code matters because a kernel OOM kill can leave no useful message in the log.

## Configuration

The example config is [`watch.conf.example`](skills/training-watch/scripts/watch.conf.example). Paths may be absolute or relative to the config file; `~` is expanded.

| Key | Default | Description |
|---|---|---|
| `name` | `train` | Run name used in alert titles |
| `pidfile` | Required | PID of the wrapper process |
| `child_pidfile` | Empty | PID of the real training process |
| `exit_code_file` | Empty | Exit code used to classify process death |
| `log` / `log_glob` | One required | A log file or a glob for multi-rank logs |
| `interval` | `30` | Sampling interval in seconds |
| `stall_sec` | `900` | Log silence before `LOG_STALL`; set above the log flush interval |
| `heartbeat_sec` | `300` | Heartbeat interval; `0` disables heartbeats |
| `gpu` | `auto` | `auto`, `on` or `off`; use `off` without NVIDIA GPUs |
| `pgid_check` | `auto` | Use process-group liveness as a fallback |
| `no_progress` | `0` | Alert after N samples with GPU at 0% and a static log |
| `no_progress_sec` | `0` | Alert after N seconds of no progress; takes precedence over `no_progress` |
| `fault_cooldown` | `1800` | Deduplication window for repeated faults with `--keep-running` |
| `state_dir` | `~/.train-watch` | Directory for alert and status files; `TRAIN_WATCH_STATE` overrides it |
| `topic` | Empty | Empty means print alerts locally without pushing |
| `ntfy_url` | `https://ntfy.sh` | ntfy server root URL, including for self-hosted servers |
| `pattern_oom`, `pattern_nan`, `pattern_traceback`, `extra_pattern` | See example | Python `re` patterns; an empty value disables that check |

## Fault codes

| Code | Meaning | Suggested response |
|---|---|---|
| `PROCESS_GONE` + `OOMKILLED` | Kernel killed the process; the log may show nothing | Reduce batch size or sequence length; do not blindly retry |
| `PROCESS_GONE` + `EXIT_1` | Training command exited with an error | Inspect the traceback |
| `PROCESS_GONE` + `SEGFAULT` | Segmentation fault | Check driver and shared-library versions |
| `LOG_STALL` | Process is alive but the log is not changing | Check for a deadlocked dataloader; `py-spy dump` may help |
| `OOM`, `NAN`, `TRACEBACK` | Log matched a configured pattern | Inspect the included log tail |
| `NO_PROGRESS` | GPU remains at 0% while the log is static | Check for a deadlock or empty data pipeline |

## Supported training setups

| Setup | Configuration |
|---|---|
| PyTorch, single GPU | Defaults |
| `torchrun`, Accelerate, DeepSpeed | Use `log_glob=run/rank*.log`, `pgid_check=on`, `interval=60`, `stall_sec=1800` |
| TensorFlow / Keras | Customize `pattern_oom` for the framework's actual log messages |
| JAX / Flax | `pattern_oom=RESOURCE_EXHAUSTED` |
| CPU / MPS / TPU | Set `gpu=off`; `NO_PROGRESS` requires GPU sampling and is unavailable |
| Metrics only in TensorBoard / W&B | Print a progress line periodically; the watchdog reads logs, not those dashboards |

Patterns use Python `re` syntax and are case-insensitive. Separate alternatives with `|` in the config file. Markdown tables escape literal pipes as `\|`.

## Install as a DeepSeek Harness skill

This repository also provides the `training-watch` skill. The skill guide and deployable scripts live together under `skills/training-watch/`.

```bash
# Install with gh
gh skill install Veryyoung957/training-watch training-watch

# Or copy the skill folder manually
git clone --depth 1 https://github.com/Veryyoung957/training-watch.git /tmp/tw
cp -r /tmp/tw/skills/training-watch ~/.dsh/skills/
```

Once installed, ask your agent to watch a remote training run or alert you if it fails.

## Development

Run the 63 offline tests with Python's built-in `unittest`; no GPU or network access is required:

```bash
python3 -m unittest discover -s tests -v
```

For the design rationale and troubleshooting steps, see [`design.md`](skills/training-watch/references/design.md) and [`troubleshooting.md`](skills/training-watch/references/troubleshooting.md). Behavior changes from the original Bash scripts are documented in [`CHANGELOG.md`](CHANGELOG.md).

## Requirements and limitations

- Python 3.8+ on the remote host and local machine; no third-party Python packages.
- Both sides must be able to reach the configured ntfy server.
- If the agent runtime stops, the local waker stops too; phone alerts remain available through ntfy.
- Do not use the public ntfy relay for sensitive logs; use a private topic or a self-hosted server.
- The watchdog reports failures but does not automatically restart training.

## License

[MIT](LICENSE)
