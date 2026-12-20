# 三省台（design-pipeline）

取意唐代三省制衡：**中书**定方案、**尚书**落代码、**门下**独立冷审封驳打回。这是一个面向 Antigravity 的开源一体化插件（同时兼容将 `skills/design-pipeline/` 单独拆出给 Codex、OMP、Claude Code 使用），将**五步工程研发流水线技能（走流程）**与**内置可视化「三省台」模型调度面板**整合在同一个仓库里：

1. **走流程技能（`skills/design-pipeline/`）**：把模糊想法转化为结构清晰、经过破坏性实测、可直接发布到 GitHub 的工程软件，杜绝瀑布流八股文档与 AI 糊弄式代码。
2. **内置「三省台」调度面板（`server/` + `mcp_config.json`）**：在 Antigravity 右侧边栏与左侧栏原生提供可视化面板，按 **规划与方案（中书）**、**写代码（尚书）**、**冷启动审验（门下）** 三个环节自由选择「留在 AGY（Gemini）」或「交给本机 Codex 任意模型」，配置即时落盘且严格零中转站探针。
3. **电脑桌面操控技能（`skills/desktop-control/` + `desk` MCP）**：接入开源 Skydive 桌面操控引擎 [DeskDive](https://github.com/lymvista/DeskDive)（轻量 Rust 单文件，无需额外大模型 API Key），让智能体能够看屏、点击、输入或在屏幕上画框指路，专门用来操作没有 AI 接口的专业课软件与本地图形界面软件。
4. **Gemini 桌面版懒人接力（`skills/gemini-relay/`）**：配合 Gemini 桌面端的「任务模式 + 关联本地文件夹」，通过项目根目录的 `交接.md` 一键交接，把读几十页大资料与写长报告交给 Gemini 桌面版省 Token，把写代码、跑测试、点软件交给三省台。
5. **v4.0 全栈原生 Rust 核心引擎（`rust/` -> `sansheng`）**：将 MCP 调度服务（`mcp`）、每轮调用前的路由同步钩子（`hook`）、Windows 高分屏原生 UIA 控件雷达（`radar`）与零 Token 工程护盾（`map` / `condense-log` / `snapshot` / `rollback` / `gate`）合一编译为约 3 MB 的原生二进制，支持 `codex_get_routing(compact=true)` 节省 >90% 上下文 Token，同时保留纯 Python 标准库回退端兼容无 Rust 环境。

## 五步研发闭环

| 阶段 | 核心动作 | 硬门禁 |
| --- | --- | --- |
| 1. 摸底与单页立项 | 静默侦察代码库与同类现成工具，用大白话讲清利弊对齐需求，落成单页 `.pipeline/<slug>/spec.md` | 冷启动双向审查（既查设计漏洞，也砍过度设计与多余依赖，最多 2 轮） |
| 2. 探路骨架（M0） | 配齐严格编译、类型检查、代码规范与测试工具链，跑通第一条最薄真实端到端链路 | 真实输入到输出闭环跑通，发现设计与现实冲突当场修正 |
| 3. 垂直切片迭代 | 按用户可感知的功能分步推进，每完成一片提交一个干净原子提交 | 编译/类型/规范零警告 + 真实测试通过 + 冷启动代码品味审查 |
| 4. 破坏性验收 | 独立冷启动测试员按黑盒方式构造至少 3 组异常/脏数据/极端界面实跑程序 | 严禁“肉眼看代码算通过”，预期外崩溃与静默吞错清零 |
| 5. 极净交付与复盘 | 清查仓库卫生、实跑核验 `README.md` 每一条命令，并生成本地大白话项目复盘卡 | `.pipeline/` 通过 `.git/info/exclude` 本地隐身，公开仓库零流程痕迹 |

## 目录结构

```text
design-pipeline/
├── plugin.json                         # Antigravity 插件清单与图标声明
├── mcp_config.json                     # 跨平台 MCP 启动配置（默认调用 python）
├── assets/
│   └── logo.svg                        # 节点拓扑风格矢量图标
├── rules/
│   └── AGENTS.md                       # 全中文交互与动态三环节调度规则
├── skills/
│   ├── design-pipeline/                # 可独立拆出的纯中文五步「走流程」技能
│   │   ├── SKILL.md                    # 五步主流程、双面角色定位与七条硬铁律
│   │   ├── templates/                  # spec / review-brief / slice-brief / handoff / debrief
│   │   └── references/
│   │       └── anti-slop-matrix.md     # 通用代码/测试 + 多领域防屎山核查表
│   ├── desktop-control/                # 电脑桌面操控技能（DeskDive / 开源 Skydive 引擎）
│   │   └── SKILL.md                    # 截屏、键鼠点击、画框教学与物理安全护栏规范
│   └── gemini-relay/                   # Gemini 桌面版懒人接力技能（共享「交接.md」）
│       └── SKILL.md                    # 一句话「接手 Gemini / 交回 Gemini」省额度工作流
├── rust/                               # v4.0 原生 Rust 高性能多合一引擎（sansheng）
│   ├── Cargo.toml                      # Release LTO 精简编译配置
│   └── src/                            # mcp / hook / radar (Win32+UIA) / toolkit 实现
├── scripts/
│   ├── build_rust.ps1                  # Windows 一键编译并安装 bin/sansheng.exe
│   └── build_rust.sh                   # macOS / Linux 一键编译并安装 bin/sansheng
└── server/
    ├── codex_bridge_mcp.py             # 跨平台纯 Python 标准库 MCP 回退服务端
    ├── toolkit.py                      # 跨平台零 Token 工具箱 Python 回退端
    ├── uia_radar.ps1                   # Windows UIA 雷达 PowerShell 回退脚本
    ├── ui/
    │   └── routing_panel.html          # 单文件打包的纯中文 MCP App 交互面板
    └── tests/
        ├── test_rust_engine.py         # 原生 Rust 引擎端到端协议与安全边界回归测试
        ├── test_codex_bridge_mcp.py    # 125 项真实子进程自动化测试
        ├── test_toolkit.py             # 22 项零 Token 工具箱单元测试
        └── test_routing_panel_ui.mjs   # 真实浏览器面板 UI 自动化测试
```

## 运行前提

- **完整插件模式（Antigravity）**：Python `>= 3.10`（仅用标准库，零第三方依赖）；如需将部分环节交给 Codex，本机需已安装 Codex CLI；如需启用电脑桌面操控，本机需安装 [DeskDive](https://github.com/lymvista/DeskDive) 并加入 `PATH`（详见 `skills/desktop-control/SKILL.md`）。
- **纯技能模式（Codex / OMP / Claude Code 等）**：无运行时依赖，仅需复制 `skills/design-pipeline/` 目录。

## 安装方式

### 方式一：作为完整 Antigravity 插件安装（推荐，含面板 + 规则 + 走流程）

将本仓库克隆到 Antigravity 全局插件目录：

```bash
git clone https://github.com/Assiby11125/design-pipeline.git ~/.gemini/config/plugins/design-pipeline
```

Windows PowerShell：

```powershell
git clone https://github.com/Assiby11125/design-pipeline.git "$env:USERPROFILE\.gemini\config\plugins\design-pipeline"
powershell -ExecutionPolicy Bypass -File "$env:USERPROFILE\.gemini\config\plugins\design-pipeline\scripts\build_rust.ps1" -ActivateNative
```

> 说明：`mcp_config.json` 默认使用 `PATH` 中的 `python` 命令；若你的系统使用 `python3` 或特定 Python 路径，将 `mcp_config.json` 里的 `"command"` 改为对应可执行文件路径即可。

### 方式二：只安装纯「走流程」技能（其他代理通用）

只复制仓库内的 `skills/design-pipeline` 目录到对应代理的技能目录：

- **通用项目级**：`<repo>/.agents/skills/design-pipeline`
- **通用用户级（macOS / Linux）**：`~/.agents/skills/design-pipeline`
- **Windows 用户级**：`%USERPROFILE%\.agents\skills\design-pipeline`

## 日常使用

1. **自由切换模型**：在 Antigravity 右侧边栏点 `+` ->「模型调度面板」，或在左侧栏直接点开「模型调度面板」，也可在对话里说“打开模型调度面板”。
   - 每个环节均可切换 `留在 AGY（Gemini）` 或 `交给 Codex`；
   - 模型下拉框自动读取本机 `~/.codex/magpie-models.json`（若有），也支持直接手填任意自定义模型名，**全程不向中转站发探针请求**；
   - 若某环节配置为 `留在 AGY`，服务端会强制拦截，不会启动 Codex。
2. **启动五步研发流水线**：在对话中直接说明需求并附带触发词（如 `走流程`、`立项`、`按方案`、`从零做`）：

```text
我想做一个本地 Markdown 断链与死图检查命令行工具，走流程。
```

## 运行自动化测试

在仓库 `server/` 目录下执行（纯标准库，无需安装依赖）：

```bash
PYTHONDONTWRITEBYTECODE=1 python -X utf8=0 -m unittest discover -s tests -p "test_*.py" -v
```

Windows PowerShell：

```powershell
$env:PYTHONDONTWRITEBYTECODE="1"; python -X utf8=0 -m unittest discover -s tests -p "test_*.py" -v
```
