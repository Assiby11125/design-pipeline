# Design Pipeline

一个跨代理通用的工程研发工作流 Skill（兼容 Antigravity、Codex、OMP、Claude Code 等），用于把模糊点子或功能需求转化为结构清晰、经过破坏性实测、可直接发布到 GitHub 的工程代码，杜绝“瀑布流八股文档”与“AI 糊弄式屎山”。

## 解决什么问题

常见 AI 编程流程容易掉进两个极端：
1. **不过脑裸写**：不看现有架构、乱引依赖、满地空 `TODO` 和吞异常、写一堆全靠 Mock 的假测试、最后塞一个满屏 Emoji 却跑不通的 `README` 丢上 GitHub。
2. **过度官僚化**：还没写第一行代码就先脑补十几节死板设计文档，把 300 行能解决的工具膨胀成 3000 行无用抽象层。

本工作流采用工业界实战的 **五步渐进闭环**：

| 阶段 | 核心动作 | 硬门禁 |
| --- | --- | --- |
| 1. 摸底与单页立项 | 静默侦察代码库/同类轮子，用大白话讲清利弊对齐需求，落成单页 `.pipeline/<slug>/spec.md` | 冷启动双向审查（既查设计漏洞，也砍过度设计与多余依赖，最多 2 轮） |
| 2. 探路骨架（M0） | 配齐严格编译/Typecheck/Lint 与测试工具链，跑通第一条最薄真实端到端链路 | 真实输入到输出闭环跑通，发现设计与现实冲突当场修正 |
| 3. 垂直切片迭代 | 按用户可感知的功能分步推进，每完成一片提交一个干净原子 Commit | 编译/类型/Lint 零警告 + 真实测试通过 + 冷启动代码品味审查 |
| 4. 破坏性验收 | 独立冷启动测试员按黑盒方式构造至少 3 组异常/脏数据/极端视口实跑程序 | 严禁“肉眼看代码算通过”，预期外崩溃与静默吞错清零 |
| 5. 极净交付与复盘 | 清查仓库卫生、实跑核验 `README.md` 每一条命令，并生成本地大白话项目复盘卡 | `.pipeline/` 通过 `.git/info/exclude` 本地隐身，公开仓库零 AI 过程痕迹 |

## 目录结构

```text
design-pipeline/
├── SKILL.md                        # 五步主流程、双面角色定位与硬门禁规则
├── templates/
│   ├── spec.md                     # 单页实战技术方案模板（含 Lite / Full 分档）
│   ├── review-brief.md             # 四合一冷启动审查指令（审方案/审切片/破坏性QA/发版终审）
│   ├── slice-brief.md              # 垂直切片开发指令与反屎山护栏
│   ├── handoff.md                  # 跨会话续写交接单
│   └── debrief.md                  # 面向项目主人的「大白话项目复盘卡」
└── references/
    └── anti-slop-matrix.md         # 通用代码/测试 + 网页UI/命令行/后端/科研实验/GitHub门面防屎山清单
```

## 安装方式

将 `design-pipeline` 目录放入对应代理的技能目录（或通过 `magpie` 等技能管理工具统一分发）：

- **通用项目级**：`<repo>/.agents/skills/design-pipeline`
- **通用用户级（macOS / Linux）**：`~/.agents/skills/design-pipeline`
- **Windows 用户级**：`%USERPROFILE%\.agents\skills\design-pipeline` 或 `%USERPROFILE%\.gemini\config\skills\design-pipeline`

## 触发与使用

在对话中直接说明需求并附带触发词（如 `走流程`、`立项`、`按方案`、`从零做`）：

```text
我想做一个本地 Markdown 断链与死图检查命令行工具，走流程。
```

代理会自动按项目体量选择 `Lite`（单会话轻量闭环）或 `Full`（多模块完整工程）档位推进；对于简单单文件拼写修复或几行配置微调（<30 行），会自动跳过重流程直接处理。
