---
name: desktop-control
description: 通过开源 Skydive 引擎（DeskDive MCP）让智能体直接看懂电脑屏幕、移动鼠标、点击按钮、输入文字或在软件界面上画框指路，专门用来操作没有 AI 接口的本地桌面软件（如专业课软件、仿真软件、桌面工具等）。
---

# 电脑桌面操控（DeskDive / 开源 Skydive 引擎）

当用户需要 AI 帮忙操作没有命令行或 API 接口的图形界面软件（例如专业课软件、工程仿真软件、实验客户端、系统设置窗口等）时，使用本技能。

底层由轻量级开源 Rust 引擎 **DeskDive**（OpenAI Skydive 的跨平台开源平替）提供标准 MCP 桌面工具，**无需额外配置大模型 API Key**，直接由当前智能体看图决策、DeskDive 负责安全执行。

## 一、可用工具清单（MCP 服务名：`desk`）

| 工具名 | 作用 | 常用参数说明 |
| --- | --- | --- |
| `desktop_observe` | 截取不含悬浮条的清晰桌面画面，并返回当前窗口信息与 `envelope` 凭证 | `max_size`: **必须是二元数组**如 `[1280, 800]`（切勿传单个数字）；可选 `roi` 局部放大、`monitor_id` 指定屏幕 |
| `desktop_act` | 执行单步桌面操作（点击、双击、拖拽、滚动、输入文字、快捷键、等待等） | 必须传入最近一次 `desktop_observe` 返回的 `envelope`，且 `action` 每次只传一个动作键（`click` / `drag` / `move` / `scroll` / `text` / `key` / `wait` / `inspect`） |
| `overlay_annotate` | 在用户屏幕上直接画框、画圈、画箭头或文字标签（纯指路教学，不动鼠标） | 传入 `envelope` 和 `shapes`；传 `shapes: []` 清空屏幕标注 |
| `session_status` | 查看当前桌面操控状态（就绪 / 被用户暂停 / 已停止） | 无必填参数 |
| `session_resume` | 只读检查用户是否已交回控制权（无法强行绕过用户暂停） | 无必填参数 |
| `session_stop` | 立即停止所有桌面操作并释放按住的键鼠 | 无必填参数 |

## 二、标准操作闭环（先看、再点、再核对）

1. **先看屏幕**：每次动手前，先调用 `desktop_observe`（推荐 `max_size: [1280, 800]`），确认目标软件已经打开、窗口没有被遮挡，并记下返回的 `envelope`。
2. **省 Token 定位法（先全景缩略、再局部放大）**：首次先用 `max_size: [1280, 800]` 看清整体布局；如果专业课软件的按钮很小看不清，先传 `roi` 只截取目标按钮周边局部放大，既看得清又省一半视觉额度。`desktop_act` 始终提交整屏归一化坐标 `[0, 1]`，自动适配 Windows 100%/150% 高分屏。
3. **一次只做一步并复查 + 三连不动熔断**：调用一次 `desktop_act` 后，如界面会弹窗、切换菜单或加载数据，必须再次调用 `desktop_observe` 确认画面真的变化，禁止盲目连点。**防死循环熔断器：如果连续 2~3 次操作后，界面画面几乎没有变化（例如软件卡死、被弹窗挡住或点歪），立刻停止自动重试并主动告知用户，绝不死磕乱点。**
4. **两种协作模式按需切换**：
   - **代为操作模式**：用户明确说“帮我点/帮我填/帮我导出来”时，用 `desktop_act` 逐步完成。
   - **画框教学模式**：用户只是问“这个功能在哪点”或操作高风险专业软件时，用 `overlay_annotate` 在屏幕上直接画红框和箭头指路，不动用户的鼠标。

## 三、物理安全护栏（铁律）

- **用户优先接管**：只要用户在电脑上移动鼠标、敲击键盘，或双击 `Esc`，DeskDive 会立刻暂停或急停。一旦 `session_status` 或返回值提示已暂停/已停止，**立刻停手并询问用户**，绝不和用户抢鼠标。
- **高危操作必须人工确认**：凡涉及删除文件、清空工程、覆盖保存、提交作业/表单、发送消息、支付下单、修改系统或账号密码等操作，必须先停下来用大白话告知用户，或等待用户在本地 DeskDive 浮层点击 `Confirm`，严禁绕过确认。
- **不碰敏感界面**：不要主动截屏或读取用户的密码管理器、银行页面、私密聊天窗口；若画面意外出现敏感内容，立即停止并提醒用户切换窗口。

## 四、首次使用 / 新电脑安装指引

如果本机提示找不到 `deskdive` 命令，按以下步骤校验哈希后安全安装（以 Windows x64 为例）：

```powershell
$archive = 'deskdive-x86_64-pc-windows-msvc.zip'
Invoke-WebRequest "https://github.com/lymvista/DeskDive/releases/download/v0.4.0/$archive" -OutFile $archive
Invoke-WebRequest "https://github.com/lymvista/DeskDive/releases/download/v0.4.0/SHA256SUMS" -OutFile SHA256SUMS
$expected = (Select-String -Path SHA256SUMS -SimpleMatch $archive | Select-Object -First 1).Line.Split(' ', [System.StringSplitOptions]::RemoveEmptyEntries)[0].ToLower()
$actual = (Get-FileHash $archive -Algorithm SHA256).Hash.ToLower()
if ($actual -ne $expected) { throw "SHA-256 校验失败" }
$dest = Join-Path $env:LOCALAPPDATA 'DeskDive\bin'
New-Item -ItemType Directory -Force -Path $dest | Out-Null
Expand-Archive -Path $archive -DestinationPath $dest -Force
```

安装完成后将 `%LOCALAPPDATA%\DeskDive\bin` 加入用户 `PATH`，运行 `deskdive doctor --json` 确认 `"status": "ok"` 即可。
