---
name: desktop-control
description: 操作无 AI 接口的本地桌面/专业课软件（DeskDive MCP + 原生 Rust UIA 雷达看屏、点击、输入与画框指路）。
---

# 电脑桌面操控（DeskDive + Rust UIA 极速双擎）

操作无命令行/API 的图形界面软件（专业课软件、仿真客户端、系统窗口等）时使用，**无需额外大模型 API Key**。

## 一、双擎工具

### 1. 原生 Rust UIA 控件雷达（0 视觉 Token、毫秒级像素中心直达）
优先使用三省台内置原生二进制 `sansheng.exe radar`（已开启高分屏物理像素对齐，返回的归一化 `(x, y)` 可直接传给 `desktop_act`；若无二进制可回退 `server/uia_radar.ps1`）：
```powershell
# 列出桌面所有可见窗口（<5ms，0 截屏）
"<插件目录>\bin\sansheng.exe" radar --list-windows

# 提取目标软件窗口内按钮/菜单/输入框精确坐标
"<插件目录>\bin\sansheng.exe" radar --window "记事本" --query "保存"
```

### 2. DeskDive MCP（服务名：`desk`）
- `desktop_observe`：截无 HUD 画面并返回 `envelope`。`max_size` **必传二元数组**，默认 **`[960, 600]`**（体积减半）；极小图标加 `roi` 裁 `[640, 400]`；连续查状态必传 `since_observation_id`（画面未变 0 图秒回）。
- `desktop_act`：传最新 `envelope`，`action` 每次只传一个键（`click`/`drag`/`move`/`scroll`/`text`/`key`/`wait`/`inspect`），坐标为整屏 `[0, 1]` 比例。
- `overlay_annotate`：画框/箭头指路教学（不动鼠标；`shapes: []` 清空）。
- `session_status` / `session_resume` / `session_stop`：查询、恢复检查或急停释放键鼠。

## 二、极速闭环与安全铁律

1. **快捷键优先**：`Ctrl+S`/`O`/`C`/`V`、`F5`、`Enter`、`Tab` 等能用 `key` 一步直达的绝不找按钮。
2. **先雷达后看图**：传统 Win32/Qt/WPF 软件先跑 `radar` 拿精确 `(x, y)`，再配一次 `desktop_observe([960, 600])` 拿 `envelope` 一步点中；自绘画布（`controls` 为空）再走视觉定位。
3. **单步复查 + 三连不动熔断**：每次点击后传 `since_observation_id` 复查；**连续 2~3 次画面无变化立即停手告知用户，严禁死磕连点**。
4. **路标缓存**：常用专业课软件摸熟菜单/快捷键后记入 `%USERPROFILE%\.config\deskdive\playbooks\<软件名>.md`。
5. **物理安全红线**：用户一动鼠键或双击 `Esc` 即暂停，检测到暂停立刻停手；删文件、清空工程、覆盖保存、交作业、付款等高危动作必须人工确认；严禁触碰密码库、银行与私密聊天窗口。
