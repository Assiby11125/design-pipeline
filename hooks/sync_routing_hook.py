import hashlib
import json
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "server"))
from codex_bridge_mcp import load_routing, resolve_implement_tier, routing_path


RUNTIME_LABELS = {
    "auto": "自动探测",
    "desktop": "Codex 桌面端内核 (WindowsApps)",
    "appserver": "Codex AppServer 内核",
    "cli": "独立 Codex CLI (PATH)",
    "custom": "自定义路径",
}


def safe_session_key(conversation_id: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_.-]+", "_", conversation_id.strip())
    return cleaned[:96] or "default"


def format_stage(label: str, route: dict) -> str:
    executor = route["executor"]
    if executor == "agy":
        return f"- {label}: executor=agy（由当前 Antigravity 直接执行，不调用 Codex）"
    model = route["model"]
    effort = route["reasoning_effort"]
    timeout_sec = route["timeout_sec"]
    details = f"- {label}: executor={executor}, model={model}, reasoning_effort={effort}, "
    if executor == "codex":
        web_search = "开" if route["enable_web_search"] else "关"
        details += f"web_search={web_search}, "
    return f"{details}timeout={timeout_sec}s"


def build_notice(routing: dict) -> str:
    stages = routing["stages"]
    runtime = routing["codex_runtime"]
    runtime_label = RUNTIME_LABELS[runtime]
    custom_path = routing["codex_custom_path"]
    if runtime == "custom" and custom_path:
        runtime_label = f"{runtime_label} ({custom_path})"
    omp_path = routing["omp_custom_path"]
    omp_label = f"自定义路径 ({omp_path})" if omp_path else "自动探测"
    handoff = routing["handoff"]
    handoff_flag = "开启" if handoff["enabled"] else "关闭"
    threshold = handoff["threshold_percent"]
    model = handoff["model"] or "继承 OMP 写码模型或使用 OMP 默认"
    thinking = handoff["thinking"]
    timeout = handoff["timeout_sec"]
    sync_flag = "开启" if routing["sync_codex_config"] else "关闭"
    tier = resolve_implement_tier(routing)
    if tier["effective"] == "weak":
        tier_line = (
            "- 写码模型档位：弱模型（执行器型）——规划书与任务书必须写得极其详尽"
            "（逐文件改动、函数签名、边界条件、禁改范围、逐条验收命令）。"
        )
    else:
        tier_line = "- 写码模型档位：强模型（标准任务书）"
    lines = [
        "【三省台实时路由已更新】以下为当前生效的路由配置（覆盖此前对话中的旧记忆）：",
        format_stage("规划 (plan)", stages["plan"]),
        format_stage("写码 (implement)", stages["implement"]),
        tier_line,
        format_stage("审验 (review)", stages["review"]),
        f"- Codex 执行端：{runtime_label}",
        f"- OMP 执行端：{omp_label}",
        f"- 同步写入 ~/.codex/config.toml：{sync_flag}",
        f"- 低额度交接（OMP）：{handoff_flag}，阈值 <{threshold}%，模型={model}，推理={thinking}，超时={timeout}s",
        "后续任务派发、低额度交接和路由答复均以本通知为准。",
    ]
    return "\n".join(lines)


def main() -> int:
    try:
        raw_stdin = sys.stdin.read().strip()
        payload = json.loads(raw_stdin) if raw_stdin else {}
        if not isinstance(payload, dict):
            payload = {}
    except Exception:
        payload = {}

    try:
        routing_file = routing_path(None, [])
        if routing_file is None or not routing_file.is_file():
            sys.stdout.write("{}\n")
            return 0

        raw_bytes = routing_file.read_bytes()
        digest = hashlib.sha256(raw_bytes).hexdigest()
        conversation_id = str(payload.get("conversationId") or "default")
        state_dir = routing_file.parent / ".hook_state"
        state_file = state_dir / f"{safe_session_key(conversation_id)}.hash"

        previous_digest = ""
        try:
            previous_digest = state_file.read_text(encoding="utf-8").strip()
        except OSError:
            previous_digest = ""

        if previous_digest == digest:
            sys.stdout.write("{}\n")
            return 0

        routing = load_routing(routing_file, [], raw_bytes=raw_bytes)

        try:
            state_dir.mkdir(parents=True, exist_ok=True)
            state_file.write_text(digest, encoding="utf-8")
        except OSError:
            pass

        result = {
            "injectSteps": [
                {
                    "systemMessage": {
                        "systemMessage": build_notice(routing),
                    }
                }
            ]
        }
        sys.stdout.write(json.dumps(result, ensure_ascii=False) + "\n")
        return 0
    except Exception:
        sys.stdout.write("{}\n")
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
