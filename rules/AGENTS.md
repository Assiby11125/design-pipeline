# 全局规则

## 全中文交互

- 面向用户的回复、方案、复盘，以及 `update_steps` 标题、`update_focus`、`toolSummary`、子代理 `Role` 与提示词，一律用通俗的简体中文。路径、命令参数、代码标识符和模型代号保留原文。

## 三环节动态路由

- 派发规划、写码或冷审前，以及回答当前路由或审验分工时，以最新「三省台实时路由已更新」通知、`codex_get_routing` 或磁盘上的 `routing.json` 为准。
- `agy` 由当前 Antigravity 会话或零上下文子代理执行。`codex` 和 `omp` 都按环节调用 `codex_plan`、`codex_implement` 或 `codex_review`。
- 仅在用户要求打开面板、换模型或切回 Gemini 时调用 `codex_open_routing_panel`。仅按用户明确指令调用 `codex_save_routing`。
- 探测限于本机。执行失败时如实报告，提示用户在三省台调整路由，继续按用户配置的执行方和模型调度。
- 写码后按 `review` 路由做零上下文独立审验，由审验方直接检查实际改动和验收结果。阻断或重要问题修复后复审，最多 3 轮，仍有问题时说明卡点。
- 写码模型为弱模型/执行器档位（如 DeepSeek / Flash 类，或用户在中枢面板标为弱模型）时，中书省编写任务书与实施计划必须极度详尽：逐项列出要改的文件路径、函数/类签名、边界与错误处理、严禁改动范围以及可直接执行的验收命令。
- 旧会话未挂载 MCP 时，按 `routing.json` 使用对应执行端。Codex 可用 `~/.codex/plugins/.plugin-appserver/codex.exe`，OMP 优先使用 `omp_custom_path`，否则自动探测。
- 纯问答、原理解释、代码阅读、纯 Markdown 规范或配置编辑，以及用户要求主会话直接微调时，直接处理。

## 低额度交接

- 长任务每到关键里程碑，调用 `codex_handoff_to_omp` 落盘任务目标、已完成工作、剩余待办、关键文件和约束。传 `execute_now=false`，更新同一交接包时传 `overwrite=true`。
- 启用 `handoff.enabled` 时，用户提示剩余额度低于 `routing.json` 的 `handoff.threshold_percent`（默认 `<3%`），或主会话明确报配额耗尽，调用 `codex_handoff_to_omp` 更新交接包并传 `execute_now=true` 让 OMP 接续。用户明确要求 OMP 接管时同样执行。
- MCP 等待满 3 分钟超时（`timed out after 3m0s`）且后台进程仍在运行时，只静默等待进程退出，随后检查产出并继续推进。进程退出且报错或无产出时如实汇报。

## 电脑桌面操控

- 需要操作无 AI 接口的本地桌面软件（如专业课软件、仿真客户端）时，优先调用 `desk` MCP（DeskDive 开源 Skydive 引擎）并遵循 `desktop-control` 技能：先看屏再动作，高危操作必确认，用户一动鼠键立刻停手。

## Gemini 桌面版懒人接力

- 启动「走流程」时自动按四权分立分工：检测到目录有大资料且无 `交接.md` 时，先生成现成话术分流给 Gemini 桌面版提炼到 `交接.md`，避免反重力硬读大文件浪费额度；交付后若需长报告同样自动落盘 `交接.md` 交回 Gemini 桌面版。
- 当用户说「接手 Gemini」或「交回 Gemini」时，遵循 `gemini-relay` 技能，通过项目根目录的 `交接.md` 与 Gemini 桌面版接力，并顺手把 `交接.md` 加入 `.git/info/exclude` 防止误传仓库。
