---
name: desktop-control
description: 通过开源 Skydive 引擎（DeskDive MCP）+ Windows 原生 UIA 控件雷达，让智能体极速看懂电脑屏幕、精准点击按钮、输入文字或在软件界面上画框指路，专门用来操作没有 AI 接口的本地桌面软件（如专业课软件、仿真软件、桌面工具等）。
---

# 电脑桌面操控（DeskDive 极速双擎版）

当用户需要 AI 帮忙操作没有命令行或 API 接口的图形界面软件（例如专业课软件、工程仿真软件、实验客户端、系统设置窗口等）时，使用本技能。

采用 **「Windows 原生 UIA 控件雷达 + DeskDive 开源 Rust 引擎」双擎配合**：
- **UIA 雷达（0 视觉 Token、像素中心直达）**：毫秒级读取传统软件窗口里所有按钮、菜单、输入框的精确中文名与归一化坐标 `(x, y)`，直接喂给 DeskDive 一步点中，彻底消灭“猜像素点歪 -> 重截屏 -> 再重来”的拖慢；
- **DeskDive MCP（`desk`）**：负责毫秒级无 HUD 截屏、高分屏键鼠执行、画框教学与物理级安全急停，**无需任何额外大模型 API Key**。

## 一、可用工具清单

### 1. DeskDive MCP 工具（服务名：`desk`）

| 工具名 | 作用 | 极速参数规范 |
| --- | --- | --- |
| `desktop_observe` | 截取不含悬浮条的清晰桌面画面，返回当前窗口信息与 `envelope` 凭证 | `max_size`: **必须是二元数组**，默认推荐 **`[960, 600]`**（比 `1280x800` 体积减半、响应快一倍）；小图标用 `roi` 局部放大 `[640, 400]`；连续检查画面是否变化必传 `since_observation_id` |
| `desktop_act` | 执行单步桌面操作（点击、双击、拖拽、滚动、输入文字、快捷键、等待等） | 必须传入最近一次 `desktop_observe` 返回的 `envelope`，且 `action` 每次只传一个动作键（`click` / `drag` / `move` / `scroll` / `text` / `key` / `wait` / `inspect`） |
| `overlay_annotate` | 在用户屏幕上直接画框、画圈、画箭头或文字标签（纯指路教学，不动鼠标） | 传入 `envelope` 和 `shapes`；传 `shapes: []` 清空屏幕标注 |
| `session_status` | 查看当前桌面操控状态（就绪 / 被用户暂停 / 已停止） | 无必填参数 |
| `session_resume` | 只读检查用户是否已交回控制权（无法强行绕过用户暂停） | 无必填参数 |
| `session_stop` | 立即停止所有桌面操作并释放按住的键鼠 | 无必填参数 |

### 2. Windows 原生 UIA 控件雷达（极速零图定位）

脚本位置：`<三省台插件目录>/server/uia_radar.ps1`（已内置物理高分屏 DPI 对齐，返回的 `(x, y)` 可直接传给 `desktop_act`）：

```powershell
# 1. 一键列出桌面所有可见窗口（0 截屏）
powershell -NoProfile -ExecutionPolicy Bypass -File "<插件目录>/server/uia_radar.ps1" -ListWindows

# 2. 直接提取指定软件窗口里的按钮/菜单/输入框精确坐标（可按关键字过滤）
powershell -NoProfile -ExecutionPolicy Bypass -File "<插件目录>/server/uia_radar.ps1" -WindowTitle "记事本" -Query "保存"
```

## 二、极速操作闭环（提速 3~5 倍铁律）

1. **优先快捷键直达**：保存（`Ctrl+S`）、打开（`Ctrl+O`）、复制粘贴（`Ctrl+C`/`V`）、运行（`F5`）、确认（`Enter`）、切焦点（`Tab`）等操作，**能用 `key` 组合键一步完成的绝不绕路找按钮**。
2. **传统软件先开 UIA 雷达，自绘界面再看图**：
   - 面对 Win32 / Qt / WPF / MFC 类专业课软件，先跑一次 `uia_radar.ps1` 拿到按钮精确 `(x, y)` 坐标，再配合一次轻量 `desktop_observe`（`[960, 600]`）拿 `envelope` 直接一步点中。
   - 若目标软件是自绘引擎（如部分 CAD/仿真画布或未开无障碍的 Electron 窗口导致 `controls` 为空），无缝回退到 `desktop_observe` 视觉定位，必要时用 `roi` 局部裁剪 `[640, 400]` 看清极小图标。
3. **一次只做一步 + 三连不动熔断**：
   - 调用 `desktop_act` 后，如界面会弹窗、切换菜单或加载数据，传 `since_observation_id` 再调用 `desktop_observe` 确认界面真的变化，禁止盲目连点。
   - **防死循环熔断器**：如果连续 2~3 次操作后界面画面几乎没有变化（例如软件卡死、被弹窗挡住或点歪），**立刻停止自动重试并主动告知用户**，绝不死磕乱点。
4. **常用软件路标缓存（Playbook）**：
   - 摸清楚某款专业课软件的常用菜单路径、快捷键或固定按钮区域后，可顺手记在 `%USERPROFILE%\.config\deskdive\playbooks\<软件名>.md`，下次操作同一软件直接秒定位。
5. **两种协作模式按需切换**：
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
