# training-watch

[![License: MIT](https://img.shields.io/github/license/Veryyoung957/training-watch)](LICENSE)
[![Python 3.8+](https://img.shields.io/badge/python-3.8%2B-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![Framework agnostic](https://img.shields.io/badge/framework-agnostic-5B8C5A)](#适配的训练场景)

**用于远程训练任务的轻量看门狗。** 监测进程退出、日志停滞、OOM、NaN 和 traceback；通过 [ntfy](https://ntfy.sh) 发送告警与日志，并唤醒 AI agent 继续处理。

[English](README.md) · [快速开始](#快速开始) · [配置](#配置) · [故障排查](skills/training-watch/references/troubleshooting.md)

```text
远端 watchdog ── 故障 + 日志尾部 ──▶ ntfy ──▶ 本机叫醒器 ──▶ agent 被唤醒
```

## 为什么使用 training-watch？

远程训练常在无人值守时失败。单纯的通知可能被错过，AI agent 的回合结束后也不会自行恢复工作。training-watch 在远端独立运行，通过 ntfy 发送故障证据；本机叫醒器以退出码触发 agent 新一轮处理。

- **与框架无关：** 训练程序只需提供 PID、退出码和日志文件。
- **保留故障证据：** 区分 `137`（SIGKILL/OOM）、`139`（段错误）等退出码，并附带近期日志。
- **仅依赖 Python 标准库：** 两端需要 Python 3.8+，不依赖 `jq`、`curl` 或 GNU coreutils。
- **不自动重启：** 脚本提供证据，由人或 agent 决定是否以及如何恢复。

## 快速开始

### 1. 获取脚本并生成 ntfy topic

```bash
git clone https://github.com/Veryyoung957/training-watch.git
cd training-watch

# topic 相当于密码，请妥善保管
TOPIC="train-$(head -c8 /dev/urandom | od -An -tx1 | tr -d ' \n')"
```

### 2. 将脚本复制到远端

```bash
scp -r skills/training-watch user@host:~/
```

### 3. 通过 wrapper 启动训练

在远端执行。wrapper 会记录自身 PID、训练子进程 PID 和训练退出码。

```bash
cd ~/training-watch
nohup python3 scripts/run_train.py \
  --pidfile ~/run/train.pid \
  --log ~/run/train.log \
  --exit-code-file ~/run/train.exit \
  -- .venv/bin/python -u train.py > /dev/null 2>&1 &
```

### 4. 配置并启动远端 watchdog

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

### 5. 启动本机叫醒器

在 agent runtime 中将它作为后台任务启动，以便任务结束时唤醒会话。手机安装 [ntfy](https://ntfy.sh) 并订阅同一个 topic，也能收到告警。

```bash
python3 scripts/watch_wake.py --topic "$TOPIC" --interval 10 --timeout 86400
```

> [!IMPORTANT]
> 请保护好 topic：知道 topic 的人可以读取对应消息。`ntfy.sh` 是公共中继，敏感日志请使用私有 topic 或自托管 ntfy。叫醒器依赖本机 agent runtime 持续运行。

## 先做一次冒烟测试

不要第一次就监控真实训练。先运行一个 6 秒后以退出码 `3` 结束的模拟任务：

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

使用 `interval=2` 的临时配置运行 watchdog，应看到 `PROCESS_GONE` 和 `exit=3 -> EXIT_3`。端到端成功的标志是：无需再输入消息，agent 会话自行唤醒。

## 工作原理

training-watch 通过三个文件探针与训练任务协作：

| 探针 | 用途 | 写入方 |
|---|---|---|
| `pidfile` 和 `<pidfile>.child` | 判断 wrapper 或训练进程是否存活 | `run_train.py` |
| `exit_code_file` | 判断进程退出原因（`137` = SIGKILL/OOM，`139` = 段错误，`1` = 错误） | `run_train.py` |
| `log` 或 `log_glob` | 判断日志是否更新并匹配故障模式 | 训练程序 |

退出码很重要：内核因 OOM 杀进程时，日志里可能没有任何提示。

## 配置

配置模板见 [`watch.conf.example`](skills/training-watch/scripts/watch.conf.example)。路径可以是绝对路径或相对配置文件的路径，也支持 `~`。

| 键 | 默认值 | 说明 |
|---|---|---|
| `name` | `train` | 告警标题中的运行名称 |
| `pidfile` | 必填 | wrapper 进程的 PID 文件 |
| `child_pidfile` | 空 | 实际训练进程的 PID 文件 |
| `exit_code_file` | 空 | 用于归类进程退出原因的退出码文件 |
| `log` / `log_glob` | 必填其一 | 单个日志文件或多 rank 日志通配符 |
| `interval` | `30` | 采样间隔（秒） |
| `stall_sec` | `900` | 日志静默多久后判为 `LOG_STALL`；需大于日志刷盘间隔 |
| `heartbeat_sec` | `300` | 心跳间隔；`0` 关闭心跳 |
| `gpu` | `auto` | `auto`、`on` 或 `off`；没有 NVIDIA GPU 时设为 `off` |
| `pgid_check` | `auto` | 是否通过进程组存活状态兜底判断 |
| `no_progress` | `0` | GPU 为 0% 且日志不变，连续 N 次采样后告警 |
| `no_progress_sec` | `0` | 无进展持续 N 秒后告警；优先于 `no_progress` |
| `fault_cooldown` | `1800` | `--keep-running` 模式下相同故障的去重时间 |
| `state_dir` | `~/.train-watch` | 告警与状态文件目录；可由 `TRAIN_WATCH_STATE` 覆盖 |
| `topic` | 空 | 留空时只在本地输出，不推送 |
| `ntfy_url` | `https://ntfy.sh` | ntfy 服务根地址，自托管时填写自己的地址 |
| `pattern_oom`、`pattern_nan`、`pattern_traceback`、`extra_pattern` | 见模板 | Python `re` 正则；留空可关闭对应判据 |

## 故障代码

| 代码 | 含义 | 建议处理 |
|---|---|---|
| `PROCESS_GONE` + `OOMKILLED` | 内核杀掉进程，日志里可能没有提示 | 降低 batch size 或序列长度，不要盲目重试 |
| `PROCESS_GONE` + `EXIT_1` | 训练命令以错误退出 | 检查 traceback |
| `PROCESS_GONE` + `SEGFAULT` | 段错误 | 检查驱动和共享库版本 |
| `LOG_STALL` | 进程仍存活，但日志没有更新 | 检查 dataloader 是否死锁；可尝试 `py-spy dump` |
| `OOM`、`NAN`、`TRACEBACK` | 日志命中配置的正则 | 查看告警附带的日志 |
| `NO_PROGRESS` | GPU 持续为 0%，同时日志静止 | 检查死锁或空数据管道 |

## 适配的训练场景

| 场景 | 配置建议 |
|---|---|
| PyTorch 单卡 | 使用默认配置 |
| `torchrun`、Accelerate、DeepSpeed | 使用 `log_glob=run/rank*.log`、`pgid_check=on`、`interval=60`、`stall_sec=1800` |
| TensorFlow / Keras | 根据框架实际日志调整 `pattern_oom` |
| JAX / Flax | 设置 `pattern_oom=RESOURCE_EXHAUSTED` |
| CPU / MPS / TPU | 设置 `gpu=off`；`NO_PROGRESS` 需要 GPU 采样，因此不可用 |
| 指标只写入 TensorBoard / W&B | 定期向日志打印进度；watchdog 不读取这些仪表盘 |

正则使用 Python `re` 语法，并忽略大小写。配置文件中多个候选项之间用普通竖线 `|`；Markdown 表格中为了保留竖线会显示为 `\|`。

## 安装为 DeepSeek Harness skill

本仓库也提供 `training-watch` skill。说明文档和可部署脚本都位于 `skills/training-watch/`。

```bash
# 使用 gh 安装
gh skill install Veryyoung957/training-watch training-watch

# 或手动复制 skill 目录
git clone --depth 1 https://github.com/Veryyoung957/training-watch.git /tmp/tw
cp -r /tmp/tw/skills/training-watch ~/.dsh/skills/
```

安装后，可以让 agent 监控远程训练任务或在训练失败时通知你。

## 开发

使用 Python 自带的 `unittest` 运行 63 个离线用例；无需 GPU 或网络：

```bash
python3 -m unittest discover -s tests -v
```

设计说明和排查步骤见 [`design.md`](skills/training-watch/references/design.md) 与 [`troubleshooting.md`](skills/training-watch/references/troubleshooting.md)。与原 Bash 版本的行为差异见 [`CHANGELOG.md`](CHANGELOG.md)。

## 依赖与限制

- 远端和本机都需要 Python 3.8+，不需要第三方 Python 包。
- 两端都需要能访问配置中的 ntfy 服务。
- agent runtime 停止后，本机叫醒器也会停止；手机仍可通过 ntfy 收到告警。
- 公共 ntfy 服务不适合传送敏感日志；请使用私有 topic 或自托管服务。
- watchdog 负责报告故障，不会自动重启训练。

## License

[MIT](LICENSE)
