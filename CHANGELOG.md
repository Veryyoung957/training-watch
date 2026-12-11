# Changelog

## 0.2.0 — 2026-12-11

**把三个 bash 脚本重写为纯标准库 Python。** 命令形态从 `bash scripts/x.sh` 变成 `python3 scripts/x.py`，
配置文件、告警字段、ntfy 消息格式保持不变。

### 依赖

| | 0.1.0（bash） | 0.2.0（python） |
|---|---|---|
| 远端 | `bash`、`curl`、GNU coreutils（`date -d`、`stat -c`）、`nvidia-smi`(可选) | `python3 >= 3.8`、`nvidia-smi`(可选) |
| 本机 | `bash`、`curl`、`jq` | `python3 >= 3.8` |

macOS 不再需要 gdate/gstat。自托管 ntfy 也只需要能出网，不再依赖 curl。

### 行为修正

按影响从大到小。每一条都对应 `tests/` 里的一个用例。

1. **空正则不再等于"匹配一切"**。旧版把 `pattern_nan=` 传给 `grep -iE ""`，grep 会匹配每一行，
   于是"按排查手册把判据置空"这个动作会让看门狗**每次采样都误报 `NAN`**。现在空模式 = 关闭该判据。
2. **`log_glob` / `state_dir` 的相对路径按配置文件所在目录解析**。旧版只对 `pidfile`、`log` 等四个键做了
   解析，`log_glob=run/rank*.log` 实际按**当前工作目录**展开，与文档承诺相反 —— 多 rank 场景从别处启动就会
   `NO_LOG`。
3. **`~` 可以用了**。旧版 `abs()` 不做展开，`pidfile=~/run/train.pid` 会变成 `<配置目录>/~/run/train.pid`
   （README 快速开始正是这么写的，所以那条命令当年是跑不通的）。
4. **正文超过 ntfy 4 KB 上限时不再丢日志尾部**。故障改成一条带故障标题和高优先级的附件消息，叫醒器取到同一个事件后下载同源附件，并将内容写入证据文件；下载大小限制为 16 MiB，失败时保留 URL。
5. **启动失败时清除旧 child PID 和退出码**。复用运行目录再启动失败，不会被上一次仍存活的训练进程误判为本次仍在运行。
6. **`alert.json` 一定是合法 JSON**。旧版手拼字符串、只把 `"` 替换成 `'`，日志里出现反斜杠就会写出坏 JSON。
7. **`no_progress_sec` 真的生效了**。旧版读了这个键但从未使用；现在它优先于 `no_progress`。
8. **`state_dir` 不可写不再致命**。旧版 `mkdir -p` 失败后继续；新版同样降级为警告（推送照常，只是没有本地证据），不会让看门狗进程直接退出。
9. **`kill -0` 返回 EPERM 视为进程存活**。跨用户查进程时旧版会误判 `PROCESS_GONE`。

10. **长告警附件不再与唤醒事件竞争**。故障标题与优先级直接放在附件消息上；叫醒器只需处理这一条事件，就能下载并保存完整附件。
11. **附件只从配置的 ntfy 同源下载**，并限制为 16 MiB；来源不匹配或下载失败时不跟随任意 URL，证据中仍保留附件地址。

### 其它改动

- 新增 `tests/`（63 个离线用例，`python3 -m unittest discover -s tests -v`）。
  覆盖配置解析、判据优先级、`SIGKILL -> 137` 归因、一次性采样，以及用本地假 ntfy 服务验证推送/轮询协议。
- 日志尾部改为从文件尾反向分块读取：不再整文件读入内存，也不再每个采样点起 4 次 `grep` 子进程。
- ntfy 文本推送改用 JSON 发布（`PUT /`），标题含中文也不会因 HTTP 头编码失败；
  附件仍是 `PUT /{topic}` + `Filename` 头，与旧版 wire 格式一致。
- 三个 `*.sh` 从工作树移除（git 历史里仍可找回）。

### 兼容性

- **配置文件完全兼容**：键名、默认值、`key=value` + `#` 注释的解析规则都没变。
- **wire 格式双向兼容**（已实测）：旧 bash 看门狗 → 新 Python 叫醒器 ✅；新 Python 看门狗 → 旧 bash 叫醒器 ✅。
  两端的 `.since_<topic>` 游标文件格式不变。
- 唯一必须改的是调用方式：`bash scripts/train_watch.sh` → `python3 scripts/train_watch.py`。

## 0.1.0 — 初版

三个 bash 脚本（`run_train.sh` / `train_watch.sh` / `watch_wake.sh`）+ 作为 DeepSeek Harness skill 分发。