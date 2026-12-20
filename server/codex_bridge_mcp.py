import argparse
import ctypes
import hashlib
import json
import os
import re
import shlex
import shutil
import signal
import socket
import stat
import struct
import subprocess
import sys
import tempfile
import time
import tomllib
from contextlib import ExitStack, contextmanager, nullcontext
from ctypes import wintypes
from functools import cache
from pathlib import Path, PureWindowsPath
from uuid import uuid4


PROTOCOL_VERSIONS = ("2025-03-26", "2024-11-05")
REASONING_EFFORTS = ("low", "medium", "high", "xhigh", "max")
CODEX_RUNTIMES = ("auto", "desktop", "appserver", "cli", "custom")
DESKTOP_PACKAGES_KEY = r"Software\Classes\Local Settings\Software\Microsoft\Windows\CurrentVersion\AppModel\Repository\Packages"
SCS_32BIT_BINARY = 0
SCS_64BIT_BINARY = 6
STAGE_DEFAULTS = {
    "plan": ("agy", "ag/gpt-6.2-sol", 600),
    "implement": ("codex", "ag/gpt-6.2-sol", 900),
    "review": ("codex", "ag/gpt-6.2-astra", 600),
}
HANDOFF_DEFAULTS = {
    "enabled": True, "threshold_percent": 3, "model": "", "thinking": "high", "timeout_sec": 1800,
}
HANDOFF_FILE = ".pipeline/handoff_omp.md"
PANEL_URI = "ui://codex-dispatch/routing-panel.html"
PANEL_TITLE = "三省台"
PANEL_MEDIA = {
    "uri": PANEL_URI,
    "mimeType": "text/html;profile=mcp-app",
    "_meta": {"ui": {"prefersBorder": False}},
}
PANEL_RESOURCE = {
    **PANEL_MEDIA,
    "name": PANEL_TITLE,
    "description": "自由切换规划、写代码与冷启动审验的执行方与模型。",
}
PANEL_SIZE_LIMIT = 10 * 1024 * 1024
IGNORED_NAMES = {
    ".git", ".pipeline", ".venv", "__pycache__", ".pytest_cache",
    ".mypy_cache", ".ruff_cache", "node_modules",
}
PLAN_DIRECTIVE = (
    "【只读规划铁律】严禁在工作目录内新建、修改或删除任何文件或目录；"
    "只检查现有资料并输出实施计划，不执行文件改动。"
)
AUDIT_DIRECTIVE = (
    "【只读冷启动审验铁律】你处于零历史上下文独立审验模式：严禁在工作目录内新建、修改或删除任何文件或目录；"
    "请直接检查真实文件与 git diff，实跑验证命令，按阻断/重要/轻微列出问题表，并在末尾输出 VERDICT: PASS 或 VERDICT: FAIL。"
)
MODEL_TIERS = ("auto", "strong", "weak")
WEAK_MODEL_KEYWORDS = (
    "deepseek", "flash", "mini", "lite", "turbo", "fast", "efficient", "haiku", "small", "free",
)
WEAK_IMPLEMENT_DIRECTIVE = (
    "【执行器级严格落实铁律】当前写码模型已标记为弱模型/执行器档位："
    "请严格逐条按任务书的文件路径、函数签名与边界要求实现，禁止擅自重构无关代码或省略边界处理，"
    "完成后必须逐条执行验收命令并如实报告结果。"
)

ROUTE_OPTIONS = {
    "model": {"type": "string", "minLength": 1, "description": "指定模型标识。"},
    "reasoning_effort": {"type": "string", "enum": list(REASONING_EFFORTS), "description": "指定模型的推理强度。"},
    "enable_web_search": {"type": "boolean", "description": "是否启用实时网页搜索。"},
    "timeout_sec": {
        "type": "integer", "minimum": 1, "maximum": 3600, "description": "执行超时秒数，取值为一至三千六百。",
    },
}
STAGE_OPTIONS = {
    "executor": {"type": "string", "enum": ["agy", "codex", "omp"], "description": "选择当前环节的执行方。"},
    **ROUTE_OPTIONS,
}
STAGE_SCHEMA = {
    "type": "object", "properties": STAGE_OPTIONS, "required": list(STAGE_OPTIONS), "additionalProperties": False,
}
HANDOFF_OPTIONS = {
    "model": {"type": "string", "description": "指定交接模型标识，留空时按交接配置回退。"},
    "thinking": ROUTE_OPTIONS["reasoning_effort"],
    "timeout_sec": ROUTE_OPTIONS["timeout_sec"],
}
EMPTY_SCHEMA = {"type": "object", "properties": {}, "additionalProperties": False}


def execution_schema(brief, brief_description, restricted_sandbox):
    return {
        "type": "object",
        "properties": {
            "workdir": {"type": "string", "minLength": 1, "description": "已存在的工作目录路径。"},
            brief: {"type": "string", "minLength": 1, "description": brief_description},
            "sandbox": {
                "type": "string",
                "enum": [restricted_sandbox, "danger-full-access"],
                "default": "danger-full-access" if os.name == "nt" else restricted_sandbox,
                "description": "选择受限的沙箱模式或不受沙箱限制的模式。",
            },
            **{
                key: {**spec, "description": spec["description"] + "未指定时使用环节配置。"}
                for key, spec in ROUTE_OPTIONS.items()
            },
        },
        "required": ["workdir", brief],
        "additionalProperties": False,
    }


EXECUTION_STAGES = {
    "codex_plan": ("plan", "plan_brief", PLAN_DIRECTIVE),
    "codex_implement": ("implement", "task_brief", None),
    "codex_review": ("review", "review_brief", AUDIT_DIRECTIVE),
}
IMPLEMENT_SCHEMA = execution_schema("task_brief", "说明要实现的任务、约束和验收要求。", "workspace-write")
IMPLEMENT_SCHEMA["properties"]["files_owned"] = {
    "type": "array",
    "items": {"type": "string", "minLength": 1},
    "description": "允许修改的工作目录相对路径；指定目录时，也允许修改其下的文件和子目录。",
}
TOOLS = [
    {
        "name": "codex_health",
        "description": "检查本地执行程序及版本、配置文件、网关端口和当前模型是否列在本地清单中。",
        "inputSchema": EMPTY_SCHEMA,
    },
    {
        "name": "codex_open_routing_panel",
        "title": PANEL_TITLE,
        "description": "打开模型调度面板，可视化切换规划、写代码与冷启动审验的执行方与模型（严格零探针）。",
        "inputSchema": EMPTY_SCHEMA,
        "_meta": {
            "ui": {"resourceUri": PANEL_URI},
            "com.google.antigravity/ui": {"entrypoints": [
                {"type": "aux_pane", "title": PANEL_TITLE},
                {"type": "global", "title": PANEL_TITLE},
            ]},
        },
    },
    {
        "name": "codex_get_routing",
        "description": "静默读取当前环节配置和本地模型清单，不打开面板。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "compact": {
                    "type": "boolean",
                    "description": "为 true 时仅在文本内容返回精简路由摘要以节省上下文 Token。",
                },
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "codex_save_routing",
        "description": "保存三个完整环节的调度配置和可选的自定义模型清单。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "stages": {
                    "type": "object", "description": "规划、实现和审验三个环节的完整配置。",
                    "properties": {stage: STAGE_SCHEMA for stage in STAGE_DEFAULTS},
                    "required": list(STAGE_DEFAULTS), "additionalProperties": False,
                },
                "custom_models": {
                    "type": "array", "items": {"type": "string"}, "description": "可选的自定义模型标识清单。",
                },
                "codex_runtime": {
                    "type": "string", "enum": list(CODEX_RUNTIMES),
                    "description": "可选：指定 Codex 执行端（auto 自动、desktop 桌面端内核、appserver 插件内核、cli 系统 PATH、custom 自定义路径）。",
                },
                "codex_custom_path": {
                    "type": "string",
                    "description": "可选：当 codex_runtime 为 custom 时指定的 codex.exe 完整路径。",
                },
                "sync_codex_config": {
                    "type": "boolean",
                    "description": "可选：保存时是否同步更新 ~/.codex/config.toml 的默认 model、review_model 与推理强度。",
                },
                "implement_model_tier": {
                    "type": "string", "enum": list(MODEL_TIERS),
                    "description": "写码模型强弱档位（auto 自动识别、strong 强模型标准任务书、weak 弱模型保姆级详尽任务书）。",
                },
                "omp_custom_path": {
                    "type": "string", "description": "指定 OMP 可执行文件路径，留空时自动探测。",
                },
                "handoff": {
                    "type": "object",
                    "description": "低额度交接设置，省略的字段继承已有配置。",
                    "properties": {
                        "enabled": {"type": "boolean", "description": "是否启用低额度交接。"},
                        "threshold_percent": {
                            "type": "integer", "minimum": 1, "maximum": 50,
                            "description": "触发低额度交接的剩余额度百分比。",
                        },
                        **HANDOFF_OPTIONS,
                    },
                    "additionalProperties": False,
                },
            },
            "required": ["stages"], "additionalProperties": False,
        },
        "_meta": {"ui": {"visibility": ["app", "model"]}},
    },
    {
        "name": "codex_plan",
        "description": "按环节配置执行只读规划，并检查工作区是否有改动。",
        "inputSchema": execution_schema("plan_brief", "说明要规划的任务和约束。", "read-only"),
    },
    {
        "name": "codex_implement",
        "description": "按环节配置实现任务，并根据指定的文件范围报告越界改动。",
        "inputSchema": IMPLEMENT_SCHEMA,
    },
    {
        "name": "codex_review",
        "description": "按环节配置进行无历史上下文的只读独立审验，并报告工作区文件改动。",
        "inputSchema": execution_schema("review_brief", "说明要独立审验的范围和验证要求。", "read-only"),
    },
    {
        "name": "codex_handoff_to_omp",
        "description": "写入 OMP 交接包并返回可复制的接管命令，或显式请求立即执行。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "workdir": {"type": "string", "minLength": 1, "description": "已存在的工作目录路径。"},
                "task_goal": {"type": "string", "minLength": 1, "description": "说明任务目标。"},
                "completed_summary": {"type": "string", "minLength": 1, "description": "总结已完成的工作。"},
                "remaining_tasks": {
                    "type": "array", "minItems": 1, "items": {"type": "string", "minLength": 1},
                    "description": "列出需要接续的任务。",
                },
                "key_files": {
                    "type": "array", "items": {"type": "string"}, "description": "列出接管时需要查看的关键文件。",
                },
                "constraints": {"type": "string", "description": "说明接管时需要遵守的约束。"},
                "handoff_file": {
                    "type": "string", "minLength": 1, "default": HANDOFF_FILE,
                    "description": "交接包在工作目录内的相对路径。",
                },
                "overwrite": {"type": "boolean", "default": False, "description": "允许原子替换已有交接包。"},
                "execute_now": {"type": "boolean", "default": False, "description": "写入交接包后立即启动 OMP。"},
                **HANDOFF_OPTIONS,
            },
            "required": ["workdir", "task_goal", "completed_summary", "remaining_tasks"],
            "additionalProperties": False,
        },
    },
]
TOOL_SCHEMAS = {tool["name"]: tool["inputSchema"] for tool in TOOLS}
ROUTING_OPTIONAL_FIELDS = TOOL_SCHEMAS["codex_save_routing"]["properties"].keys() - {"stages"}


def tool_result(payload, is_error=False, *, text_override=None):
    text = text_override
    if text is None:
        text = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    return {
        "content": [{"type": "text", "text": text}],
        "structuredContent": payload,
        "isError": is_error,
    }


def routing_path(cli_data_dir, warnings):
    plugin_data_dir = os.environ.get("PLUGIN_DATA", "").strip()
    sources = (
        ("--data-dir", cli_data_dir),
        ("CODEX_DISPATCH_DATA_DIR", os.environ.get("CODEX_DISPATCH_DATA_DIR", "").strip()),
        ("PLUGIN_DATA", plugin_data_dir),
    )
    for source, value in sources:
        if value:
            if re.search(r"\$\{[^}]*\}", value):
                warnings.append(f"{source} 包含未展开的占位符，已忽略此数据目录。")
            elif source == "--data-dir" and plugin_data_dir and value.strip() == plugin_data_dir:
                # mcp_config.json forwards PLUGIN_DATA as the plugin's fallback.
                continue
            else:
                try:
                    directory = Path(value).expanduser()
                    if source != "--data-dir" and not directory.is_absolute():
                        # The MCP server and Hook can start in different working directories.
                        base = Path(__file__).resolve().parents[1]
                        if directory.drive and directory.drive.casefold() != base.drive.casefold():
                            base = Path(f"{directory.drive}/")
                        directory = base / directory
                    return directory.absolute() / "routing.json"
                except (RuntimeError, OSError) as exc:
                    warnings.append(f"{source} 的数据目录无法解析，已忽略：{exc}")
    try:
        return Path.home() / ".gemini/antigravity/plugin_data/codex-tri-model-dispatch/routing.json"
    except (RuntimeError, OSError) as exc:
        warnings.append(f"无法确定默认数据目录：{exc}")
        return None


def default_routing():
    return {
        "version": 1,
        "stages": {
            stage: {
                "executor": executor, "model": model, "reasoning_effort": "high",
                "timeout_sec": timeout, "enable_web_search": False,
            }
            for stage, (executor, model, timeout) in STAGE_DEFAULTS.items()
        },
        "custom_models": [],
        "codex_runtime": "auto",
        "codex_custom_path": "",
        "sync_codex_config": False,
        "omp_custom_path": "",
        "implement_model_tier": "auto",
        "handoff": dict(HANDOFF_DEFAULTS),
    }


def is_weak_model_name(model: str) -> bool:
    lowered = model.lower()
    return any(keyword in lowered for keyword in WEAK_MODEL_KEYWORDS)


def resolve_implement_tier(routing: dict) -> dict:
    implement = routing["stages"]["implement"]
    configured = routing.get("implement_model_tier", "auto")
    auto_weak = implement["executor"] != "agy" and is_weak_model_name(implement["model"])
    effective = ("weak" if auto_weak else "strong") if configured == "auto" else configured
    return {"configured": configured, "effective": effective, "auto_detected_weak": auto_weak}


def validate_stage(stage, options):
    if not isinstance(options, dict) or options.keys() != STAGE_OPTIONS.keys():
        raise ValueError(f"环节 {stage} 必须包含且仅包含全部规定字段：{', '.join(STAGE_OPTIONS)}。")
    for key in ("executor", "reasoning_effort"):
        choices = STAGE_OPTIONS[key]["enum"]
        if options[key] not in choices:
            raise ValueError(f"环节 {stage} 的 {key} 必须为 {'、'.join(choices)} 之一。")
    model = options["model"]
    if not isinstance(model, str) or not model.strip():
        raise ValueError(f"环节 {stage} 的 model 必须是非空字符串。")
    timeout = options["timeout_sec"]
    if type(timeout) is not int or not 1 <= timeout <= 3600:
        raise ValueError(f"环节 {stage} 的 timeout_sec 必须是一至三千六百之间的整数。")
    if type(options["enable_web_search"]) is not bool:
        raise ValueError(f"环节 {stage} 的 enable_web_search 必须是布尔值。")
    return {**options, "model": model.strip()}


def validate_handoff_options(options):
    if not isinstance(options["model"], str):
        raise ValueError("handoff.model 必须是字符串。")
    if options["thinking"] not in REASONING_EFFORTS:
        raise ValueError(f"handoff.thinking 必须为 {'、'.join(REASONING_EFFORTS)} 之一。")
    timeout = options["timeout_sec"]
    if type(timeout) is not int or not 1 <= timeout <= 3600:
        raise ValueError("handoff.timeout_sec 必须是一至三千六百之间的整数。")
    return {**options, "model": options["model"].strip()}


def validate_handoff(handoff):
    if not isinstance(handoff, dict) or handoff.keys() - HANDOFF_DEFAULTS.keys():
        raise ValueError("handoff 必须是仅包含规定字段的对象。")
    options = {**HANDOFF_DEFAULTS, **handoff}
    if type(options["enabled"]) is not bool:
        raise ValueError("handoff.enabled 必须是布尔值。")
    threshold = options["threshold_percent"]
    if type(threshold) is not int or not 1 <= threshold <= 50:
        raise ValueError("handoff.threshold_percent 必须是一至五十之间的整数。")
    return validate_handoff_options(options)


def validate_routing(stages, custom_models, codex_runtime="auto", codex_custom_path="", sync_codex_config=False,
                     *, omp_custom_path="", handoff=HANDOFF_DEFAULTS, implement_model_tier="auto"):
    if not isinstance(stages, dict) or stages.keys() != STAGE_DEFAULTS.keys():
        raise ValueError("stages 必须包含且仅包含 plan、implement、review 三个完整环节。")
    stages = {stage: validate_stage(stage, stages[stage]) for stage in STAGE_DEFAULTS}
    if not isinstance(custom_models, list) or any(not isinstance(model, str) for model in custom_models):
        raise ValueError("custom_models 必须是字符串数组。")
    if codex_runtime not in CODEX_RUNTIMES:
        raise ValueError(f"codex_runtime 必须为 {'、'.join(CODEX_RUNTIMES)} 之一。")
    if not isinstance(codex_custom_path, str):
        raise ValueError("codex_custom_path 必须是字符串。")
    cleaned_custom_path = codex_custom_path.strip()
    if codex_runtime == "custom" and any(route["executor"] == "codex" for route in stages.values()):
        if not cleaned_custom_path:
            raise ValueError("选择自定义 Codex 执行端时，codex_custom_path 不能为空。")
        if not Path(cleaned_custom_path).is_absolute():
            raise ValueError("选择自定义 Codex 执行端时，codex_custom_path 必须填写完整绝对路径。")
    if type(sync_codex_config) is not bool:
        raise ValueError("sync_codex_config 必须是布尔值。")
    if not isinstance(omp_custom_path, str):
        raise ValueError("omp_custom_path 必须是字符串。")
    if implement_model_tier not in MODEL_TIERS:
        raise ValueError(f"implement_model_tier 必须为 {'、'.join(MODEL_TIERS)} 之一。")
    return {
        "version": 1,
        "stages": stages,
        "custom_models": list(dict.fromkeys(model for item in custom_models if (model := item.strip()))),
        "codex_runtime": codex_runtime,
        "codex_custom_path": cleaned_custom_path,
        "sync_codex_config": sync_codex_config,
        "omp_custom_path": omp_custom_path.strip(),
        "implement_model_tier": implement_model_tier,
        "handoff": validate_handoff(handoff),
    }


def load_routing(path, warnings, *, require_readable=False, raw_bytes=None):
    defaults = default_routing()
    if path is not None or raw_bytes is not None:
        try:
            text = path.read_text(encoding="utf-8") if raw_bytes is None else raw_bytes.decode("utf-8")
            document = json.loads(text, parse_constant=reject_json_constant)
            if (not isinstance(document, dict) or document.keys() - defaults.keys()
                    or type(document.get("version")) is not int or document["version"] != 1):
                raise ValueError("配置格式或版本不受支持。")
            return validate_routing(
                document.get("stages"),
                **{key: document.get(key, defaults[key]) for key in ROUTING_OPTIONAL_FIELDS},
            )
        except FileNotFoundError:
            return defaults
        except (OSError, ValueError, RecursionError) as exc:
            if require_readable and isinstance(exc, OSError):
                raise
            warnings.append(f"routing.json 无法读取或格式不合法，已使用默认配置：{exc}")
    return defaults


def write_routing(path, routing):
    temporary = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent,
                                         prefix=".routing-", suffix=".tmp", delete=False) as output:
            temporary = Path(output.name)
            json.dump(routing, output, ensure_ascii=False, indent=2)
            output.write("\n")
        os.replace(temporary, path)
        temporary = None
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def existing_file(path, diagnostics=None):
    try:
        return path.absolute() if stat.S_ISREG(path.stat().st_mode) else None
    except (FileNotFoundError, NotADirectoryError):
        return None
    except OSError as exc:
        if diagnostics is not None:
            diagnostics.append(f"无法读取文件 {path}：{exc}")
        return None


def windows_pe_error(path, binary_type):
    with path.open("rb") as image:
        header = image.read(4096)
        image_size = os.fstat(image.fileno()).st_size
        if len(header) < 64 or not header.startswith(b"MZ"):
            return "缺少完整的 MZ 文件头"
        pe_offset, = struct.unpack_from("<I", header, 0x3C)
        if not 64 <= pe_offset <= image_size - 24:
            return "PE 文件头偏移无效"

        image.seek(pe_offset)
        coff = image.read(24)
        if len(coff) != 24 or not coff.startswith(b"PE\0\0"):
            return "缺少 PE 签名或完整的 COFF 文件头"
        machine, section_count, optional_size, flags = struct.unpack_from("<HH12xHH", coff, 4)
        executable_image, dll = 0x0002, 0x2000
        if not machine or not 1 <= section_count <= 96 or not flags & executable_image or flags & dll:
            return "COFF 文件头未声明有效的可执行映像"

        magic, minimum_size = (0x10B, 96) if binary_type == SCS_32BIT_BINARY else (0x20B, 112)
        optional = image.read(optional_size)
        if (len(optional) != optional_size or optional_size < minimum_size
                or struct.unpack_from("<H", optional)[0] != magic):
            return "PE 可选文件头不完整或与映像类型不符"
        directory_count, = struct.unpack_from("<I", optional, minimum_size - 4)
        if directory_count > (optional_size - minimum_size) // 8:
            return "PE 数据目录超出可选文件头范围"

        headers_size, = struct.unpack_from("<I", optional, 60)
        sections = image.read(section_count * 40)
        if len(sections) != section_count * 40 or not image.tell() <= headers_size <= image_size:
            return "PE 节表或文件头不完整"
        has_raw_data = False
        for index in range(section_count):
            raw_size, raw_offset = struct.unpack_from("<II", sections, index * 40 + 16)
            if raw_size:
                has_raw_data = True
                if not headers_size <= raw_offset <= image_size - raw_size:
                    return "PE 节数据超出文件范围，映像已截断"
        if not has_raw_data:
            return "PE 映像缺少节数据"
    return None


def executable_file(path, diagnostics=None, *, source="Codex"):
    candidate = existing_file(path, diagnostics)
    if candidate is None:
        return None
    suffix = candidate.suffix.casefold()
    if suffix == ".py":
        return candidate
    if os.name == "nt" and suffix in (".exe", ".com"):
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        get_binary_type = bind_windows_function(
            kernel, "GetBinaryTypeW", wintypes.BOOL, wintypes.LPCWSTR, ctypes.POINTER(wintypes.DWORD),
        )
        binary_type = wintypes.DWORD()
        if not get_binary_type(str(candidate), ctypes.byref(binary_type)):
            error = f"GetBinaryTypeW 错误 {ctypes.get_last_error()}"
        elif binary_type.value not in (SCS_32BIT_BINARY, SCS_64BIT_BINARY):
            error = f"GetBinaryTypeW 返回非原生映像类型 {binary_type.value}"
        else:
            try:
                error = windows_pe_error(candidate, binary_type.value)
            except OSError as exc:
                error = f"无法读取 PE 文件头：{exc}"
            if error is None:
                return candidate
        if diagnostics is not None:
            diagnostics.append(f"无法识别为可用的 Windows 可执行文件：{candidate}（{error}）")
        return None
    if os.name != "nt" and os.access(candidate, os.X_OK):
        return candidate
    if diagnostics is not None:
        diagnostics.append(f"{source} is not executable: {candidate}")
    return None


def store_version(path):
    package = path.parents[2].name
    match = re.match(r"OpenAI\.Codex_(\d+(?:\.\d+)*)(?:_|$)", package, re.IGNORECASE)
    version = tuple(map(int, match[1].split("."))) if match else ()
    return version, package.casefold()


def is_batch_file(path):
    return path.name.rstrip(" .").casefold().endswith((".cmd", ".bat"))


def get_codex_home(diagnostics):
    try:
        return Path.home() / ".codex"
    except (RuntimeError, OSError) as exc:
        diagnostic = f"User home directory is unavailable: {exc}"
        if diagnostic not in diagnostics:
            diagnostics.append(diagnostic)
        return None


def _desktop_registry_bins(key, windows_apps, diagnostics):
    import winreg

    registry_bins = []
    idx = 0
    while True:
        try:
            sub = winreg.EnumKey(key, idx)
        except OSError as exc:
            if getattr(exc, "winerror", None) != 259 and diagnostics is not None:  # ERROR_NO_MORE_ITEMS
                diagnostics.append(f"无法枚举 Codex 桌面端注册表包：{exc}")
            return registry_bins
        idx += 1
        if not sub.casefold().startswith("openai.codex_"):
            continue
        try:
            with winreg.OpenKey(key, sub) as sub_key:
                root, _ = winreg.QueryValueEx(sub_key, "PackageRootFolder")
            root_path = Path(root)
            if root_path.parent == windows_apps:
                registry_bins.append(root_path / "app/resources/codex.exe")
        except FileNotFoundError:
            continue
        except OSError as exc:
            if diagnostics is not None:
                diagnostics.append(f"无法读取 Codex 桌面端注册表包 {sub} 的安装路径：{exc}")


def resolve_desktop_codex(diagnostics=None, *, packages_key=DESKTOP_PACKAGES_KEY):
    program_files = os.environ.get("ProgramW6432") or os.environ.get("ProgramFiles")
    if os.name != "nt" or not program_files:
        return None
    windows_apps = Path(program_files) / "WindowsApps"
    store_bins = []
    directory_error = None
    diagnostic_start = len(diagnostics) if diagnostics is not None else 0
    try:
        store_bins = [
            package / "app/resources/codex.exe" for package in windows_apps.iterdir()
            if package.name.casefold().startswith("openai.codex_")
        ]
    except FileNotFoundError:
        pass
    except OSError as exc:
        directory_error = exc
    for path in sorted(store_bins, key=store_version, reverse=True):
        if candidate := executable_file(path, diagnostics):
            return candidate

    import winreg

    registry_bins = []
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, packages_key) as key:
            registry_bins = _desktop_registry_bins(key, windows_apps, diagnostics)
    except FileNotFoundError:
        pass
    except OSError as exc:
        if diagnostics is not None:
            diagnostics.append(f"无法打开 Codex 桌面端注册表项 HKCU\\{packages_key}：{exc}")
    for path in sorted(registry_bins, key=store_version, reverse=True):
        if candidate := executable_file(path, diagnostics):
            return candidate
    if directory_error is not None and diagnostics is not None:
        diagnostics.insert(diagnostic_start, f"无法读取 Codex 桌面端安装目录 {windows_apps}：{directory_error}")
    return None


def resolve_appserver_codex(diagnostics):
    codex_home = get_codex_home(diagnostics)
    if codex_home is not None:
        for path in ("plugins/.plugin-appserver/codex.exe", ".sandbox-bin/codex.exe"):
            if candidate := executable_file(codex_home / path, diagnostics):
                return candidate
    return None


def resolve_cli_codex(diagnostics):
    if os.name != "nt":
        on_path = shutil.which("codex")
        return executable_file(Path(on_path), diagnostics) if on_path else None

    search_path = os.environ.get("PATH")
    if not search_path:
        return None
    npm_patterns = (
        "@openai/codex/vendor/*-pc-windows-msvc/codex/codex.exe",
        "@openai/codex/node_modules/@openai/codex-win32-*/vendor/*-pc-windows-msvc/codex/codex.exe",
        "@openai/codex-win32-*/vendor/*-pc-windows-msvc/codex/codex.exe",
        "@openai/codex/bin/codex.exe",
    )
    for directory in search_path.split(os.pathsep):
        root = Path(directory.strip('"'))
        for filename in ("codex.exe", "codex.com"):
            if candidate := executable_file(root / filename, diagnostics):
                return candidate
        for filename in ("codex.cmd", "codex.bat"):
            shim = existing_file(root / filename, diagnostics)
            if shim is None:
                continue
            npm_roots = [shim.parent / "node_modules"]
            if shim.parent.name.casefold() == ".bin" and shim.parent.parent.name.casefold() == "node_modules":
                npm_roots.append(shim.parent.parent)
            for npm_root in npm_roots:
                for pattern in npm_patterns:
                    for binary in sorted(npm_root.glob(pattern)):
                        if candidate := executable_file(binary, diagnostics):
                            return candidate
            diagnostics.append(f"Found batch file on PATH; skipping it for safety: {shim}")
    return None


def resolve_selected_runtime_binary(runtime, custom_path, diagnostics):
    if runtime == "desktop":
        candidate = resolve_desktop_codex(diagnostics)
        if candidate is None:
            diagnostics.append("未检测到 Codex 桌面端内核（WindowsApps\\OpenAI.Codex_*）。")
        return candidate
    if runtime == "appserver":
        candidate = resolve_appserver_codex(diagnostics)
        if candidate is None:
            diagnostics.append("未检测到 Codex AppServer 内核（~/.codex/plugins/.plugin-appserver/codex.exe）。")
        return candidate
    if runtime == "cli":
        candidate = resolve_cli_codex(diagnostics)
        if candidate is None:
            diagnostics.append("未在系统 PATH 中检测到独立的原生 codex CLI 可执行文件。")
        return candidate
    if runtime == "custom":
        cleaned = (custom_path or "").strip()
        if not cleaned:
            diagnostics.append("未配置自定义 Codex 可执行文件路径。")
            return None
        path = Path(cleaned)
        if not path.is_absolute():
            diagnostics.append("自定义 Codex 路径必须填写完整绝对路径。")
            return None
        if is_batch_file(path):
            diagnostics.append("自定义 Codex 路径不能指向 .cmd 或 .bat 批处理文件。")
            return None
        candidate = executable_file(path, diagnostics)
        if candidate is None:
            diagnostics.append(f"自定义 Codex 路径不存在或不可执行：{cleaned}")
        return candidate
    return None


def resolve_codex(diagnostics, runtime="auto", custom_path=""):
    override = os.environ.get("CODEX_BIN")
    if override:
        path = Path(override)
        if is_batch_file(path):
            diagnostics.append("CODEX_BIN cannot point to a .cmd or .bat file; ignoring the override.")
        elif candidate := executable_file(path, diagnostics, source="CODEX_BIN"):
            return candidate

    if runtime != "auto" and runtime in CODEX_RUNTIMES:
        return resolve_selected_runtime_binary(runtime, custom_path, diagnostics)
    if candidate := resolve_desktop_codex(diagnostics):
        return candidate
    if candidate := resolve_appserver_codex(diagnostics):
        return candidate
    return resolve_cli_codex(diagnostics)


def detect_codex_runtimes(diagnostics, runtime="auto", custom_path=""):
    desktop = resolve_desktop_codex(diagnostics)
    appserver = resolve_appserver_codex(diagnostics)
    cli = resolve_cli_codex(diagnostics)
    active = resolve_codex(diagnostics, runtime, custom_path)
    diagnostics[:] = list(dict.fromkeys(diagnostics))
    return {
        "desktop": str(desktop) if desktop else None,
        "appserver": str(appserver) if appserver else None,
        "cli": str(cli) if cli else None,
        "custom": custom_path or None,
        "active": str(active) if active else None,
    }


def resolve_omp(diagnostics, custom_path=""):
    def check(path):
        if is_batch_file(path):
            diagnostics.append(f"OMP 路径不能指向 .cmd 或 .bat 批处理文件：{path}")
            return None
        try:
            return executable_file(path, diagnostics, source="OMP")
        except ValueError:
            diagnostics.append("OMP 可执行文件路径不合法。")
            return None

    if custom_path:
        if binary := check(Path(custom_path)):
            return binary, "custom"
        diagnostics.append(f"omp_custom_path 不存在或不可执行：{custom_path}")
    if on_path := shutil.which("omp"):
        if binary := check(Path(on_path)):
            return binary, "path"
    if local_app_data := os.environ.get("LOCALAPPDATA"):
        if binary := check(Path(local_app_data) / "omp/omp.exe"):
            return binary, "localappdata"
    return None, None


_ORIGINAL_RUN_COMMAND = None

_LOCAL_MODELS_CACHE = {}
_OMP_MODELS_CACHE = {}
_OMP_VERSION_CACHE = {}


def _file_cache_key(path):
    try:
        info = path.stat()
        return str(path.resolve()), info.st_mtime_ns, info.st_size
    except OSError:
        return None


def detect_omp_runtime(diagnostics, custom_path=""):
    binary, source = resolve_omp(diagnostics, custom_path)
    runtime = {
        "available": binary is not None, "path": str(binary) if binary else None,
        "version": None, "source": source,
    }
    if binary is not None:
        use_cache = run_command is _ORIGINAL_RUN_COMMAND and __name__ == "__main__"
        cache_key = _file_cache_key(binary) if use_cache else None
        if cache_key is not None and cache_key in _OMP_VERSION_CACHE:
            runtime["version"] = _OMP_VERSION_CACHE[cache_key]
            return runtime
        try:
            returncode, stdout, _, timed_out = run_command(executable_command(binary, "--version"), 10)
        except (OSError, ValueError):
            diagnostics.append("无法启动 OMP 进行本地版本检查。")
        else:
            if timed_out:
                diagnostics.append("OMP 本地版本检查超过 10 秒。")
            elif returncode != 0:
                diagnostics.append(f"OMP 本地版本检查失败（退出码 {returncode}）。")
            else:
                version = stdout.decode("utf-8", errors="replace").strip()
                runtime["version"] = version
                if cache_key is not None:
                    _OMP_VERSION_CACHE[cache_key] = version
    return runtime


def _toml_quote(value):
    escaped = value.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def _replace_toml_value(line, value_start, value):
    suffix_start = len(line.rstrip("\r\n"))
    # A comment starts with '#' after a complete TOML assignment.
    for marker in re.finditer("#", line):
        try:
            tomllib.loads(line[:marker.start()])
        except (ValueError, RecursionError):
            continue
        suffix_start = marker.start()
        break
    value_end = len(line[:suffix_start].rstrip(" \t"))
    return line[:value_start] + _toml_quote(value) + line[value_end:]


def _prepare_codex_toml(codex_home, routing):
    stages = routing["stages"]
    updates = {}
    if stages["implement"]["executor"] == "codex":
        updates["model"] = stages["implement"]["model"]
        updates["model_reasoning_effort"] = stages["implement"]["reasoning_effort"]
    if stages["review"]["executor"] == "codex":
        updates["review_model"] = stages["review"]["model"]
    if not updates:
        return None
    if codex_home is None:
        raise ValueError("无法定位 ~/.codex/config.toml")
    config_path = codex_home / "config.toml"
    try:
        original_toml_bytes = config_path.read_bytes()
        original = original_toml_bytes.decode("utf-8")
    except FileNotFoundError as exc:
        raise ValueError(f"未找到待同步的 Codex 配置文件 {config_path}") from exc
    except (OSError, UnicodeDecodeError) as exc:
        raise ValueError(f"无法以 UTF-8 读取 {config_path}：{exc}") from exc

    # Reuse float objects so unchanged NaNs compare equal inside the two trees.
    parse_float = cache(float)
    try:
        parsed_original = tomllib.loads(original, parse_float=parse_float)
    except (ValueError, RecursionError) as exc:
        raise ValueError(f"原文件 {config_path} 的 TOML 格式不合法：{exc}") from exc

    lines = original.splitlines(keepends=True)
    header_end = len(lines)
    for idx, line in enumerate(lines):
        if re.match(r"^\s*\[", line):
            header_end = idx
            break

    top_lines = lines[:header_end]
    rest_lines = lines[header_end:]
    seen = set()
    new_top = []
    for line in top_lines:
        for key, value in updates.items():
            if assignment := re.match(rf"^[ \t]*{re.escape(key)}[ \t]*=[ \t]*", line):
                if parsed_original.get(key) != value:
                    line = _replace_toml_value(line, assignment.end(), value)
                seen.add(key)
                break
        new_top.append(line)

    newline = "\r\n" if "\r\n" in original else "\n"
    missing = [f"{key} = {_toml_quote(value)}{newline}" for key, value in updates.items() if key not in seen]
    new_content = "".join(missing + new_top + rest_lines)
    try:
        parsed_new = tomllib.loads(new_content, parse_float=parse_float)
    except (ValueError, RecursionError) as exc:
        raise ValueError(f"无法安全改写 {config_path}，生成的 TOML 格式不合法：{exc}") from exc
    if any(parsed_new.get(key) != value for key, value in updates.items()):
        raise ValueError(f"无法安全改写 {config_path}，生成的顶层模型设置与预期不符")
    if ({key: value for key, value in parsed_new.items() if key not in updates}
            != {key: value for key, value in parsed_original.items() if key not in updates}):
        raise ValueError(f"无法安全改写 {config_path}，生成的 TOML 会更改其他设置")
    if new_content == original:
        return config_path, original_toml_bytes, None
    try:
        return config_path, original_toml_bytes, new_content.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise ValueError(f"无法安全改写 {config_path}，生成的内容无法编码为 UTF-8：{exc}") from exc


def _write_codex_toml(config_path, expected_content, new_content):
    temporary = None
    try:
        if new_content is not None:
            with tempfile.NamedTemporaryFile(
                mode="wb", dir=config_path.parent, prefix=".config-", suffix=".tmp", delete=False,
            ) as output:
                temporary = Path(output.name)
                output.write(new_content)
        # Compare after staging, immediately before replacing the destination.
        try:
            current_content = config_path.read_bytes()
        except FileNotFoundError as exc:
            raise ValueError(f"检测到 {config_path} 的并发修改冲突，文件已不存在。") from exc
        if current_content != expected_content:
            raise ValueError(f"检测到 {config_path} 的并发修改冲突，文件内容已变化。")
        if temporary is not None:
            os.replace(temporary, config_path)
            temporary = None
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def sync_codex_toml(codex_home, routing, warnings):
    try:
        prepared = _prepare_codex_toml(codex_home, routing)
    except ValueError as exc:
        warnings.append(f"{exc}，已跳过同步。")
        return False
    if prepared is None:
        return False
    try:
        _write_codex_toml(*prepared)
    except (OSError, ValueError) as exc:
        warnings.append(f"同步写入 {prepared[0]} 失败：{exc}")
        return False
    return True


def executable_command(binary, *arguments):
    executable = [sys.executable, str(binary)] if binary.suffix.casefold() == ".py" else [str(binary)]
    return [*executable, *arguments]


def omp_command(binary, workdir, model, thinking, timeout, *, read_only=False):
    model_args = ["--model", model] if model else []
    tools = ["--no-tools", "--tools=read,grep,find,ls"] if read_only else ["--approval-mode", "yolo"]
    return executable_command(
        binary, "-p", "--no-session", "--mode", "text", "--cwd", str(workdir), *model_args,
        "--thinking", thinking, "--max-time", str(timeout), *tools,
    )


def gateway_reachable():
    try:
        with socket.create_connection(("127.0.0.1", 3425), timeout=2):
            return True
    except OSError:
        return False


def read_local_models(codex_home, warnings):
    if codex_home is None:
        return []
    path = codex_home / "magpie-models.json"
    cache_key = _file_cache_key(path)
    if cache_key is not None and cache_key in _LOCAL_MODELS_CACHE:
        models, cached_warnings = _LOCAL_MODELS_CACHE[cache_key]
        warnings.extend(cached_warnings)
        return list(models)
    cached_warnings = []
    try:
        document = json.loads(path.read_text(encoding="utf-8"), parse_constant=reject_json_constant)
        entries = document.get("models") if isinstance(document, dict) else document
        if not isinstance(entries, list):
            raise ValueError("本地清单缺少模型数组。")
    except FileNotFoundError:
        cached_warnings.append("未找到本地模型清单 magpie-models.json。")
    except (OSError, ValueError, RecursionError) as exc:
        cached_warnings.append(f"本地模型清单 magpie-models.json 无法读取或格式不合法：{exc}")
    else:
        models = list(dict.fromkeys(
            value for entry in entries if isinstance(entry, dict)
            for key in ("slug", "id") if isinstance(value := entry.get(key), str) and value.strip()
        ))
        if cache_key is not None:
            _LOCAL_MODELS_CACHE[cache_key] = (tuple(models), ())
        return models
    warnings.extend(cached_warnings)
    return []


OMP_YAML_QUOTE_END = {
    '"': re.compile(r'(?:[^"\\]|\\.)*"'),
    "'": re.compile(r"(?:[^']|'')*'(?!')"),
}
OMP_YAML_QUOTED = "(?:" + "|".join(quote + end.pattern for quote, end in OMP_YAML_QUOTE_END.items()) + ")"
OMP_YAML_TOKEN = re.compile(r"""(?<!\S)#|[{}\[\],:'"!&]|[-?](?=[ \t]|$)""")
OMP_YAML_PROPERTY = re.compile(r"[^ \t]*[ \t]+")
OMP_YAML_MAPPING = re.compile(
    rf"({OMP_YAML_QUOTED}" r"""|[^ \t"'#\[\]{}\n][^\n]*?)[ \t]*:(?=$|[ \t])[ \t]*(.*)""",
    re.DOTALL,
)
OMP_YAML_SCALAR = re.compile(rf"({OMP_YAML_QUOTED})(?:[ \t]+#.*)?[ \t]*", re.DOTALL)
OMP_YAML_ITEM = re.compile(r"-(?:[ \t]+|$)")
OMP_YAML_MARKER = re.compile(r"(?:---|\.\.\.)(?:[ \t]+#.*)?[ \t]*")
OMP_YAML_LINE_BREAKS = r"\n(?:[ \t]*\n)*[ \t]*"
OMP_YAML_SINGLE_FOLD = re.compile(rf"[ \t]*{OMP_YAML_LINE_BREAKS}")
OMP_YAML_DOUBLE_FOLD = re.compile(rf"\\{OMP_YAML_LINE_BREAKS}|\\.|[ \t]*{OMP_YAML_LINE_BREAKS}")


def _omp_yaml_lines(document):
    quote, flow_depth = None, 0
    pending = []
    for line in document.split("\n"):
        pending.append(line)
        text = line.lstrip(" \t")
        offset = scalar_start = quoted_end = 0
        while True:
            if quote is not None:
                end = OMP_YAML_QUOTE_END[quote].match(text, offset)
                if end is None:
                    break
                quote = None
                offset = quoted_end = end.end()
            match = OMP_YAML_TOKEN.search(text, offset)
            if match is None or match[0] == "#":
                break
            token = match[0]
            offset = match.end()
            at_start = match.start() == scalar_start
            if token in ("'", '"'):
                # Quotes inside plain scalars are literal, as in d'Artagnan.
                if at_start:
                    quote = token
                continue
            if token in "!&" and at_start:
                if property_token := OMP_YAML_PROPERTY.match(text, offset):
                    offset = scalar_start = property_token.end()
                continue
            if token == ":":
                if offset < len(text) and text[offset] not in " \t":
                    if not flow_depth or (match.start() != quoted_end and text[offset] not in "[]{},"):
                        continue
            elif token in "[{" and at_start:
                flow_depth += 1
            elif token in "]}" and flow_depth:
                flow_depth -= 1
            elif not ((token == "," and flow_depth) or (token in "-?" and at_start)):
                continue
            while offset < len(text) and text[offset] in " \t":
                offset += 1
            scalar_start = offset
        if quote is None and not flow_depth:
            yield "\n".join(pending)
            pending.clear()
    if quote is not None:
        raise ValueError("Unclosed quoted scalar")
    if flow_depth:
        raise ValueError("Unclosed flow collection")


def _fold_omp_yaml_scalar(quoted):
    double_quoted = quoted.startswith('"')
    pattern = OMP_YAML_DOUBLE_FOLD if double_quoted else OMP_YAML_SINGLE_FOLD

    def fold(match):
        text = match[0]
        breaks = text.count("\n")
        if not breaks:
            return text  # Preserve double-quoted escape sequences for JSON decoding.
        if breaks > 1:
            return (r"\n" if double_quoted else "\n") * (breaks - 1)
        return "" if text.startswith("\\") else " "

    return pattern.sub(fold, quoted)


def _omp_yaml_value(text):
    if text.startswith(("'", '"')):
        match = OMP_YAML_SCALAR.fullmatch(text)
        if not match:
            raise ValueError("Invalid quoted scalar")
        quoted = match[1]
        if "\n" in quoted:
            quoted = _fold_omp_yaml_scalar(quoted)
        return quoted[1:-1].replace("''", "'") if quoted.startswith("'") else json.loads(quoted)
    return re.split(r"(?<!\S)#", text, maxsplit=1)[0].rstrip()


def _omp_yaml_mapping(text):
    match = OMP_YAML_MAPPING.fullmatch(text)
    if not match:
        raise ValueError("Expected a mapping")
    return _omp_yaml_value(match[1]), match[2]


def _omp_yaml_block(value, empty):
    if not value or value.startswith("#"):
        return True
    if not value.startswith(("'", '"')) and _omp_yaml_value(value) == empty:
        return False
    raise ValueError("Expected an indented block")


def _omp_model_ids(document):
    models = {}
    root_key = None
    in_providers = in_provider = in_models = False
    provider_indent = setting_indent = item_indent = field_indent = None
    setting_key = None
    for line in _omp_yaml_lines(document):
        text = line.lstrip(" ")
        if not text.strip() or text.lstrip("\t").startswith("#"):
            continue
        indent = len(line) - len(text)
        if text.startswith("\t"):
            raise ValueError("Invalid indentation")
        item = OMP_YAML_ITEM.match(text)
        if indent == 0:
            if OMP_YAML_MARKER.fullmatch(text):
                root_key, in_providers = None, False
                continue
            if item and root_key not in (None, "providers"):
                continue  # An indentless list under an unrelated root key.
            root_key, value = _omp_yaml_mapping(text)
            in_providers = root_key == "providers" and _omp_yaml_block(value, "{}")
            provider_indent = None
            continue
        if not in_providers:
            if root_key in (None, "providers"):
                raise ValueError("Unexpected content outside providers")
            continue

        if provider_indent is None:
            provider_indent = indent
        if indent == provider_indent:
            _, value = _omp_yaml_mapping(text)
            in_provider = _omp_yaml_block(value, "{}")
            setting_indent, in_models = None, False
            continue
        if indent < provider_indent or not in_provider:
            raise ValueError("Invalid provider indentation")

        if setting_indent is None:
            if item:
                raise ValueError("Expected provider settings")
            setting_indent = indent
        if indent == setting_indent and not item:
            setting_key, value = _omp_yaml_mapping(text)
            in_models = setting_key == "models" and _omp_yaml_block(value, "[]")
            item_indent = field_indent = None
            continue
        if indent < setting_indent:
            raise ValueError("Invalid provider setting indentation")
        if not in_models:
            if setting_key == "models":
                raise ValueError("Unexpected content after an empty models list")
            continue

        if item_indent is None or indent == item_indent:
            if not item:
                raise ValueError("Expected a model list item")
            item_indent = indent
            text = text[item.end():]
            if not text or text.startswith("#"):
                field_indent = None
                continue
            field_indent = indent + item.end()
        else:
            if field_indent is None:
                field_indent = indent
            if indent > field_indent or (indent == field_indent and item):
                continue  # A nested model setting, possibly an indentless sequence.
            if indent < field_indent:
                raise ValueError("Invalid model field indentation")

        key, value = _omp_yaml_mapping(text)
        if key == "id":
            quoted = value.startswith(("'", '"'))
            model = _omp_yaml_value(value)
            if not model.strip() or (not quoted and (model[0] in "[{!&*|>" or re.search(r":(?:[ \t]|$)", model))):
                raise ValueError("Invalid model ID")
            models[model] = None
    return list(models)


def read_omp_models(warnings):
    try:
        if agent_dir := os.environ.get("OMP_AGENT_DIR"):
            path = Path(agent_dir).expanduser() / "models.yml"
        else:
            home = os.environ.get("OMP_HOME")
            path = (Path(home).expanduser() if home else Path.home() / ".omp") / "agent/models.yml"
        cache_key = _file_cache_key(path)
        if cache_key is not None and cache_key in _OMP_MODELS_CACHE:
            return list(_OMP_MODELS_CACHE[cache_key])
        models = _omp_model_ids(path.read_text(encoding="utf-8-sig"))
        if cache_key is not None:
            _OMP_MODELS_CACHE[cache_key] = tuple(models)
        return models
    except FileNotFoundError:
        return []
    except (OSError, ValueError, RuntimeError):
        # YAML lines and exception details can contain provider credentials.
        warnings.append("OMP 本地模型清单 models.yml 无法读取或格式不合法。")
        return []


def routing_tool(name, arguments, cli_data_dir):
    warnings = []
    synced_codex_config = False
    if name == "codex_save_routing":
        if not isinstance(arguments, dict):
            raise ValueError("保存路由的参数必须是对象。")
        unknown = arguments.keys() - TOOL_SCHEMAS[name]["properties"].keys()
        if unknown:
            raise ValueError(f"保存路由时收到未知字段：{', '.join(sorted(unknown))}。")
        path = routing_path(cli_data_dir, warnings)
        requested_handoff = arguments.get("handoff")
        inherits_handoff_fields = isinstance(requested_handoff, dict) and not HANDOFF_DEFAULTS.keys() <= requested_handoff.keys()
        requires_existing = not ROUTING_OPTIONAL_FIELDS.issubset(arguments) or inherits_handoff_fields
        try:
            existing = load_routing(path, warnings, require_readable=requires_existing)
        except OSError as exc:
            return tool_result({
                "error": f"无法保存 routing.json，读取现有配置失败，无法继承未提交的字段：{exc}",
                "warnings": warnings,
            }, True)
        options = {key: arguments.get(key, existing[key]) for key in ROUTING_OPTIONAL_FIELDS}
        if isinstance(options["handoff"], dict):
            options["handoff"] = {**existing["handoff"], **options["handoff"]}
        routing = validate_routing(arguments.get("stages"), **options)
        if path is None:
            return tool_result({"error": "无法确定配置文件的保存位置。", "warnings": warnings}, True)
        runtime = routing["codex_runtime"]
        executors = {route["executor"] for route in routing["stages"].values()}
        if runtime != "auto" and "codex" in executors:
            save_diag = []
            if resolve_selected_runtime_binary(runtime, routing["codex_custom_path"], save_diag) is None:
                return tool_result({
                    "error": f"所选的 Codex 执行端（{runtime}）不可用，无法保存配置。{'；'.join(save_diag)}",
                    "warnings": warnings,
                }, True)
        omp_path = routing["omp_custom_path"]
        omp_path_changed = "omp_custom_path" in arguments and omp_path != existing["omp_custom_path"]
        if "omp" in executors or (omp_path and omp_path_changed):
            save_diag = []
            binary, source = resolve_omp(save_diag, omp_path)
            if binary is None or (omp_path and source != "custom"):
                details = "；".join(save_diag)
                return tool_result({
                    "error": f"所选的 OMP 执行端不可用，无法保存配置。{details}",
                    "warnings": warnings,
                }, True)
        prepared_toml = None
        if routing["sync_codex_config"]:
            try:
                prepared_toml = _prepare_codex_toml(get_codex_home(warnings), routing)
            except ValueError as exc:
                return tool_result({
                    "error": f"{exc}，已取消保存并保留原 routing.json 与 config.toml。",
                    "warnings": warnings,
                }, True)
        if prepared_toml is not None:
            try:
                _write_codex_toml(*prepared_toml)
            except (OSError, ValueError) as exc:
                return tool_result({
                    "error": f"无法同步写入 config.toml，已取消保存 routing.json：{exc}",
                    "warnings": warnings,
                }, True)
            synced_codex_config = True
        try:
            write_routing(path, routing)
        except (OSError, ValueError) as exc:
            error = f"无法保存 routing.json：{exc}"
            if prepared_toml is not None:
                config_path, original_toml_bytes, new_toml_bytes = prepared_toml
                if new_toml_bytes is not None:
                    try:
                        _write_codex_toml(config_path, new_toml_bytes, original_toml_bytes)
                    except (OSError, ValueError) as rollback_exc:
                        error += f"。恢复原 config.toml 失败：{rollback_exc}"
                    else:
                        error += "。已恢复原 config.toml。"
            return tool_result({"error": error, "warnings": warnings}, True)
    else:
        path = routing_path(cli_data_dir, warnings)
        routing = load_routing(path, warnings)
    codex_home = get_codex_home(warnings)
    local_models = read_local_models(codex_home, warnings)
    codex_runtimes = detect_codex_runtimes(warnings, routing["codex_runtime"], routing["codex_custom_path"])
    payload = {
        "routing": routing,
        "implement_tier_info": resolve_implement_tier(routing),
        "local_models": local_models,
        "codex_runtimes": codex_runtimes,
        "omp_runtime": detect_omp_runtime(warnings, routing["omp_custom_path"]),
        "omp_models": read_omp_models(warnings),
        "synced_codex_config": synced_codex_config,
        "config_path": str(path) if path is not None else None,
        "warnings": warnings,
    }
    if name == "codex_get_routing" and arguments.get("compact") is True:
        compact_stages = {
            stage: "agy" if route["executor"] == "agy" else f'{route["executor"]}:{route["model"]}'
            for stage, route in routing["stages"].items()
        }
        summary = {
            "stages": compact_stages,
            "implement_tier": payload["implement_tier_info"]["effective"],
            "handoff": {
                "enabled": routing["handoff"]["enabled"],
                "threshold_percent": routing["handoff"]["threshold_percent"],
            },
            "warnings": [warning for warning in warnings if "routing.json" in warning],
        }
        return tool_result(
            payload,
            text_override=json.dumps(summary, ensure_ascii=False, separators=(",", ":")),
        )
    return tool_result(payload)


def read_panel():
    override = os.environ.get("CODEX_DISPATCH_UI_HTML")
    path = Path(override) if override is not None else Path(__file__).resolve().parent / "ui" / "routing_panel.html"
    if not stat.S_ISREG(path.stat().st_mode):
        raise ValueError("模型调度面板资源不是普通文件。")
    with path.open("rb") as source:
        content = source.read(PANEL_SIZE_LIMIT)
    if not content or len(content) >= PANEL_SIZE_LIMIT:
        raise ValueError("模型调度面板文件为空或达到大小上限。")
    return {"contents": [{**PANEL_MEDIA, "text": content.decode("utf-8")}]}


class JobBasicLimits(ctypes.Structure):
    _fields_ = [
        ("PerProcessUserTimeLimit", ctypes.c_longlong),
        ("PerJobUserTimeLimit", ctypes.c_longlong),
        ("LimitFlags", wintypes.DWORD),
        ("MinimumWorkingSetSize", ctypes.c_size_t),
        ("MaximumWorkingSetSize", ctypes.c_size_t),
        ("ActiveProcessLimit", wintypes.DWORD),
        ("Affinity", ctypes.c_size_t),
        ("PriorityClass", wintypes.DWORD),
        ("SchedulingClass", wintypes.DWORD),
    ]


class JobExtendedLimits(ctypes.Structure):
    _fields_ = [
        ("BasicLimitInformation", JobBasicLimits),
        ("IoInfo", ctypes.c_ulonglong * 6),
        ("ProcessMemoryLimit", ctypes.c_size_t),
        ("JobMemoryLimit", ctypes.c_size_t),
        ("PeakProcessMemoryUsed", ctypes.c_size_t),
        ("PeakJobMemoryUsed", ctypes.c_size_t),
    ]


def bind_windows_function(library, name, restype, *argtypes):
    function = getattr(library, name)
    function.restype = restype
    function.argtypes = argtypes
    return function


def windows_system_executable(filename):
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    get_directory = bind_windows_function(
        kernel, "GetSystemDirectoryW", wintypes.UINT, wintypes.LPWSTR, wintypes.UINT,
    )
    buffer = ctypes.create_unicode_buffer(32768)
    if 0 < get_directory(buffer, len(buffer)) < len(buffer):
        if candidate := existing_file(Path(buffer.value) / filename):
            return candidate
    for name in ("SystemRoot", "WINDIR"):
        if root := os.environ.get(name):
            if candidate := existing_file(Path(root) / "System32" / filename):
                return candidate
    return None


@cache
def windows_directory_functions():
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    handle, dword = wintypes.HANDLE, wintypes.DWORD
    open_directory = bind_windows_function(
        kernel, "CreateFileW", handle, wintypes.LPCWSTR, dword, dword, ctypes.c_void_p, dword, dword, handle,
    )
    query = bind_windows_function(
        kernel, "GetFileInformationByHandleEx", wintypes.BOOL, handle, ctypes.c_int, ctypes.c_void_p, dword,
    )
    close = bind_windows_function(kernel, "CloseHandle", wintypes.BOOL, handle)
    return open_directory, query, close


def windows_case_insensitive(directory):
    file_read_attributes = 0x0080
    share_read_write_delete = 0x0007
    open_existing = 3
    file_flag_backup_semantics = 0x02000000
    file_case_sensitive_info = 23
    open_directory, query, close = windows_directory_functions()
    handle = open_directory(str(directory), file_read_attributes, share_read_write_delete, None,
                            open_existing, file_flag_backup_semantics, None)
    if handle == ctypes.c_void_p(-1).value:
        return False
    try:
        flags = wintypes.ULONG()
        return bool(query(handle, file_case_sensitive_info, ctypes.byref(flags), ctypes.sizeof(flags))) and flags.value == 0
    finally:
        close(handle)


class WindowsFileInformation(ctypes.Structure):
    _fields_ = [
        ("attributes", wintypes.DWORD),
        ("creation_time", wintypes.FILETIME),
        ("access_time", wintypes.FILETIME),
        ("write_time", wintypes.FILETIME),
        ("volume_serial", wintypes.DWORD),
        ("size_high", wintypes.DWORD),
        ("size_low", wintypes.DWORD),
        ("links", wintypes.DWORD),
        ("index_high", wintypes.DWORD),
        ("index_low", wintypes.DWORD),
    ]


def windows_workdir_identity(workdir):
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    get_info = bind_windows_function(
        kernel, "GetFileInformationByHandle", wintypes.BOOL,
        wintypes.HANDLE, ctypes.POINTER(WindowsFileInformation),
    )
    open_directory, _, close = windows_directory_functions()
    file_read_attributes = 0x0080
    share_read_write_delete = 0x0007
    open_existing = 3
    file_flag_backup_semantics = 0x02000000
    file_flag_open_reparse_point = 0x00200000
    handle = open_directory(str(workdir), file_read_attributes, share_read_write_delete, None,
                            open_existing, file_flag_backup_semantics | file_flag_open_reparse_point, None)
    if handle == ctypes.c_void_p(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        info = WindowsFileInformation()
        if not get_info(handle, ctypes.byref(info)):
            raise ctypes.WinError(ctypes.get_last_error())
    finally:
        close(handle)
    if not info.attributes & stat.FILE_ATTRIBUTE_DIRECTORY or info.attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        raise OSError(f"Workdir root was replaced or is not a plain directory: {workdir}")
    inode = (info.index_high << 32) | info.index_low
    if not inode:
        raise OSError(f"Could not determine workdir root identity: {workdir}")
    return info.volume_serial, inode


class JobBasicAccounting(ctypes.Structure):
    _fields_ = [
        ("user_and_kernel_times", ctypes.c_longlong * 4),
        ("total_page_faults", wintypes.DWORD),
        ("total_processes", wintypes.DWORD),
        ("active_processes", wintypes.DWORD),
        ("total_terminated_processes", wintypes.DWORD),
    ]


class WindowsJob:
    CREATE_SUSPENDED = 0x00000004
    JOB_OBJECT_BASIC_ACCOUNTING_INFORMATION = 1
    JOB_OBJECT_EXTENDED_LIMIT_INFORMATION = 9
    JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
    PROCESS_TERMINATE = 0x0001
    PROCESS_SET_QUOTA = 0x0100
    PROCESS_SUSPEND_RESUME = 0x0800

    def __init__(self):
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)

        def bind(name, restype, *argtypes):
            return bind_windows_function(kernel, name, restype, *argtypes)

        handle = wintypes.HANDLE
        boolean = wintypes.BOOL
        dword = wintypes.DWORD
        create = bind("CreateJobObjectW", handle, ctypes.c_void_p, wintypes.LPCWSTR)
        configure = bind("SetInformationJobObject", boolean, handle, ctypes.c_int, ctypes.c_void_p, dword)
        self.open_process = bind("OpenProcess", handle, dword, boolean, dword)
        self.assign = bind("AssignProcessToJobObject", boolean, handle, handle)
        self.terminate_job = bind("TerminateJobObject", boolean, handle, wintypes.UINT)
        self.query = bind("QueryInformationJobObject", boolean, handle, ctypes.c_int, ctypes.c_void_p, dword,
                          ctypes.POINTER(dword))
        self.close_handle = bind("CloseHandle", boolean, handle)
        ntdll = ctypes.WinDLL("ntdll")
        self.resume_process = bind_windows_function(ntdll, "NtResumeProcess", ctypes.c_long, handle)
        self.status_to_error = bind_windows_function(ntdll, "RtlNtStatusToDosError", dword, ctypes.c_long)

        self.handle = create(None, None)
        if not self.handle:
            raise ctypes.WinError(ctypes.get_last_error())
        limits = JobExtendedLimits()
        limits.BasicLimitInformation.LimitFlags = self.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if not configure(self.handle, self.JOB_OBJECT_EXTENDED_LIMIT_INFORMATION,
                         ctypes.byref(limits), ctypes.sizeof(limits)):
            error = ctypes.WinError(ctypes.get_last_error())
            self.close()
            raise error

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        self.close()

    def close(self):
        if self.handle:
            self.close_handle(self.handle)
            self.handle = None

    def attach_and_resume(self, pid):
        access = self.PROCESS_TERMINATE | self.PROCESS_SET_QUOTA | self.PROCESS_SUSPEND_RESUME
        process = self.open_process(access, False, pid)
        if not process:
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            if not self.assign(self.handle, process):
                raise ctypes.WinError(ctypes.get_last_error())
            status = self.resume_process(process)
            if status < 0:
                raise ctypes.WinError(self.status_to_error(status))
        finally:
            self.close_handle(process)

    def terminate(self):
        if not self.terminate_job(self.handle, 1):
            error = ctypes.WinError(ctypes.get_last_error())
            self.close()
            raise error

    def wait_until_empty(self, timeout):
        info = JobBasicAccounting()
        deadline = time.monotonic() + timeout
        while True:
            if not self.query(self.handle, self.JOB_OBJECT_BASIC_ACCOUNTING_INFORMATION,
                              ctypes.byref(info), ctypes.sizeof(info), None):
                raise ctypes.WinError(ctypes.get_last_error())
            if not info.active_processes:
                return
            if time.monotonic() >= deadline:
                raise TimeoutError("Windows job still has active processes")
            time.sleep(0.05)


def kill_process_tree(proc, job):
    """Terminate the Windows job tree or only the spawned process group on POSIX."""
    if job is not None and proc.poll() is None:
        if taskkill := windows_system_executable("taskkill.exe"):
            try:
                subprocess.run([str(taskkill), "/F", "/T", "/PID", str(proc.pid)], timeout=3,
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            except (OSError, subprocess.TimeoutExpired) as exc:
                print(f"taskkill failed for PID {proc.pid}: {exc}", file=sys.stderr)
    try:
        if job is not None:
            job.terminate()
        else:
            os.killpg(proc.pid, signal.SIGKILL)
    except ProcessLookupError:
        return
    except OSError as exc:
        print(f"Could not terminate processes for PID {proc.pid}: {exc}", file=sys.stderr)
    finally:
        if proc.poll() is None:
            proc.kill()


def run_command(command, timeout, prompt=b""):
    job_context = WindowsJob if os.name == "nt" else nullcontext
    with tempfile.TemporaryFile() as stdin_file, job_context() as job:
        stdin_file.write(prompt)
        stdin_file.seek(0)
        proc = subprocess.Popen(
            command, stdin=stdin_file, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            start_new_session=job is None, creationflags=job.CREATE_SUSPENDED if job else 0,
        )
        if job is not None:
            try:
                job.attach_and_resume(proc.pid)
            except OSError:
                proc.kill()
                proc.stdout.close()
                proc.stderr.close()
                proc.wait(timeout=3)
                raise
        try:
            stdout, stderr = proc.communicate(timeout=timeout)
            return proc.returncode, stdout, stderr, False
        except subprocess.TimeoutExpired as first_timeout:
            kill_process_tree(proc, job)
            try:
                stdout, stderr = proc.communicate(timeout=3)
            except subprocess.TimeoutExpired as drain_timeout:
                stdout = drain_timeout.output or first_timeout.output or b""
                stderr = drain_timeout.stderr or first_timeout.stderr or b""
            return proc.poll(), stdout, stderr, True


_ORIGINAL_RUN_COMMAND = run_command


def codex_health(cli_data_dir=None):
    binary_error = "Codex binary not found."
    diagnostics = []
    routing = load_routing(routing_path(cli_data_dir, diagnostics), diagnostics)
    try:
        binary = resolve_codex(diagnostics, routing["codex_runtime"], routing["codex_custom_path"])
    except (OSError, ValueError) as exc:
        binary, binary_error = None, str(exc)
    codex_home = get_codex_home(diagnostics)
    config_exists = False
    if codex_home is not None:
        config = codex_home / "config.toml"
        try:
            config_exists = stat.S_ISREG(config.stat().st_mode)
        except FileNotFoundError:
            config_exists = False
        except OSError as exc:
            diagnostics.append(f"{config.name}: {exc}")
        else:
            if not config_exists:
                diagnostics.append(f"{config.name}: not a regular file.")
    routing_summary = {
        stage: {"executor": route["executor"], "model": route["model"]}
        for stage, route in routing["stages"].items()
    }
    local_models = set(read_local_models(codex_home, diagnostics))
    payload = {
        "codex_bin": str(binary) if binary else None,
        "codex_runtime": routing["codex_runtime"],
        "codex_runtimes": detect_codex_runtimes(diagnostics, routing["codex_runtime"], routing["codex_custom_path"]),
        "omp_runtime": detect_omp_runtime(diagnostics, routing["omp_custom_path"]),
        "omp_models": read_omp_models(diagnostics),
        "sync_codex_config": routing["sync_codex_config"],
        "version": None,
        "config_exists": config_exists,
        "gateway_reachable": gateway_reachable(),
        "models": {route["model"]: route["model"] in local_models
                   for route in routing_summary.values() if route["executor"] == "codex"},
        "routing_summary": routing_summary,
        "diagnostics": diagnostics,
    }
    if binary is None:
        payload["error"] = binary_error
    else:
        try:
            returncode, stdout, stderr, timed_out = run_command(executable_command(binary, "--version"), 10)
        except OSError as exc:
            payload["version_error"] = str(exc)
        else:
            if timed_out:
                payload["version_error"] = "Codex version check timed out after 10 seconds."
            elif returncode:
                payload["version_error"] = stderr.decode("utf-8", errors="replace").strip() or f"Exit {returncode}"
            else:
                payload["version"] = stdout.decode("utf-8", errors="replace").strip()
    return tool_result(payload, binary is None)


def normalize_owned(workdir, paths):
    if not isinstance(paths, list):
        raise ValueError("files_owned must be an array of relative path strings.")
    owned = set()
    for value in paths:
        if not isinstance(value, str) or not value.strip():
            raise ValueError("files_owned entries must be non-empty relative paths.")
        path = value.replace("\\", "/")
        if path.startswith("/") or PureWindowsPath(path).drive:
            raise ValueError(f"files_owned path must be relative: {value!r}")
        segments = path.split("/")
        if ".." in segments:
            raise ValueError(f"files_owned path must not contain '..': {value!r}")
        parts = [part for part in segments if part not in ("", ".")]
        if not parts or any(PureWindowsPath(part).drive for part in parts):
            raise ValueError(f"files_owned path must name a relative file or directory: {value!r}")
        normalized = "/".join(parts)
        if not (workdir / normalized).resolve().is_relative_to(workdir):
            raise ValueError(f"files_owned path escapes workdir: {value!r}")
        owned.add(tuple(parts))
    return owned


def is_owned(path, owned, case_insensitive):
    parts = tuple(path.split("/"))
    for allowed in owned:
        prefix = parts[:len(allowed)]
        if prefix == allowed:
            return True
        if len(prefix) == len(allowed) and all(
            actual == expected or (
                prefix[:index] in case_insensitive and os.path.normcase(actual) == os.path.normcase(expected)
            )
            for index, (actual, expected) in enumerate(zip(prefix, allowed))
        ):
            return True
    return False


def snapshot(workdir, case_insensitive=None, *, strict=False, include_ignored=False):
    files = {}
    directories = [workdir]
    while directories:
        directory = directories.pop()
        insensitive = os.name == "nt" and windows_case_insensitive(directory)
        if insensitive and case_insensitive is not None:
            case_insensitive.add(directory.relative_to(workdir).parts)
        for path in directory.iterdir():
            info = path.lstat()
            relative = path.relative_to(workdir).as_posix()
            junction = getattr(info, "st_reparse_tag", 0) == getattr(stat, "IO_REPARSE_TAG_MOUNT_POINT", -1)
            if stat.S_ISLNK(info.st_mode) or junction:
                files[relative] = ("link", hashlib.sha256(os.fsencode(path.readlink())).hexdigest())
            elif stat.S_ISDIR(info.st_mode):
                if strict or include_ignored or (path.name.casefold() if insensitive else path.name) not in IGNORED_NAMES:
                    files[relative] = ("directory", stat.S_IMODE(info.st_mode))
                    directories.append(path)
            elif stat.S_ISREG(info.st_mode):
                digest = hashlib.sha256()
                with path.open("rb") as source:
                    for chunk in iter(lambda: source.read(65536), b""):
                        digest.update(chunk)
                if os.name == "nt":
                    permissions = bool(info.st_file_attributes & stat.FILE_ATTRIBUTE_READONLY)
                else:
                    permissions = stat.S_IMODE(info.st_mode)
                files[relative] = ("file", digest.hexdigest(), permissions)
            else:
                files[relative] = ("special", info.st_mode)
    return files


def workdir_identity(workdir):
    info = workdir.lstat()
    reparse_point = getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    if not stat.S_ISDIR(info.st_mode) or reparse_point:
        raise OSError(f"Workdir root was replaced or is not a plain directory: {workdir}")
    if info.st_ino:
        return info.st_dev, info.st_ino
    if os.name == "nt":
        return windows_workdir_identity(workdir)
    raise OSError(f"Could not determine workdir root identity: {workdir}")


def post_snapshot(workdir, case_insensitive, expected_identity, *, strict=False, include_ignored=False):
    def check_identity():
        if workdir_identity(workdir) != expected_identity:
            raise OSError(f"Workdir root was replaced: {workdir}")

    try:
        check_identity()
    except FileNotFoundError:
        return {}, True
    try:
        return snapshot(workdir, case_insensitive, strict=strict, include_ignored=include_ignored), False
    except FileNotFoundError:
        try:
            check_identity()
        except FileNotFoundError:
            return {}, True
        raise


def resolve_workdir(value):
    if not isinstance(value, str) or not value.strip() or not Path(value).is_dir():
        raise ValueError("workdir must be an existing directory path.")
    return Path(value).resolve(strict=True)


def execute_tool(name, arguments, cli_data_dir=None):
    stage, brief_key, directive = EXECUTION_STAGES[name]
    read_only = directive is not None
    diagnostics = []
    full_routing = load_routing(routing_path(cli_data_dir, diagnostics), diagnostics)
    route = full_routing["stages"][stage]
    executor = route["executor"]
    if executor == "agy":
        return tool_result({
            "error": "当前环节已配置为留在 Antigravity 由 Gemini 直接执行；如需改由 Codex 执行，请在模型调度面板切换。",
            "stage": stage, "executor": "agy",
        }, True)
    selected = validate_stage(stage, {**route, **{key: arguments[key] for key in ROUTE_OPTIONS if key in arguments}})
    properties = TOOL_SCHEMAS[name]["properties"]
    workdir = resolve_workdir(arguments.get("workdir"))
    brief = arguments.get(brief_key)
    if not isinstance(brief, str) or not brief.strip():
        raise ValueError(f"{brief_key} must be a non-empty string.")
    sandbox_spec = properties["sandbox"]
    sandbox = arguments.get("sandbox", sandbox_spec["default"])
    if sandbox not in sandbox_spec["enum"]:
        raise ValueError(f"Invalid sandbox; expected one of {', '.join(sandbox_spec['enum'])}.")
    timeout = selected["timeout_sec"]
    owned = normalize_owned(workdir, arguments.get("files_owned", []))
    is_omp = executor == "omp"
    runtime_name = "OMP" if is_omp else "Codex"
    if is_omp:
        binary, _ = resolve_omp(diagnostics, full_routing["omp_custom_path"])
    else:
        binary = resolve_codex(diagnostics, full_routing["codex_runtime"], full_routing["codex_custom_path"])
    if binary is None:
        return tool_result({
            "error": f"{runtime_name} binary not found.", "executor": executor, "diagnostics": diagnostics,
        }, True)

    model = selected["model"]
    prompt_prefix = directive
    if stage == "implement":
        tier_routing = {
            **full_routing,
            "stages": {**full_routing["stages"], "implement": {**route, "model": model}},
        }
        if resolve_implement_tier(tier_routing)["effective"] == "weak":
            prompt_prefix = WEAK_IMPLEMENT_DIRECTIVE
    prompt = f"{prompt_prefix}\n\n{brief}" if prompt_prefix else brief
    prompt_bytes = prompt.encode("utf-8")
    before_case, after_case = set(), set()
    check_windows_case = os.name == "nt" and bool(owned)
    auditing = is_omp or read_only or bool(owned)
    strict_snapshot = stage == "plan" or (is_omp and read_only)
    run_error = None
    audit_error = None
    output_errors = []
    last_message = ""
    last_msg_path = None
    workdir_missing = False
    workdir_fd = os.open(workdir, os.O_RDONLY | os.O_DIRECTORY) if auditing and os.name != "nt" else None
    try:
        before_identity = workdir_identity(workdir) if auditing else None
        if workdir_fd is not None:
            info = os.fstat(workdir_fd)
            if before_identity != (info.st_dev, info.st_ino):
                raise OSError(f"Workdir root was replaced: {workdir}")
        before = snapshot(
            workdir, before_case if check_windows_case else None, strict=strict_snapshot, include_ignored=is_omp,
        ) if auditing else None
        try:
            effort = selected["reasoning_effort"]
            if is_omp:
                command = omp_command(binary, workdir, model, effort, timeout,
                                      read_only=stage == "plan" or sandbox == "read-only")
            else:
                with tempfile.NamedTemporaryFile(prefix="codex-bridge-", suffix=".txt", delete=False) as output:
                    last_msg_path = Path(output.name)
                web_search = "live" if selected["enable_web_search"] else "disabled"
                command = executable_command(
                    binary, "exec", "-m", model, "--skip-git-repo-check", "--ephemeral", "--color", "never",
                    "-C", str(workdir), "-s", sandbox, "-c", f'model_reasoning_effort="{effort}"',
                    "-c", f'web_search="{web_search}"', "-o", str(last_msg_path), "-",
                )
            started = time.monotonic()
            returncode, stdout, stderr, timed_out = run_command(command, timeout, prompt_bytes)
            duration = round(time.monotonic() - started, 3)
            if is_omp:
                last_message = stdout.decode("utf-8", errors="replace")
        except OSError as exc:
            run_error = str(exc)
        finally:
            if last_msg_path is not None:
                try:
                    last_message = last_msg_path.read_text(encoding="utf-8", errors="replace")
                except OSError as exc:
                    output_errors.append(f"Could not read Codex output file: {exc}")
                try:
                    last_msg_path.unlink(missing_ok=True)
                except OSError as exc:
                    output_errors.append(f"Could not clean up Codex output file: {exc}")
            if before is not None:
                try:
                    after, workdir_missing = post_snapshot(
                        workdir, after_case if check_windows_case else None, before_identity,
                        strict=strict_snapshot, include_ignored=is_omp,
                    )
                except OSError as exc:
                    audit_error = f"Workspace audit incomplete: could not scan workdir after execution: {exc}"
    finally:
        if workdir_fd is not None:
            os.close(workdir_fd)

    payload = {"executor": executor}
    if output_errors:
        diagnostics.extend(output_errors)
        payload["output_error"] = "; ".join(output_errors)
    if run_error is not None:
        payload["error"] = run_error
        failed = True
    else:
        payload.update({
            "last_message": last_message,
            "returncode": returncode,
            "stderr_tail": stderr.decode("utf-8", errors="replace")[-4000:],
            "duration_sec": duration,
            "model": model,
            "sandbox": sandbox,
            "timed_out": timed_out,
        })
        if timed_out:
            payload["error"] = f"{runtime_name} timed out after {timeout}s."
        if returncode not in (None, 0):
            diagnostics.append(
                "OMP 执行失败。" if is_omp else
                "Codex 执行失败；若所选模型已下线，请在模型调度面板更换模型或切回 AGY 直接执行。"
            )
        failed = timed_out or returncode != 0
    if diagnostics or run_error is not None:
        payload["diagnostics"] = diagnostics
    if audit_error is not None:
        payload["audit_error"] = audit_error
        payload.setdefault("error", audit_error)
        return tool_result(payload, True)
    if workdir_missing:
        payload.setdefault("error", f"Workdir disappeared during {runtime_name} execution.")
    if output_errors:
        payload.setdefault("error", payload["output_error"])
    changed = []
    violations = []
    if before is not None:
        changes = {path for path in before.keys() | after.keys() if before.get(path) != after.get(path)}
        if not strict_snapshot:
            # Added or removed directories with changed children are represented by their children.
            parents = {path.rpartition("/")[0] for path in changes}
            changes.difference_update(
                path for path in parents & (before.keys() ^ after.keys())
                if (before.get(path) or after[path])[0] == "directory"
            )
        changed = sorted(changes)
        if read_only:
            violations = changed
        elif owned:
            violations = [
                path for path in changed
                if (path in before and not is_owned(path, owned, before_case))
                or (path in after and not is_owned(path, owned, after_case))
            ]
    if read_only:
        payload["unexpected_mutations"] = violations
    else:
        payload.update(changed_files=changed, boundary_violations=violations)
    return tool_result(payload, failed or workdir_missing or bool(violations or output_errors))


def _contained_handoff_path(workdir, candidate):
    parent = candidate.parent.resolve()
    resolved = candidate.resolve()
    root = workdir.parts
    # Windows paths can compare equal across differently cased, distinct directories.
    if (parent.parts[:len(root)] != root or resolved.parts[:len(root)] != root
            or len(resolved.parts) <= len(root)):
        raise ValueError("handoff_file 路径必须位于工作目录内。")
    return parent / candidate.name


@contextmanager
def _pin_handoff_parent(workdir, parent, root_identity):
    windows = os.name == "nt"
    if windows:
        open_directory, _, close = windows_directory_functions()
        file_list_directory = 0x0001
        share_read_write = 0x0003  # Deny renames and deletes while each directory is open.
        open_existing = 3
        file_flag_backup_semantics = 0x02000000
        file_flag_open_reparse_point = 0x00200000
    else:
        directory_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    directory, dir_fd = workdir, None
    with ExitStack() as handles:
        for part in ("", *parent.parts[len(workdir.parts):]):
            if part:
                directory /= part
                try:
                    os.mkdir(directory if windows else part, dir_fd=dir_fd)
                except FileExistsError:
                    pass
            if windows:
                handle = open_directory(
                    str(directory), file_list_directory, share_read_write, None, open_existing,
                    file_flag_backup_semantics | file_flag_open_reparse_point, None,
                )
                if handle == ctypes.c_void_p(-1).value:
                    raise ctypes.WinError(ctypes.get_last_error())
                handles.callback(close, handle)
                identity = workdir_identity(directory)
            else:
                dir_fd = os.open(part or directory, directory_flags, dir_fd=dir_fd)
                handles.callback(os.close, dir_fd)
                info = os.fstat(dir_fd)
                identity = info.st_dev, info.st_ino
            if not part and identity != root_identity:
                raise OSError("handoff_file 的工作目录在写入期间发生了变化。")
        yield dir_fd, identity


def write_handoff(workdir, relative, content, overwrite):
    if not isinstance(relative, str) or not relative.strip():
        raise ValueError("handoff_file 必须是非空的相对文件路径。")
    path = relative.replace("\\", "/")
    segments = path.split("/")
    parts = [part for part in segments if part not in ("", ".")]
    if (path.startswith("/") or "\x00" in path or ".." in segments or segments[-1] in ("", ".")
            or any(PureWindowsPath(part).drive for part in parts)):
        raise ValueError("handoff_file 必须是工作目录内不含盘符或 '..' 的相对文件路径。")
    if os.name == "nt":
        is_reserved = getattr(os.path, "isreserved", None)
        if any(is_reserved(part) if is_reserved else (
            ":" in part or part.endswith((" ", ".")) or PureWindowsPath(part).is_reserved()
        ) for part in parts):
            raise ValueError("handoff_file 包含 Windows 保留文件名或路径组件。")

    root_identity = workdir_identity(workdir)
    target = _contained_handoff_path(workdir, workdir.joinpath(*parts))
    parent = target.parent
    try:
        initial_parent_identity = workdir_identity(parent)
    except FileNotFoundError:
        initial_parent_identity = None
    parent_changed = "handoff_file 的父目录在写入期间发生了变化。"
    with _pin_handoff_parent(workdir, parent, root_identity) as (dir_fd, parent_identity):
        if initial_parent_identity is not None and initial_parent_identity != parent_identity:
            raise OSError(parent_changed)
        filename = target.name if dir_fd is not None else target

        def check_parent():
            try:
                # The original resolved parent was already checked against workdir.
                unchanged = (parent.resolve(strict=True).parts == parent.parts
                             and workdir_identity(workdir) == root_identity
                             and workdir_identity(parent) == parent_identity)
            except OSError as exc:
                raise OSError(parent_changed) from exc
            if not unchanged:
                raise OSError(parent_changed)

        def check_target():
            try:
                info = target.lstat() if dir_fd is None else os.stat(filename, dir_fd=dir_fd, follow_symlinks=False)
            except FileNotFoundError:
                return
            if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                raise ValueError("handoff_file 不能覆盖符号链接或目录联接。")
            if not stat.S_ISREG(info.st_mode):
                raise ValueError("handoff_file 只能覆盖普通文件。")

        check_parent()
        staged = filename
        if overwrite:
            check_target()
            temporary_name = f".handoff-{uuid4().hex}.tmp"
            staged = temporary_name if dir_fd is not None else target.with_name(temporary_name)
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
        try:
            fd = os.open(staged, flags, 0o600, dir_fd=dir_fd)
        except OSError as exc:
            if not overwrite and (isinstance(exc, FileExistsError)
                                  or (dir_fd is None and isinstance(exc, PermissionError) and target.is_dir())):
                raise FileExistsError("handoff_file 已存在。要替换此交接包，请显式指定 overwrite=True。") from exc
            raise
        cleanup = True
        try:
            with os.fdopen(fd, "wb") as output:
                check_parent()
                output.write(content)
            if overwrite:
                check_target()
            check_parent()
            if overwrite:
                os.replace(staged, filename, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
            cleanup = False
            if overwrite:
                check_parent()
        finally:
            if cleanup:
                try:
                    os.unlink(staged, dir_fd=dir_fd)
                except FileNotFoundError:
                    pass
    return target


def handoff_command_line(command, target):
    if os.name != "nt":
        return f"{shlex.join(command)} < {shlex.quote(str(target))}"

    def quote(value):
        return "'" + value.replace("'", "''") + "'"

    return (
        f"Start-Process -FilePath {quote(command[0])} -ArgumentList {quote(subprocess.list2cmdline(command[1:]))} "
        f"-RedirectStandardInput {quote(str(target))} -NoNewWindow -Wait"
    )


def handoff_tool(arguments, cli_data_dir=None):
    workdir = resolve_workdir(arguments.get("workdir"))
    goal = arguments.get("task_goal")
    summary = arguments.get("completed_summary")
    remaining = arguments.get("remaining_tasks")
    key_files = arguments.get("key_files", [])
    constraints = arguments.get("constraints", "")
    overwrite = arguments.get("overwrite", False)
    execute_now = arguments.get("execute_now", False)
    for key, value in (("task_goal", goal), ("completed_summary", summary)):
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"{key} 必须是非空字符串。")
    if not isinstance(remaining, list) or not remaining or any(
        not isinstance(task, str) or not task.strip() for task in remaining
    ):
        raise ValueError("remaining_tasks 必须是由非空字符串组成的非空数组。")
    if not isinstance(key_files, list) or any(not isinstance(path, str) for path in key_files):
        raise ValueError("key_files 必须是字符串数组。")
    if not isinstance(constraints, str):
        raise ValueError("constraints 必须是字符串。")
    if type(overwrite) is not bool or type(execute_now) is not bool:
        raise ValueError("overwrite 和 execute_now 必须是布尔值。")

    diagnostics = []
    routing = load_routing(routing_path(cli_data_dir, diagnostics), diagnostics)
    handoff = routing["handoff"]
    overrides = validate_handoff_options({key: arguments.get(key, handoff[key]) for key in HANDOFF_OPTIONS})
    implement = routing["stages"]["implement"]
    model = overrides["model"] or handoff["model"]
    if not model and implement["executor"] == "omp":
        model = implement["model"]

    sections = [
        "# OMP 任务交接", "请依据以下交接信息，在当前工作目录接续剩余任务。",
        f"## 任务目标\n\n{goal.strip()}",
        f"## 已完成的工作\n\n{summary.strip()}",
        "## 剩余任务\n\n" + "\n".join(f"- {task.strip()}" for task in remaining),
    ]
    if key_files:
        sections.append("## 关键文件\n\n" + "\n".join(f"- {path}" for path in key_files))
    if constraints.strip():
        sections.append(f"## 约束\n\n{constraints.strip()}")
    content = ("\n\n".join(sections) + "\n").encode("utf-8")
    target = write_handoff(workdir, arguments.get("handoff_file", HANDOFF_FILE), content, overwrite)

    binary, _ = resolve_omp(diagnostics, routing["omp_custom_path"])
    timeout = overrides["timeout_sec"]
    command = omp_command(binary or Path("omp"), workdir, model, overrides["thinking"], timeout)
    payload = {
        "executor": "omp", "handoff_file": str(target), "command": command, "stdin_file": str(target),
        "command_line": handoff_command_line(command, target), "executed": False, "model": model or None,
    }
    if diagnostics:
        payload["diagnostics"] = diagnostics
    if not execute_now:
        return tool_result(payload)
    if binary is None:
        return tool_result({**payload, "error": "OMP binary not found."}, True)
    started = time.monotonic()
    try:
        returncode, stdout, stderr, timed_out = run_command(command, timeout, content)
    except (OSError, ValueError) as exc:
        return tool_result({**payload, "error": str(exc)}, True)
    payload.update(
        executed=True, last_message=stdout.decode("utf-8", errors="replace"), returncode=returncode,
        stderr_tail=stderr.decode("utf-8", errors="replace")[-4000:],
        duration_sec=round(time.monotonic() - started, 3), timed_out=timed_out,
    )
    if timed_out:
        payload["error"] = f"OMP timed out after {timeout}s."
    elif returncode != 0:
        payload["error"] = f"OMP 执行失败（退出码 {returncode}）。"
    return tool_result(payload, timed_out or returncode != 0)


def rpc_error(code, message, request_id=None):
    return {"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}}


def handle_request(message, cli_data_dir=None):
    if not isinstance(message, dict):
        return rpc_error(-32600, "Invalid Request")
    method = message.get("method")
    request_id = message.get("id")
    if "id" in message and type(request_id) not in (str, int):
        return rpc_error(-32600, "Invalid Request")
    if message.get("jsonrpc") != "2.0" or not isinstance(method, str) or not method:
        return rpc_error(-32600, "Invalid Request", request_id)
    response = dispatch_request(method, message.get("params", {}), request_id, cli_data_dir)
    return response if "id" in message else None


def dispatch_request(method, params, request_id, cli_data_dir=None):
    if method not in ("initialize", "ping", "tools/list", "tools/call", "resources/list", "resources/read"):
        return rpc_error(-32601, "Method not found", request_id)
    if not isinstance(params, dict):
        return rpc_error(-32602, "Invalid params", request_id)

    if method == "initialize":
        version = params.get("protocolVersion")
        capabilities = params.get("capabilities")
        client_info = params.get("clientInfo")
        if (not isinstance(version, str) or not version or not isinstance(capabilities, dict)
                or not isinstance(client_info, dict) or not isinstance(client_info.get("name"), str)
                or not client_info["name"] or not isinstance(client_info.get("version"), str)
                or not client_info["version"]):
            return rpc_error(-32602, "Invalid initialize params", request_id)
        result = {
            "protocolVersion": version if version in PROTOCOL_VERSIONS else PROTOCOL_VERSIONS[0],
            "capabilities": {
                "tools": {"listChanged": False}, "resources": {"subscribe": False, "listChanged": False},
            },
            "serverInfo": {"name": "codex-tri-model-dispatch", "version": "1.0.0"},
        }
    elif method == "ping":
        result = {}
    elif method in ("tools/list", "resources/list"):
        if "cursor" in params and not isinstance(params["cursor"], str):
            return rpc_error(-32602, f"Invalid {method} cursor", request_id)
        result = {"tools": TOOLS} if method == "tools/list" else {"resources": [PANEL_RESOURCE]}
    elif method == "resources/read":
        uri = params.get("uri")
        if not isinstance(uri, str) or uri != PANEL_URI:
            return rpc_error(-32602, "无效的模型调度面板资源地址。", request_id)
        try:
            result = read_panel()
        except (OSError, ValueError, RuntimeError) as exc:
            return rpc_error(-32603, f"无法读取模型调度面板：{exc}", request_id)
    else:
        name = params.get("name")
        arguments = params.get("arguments", {})
        if not isinstance(name, str) or name not in TOOL_SCHEMAS:
            return rpc_error(-32602, "Invalid tool name or arguments", request_id)
        if name != "codex_save_routing":
            if not isinstance(arguments, dict):
                return rpc_error(-32602, "Invalid tool name or arguments", request_id)
            if arguments.keys() - TOOL_SCHEMAS[name]["properties"].keys():
                return rpc_error(-32602, "Unknown tool arguments", request_id)
        try:
            if name == "codex_health":
                result = codex_health(cli_data_dir)
            elif name in EXECUTION_STAGES:
                result = execute_tool(name, arguments, cli_data_dir)
            elif name == "codex_handoff_to_omp":
                result = handoff_tool(arguments, cli_data_dir)
            else:
                result = routing_tool(name, arguments, cli_data_dir)
        except (OSError, ValueError, RuntimeError) as exc:
            result = tool_result({"error": str(exc)}, True)
    return {"jsonrpc": "2.0", "id": request_id, "result": result}


def handle_payload(message, cli_data_dir=None):
    if not isinstance(message, list):
        return handle_request(message, cli_data_dir)
    if not message:
        return rpc_error(-32600, "Invalid Request")
    responses = [response for entry in message if (response := handle_request(entry, cli_data_dir)) is not None]
    return responses or None


def read_frame(source):
    line = source.readline()
    if not line:
        return None
    header, colon, _ = line.partition(b":")
    if not colon or header.lower() not in (b"content-length", b"content-type"):
        return line, False

    length = None
    while line not in (b"\r\n", b"\n"):
        if not line:
            return None, True
        key, _, value = line.partition(b":")
        if key.strip().lower() == b"content-length" and length is None:
            try:
                length = int(value) if value.strip().isdigit() else -1
            except ValueError:
                length = -1
        line = source.readline()
    if length is None or length < 0:
        return None, True
    body = bytearray()
    while len(body) < length:
        chunk = source.read(min(length - len(body), 65536))
        if not chunk:
            return None, True
        body.extend(chunk)
    return body, True


def reject_json_constant(value):
    raise ValueError(f"Invalid JSON constant: {value}")


def serve(source, sink, cli_data_dir=None):
    while (frame := read_frame(source)) is not None:
        data, framed = frame
        try:
            if data is None:
                raise ValueError("Invalid Content-Length frame")
            message = json.loads(data.decode("utf-8"), parse_constant=reject_json_constant)
        except (ValueError, RecursionError):
            response = rpc_error(-32700, "Parse error")
        else:
            response = handle_payload(message, cli_data_dir)
        if response is not None:
            body = json.dumps(response, ensure_ascii=False).encode("utf-8", errors="backslashreplace")
            if framed:
                sink.write(f"Content-Length: {len(body)}\r\n\r\n".encode("ascii") + body)
            else:
                sink.write(body + b"\n")
            sink.flush()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(allow_abbrev=False)
    parser.add_argument("--data-dir", help="路由配置数据目录。")
    serve(sys.stdin.buffer, sys.stdout.buffer, parser.parse_args().data_dir)
