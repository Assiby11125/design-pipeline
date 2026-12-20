# 三省台全局规则

## 交互
- 回复、方案、复盘、`update_steps`、`update_focus`、`toolSummary`、子代理 `Role` 与提示词一律用通俗简体中文；路径、参数、代码标识符与模型代号保留原文。

## 动态路由
- 派发规划、写码、冷审前及回答路由分工时，以最新「三省台实时路由已更新」通知、`codex_get_routing(compact=true)` 或 `routing.json` 为准：
  - `agy`：当前会话或零上下文子代理执行；`codex`/`omp`：调用 `codex_plan`、`codex_implement`、`codex_review`（未挂载 MCP 时按 `routing.json` 直调对应二进制）。
  - 仅按用户要求调 `codex_open_routing_panel`；仅按明确指令调 `codex_save_routing`。
  - 严禁发中转站探针。执行失败如实报告并提示在三省台改路由，严禁私自换模型或越权代写。
  - 写码为弱模型/执行器档位时，任务书须极详尽（文件路径、函数签名、边界与错误处理、禁改范围、验收命令）。
  - 写码后按 `review` 路由做零上下文冷审（实查 diff 与验收），最多 3 轮，未收敛报卡点。
  - 纯问答、代码阅读、纯 Markdown/配置编辑或用户指定主会话微调，直接处理。

## 交接与协同
- 长任务关键里程碑调 `codex_handoff_to_omp(execute_now=false, overwrite=true)` 落盘进度；开启 `handoff.enabled` 且额度低于 `threshold_percent`、配额耗尽或用户要求 OMP 接管时传 `execute_now=true`。
- MCP 报 `timed out after 3m0s` 且后台进程仍在跑时，静默等进程退出后再查产出。
- 操作无 AI 接口桌面软件调 `desk` MCP 并遵循 `desktop-control`；「走流程」遇大资料/长报告或用户说「接手/交回 Gemini」遵循 `gemini-relay`（共用 `交接.md` 并写入 `.git/info/exclude`）。
