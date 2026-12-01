import argparse
import ctypes
import hashlib
import json
import os
import re
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import time
from contextlib import nullcontext
from ctypes import wintypes
from functools import cache
from pathlib import Path, PureWindowsPath


PROTOCOL_VERSIONS = ("2025-03-26", "2024-11-05")
REASONING_EFFORTS = ("low", "medium", "high", "xhigh", "max")
STAGE_DEFAULTS = {
    "plan": ("agy", "ag/gpt-6.2-sol", 600),
    "implement": ("codex", "ag/gpt-6.2-sol", 900),
    "review": ("codex", "ag/gpt-6.2-astra", 600),
}
PANEL_URI = "ui://codex-dispatch/routing-panel.html"
PANEL_TITLE = "模型调度面板"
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

ROUTE_OPTIONS = {
    "model": {"type": "string", "minLength": 1, "description": "指定模型标识。"},
    "reasoning_effort": {"type": "string", "enum": list(REASONING_EFFORTS), "description": "指定模型的推理强度。"},
    "enable_web_search": {"type": "boolean", "description": "是否启用实时网页搜索。"},
    "timeout_sec": {
        "type": "integer", "minimum": 1, "maximum": 3600, "description": "执行超时秒数，取值为一至三千六百。",
    },
}
STAGE_OPTIONS = {
    "executor": {"type": "string", "enum": ["agy", "codex"], "description": "选择当前环节的执行方。"},
    **ROUTE_OPTIONS,
}
STAGE_SCHEMA = {
    "type": "object", "properties": STAGE_OPTIONS, "required": list(STAGE_OPTIONS), "additionalProperties": False,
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
        "inputSchema": EMPTY_SCHEMA,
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
]
TOOL_SCHEMAS = {tool["name"]: tool["inputSchema"] for tool in TOOLS}


def tool_result(payload, is_error=False):
    return {
        "content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False, indent=2)}],
        "structuredContent": payload,
        "isError": is_error,
    }


def routing_path(cli_data_dir, warnings):
    for source, value in (("--data-dir", cli_data_dir), ("CODEX_DISPATCH_DATA_DIR", os.environ.get("CODEX_DISPATCH_DATA_DIR"))):
        if value:
            if re.search(r"\$\{[^}]*\}", value):
                warnings.append(f"{source} 包含未展开的占位符，已忽略此数据目录。")
            else:
                try:
                    return Path(value).expanduser().absolute() / "routing.json"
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
    }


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


def validate_routing(stages, custom_models):
    if not isinstance(stages, dict) or stages.keys() != STAGE_DEFAULTS.keys():
        raise ValueError("stages 必须包含且仅包含 plan、implement、review 三个完整环节。")
    if not isinstance(custom_models, list) or any(not isinstance(model, str) for model in custom_models):
        raise ValueError("custom_models 必须是字符串数组。")
    return {
        "version": 1,
        "stages": {stage: validate_stage(stage, stages[stage]) for stage in STAGE_DEFAULTS},
        "custom_models": list(dict.fromkeys(model for item in custom_models if (model := item.strip()))),
    }


def load_routing(path, warnings):
    if path is not None:
        try:
            document = json.loads(path.read_text(encoding="utf-8"), parse_constant=reject_json_constant)
            if (not isinstance(document, dict) or document.keys() - {"version", "stages", "custom_models"}
                    or type(document.get("version")) is not int or document["version"] != 1):
                raise ValueError("配置格式或版本不受支持。")
            return validate_routing(document.get("stages"), document.get("custom_models", []))
        except FileNotFoundError:
            return default_routing()
        except (OSError, ValueError, RecursionError) as exc:
            warnings.append(f"routing.json 无法读取或格式不合法，已使用默认配置：{exc}")
    return default_routing()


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


def existing_file(path):
    try:
        return path.absolute() if path.is_file() else None
    except OSError:
        return None


def executable_file(path, diagnostics=None):
    candidate = existing_file(path)
    if candidate is None:
        return None
    suffix = candidate.suffix.casefold()
    if suffix == ".py" or (suffix in (".exe", ".com") if os.name == "nt" else os.access(candidate, os.X_OK)):
        return candidate
    if diagnostics is not None:
        diagnostics.append(f"CODEX_BIN is not executable; ignoring the override: {candidate}")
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


def resolve_codex(diagnostics):
    override = os.environ.get("CODEX_BIN")
    if override:
        path = Path(override)
        if is_batch_file(path):
            diagnostics.append("CODEX_BIN cannot point to a .cmd or .bat file; ignoring the override.")
        elif candidate := executable_file(path, diagnostics):
            return candidate
    codex_home = get_codex_home(diagnostics)
    if codex_home is not None and (candidate := executable_file(codex_home / "plugins/.plugin-appserver/codex.exe")):
        return candidate
    program_files = os.environ.get("ProgramW6432") or os.environ.get("ProgramFiles")
    if os.name == "nt" and program_files:
        windows_apps = Path(program_files) / "WindowsApps"
        try:
            store_bins = sorted(
                windows_apps.glob("OpenAI.Codex_*/app/resources/codex.exe"),
                key=store_version,
                reverse=True,
            )
        except OSError:
            store_bins = []
        for path in store_bins:
            if candidate := executable_file(path):
                return candidate
    if codex_home is not None and (candidate := executable_file(codex_home / ".sandbox-bin/codex.exe")):
        return candidate
    if on_path := shutil.which("codex"):
        path = Path(on_path)
        if is_batch_file(path):
            diagnostics.append(f"Found batch file on PATH; skipping it for safety: {path}")
        elif candidate := executable_file(path):
            return candidate
    if os.name == "nt":
        if search_path := os.environ.get("PATH"):
            for directory in search_path.split(os.pathsep):
                for filename in ("codex.exe", "codex.com"):
                    if candidate := executable_file(Path(directory) / filename):
                        return candidate
    return None


def codex_command(binary, *arguments):
    executable = [sys.executable, str(binary)] if binary.suffix.casefold() == ".py" else [str(binary)]
    return [*executable, *arguments]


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
    try:
        document = json.loads(path.read_text(encoding="utf-8"), parse_constant=reject_json_constant)
        entries = document.get("models") if isinstance(document, dict) else document
        if not isinstance(entries, list):
            raise ValueError("本地清单缺少模型数组。")
    except FileNotFoundError:
        warnings.append("未找到本地模型清单 magpie-models.json。")
    except (OSError, ValueError, RecursionError) as exc:
        warnings.append(f"本地模型清单 magpie-models.json 无法读取或格式不合法：{exc}")
    else:
        return list(dict.fromkeys(
            value for entry in entries if isinstance(entry, dict)
            for key in ("slug", "id") if isinstance(value := entry.get(key), str) and value.strip()
        ))
    return []


def routing_tool(name, arguments, cli_data_dir):
    warnings = []
    if name == "codex_save_routing":
        if not isinstance(arguments, dict):
            raise ValueError("保存路由的参数必须是对象。")
        unknown = arguments.keys() - TOOL_SCHEMAS[name]["properties"].keys()
        if unknown:
            raise ValueError(f"保存路由时收到未知字段：{', '.join(sorted(unknown))}。")
        routing = validate_routing(arguments.get("stages"), arguments.get("custom_models", []))
        path = routing_path(cli_data_dir, warnings)
        if path is None:
            return tool_result({"error": "无法确定配置文件的保存位置。", "warnings": warnings}, True)
        try:
            write_routing(path, routing)
        except (OSError, ValueError) as exc:
            return tool_result({"error": f"无法保存 routing.json：{exc}", "warnings": warnings}, True)
    else:
        path = routing_path(cli_data_dir, warnings)
        routing = load_routing(path, warnings)
    local_models = read_local_models(get_codex_home(warnings), warnings)
    return tool_result({
        "routing": routing, "local_models": local_models,
        "config_path": str(path) if path is not None else None, "warnings": warnings,
    })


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


class WindowsJob:
    CREATE_SUSPENDED = 0x00000004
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


def codex_health(cli_data_dir=None):
    binary_error = "Codex binary not found."
    diagnostics = []
    try:
        binary = resolve_codex(diagnostics)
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
    routing = load_routing(routing_path(cli_data_dir, diagnostics), diagnostics)
    routing_summary = {
        stage: {"executor": route["executor"], "model": route["model"]}
        for stage, route in routing["stages"].items()
    }
    local_models = set(read_local_models(codex_home, diagnostics))
    payload = {
        "codex_bin": str(binary) if binary else None,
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
            returncode, stdout, stderr, timed_out = run_command(codex_command(binary, "--version"), 10)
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


def snapshot(workdir, case_insensitive=None, *, strict=False):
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
                if strict:
                    files[relative] = ("directory", stat.S_IMODE(info.st_mode))
                if strict or (path.name.casefold() if insensitive else path.name) not in IGNORED_NAMES:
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


def post_snapshot(workdir, case_insensitive, expected_identity, *, strict=False):
    def check_identity():
        if workdir_identity(workdir) != expected_identity:
            raise OSError(f"Workdir root was replaced: {workdir}")

    try:
        check_identity()
    except FileNotFoundError:
        return {}, True
    try:
        return snapshot(workdir, case_insensitive, strict=strict), False
    except FileNotFoundError:
        try:
            check_identity()
        except FileNotFoundError:
            return {}, True
        raise


def execute_tool(name, arguments, cli_data_dir=None):
    stage, brief_key, directive = EXECUTION_STAGES[name]
    read_only = directive is not None
    strict_snapshot = stage == "plan"
    diagnostics = []
    route = load_routing(routing_path(cli_data_dir, diagnostics), diagnostics)["stages"][stage]
    if route["executor"] == "agy":
        return tool_result({
            "error": "当前环节已配置为留在 Antigravity 由 Gemini 直接执行；如需改由 Codex 执行，请在模型调度面板切换。",
            "stage": stage, "executor": "agy",
        }, True)
    selected = validate_stage(stage, {**route, **{key: arguments[key] for key in ROUTE_OPTIONS if key in arguments}})
    properties = TOOL_SCHEMAS[name]["properties"]
    workdir_value = arguments.get("workdir")
    if not isinstance(workdir_value, str) or not workdir_value.strip() or not Path(workdir_value).is_dir():
        raise ValueError("workdir must be an existing directory path.")
    workdir = Path(workdir_value).resolve(strict=True)
    brief = arguments.get(brief_key)
    if not isinstance(brief, str) or not brief.strip():
        raise ValueError(f"{brief_key} must be a non-empty string.")
    sandbox_spec = properties["sandbox"]
    sandbox = arguments.get("sandbox", sandbox_spec["default"])
    if sandbox not in sandbox_spec["enum"]:
        raise ValueError(f"Invalid sandbox; expected one of {', '.join(sandbox_spec['enum'])}.")
    timeout = selected["timeout_sec"]
    owned = normalize_owned(workdir, arguments.get("files_owned", []))
    binary = resolve_codex(diagnostics)
    if binary is None:
        return tool_result({"error": "Codex binary not found.", "diagnostics": diagnostics}, True)

    model = selected["model"]
    web_search = "live" if selected["enable_web_search"] else "disabled"
    prompt = f"{directive}\n\n{brief}" if read_only else brief
    prompt_bytes = prompt.encode("utf-8")
    before_case, after_case = set(), set()
    check_windows_case = os.name == "nt" and bool(owned)
    auditing = read_only or bool(owned)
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
        before = snapshot(workdir, before_case if check_windows_case else None, strict=strict_snapshot) if auditing else None
        try:
            with tempfile.NamedTemporaryFile(prefix="codex-bridge-", suffix=".txt", delete=False) as output:
                last_msg_path = Path(output.name)
            command = codex_command(
                binary, "exec", "-m", model, "--skip-git-repo-check", "--ephemeral", "--color", "never",
                "-C", str(workdir), "-s", sandbox, "-c", f'model_reasoning_effort="{selected["reasoning_effort"]}"',
                "-c", f'web_search="{web_search}"', "-o", str(last_msg_path), "-",
            )
            started = time.monotonic()
            returncode, _, stderr, timed_out = run_command(command, timeout, prompt_bytes)
            duration = round(time.monotonic() - started, 3)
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
                        workdir, after_case if check_windows_case else None, before_identity, strict=strict_snapshot,
                    )
                except OSError as exc:
                    audit_error = f"Workspace audit incomplete: could not scan workdir after execution: {exc}"
    finally:
        if workdir_fd is not None:
            os.close(workdir_fd)

    payload = {}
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
            payload["error"] = f"Codex timed out after {timeout}s."
        if returncode not in (None, 0):
            diagnostics.append("Codex 执行失败；若所选模型已下线，请在模型调度面板更换模型或切回 AGY 直接执行。")
        failed = timed_out or returncode != 0
    if diagnostics or run_error is not None:
        payload["diagnostics"] = diagnostics
    if audit_error is not None:
        payload["audit_error"] = audit_error
        payload.setdefault("error", audit_error)
        return tool_result(payload, True)
    if workdir_missing:
        payload.setdefault("error", "Workdir disappeared during Codex execution.")
    if output_errors:
        payload.setdefault("error", payload["output_error"])
    changed = []
    violations = []
    if before is not None:
        changed = sorted(path for path in before.keys() | after.keys() if before.get(path) != after.get(path))
        violations = changed if read_only else [
            path for path in changed
            if (path in before and not is_owned(path, owned, before_case))
            or (path in after and not is_owned(path, owned, after_case))
        ]
    if read_only:
        payload["unexpected_mutations"] = violations
    else:
        payload.update(changed_files=changed, boundary_violations=violations)
    return tool_result(payload, failed or workdir_missing or bool(violations or output_errors))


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
