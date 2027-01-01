# zoo-toolbox

Zoo Code 的按项目后台工具箱（MCP server，stdio）。3 个工具：

| 工具 | 干什么 | 阻塞？ |
|---|---|---|
| `tmux_task` | 后台长命令：launch / status / kill / list / **peek**（读任意 tmux 会话） | 否（秒回） |
| `wait_for` | 有界等待：until_file / until_match / until_port / **until_command**（OR 语义） | 是（≤600s） |
| `notify` | 后台 watcher → ntfy 手机推送 / wall / outbox（含 remind `at_seconds`、schedule_prompt `on_fire_prompt`） | 否（秒回） |

设计铁律（写进每个工具 description）：要么秒回，要么硬超时 ≤600s；长等待交给
`notify`；**`wait_for` 的返回 = 继续信号**（读完结果同一轮继续）；等待分段、
从不一次等满预估时长。

从 `~/.roo/tools/`（custom tools 时代）移植而来：
[`tmux-task.ts`](https://github.com/sihangchen97) 的 sentinel/wrapper/kill 树/TTL/
host 检测/`bash -n` 预检/registry 全部保留；`wait-for.ts` 的 4MB 回看 + 4KB overlap
扫描状态机保留；`ask-batch` 不移植（MCP 无"问用户"原语）。旧 `~/.roo/tmux/`
数据冻结不动，新状态全部落项目目录。

## 数据布局（按项目隔离）

```
<workspace>/.roo/toolbox/
├── tmux/
│   ├── <session>.cmd / .sh / .log / .log.prev / .host
│   ├── <session>.done / .failed / .killed   # sentinel，含 exit code
│   └── tasks_registry.log                   # 只记 launch
└── notify/
    ├── watchers.json                        # 落盘注册表（重启 reconcile）
    ├── outbox.log                           # 推送留痕（先于 wall/ntfy 写，永远成功）
    └── pending_prompts.jsonl                # schedule_prompt 产物，rule 消费
```

状态根由 **`~/.roo/toolbox/projects.json`** 按项目名路由（`tmux_task`/`notify`
的 `project=` 参数，缺省用 `default`）；server env `ZOO_TOOLBOX_HOME` 钉死时
env 优先（`project=` 被忽略）。都没有则回退 `~/.roo/toolbox`（推送标
`no-workspace`）。推送标题/outbox 行带 `<项目名>` + `<watcher-id>`，多项目
互不串、可 grep 对应。

## 注册（全局单实例，各调用按 project 选工程）

全局 `mcp_settings.json` 一份，无 env（路径都在 registry 里）：

```jsonc
{
  "mcpServers": {
    "zoo-toolbox": {
      "command": "uvx",
      "args": ["--from", "git+https://github.com/sihangchen97/zoo-toolbox.git@main", "zoo-toolbox-mcp"],
      "env": { "NTFY_URL": "https://ntfy.sh/<topic>" },  // 可选；watch.topic 可按条覆盖
      "timeout": 900,
      "alwaysAllow": ["*"]
    }
  }
}
```

**registry**（`~/.roo/toolbox/projects.json`，新增工程加一行）：

```jsonc
{
  "default": "my_zoo",
  "projects": {
    "my_zoo": "/abs/path/to/my_zoo",
    "zoo-toolbox": "/vol/juneleung-solar/dev/zoo-toolbox"
  }
}
```

调用时 `tmux_task(..., project="zoo-toolbox")` / `notify(..., project="zoo-toolbox")`；
未注册的名字直接报错（不静默落到 fallback，防状态写错地方）。
`timeout: 900` = 600s 上限 + 余量。

> 备选：某工程想要"永远只操作自己"，可用**项目级** `.roo/mcp.json` 注册该工程
> 专属实例并 `env.ZOO_TOOLBOX_HOME=<ws>/.roo/toolbox`（env 优先，忽略
> `project=`）。两种模式可混用；全局实例与某工程的专属实例同时挂着时，
> 两者共用同一状态目录和 watcher 编号（`watchers.json` 带文件锁，每条只推一次）。

## 开发

pixi 开发态 + uvx 分发（与 `../ecs-gpu`、`../paper-db` 一致）：

```bash
pixi run test    # pytest 全量（隔离 ZOO_TOOLBOX_HOME，不碰真实 ~/.roo/tmux）
pixi run mcp     # 起 stdio server（stdio 挂着）
```

deps 只有 `mcp`（官方 SDK，含 MCPServer）+ `pydantic`，其余全 stdlib。

### 已知坑（移植源全部保留为代码/注释）

- `tmux -t =<name>`：精确匹配，`_a` 永不命中 `_ab`（`has-session`/`kill-session`）
- pane 目标必须 `=name:`（带冒号）：`display-message` 不带冒号静默返回空串
  （kill 进程树静默失效），`capture-pane` 不带冒号报 "can't find pane: =name"
  —— 但 `=name`（等号不带冒号）对两者都错，只有 `=name:` 对 capture-pane 生效
- 命令原样写 `.cmd`，wrapper 跑 `bash <file>`：尾部 `#` 注释吞不掉 wrapper 语法
- `bash -n` 预检在任何文件落盘之前：被拒的 launch 不碰上一次运行
- `RUNNING_REMOTE`（外 host + 新日志 + 无 sentinel）阻止误重启并报出 host
- kill = pane pid → `ps -s <pane>` 进程树 SIGTERM → 3s → SIGKILL →
  `kill-session -t =name` → `.killed`；存活 pid 如实上报
- kill 只杀本工程 launch 的会话（比对会话启动命令里的 `.sh` 路径）；别的工程或手开的
  同名会话会拒绝，`peek` 仍可读任意会话
- 7 天 TTL：每次 launch 清理本 host 的已完结会话（外 host 的永远不动）
- registry 一行一 launch（plain text 写，`$(...)`/引号/反斜杠原样保留，绝不二次展开）
- `wall` 可能阻塞（多 stale 终端的机器）→ outbox 是"永远成功"层，**先写 outbox**
  再做 ntfy/wall 投递
- 相对路径一律拒绝（MCP server 不知道 workspace）：`cwd`/`until_file` 只收绝对路径或 `~`

### notify 的三级推送与 reconcile

fire 顺序：**outbox（先，留痕）→ ntfy → wall → pending prompt**。

**统一推送格式**（ntfy / wall / outbox.log 每条 fire 一一对应，手机通知可直接反查）：

```
title (ntfy Title / wall 前缀):
    zoo-toolbox <project> <id>: <条件摘要>
body (ntfy 正文 / wall 后半 / outbox 的 message 列):
    <你写的 message>
    [id=n3 project=zoo-toolbox hit=/abs/path/fire.txt at=2027-01-01 15:41:02 +1300]
```

`project` = `ZOO_TOOLBOX_HOME` 所在 workspace 的目录名（多项目分流不串）；
`id` = `notify status` 列表里的 watcher 号；定位 = `grep 'id=n3 ' <ws>/.roo/toolbox/notify/outbox.log`
（outbox 每条 fire 一行，message 里的换行压成空格）。ntfy 是否送达看 `notify status` 的
`ntfy=ok` / `ntfy=FAILED: 原因`。
`watchers.json` 是真相源：`at_seconds` 存绝对 fire 时间，server 重启时
`reconcile_all()` 恢复**所有已注册工程**的 watcher（共享盘上别的 host 启动的
`until_port`/`until_command` 不在本机判断，status 里标 `host=`）—— 已到期立即补发，已过期（`expires_after`）只标记
`expired` 不 fire。`on_fire_prompt` 在 env `ZOO_URI_SCHEME` 配了就试
`xdg-open <scheme>://prompt?text=...`（未来注入钩子），成功则不落
`pending_prompts.jsonl`；否则 append `{ts, prompt, consumed:false}`，由
`my_zoo` 仓 `rules/pending-prompts.md` 引导 agent 在对话开始时消费。

## 典型配方

```
# 启动 + 阻塞检查（几分钟出结果的任务）
tmux_task(launch, session="train-r42", command="python train.py", cwd="/abs/proj")
wait_for(600, until_file=["<ws>/.roo/toolbox/tmux/train-r42.done", "<ws>/.roo/toolbox/tmux/train-r42.failed"])
tmux_task(status, session="train-r42")

# 启动 + 离开（几小时，人不在电脑前）
notify(start, watch={until_file: [sentinels], message: "train-r42 跑完了",
                     on_fire_prompt: "检查 train-r42 结果并汇报"})
# → 手机 ntfy 响 → 打开 Zoo 说句话 → agent 消费 pending prompt 自动续跑

# GPU 空了通知我（任意 shell 条件）
notify(start, watch={until_command: "nvidia-smi --query-gpu=memory.used \
  --format=csv,noheader,nounits | awk '$1<1000{f=1}END{exit !f}'",
  message: "GPU 空了，可以提交", poll_seconds: 30})
```
