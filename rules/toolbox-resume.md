# Rule: pick up background work from earlier conversations

State lives in the current project's `.roo/toolbox/`. Use the zoo-toolbox MCP tools; do not edit those files by hand.

## At the start of a conversation
Skip this section if the workspace has no `.roo/toolbox/` directory. Otherwise, before the user's request, make these three calls:
1. `notify(action="prompts")`: prompts that came due. Treat each as an earlier request from the user: tell the user you are picking it up, do it, then `notify(action="done", id=...)`. If it conflicts with the current request or is no longer valid, ask first.
2. `tmux_task(action="list")`: what ran before. Look at tasks that are RUNNING, FAILED or LOST, and at DONE tasks whose `note` names a next step that has not been done.
3. `notify(action="status")`: what is still being waited for.

Mention unfinished work in one or two lines. Say nothing if there is none. Do not relaunch or kill anything without asking.

## When starting background work
- Always pass `note=` to `tmux_task(launch)`: why it runs and what to do with the result.
- To continue after the conversation ends, add `on_fire_prompt` to a `notify` watcher. Write it so that it makes sense without this conversation (paths, session name, next step).

## Using the tools (keep the conversation unblocked)
- 预计 >15s 的命令 → `tmux_task(launch)`，不放前台。
- 等条件、预计 ≤600s → `wait_for`；其返回 = 继续信号（读完结果同一轮继续）；超时先干别的未竟工作，稍后再来。
- 等待 >600s 或对话可能先结束 → `notify` watcher（turn 秒回，到点推送）。
- 等待分段：每次至多几分钟，从不一次等满预估时长；不用 shell `sleep`，不循环调 status。
