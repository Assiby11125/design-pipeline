import ast
import base64
import io
import json
import os
import queue
import shutil
import socket
import stat
import struct
import subprocess
import sys
import tempfile
import threading
import time
import tomllib
import unittest
from contextlib import contextmanager, nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest import mock
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import codex_bridge_mcp as bridge


SERVER = Path(__file__).resolve().parents[1] / "codex_bridge_mcp.py"
PANEL_URI = "ui://codex-dispatch/routing-panel.html"
PANEL_MIME = "text/html;profile=mcp-app"
STAGE_BRIEFS = {"plan": "plan_brief", "implement": "task_brief", "review": "review_brief"}
DEFAULT_HANDOFF = {"enabled": True, "threshold_percent": 3, "model": "", "thinking": "high", "timeout_sec": 1800}
FAKE_CODEX = r'''
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

args = sys.argv[1:]
with Path(os.environ["BRIDGE_FAKE_LAUNCH_LOG"]).open("a", encoding="utf-8") as log:
    log.write(json.dumps(args) + "\n")
if args == ["--version"]:
    sys.stdout.buffer.write("codex 1.2.3 测试\n".encode("utf-8"))
    raise SystemExit(0)

behavior = json.loads(os.environ["BRIDGE_FAKE_BEHAVIOR"])
if "grandchild_port" in behavior:
    subprocess.Popen(
        [sys.executable, "-c", 'import socket, sys, time; '
         'connection = socket.create_connection(("127.0.0.1", int(sys.argv[1]))); time.sleep(20)',
         str(behavior["grandchild_port"])],
        stdin=subprocess.DEVNULL, stdout=sys.stdout, stderr=sys.stderr,
        creationflags=subprocess.DETACHED_PROCESS if os.name == "nt" else 0,
    )
    sys.stderr.buffer.write(b"Launcher exited without waiting for its child.\n")
    raise SystemExit(0)
if behavior.get("sleep"):
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(20)"])
    sys.stderr.buffer.write(b"Child started without reading stdin.\n")
    sys.stderr.buffer.flush()
    child.wait()
prompt = sys.stdin.buffer.read().decode("utf-8")
workdir = Path(args[args.index("-C") + 1])
output = Path(args[args.index("-o") + 1])
for name, text in behavior.get("writes", {}).items():
    path = workdir / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
for name in behavior.get("mkdirs", []):
    (workdir / name).mkdir(parents=True)
for name in behavior.get("deletes", []):
    (workdir / name).unlink()
for name, mode in behavior.get("chmod", {}).items():
    (workdir / name).chmod(mode)
if behavior.get("remove_workdir"):
    workdir.rmdir()
    if behavior.get("replace_workdir_with_file"):
        workdir.write_text("not a directory", encoding="utf-8")
    elif target := behavior.get("replace_workdir_with_link"):
        if os.name == "nt":
            import _winapi
            _winapi.CreateJunction(target, str(workdir))
        else:
            workdir.symlink_to(target, target_is_directory=True)
if "recreate_workdir" in behavior:
    shutil.rmtree(workdir)
    workdir.mkdir()
    for name, text in behavior["recreate_workdir"].items():
        (workdir / name).write_text(text, encoding="utf-8")
if behavior.get("replace_output_with_directory"):
    output.unlink()
    output.mkdir()
elif behavior.get("remove_output"):
    output.unlink()
else:
    output.write_text(json.dumps({"argv": args, "prompt": prompt}, ensure_ascii=False), encoding="utf-8")
sys.stdout.buffer.write(b"The fake CLI's stdout is not an MCP frame.\n")
sys.stderr.buffer.write("诊断\n".encode("utf-8"))
sys.stderr.buffer.flush()
raise SystemExit(behavior.get("returncode", 0))
'''
FAKE_OMP = r'''
import json
import os
import sys
import time
from pathlib import Path

args = sys.argv[1:]
with Path(os.environ["BRIDGE_FAKE_OMP_LOG"]).open("a", encoding="utf-8") as log:
    log.write(json.dumps(args) + "\n")
if args == ["--version"]:
    sys.stdout.buffer.write("omp 19.4.11 测试\n".encode("utf-8"))
    raise SystemExit(0)

prompt = sys.stdin.buffer.read().decode("utf-8")
workdir = Path(args[args.index("--cwd") + 1])
behavior = json.loads(os.environ.get("BRIDGE_FAKE_OMP_BEHAVIOR", "{}"))
for name, text in behavior.get("writes", {}).items():
    path = workdir / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
for name in behavior.get("deletes", []):
    (workdir / name).unlink()
for name in behavior.get("mkdirs", []):
    (workdir / name).mkdir(parents=True)
sys.stdout.buffer.write(json.dumps({"argv": args, "prompt": prompt}, ensure_ascii=False).encode("utf-8"))
sys.stdout.buffer.flush()
sys.stderr.buffer.write("OMP 诊断\n".encode("utf-8"))
sys.stderr.buffer.flush()
if behavior.get("sleep"):
    time.sleep(20)
raise SystemExit(behavior.get("returncode", 0))
'''


def request(method, request_id=None, **params):
    message = {"jsonrpc": "2.0", "method": method}
    if request_id is not None:
        message["id"] = request_id
    if params:
        message["params"] = params
    return message


def call(name, **arguments):
    return request("tools/call", 1, name=name, arguments=arguments)


def default_stages():
    return {
        "plan": dict(executor="agy", model="ag/gpt-6.2-sol", reasoning_effort="high",
                     timeout_sec=600, enable_web_search=False),
        "implement": dict(executor="codex", model="ag/gpt-6.2-sol", reasoning_effort="high",
                          timeout_sec=900, enable_web_search=False),
        "review": dict(executor="codex", model="ag/gpt-6.2-astra", reasoning_effort="high",
                       timeout_sec=600, enable_web_search=False),
    }


def encode_frame(message, separator=None, *, content_type_first=False):
    body = message if isinstance(message, bytes) else json.dumps(message, ensure_ascii=False).encode("utf-8")
    if separator is None:
        return body + b"\n"
    headers = [
        f"cOnTeNt-LeNgTh: {len(body)}".encode("ascii"),
        b"Content-Type: application/vscode-jsonrpc; charset=utf-8",
    ]
    if content_type_first:
        headers.reverse()
    return separator.join(headers) + separator * 2 + body


class BridgeTestCase(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="codex bridge test ")
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name).resolve()
        self.workdir = root / "target workspace"
        self.home = root / "isolated home"
        self.messages = root / "last messages"
        self.data_dir = root / "routing data"
        self.launch_log = root / "fake launches.jsonl"
        self.codex_home = self.home / ".codex"
        tools = root / "fake tools"
        program_files = root / "program files"
        for directory in (self.workdir, self.codex_home, self.messages, tools, program_files):
            directory.mkdir(parents=True)
        self.binary = tools / "fake_codex.py"
        self.binary.write_text(FAKE_CODEX, encoding="utf-8")
        self.env = dict(
            os.environ,
            CODEX_BIN=str(self.binary),
            CODEX_DISPATCH_DATA_DIR=str(self.data_dir), BRIDGE_FAKE_LAUNCH_LOG=str(self.launch_log),
            HOME=str(self.home), USERPROFILE=str(self.home), PATH="", PYTHONPATH="",
            PROGRAMFILES=str(program_files), PROGRAMW6432=str(program_files),
            LOCALAPPDATA=str(root / "isolated local app data"),
            TMPDIR=str(self.messages), TMP=str(self.messages), TEMP=str(self.messages),
        )
        for name in ("CODEX_DISPATCH_UI_HTML", "OMP_AGENT_DIR", "OMP_HOME", "PLUGIN_DATA"):
            self.env.pop(name, None)

    def bridge_args(self, behavior, overrides):
        env = dict(self.env, BRIDGE_FAKE_BEHAVIOR=json.dumps(behavior or {}))
        for key, value in (overrides or {}).items():
            if value is None:
                env.pop(key, None)
            else:
                env[key] = value
        return [sys.executable, "-X", "utf8=0", str(SERVER)], env

    def exchange(self, *messages, separator=None, content_type_first=False, behavior=None, overrides=None, cli=()):
        command, env = self.bridge_args(behavior, overrides)
        completed = subprocess.run(
            [*command, *cli], input=b"".join(
                encode_frame(message, separator, content_type_first=content_type_first) for message in messages
            ),
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, cwd=self.workdir.parent, env=env, timeout=15,
        )
        self.assertEqual(completed.returncode, 0, completed.stderr.decode("utf-8", errors="replace"))
        self.assertEqual(list(self.messages.iterdir()), [])
        replies = []
        with io.BytesIO(completed.stdout) as stream:
            while line := stream.readline():
                if separator is not None:
                    key, _, value = line.partition(b":")
                    self.assertEqual(key.lower(), b"content-length")
                    self.assertEqual(stream.readline(), b"\r\n")
                    length = int(value)
                    body = stream.read(length)
                    self.assertEqual(len(body), length)
                else:
                    self.assertTrue(line.endswith(b"\n"))
                    body = line
                replies.append(json.loads(body.decode("utf-8")))
        return replies

    @contextmanager
    def stream(self, behavior=None):
        command, env = self.bridge_args(behavior, None)
        replies = queue.Queue()
        with subprocess.Popen(
            command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            cwd=self.workdir.parent, env=env,
        ) as server:
            def read_replies():
                for line in server.stdout:
                    replies.put(line)

            reader = threading.Thread(target=read_replies, daemon=True)
            reader.start()

            def send(message):
                server.stdin.write(encode_frame(message))
                server.stdin.flush()

            def receive(timeout=3):
                try:
                    line = replies.get(timeout=timeout)
                except queue.Empty:
                    self.fail("Bridge did not answer before the next request")
                return json.loads(line.decode("utf-8"))

            try:
                yield send, receive
                server.stdin.close()
                self.assertEqual(server.wait(timeout=3), 0)
            finally:
                if server.poll() is None:
                    server.kill()
                reader.join(timeout=3)
            self.assertTrue(replies.empty())

    def install_native_python(self, binary):
        python = Path(getattr(sys, "_base_executable", sys.executable)).resolve()
        binary.parent.mkdir(parents=True, exist_ok=True)
        if os.name == "nt":
            shutil.copyfile(python, binary)
            for library in python.parent.glob("python*.dll"):
                shutil.copyfile(library, binary.parent / library.name)
        else:
            binary.symlink_to(python)

    def enable_windows_case_sensitivity(self, directory):
        fsutil = shutil.which("fsutil") or bridge.windows_system_executable("fsutil.exe")
        if not fsutil:
            self.skipTest("Could not locate fsutil.exe")
        completed = subprocess.run(
            [str(fsutil), "file", "setCaseSensitiveInfo", str(directory), "enable"], capture_output=True, timeout=3,
        )
        if completed.returncode:
            self.skipTest("Temporary filesystem does not allow enabling Windows case sensitivity")

    def result_payload(self, response, is_error=False):
        self.assertEqual(response["jsonrpc"], "2.0")
        self.assertEqual(response["id"], 1)
        result = response["result"]
        self.assertIs(result["isError"], is_error)
        self.assertEqual(len(result["content"]), 1)
        content = result["content"][0]
        self.assertEqual(content["type"], "text")
        self.assertEqual(json.loads(content["text"]), result["structuredContent"])
        return result["structuredContent"]

    def stage_call(self, stage, **options):
        return call(f"codex_{stage}", workdir=str(self.workdir), **{STAGE_BRIEFS[stage]: "检查工作区。"}, **options)


class BridgeTests(BridgeTestCase):
    def test_handshake_and_framing(self):
        for separator in (None, b"\r\n", b"\n"):
            for version in ("2024-11-05", "2025-03-26", "unsupported"):
                with self.subTest(separator=separator, version=version):
                    replies = self.exchange(
                        request("initialize", 1, protocolVersion=version, capabilities={},
                                clientInfo={"name": "test", "version": "1.0"}),
                        request("notifications/initialized"),
                        request("notifications/cancelled", requestId=17),
                        request("unrecognized-notification"),
                        request("ping", "你好"),
                        request("tools/list", 3),
                        request("unknown", 4),
                        separator=separator,
                    )
                    self.assertEqual([reply["id"] for reply in replies], [1, "你好", 3, 4])
                    self.assertEqual(replies[0]["result"], {
                        "protocolVersion": "2025-03-26" if version == "unsupported" else version,
                        "capabilities": {
                            "tools": {"listChanged": False}, "resources": {"subscribe": False, "listChanged": False},
                        },
                        "serverInfo": {"name": "codex-tri-model-dispatch", "version": "1.0.0"},
                    })
                    self.assertEqual(replies[1], {"jsonrpc": "2.0", "id": "你好", "result": {}})
                    self.assertEqual(replies[3]["error"]["code"], -32601)
                    tools = replies[2]["result"]["tools"]
                    for tool in tools:
                        self.assertRegex(tool["description"], r"[\u4e00-\u9fff]")
                        for property_schema in tool["inputSchema"]["properties"].values():
                            self.assertRegex(property_schema["description"], r"[\u4e00-\u9fff]")
                    schemas = {tool["name"]: tool["inputSchema"] for tool in tools}
                    self.assertEqual(set(schemas), {
                        "codex_health", "codex_open_routing_panel", "codex_get_routing", "codex_save_routing",
                        "codex_plan", "codex_implement", "codex_review", "codex_handoff_to_omp",
                    })
                    self.assertEqual(schemas["codex_health"], {
                        "type": "object", "properties": {}, "additionalProperties": False,
                    })
                    for name, brief, sandbox in (
                        ("codex_plan", "plan_brief", "read-only"),
                        ("codex_implement", "task_brief", "workspace-write"),
                        ("codex_review", "review_brief", "read-only"),
                    ):
                        schema = schemas[name]
                        self.assertEqual(schema["required"], ["workdir", brief])
                        self.assertFalse(schema["additionalProperties"])
                        props = schema["properties"]
                        self.assertEqual(props["sandbox"]["enum"], [sandbox, "danger-full-access"])
                        self.assertEqual(props["sandbox"]["default"], "danger-full-access" if os.name == "nt" else sandbox)
                        self.assertEqual(props["reasoning_effort"]["enum"], ["low", "medium", "high", "xhigh", "max"])
                        self.assertEqual(props["enable_web_search"]["type"], "boolean")
                        self.assertEqual((props["timeout_sec"]["minimum"], props["timeout_sec"]["maximum"]), (1, 3600))
                        self.assertEqual(props["model"]["type"], "string")
                        self.assertEqual(props["model"]["minLength"], 1)
                        for key in ("model", "reasoning_effort", "timeout_sec", "enable_web_search"):
                            self.assertNotIn("default", props[key])
                    self.assertEqual(schemas["codex_implement"]["properties"]["files_owned"]["items"]["type"], "string")
                    self.assertNotIn("files_owned", schemas["codex_review"]["properties"])

    def test_content_type_before_content_length_returns_one_framed_reply(self):
        replies = self.exchange(request("ping", 1), separator=b"\r\n", content_type_first=True)
        self.assertEqual(replies, [{"jsonrpc": "2.0", "id": 1, "result": {}}])
        replies = self.exchange(b"{broken", separator=b"\r\n", content_type_first=True)
        self.assertEqual(replies, [bridge.rpc_error(-32700, "Parse error")])

    def test_batches_use_request_framing_and_omit_notifications(self):
        for separator in (None, b"\r\n"):
            with self.subTest(separator=separator):
                replies = self.exchange(
                    [request("ping", 1), request("ping"), request("ping", 2)],
                    [request("notifications/initialized"), request("ping")],
                    [],
                    [False, {}, [request("ping", 3)]],
                    separator=separator,
                )
                self.assertEqual(replies, [
                    [{"jsonrpc": "2.0", "id": 1, "result": {}}, {"jsonrpc": "2.0", "id": 2, "result": {}}],
                    bridge.rpc_error(-32600, "Invalid Request"),
                    [bridge.rpc_error(-32600, "Invalid Request")] * 3,
                ])

    def test_invalid_envelopes_without_ids_are_not_notifications(self):
        replies = self.exchange(
            {}, {"jsonrpc": "1.0", "method": "ping"}, request("", 7),
            request("notifications/initialized", 8),
        )
        self.assertEqual(replies, [
            bridge.rpc_error(-32600, "Invalid Request"),
            bridge.rpc_error(-32600, "Invalid Request"),
            bridge.rpc_error(-32600, "Invalid Request", 7),
            bridge.rpc_error(-32601, "Method not found", 8),
        ])

    def test_only_string_and_integer_ids_are_valid(self):
        invalid_ids = (None, 1.5, 1.0, True, [], {})
        replies = self.exchange(
            *({**request("ping"), "id": invalid_id} for invalid_id in invalid_ids),
            request("ping"), request("ping", ""), request("ping", 0),
        )
        self.assertEqual(replies, [bridge.rpc_error(-32600, "Invalid Request")] * len(invalid_ids) + [
            {"jsonrpc": "2.0", "id": "", "result": {}},
            {"jsonrpc": "2.0", "id": 0, "result": {}},
        ])

    def test_initialize_rejects_invalid_params(self):
        client = {"name": "test", "version": "1.0"}
        valid = {"protocolVersion": "2025-03-26", "capabilities": {}, "clientInfo": client}
        base = request("initialize", 1)
        invalid = [[], {"capabilities": {}, "clientInfo": client},
                   {"protocolVersion": "2025-03-26", "clientInfo": client},
                   {"protocolVersion": "2025-03-26", "capabilities": {}}]
        invalid.extend({**valid, key: value} for key, value in (
            ("protocolVersion", 42), ("protocolVersion", ""), ("capabilities", []),
            ("clientInfo", []), ("clientInfo", {}), ("clientInfo", {**client, "name": ""}),
            ("clientInfo", {**client, "name": 42}), ("clientInfo", {"name": "test"}),
            ("clientInfo", {**client, "version": 42}), ("clientInfo", {**client, "version": ""}),
        ))
        replies = self.exchange(base, *({**base, "params": params} for params in invalid))
        self.assertEqual([reply["error"]["code"] for reply in replies], [-32602] * (1 + len(invalid)))

    def test_tools_list_validates_params_and_cursor(self):
        listing = request("tools/list", 1)
        invalid_params = (None, [], {"cursor": 123}, {"cursor": None})
        replies = self.exchange(
            *({**listing, "params": params} for params in invalid_params), listing,
            request("tools/list", 2, cursor="opaque"),
        )
        self.assertEqual([reply["error"]["code"] for reply in replies[:-2]], [-32602] * len(invalid_params))
        self.assertEqual(replies[-2]["result"], replies[-1]["result"])

    def test_lists_and_reads_panel_resource_with_mcp_app_metadata(self):
        listed, read, bad_cursor, unknown_uri, empty_uri, missing_uri, wrong_uri_type = self.exchange(
            request("resources/list", 1, cursor=""),
            request("resources/read", 2, uri=PANEL_URI),
            request("resources/list", 3, cursor=None),
            request("resources/read", 4, uri="ui://wrong"),
            request("resources/read", 5, uri=""),
            request("resources/read", 6),
            request("resources/read", 7, uri=1),
            separator=b"\r\n",
        )
        shared = {"uri": PANEL_URI, "mimeType": PANEL_MIME, "_meta": {"ui": {"prefersBorder": False}}}
        self.assertEqual(listed["result"], {"resources": [{
            **shared, "name": "三省台", "description": "自由切换规划、写代码与冷启动审验的执行方与模型。",
        }]})
        expected_html = (SERVER.parent / "ui" / "routing_panel.html").read_bytes().decode("utf-8")
        self.assertIn('lang="zh-CN"', expected_html)
        self.assertIn("<title>三省台</title>", expected_html)
        self.assertEqual(read["result"], {"contents": [{**shared, "text": expected_html}]})
        for reply in (bad_cursor, unknown_uri, empty_uri, missing_uri, wrong_uri_type):
            self.assertEqual(reply["error"]["code"], -32602)

    def test_panel_resource_override_and_read_failures(self):
        panel = self.data_dir / "panel.html"
        self.data_dir.mkdir()
        overrides = {"CODEX_DISPATCH_UI_HTML": str(panel)}
        html = "<!doctype html>\r\n<title>替换面板</title>\r\n"
        panel.write_bytes(html.encode("utf-8"))
        response, = self.exchange(request("resources/read", 1, uri=PANEL_URI), overrides=overrides)
        self.assertEqual(response["result"]["contents"][0]["text"], html)
        panel.unlink()
        for invalid in (None, b"", b"\xff", b" " * (10 * 1024 * 1024)):
            with self.subTest(size=None if invalid is None else len(invalid)):
                if invalid is not None:
                    panel.write_bytes(invalid)
                failure, ping = self.exchange(
                    request("resources/read", 1, uri=PANEL_URI), request("ping", 2), overrides=overrides,
                )
                self.assertEqual(failure["error"]["code"], -32603)
                self.assertEqual(ping["result"], {})
        panel.unlink()
        panel.mkdir()
        failure, = self.exchange(request("resources/read", 1, uri=PANEL_URI), overrides=overrides)
        self.assertEqual(failure["error"]["code"], -32603)

    def test_routing_tool_metadata_and_local_catalog(self):
        catalog = self.codex_home / "magpie-models.json"
        catalog.write_text(json.dumps({"models": [
            {"slug": "workbuddy/glm-5.3", "id": "模型甲", "description": "不是模型标识"},
            {"id": "workbuddy/glm-5.3", "slug": False}, {"id": "模型乙"},
            {"slug": "模型甲"}, {"id": " "},
        ]}, ensure_ascii=False), encoding="utf-8")
        listed, opened, queried = self.exchange(
            request("tools/list", 4), call("codex_open_routing_panel"), call("codex_get_routing"),
        )
        tools = {tool["name"]: tool for tool in listed["result"]["tools"]}
        panel = tools["codex_open_routing_panel"]
        self.assertEqual(panel["title"], "三省台")
        self.assertEqual(panel["inputSchema"], {"type": "object", "properties": {}, "additionalProperties": False})
        self.assertEqual(panel["_meta"], {
            "ui": {"resourceUri": PANEL_URI},
            "com.google.antigravity/ui": {"entrypoints": [
                {"type": "aux_pane", "title": "三省台"}, {"type": "global", "title": "三省台"},
            ]},
        })
        self.assertNotIn("ui", tools["codex_get_routing"].get("_meta", {}))
        self.assertEqual(tools["codex_save_routing"]["_meta"], {"ui": {"visibility": ["app", "model"]}})
        queried_payload = self.result_payload(queried)
        self.assertEqual(self.result_payload(opened), queried_payload)
        self.assertEqual(queried_payload["routing"], {
            "version": 1, "stages": default_stages(), "custom_models": [],
            "codex_runtime": "auto", "codex_custom_path": "", "sync_codex_config": False,
            "omp_custom_path": "", "implement_model_tier": "auto", "handoff": DEFAULT_HANDOFF,
        })
        self.assertEqual(queried_payload["implement_tier_info"], {
            "configured": "auto", "effective": "strong", "auto_detected_weak": False,
        })
        self.assertEqual(queried_payload["local_models"], ["workbuddy/glm-5.3", "模型甲", "模型乙"])
        self.assertEqual(queried_payload["config_path"], str(self.data_dir / "routing.json"))
        self.assertEqual(queried_payload["warnings"], [])
        self.assertIs(queried_payload["synced_codex_config"], False)
        self.assertIn("codex_runtimes", queried_payload)
        self.assertFalse(self.launch_log.exists())
        self.assertFalse(self.data_dir.exists())

    def test_data_dir_priority_and_placeholder_fallback(self):
        cli_dir = self.data_dir.parent / "CLI data"
        default_dir = self.home / ".gemini/antigravity/plugin_data/codex-tri-model-dispatch"
        cases = (
            ((f"--data-dir={cli_dir}",), str(self.data_dir), cli_dir, ()),
            (("--data-dir", str(cli_dir)), "${UNUSED}", cli_dir, ()),
            (("--data-dir=${PLUGIN_DATA}/child",), str(self.data_dir), self.data_dir, ("--data-dir",)),
            (("--data-dir", "${PLUGIN_DATA}"), "root/${UNRESOLVED}", default_dir,
             ("--data-dir", "CODEX_DISPATCH_DATA_DIR")),
            ((), None, default_dir, ()),
        )
        for cli, env_dir, expected_dir, ignored_sources in cases:
            with self.subTest(cli=cli, env_dir=env_dir):
                response, = self.exchange(call("codex_get_routing"), cli=cli,
                                          overrides={"CODEX_DISPATCH_DATA_DIR": env_dir})
                payload = self.result_payload(response)
                self.assertEqual(Path(payload["config_path"]), expected_dir / "routing.json")
                placeholders = [warning.split()[0] for warning in payload["warnings"] if "未展开" in warning]
                self.assertEqual(placeholders, list(ignored_sources))
        response, = self.exchange(call("codex_save_routing", stages=default_stages()), cli=("--data-dir", str(cli_dir)))
        self.assertEqual(Path(self.result_payload(response)["config_path"]), cli_dir / "routing.json")
        self.assertTrue((cli_dir / "routing.json").is_file())
        self.assertFalse(self.data_dir.exists())

    def test_save_atomically_replaces_routing_and_normalizes_models(self):
        stages = default_stages()
        first, = self.exchange(call("codex_save_routing", stages=stages))
        config = self.data_dir / "routing.json"
        first_bytes = config.read_bytes()
        self.assertEqual(json.loads(first_bytes), self.result_payload(first)["routing"])
        previous = self.data_dir.parent / "previous routing.json"
        os.link(config, previous)
        stages["review"]["model"] = "  workbuddy/glm-5.3  "
        saved, loaded = self.exchange(call(
            "codex_save_routing", stages=stages, custom_models=[" workbuddy/glm-5.3", "", " 模型甲 ", "模型甲", "  "],
        ), call("codex_get_routing"))
        payload = self.result_payload(saved)
        self.assertEqual(payload, self.result_payload(loaded))
        self.assertEqual(payload["routing"]["custom_models"], ["workbuddy/glm-5.3", "模型甲"])
        self.assertEqual(payload["routing"]["stages"]["review"]["model"], "workbuddy/glm-5.3")
        self.assertEqual(json.loads(config.read_bytes()), payload["routing"])
        self.assertEqual(previous.read_bytes(), first_bytes)
        self.assertEqual(list(self.data_dir.iterdir()), [config])
        self.assertFalse(self.launch_log.exists())

    def test_save_only_stages_preserves_custom_models_until_explicitly_cleared(self):
        stages = default_stages()
        models = ["provider/model", "自定义模型"]
        original, = self.exchange(call("codex_save_routing", stages=stages, custom_models=models))
        self.assertEqual(self.result_payload(original)["routing"]["custom_models"], models)

        stages["review"]["model"] = "new/review"
        saved, loaded = self.exchange(call("codex_save_routing", stages=stages), call("codex_get_routing"))
        for response in (saved, loaded):
            routing = self.result_payload(response)["routing"]
            self.assertEqual(routing["stages"], stages)
            self.assertEqual(routing["custom_models"], models)

        cleared, loaded = self.exchange(
            call("codex_save_routing", stages=stages, custom_models=[]), call("codex_get_routing"),
        )
        for response in (cleared, loaded):
            self.assertEqual(self.result_payload(response)["routing"]["custom_models"], [])

    def test_save_reports_replace_failure_and_cleans_temporary_file(self):
        config = self.data_dir / "routing.json"
        config.mkdir(parents=True)
        existing = config / "existing.txt"
        existing.write_text("保留内容", encoding="utf-8")
        failed, ping = self.exchange(call(
            "codex_save_routing", stages=default_stages(), custom_models=[],
            codex_runtime="auto", codex_custom_path="", sync_codex_config=False,
            omp_custom_path="", implement_model_tier="auto", handoff=DEFAULT_HANDOFF,
        ), request("ping", 2))
        self.assertIn("无法保存 routing.json", self.result_payload(failed, is_error=True)["error"])
        self.assertEqual(existing.read_text(encoding="utf-8"), "保留内容")
        self.assertEqual(list(self.data_dir.iterdir()), [config])
        self.assertEqual(ping["result"], {})

    def test_invalid_routing_arguments_leave_file_intact(self):
        stages = default_stages()
        saved, = self.exchange(call("codex_save_routing", stages=stages, custom_models=["保留模型"]))
        config = Path(self.result_payload(saved)["config_path"])
        original = config.read_bytes()
        invalid = [
            ({}, "stages"), ({"stages": []}, "stages"), ({"stages": {"plan": stages["plan"]}}, "stages"),
            ({"stages": {**stages, "extra": {}}}, "stages"),
            ({"stages": {**stages, "review": {"model": "missing-fields"}}}, "review"),
            ({"stages": stages, "custom_models": "模型"}, "custom_models"),
            ({"stages": stages, "custom_models": [True]}, "custom_models"),
            ({"stages": stages, "extra": True}, "extra"),
            ([], "对象"),
        ]
        for key, value in (
            ("executor", "other"), ("model", " \t"), ("model", 1), ("reasoning_effort", "ultra"),
            ("timeout_sec", True), ("timeout_sec", 1.0), ("timeout_sec", 0), ("timeout_sec", 3601),
            ("enable_web_search", 1), ("extra", None),
        ):
            invalid.append(({"stages": {**stages, "review": {**stages["review"], key: value}}},
                            "review" if key == "extra" else key))
        replies = self.exchange(*(request("tools/call", 1, name="codex_save_routing", arguments=args) for args, _ in invalid))
        for response, (args, field) in zip(replies, invalid, strict=True):
            with self.subTest(args=args):
                error = self.result_payload(response, is_error=True)["error"]
                self.assertIn(field, error)
                self.assertRegex(error, r"[\u4e00-\u9fff]")
        self.assertEqual(config.read_bytes(), original)
        self.assertEqual(list(self.data_dir.iterdir()), [config])

    def test_save_unavailable_runtime_preserves_existing_routing(self):
        stages = default_stages()
        saved, = self.exchange(call("codex_save_routing", stages=stages, custom_models=["保留模型"]))
        config = Path(self.result_payload(saved)["config_path"])
        original = config.read_bytes()

        # The valid CODEX_BIN in self.env must not satisfy an explicit runtime selection.
        for runtime, custom_path, diagnostic in (
            ("cli", "", "未在系统 PATH 中检测到独立的原生 codex CLI"),
            ("custom", str(self.home / "missing.exe"), "自定义 Codex 路径不存在或不可执行"),
        ):
            with self.subTest(runtime=runtime):
                response, = self.exchange(call(
                    "codex_save_routing", stages=stages, codex_runtime=runtime, codex_custom_path=custom_path,
                ))
                payload = self.result_payload(response, is_error=True)
                self.assertIn("所选的 Codex 执行端", payload["error"])
                self.assertIn("无法保存配置", payload["error"])
                self.assertIn(diagnostic, payload["error"])
                self.assertEqual(payload["warnings"], [])
                self.assertEqual(config.read_bytes(), original)
                self.assertEqual(list(self.data_dir.iterdir()), [config])

    @unittest.skipUnless(os.name == "nt", "Windows executable image validation is Windows-only")
    def test_save_rejects_zero_byte_custom_executable(self):
        config = self.data_dir / "routing.json"
        bridge.write_routing(config, bridge.default_routing())
        original = config.read_bytes()
        binary = self.workdir / "codex.exe"
        binary.touch()

        response, = self.exchange(call(
            "codex_save_routing", stages=default_stages(), codex_runtime="custom", codex_custom_path=str(binary),
        ))
        error = self.result_payload(response, is_error=True)["error"]
        self.assertIn("无法识别为可用的 Windows 可执行文件", error)
        self.assertIn(str(binary), error)
        self.assertEqual(config.read_bytes(), original)

    def test_save_only_stages_preserves_corrupt_routing_warning(self):
        self.data_dir.mkdir()
        config = self.data_dir / "routing.json"
        config.write_bytes(b"{corrupt")
        stages = default_stages()
        stages["review"]["model"] = "new/review"

        response, = self.exchange(call("codex_save_routing", stages=stages))
        payload = self.result_payload(response)
        self.assertTrue(any("routing.json 无法读取或格式不合法，已使用默认配置" in warning
                            for warning in payload["warnings"]))
        self.assertEqual(payload["routing"]["stages"], stages)
        self.assertEqual(payload["routing"]["codex_runtime"], "auto")
        self.assertEqual(json.loads(config.read_bytes()), payload["routing"])

    @unittest.skipUnless(os.name == "nt", "Windows file ACLs are Windows-only")
    def test_partial_save_rejects_routing_with_read_denied_acl(self):
        config = self.data_dir / "routing.json"
        routing = {**bridge.default_routing(), "custom_models": ["保留模型"], "sync_codex_config": True}
        bridge.write_routing(config, routing)
        original = config.read_bytes()
        powershell = bridge.windows_system_executable("WindowsPowerShell/v1.0/powershell.exe")
        self.assertIsNotNone(powershell)
        acl_script = r"""
$ErrorActionPreference = 'Stop'
$path = $env:CODEX_TEST_ROUTING_PATH
$acl = [System.IO.File]::GetAccessControl($path, [System.Security.AccessControl.AccessControlSections]::Access)
$sid = [System.Security.Principal.WindowsIdentity]::GetCurrent().User
$rule = [System.Security.AccessControl.FileSystemAccessRule]::new($sid, 'ReadData', 'Deny')
if ($env:CODEX_TEST_DENY_READ -eq '1') { $acl.AddAccessRule($rule) }
else { $acl.RemoveAccessRuleSpecific($rule) }
[System.IO.File]::SetAccessControl($path, $acl)
"""

        def set_read_denied(denied):
            completed = subprocess.run(
                [str(powershell), "-NoProfile", "-NonInteractive", "-Command", acl_script],
                env={**os.environ, "CODEX_TEST_ROUTING_PATH": str(config), "CODEX_TEST_DENY_READ": str(int(denied))},
                capture_output=True, timeout=10,
            )
            self.assertEqual(completed.returncode, 0, completed.stderr)

        set_read_denied(True)
        try:
            with self.assertRaises(PermissionError):
                config.read_bytes()
            response, = self.exchange(call("codex_save_routing", stages=default_stages()))
            payload = self.result_payload(response, is_error=True)
            self.assertIn("无法保存 routing.json", payload["error"])
            self.assertIn("无法继承未提交的字段", payload["error"])
            self.assertEqual(payload["warnings"], [])
        finally:
            set_read_denied(False)
        self.assertEqual(config.read_bytes(), original)
        self.assertEqual(list(self.data_dir.iterdir()), [config])

    def test_bad_routing_or_catalog_gracefully_falls_back(self):
        self.data_dir.mkdir()
        config = self.data_dir / "routing.json"
        catalog = self.codex_home / "magpie-models.json"
        cases = (
            (b"{corrupt", None),
            (b'{"version":1,"stages":{}}', b"{corrupt"),
            (json.dumps({"version": True, "stages": default_stages()}).encode("utf-8"), b'{"models":{}}'),
        )
        for routing_bytes, catalog_bytes in cases:
            with self.subTest(routing=routing_bytes, catalog=catalog_bytes):
                config.write_bytes(routing_bytes)
                if catalog_bytes is not None:
                    catalog.write_bytes(catalog_bytes)
                response, ping = self.exchange(call("codex_get_routing"), request("ping", 2))
                payload = self.result_payload(response)
                self.assertEqual(payload["routing"], {
                    "version": 1, "stages": default_stages(), "custom_models": [],
                    "codex_runtime": "auto", "codex_custom_path": "", "sync_codex_config": False,
                    "omp_custom_path": "", "implement_model_tier": "auto", "handoff": DEFAULT_HANDOFF,
                })
                self.assertEqual(payload["local_models"], [])
                routing_warning, catalog_warning = payload["warnings"]
                self.assertIn("routing.json 无法读取或格式不合法", routing_warning)
                self.assertIn("magpie-models.json", catalog_warning)
                self.assertEqual(config.read_bytes(), routing_bytes)
                self.assertEqual(ping["result"], {})

    def test_agy_blocks_all_three_stages_even_with_model_override(self):
        stages = default_stages()
        for route in stages.values():
            route["executor"] = "agy"
        default_plan, saved, *blocked = self.exchange(
            self.stage_call("plan"), call("codex_save_routing", stages=stages),
            *(self.stage_call(stage, model="workbuddy/glm-5.3") for stage in stages),
        )
        self.assertEqual(self.result_payload(default_plan, is_error=True)["executor"], "agy")
        self.result_payload(saved)
        for stage, response in zip(stages, blocked, strict=True):
            self.assertEqual(self.result_payload(response, is_error=True), {
                "error": "当前环节已配置为留在 Antigravity 由 Gemini 直接执行；如需改由 Codex 执行，请在模型调度面板切换。",
                "stage": stage, "executor": "agy",
            })
        self.assertFalse(self.launch_log.exists())

    def test_weak_model_tier_helpers(self):
        for model in (
            "deepseek-chat", "workbuddy-ai/DeepSeek-V4.1", "gemini-2.0-flash", "gpt-4o-mini",
            "qwen-lite", "model-turbo", "fast-model", "efficient-x", "claude-haiku", "small-llm", "free-tier",
        ):
            with self.subTest(model=model):
                self.assertTrue(bridge.is_weak_model_name(model))
        for model in ("ag/gpt-6.2-sol", "ag/gpt-6.2-astra", "claude-opus-4", "gpt-5"):
            with self.subTest(model=model):
                self.assertFalse(bridge.is_weak_model_name(model))

        routing = bridge.default_routing()
        self.assertEqual(bridge.resolve_implement_tier(routing), {
            "configured": "auto", "effective": "strong", "auto_detected_weak": False,
        })
        routing["stages"]["implement"].update(executor="codex", model="workbuddy-ai/deepseek-v4.1-flash")
        self.assertEqual(bridge.resolve_implement_tier(routing), {
            "configured": "auto", "effective": "weak", "auto_detected_weak": True,
        })
        routing["implement_model_tier"] = "strong"
        self.assertEqual(bridge.resolve_implement_tier(routing), {
            "configured": "strong", "effective": "strong", "auto_detected_weak": True,
        })
        routing["stages"]["implement"].update(executor="codex", model="ag/gpt-6.2-sol")
        routing["implement_model_tier"] = "weak"
        self.assertEqual(bridge.resolve_implement_tier(routing), {
            "configured": "weak", "effective": "weak", "auto_detected_weak": False,
        })
        routing["stages"]["implement"].update(executor="agy", model="deepseek-chat")
        routing["implement_model_tier"] = "auto"
        self.assertEqual(bridge.resolve_implement_tier(routing), {
            "configured": "auto", "effective": "strong", "auto_detected_weak": False,
        })

    def test_implement_model_tier_defaults_validation_and_persistence(self):
        tools = {tool["name"]: tool for tool in bridge.handle_request(request("tools/list", 1))["result"]["tools"]}
        tier_schema = tools["codex_save_routing"]["inputSchema"]["properties"]["implement_model_tier"]
        self.assertEqual(tier_schema["enum"], ["auto", "strong", "weak"])

        initial, = self.exchange(call("codex_get_routing"))
        payload = self.result_payload(initial)
        self.assertEqual(payload["routing"]["implement_model_tier"], "auto")
        self.assertEqual(payload["implement_tier_info"], {
            "configured": "auto", "effective": "strong", "auto_detected_weak": False,
        })

        stages = default_stages()
        stages["implement"]["model"] = "workbuddy-ai/deepseek-v4.1-flash"
        saved, loaded = self.exchange(
            call("codex_save_routing", stages=stages, implement_model_tier="weak"),
            call("codex_get_routing"),
        )
        saved_payload = self.result_payload(saved)
        self.assertEqual(saved_payload["routing"]["implement_model_tier"], "weak")
        self.assertEqual(saved_payload["implement_tier_info"], {
            "configured": "weak", "effective": "weak", "auto_detected_weak": True,
        })
        self.assertEqual(self.result_payload(loaded)["routing"]["implement_model_tier"], "weak")
        config = self.data_dir / "routing.json"
        self.assertEqual(json.loads(config.read_bytes())["implement_model_tier"], "weak")

        inherited, = self.exchange(call("codex_save_routing", stages=default_stages()))
        self.assertEqual(self.result_payload(inherited)["routing"]["implement_model_tier"], "weak")

        before = config.read_bytes()
        invalid = [("medium",), (None,), (True,), (1,), ("AUTO",)]
        replies = self.exchange(*(
            call("codex_save_routing", stages=default_stages(), implement_model_tier=value)
            for (value,) in invalid
        ))
        for response, (value,) in zip(replies, invalid, strict=True):
            with self.subTest(value=value):
                error = self.result_payload(response, is_error=True)["error"]
                self.assertIn("implement_model_tier", error)
        self.assertEqual(config.read_bytes(), before)

    def test_weak_implement_model_injects_executor_directive(self):
        brief = "实现功能。"
        weak_stages = default_stages()
        weak_stages["implement"]["model"] = "workbuddy-ai/deepseek-v4.1-flash"
        strong_stages = default_stages()
        replies = self.exchange(
            call("codex_save_routing", stages=weak_stages, implement_model_tier="auto"),
            call("codex_implement", workdir=str(self.workdir), task_brief=brief),
            call("codex_implement", workdir=str(self.workdir), task_brief=brief, model="ag/gpt-6.2-sol"),
            call("codex_save_routing", stages=strong_stages, implement_model_tier="auto"),
            call("codex_implement", workdir=str(self.workdir), task_brief=brief,
                 model="workbuddy-ai/deepseek-v4.1-flash"),
            call("codex_save_routing", stages=weak_stages, implement_model_tier="strong"),
            call("codex_implement", workdir=str(self.workdir), task_brief=brief),
            call("codex_save_routing", stages=strong_stages, implement_model_tier="weak"),
            call("codex_implement", workdir=str(self.workdir), task_brief=brief),
        )
        for index in (0, 3, 5, 7):
            self.result_payload(replies[index])
        expected = [True, False, True, False, True]
        for index, (response, weak) in enumerate(
            zip((replies[i] for i in (1, 2, 4, 6, 8)), expected), start=1,
        ):
            with self.subTest(case=index):
                prompt = json.loads(self.result_payload(response)["last_message"])["prompt"]
                self.assertEqual(
                    prompt, f"{bridge.WEAK_IMPLEMENT_DIRECTIVE}\n\n{brief}" if weak else brief,
                )

    def test_execution_uses_current_routes_and_valid_per_call_overrides(self):
        stages = default_stages()
        model = "workbuddy/glm-5.3"
        for route in stages.values():
            route.update(executor="codex", model=model, reasoning_effort="max", enable_web_search=True)
        saved, *executed = self.exchange(
            call("codex_save_routing", stages=stages, custom_models=[model]),
            *(self.stage_call(stage) for stage in stages),
            *(self.stage_call(stage, model="  other/model ", reasoning_effort="low", enable_web_search=False,
                              timeout_sec=60) for stage in stages),
            call("codex_get_routing"),
        )
        self.assertEqual(self.result_payload(saved), self.result_payload(executed.pop()))
        for index, response in enumerate(executed):
            payload = self.result_payload(response)
            self.assertEqual(payload["executor"], "codex")
            report = json.loads(payload["last_message"])
            expected_model, effort, search = (model, "max", "live") if index < 3 else ("other/model", "low", "disabled")
            self.assertEqual(report["argv"][1:3], ["-m", expected_model])
            self.assertEqual(payload["model"], expected_model)
            self.assertIn(f'model_reasoning_effort="{effort}"', report["argv"])
            self.assertIn(f'web_search="{search}"', report["argv"])
            if index % 3 == 0:
                self.assertTrue(report["prompt"].startswith("【只读规划铁律】严禁在工作目录内新建、修改或删除任何文件或目录"))
                self.assertTrue(report["prompt"].endswith("\n\n检查工作区。"))
                self.assertEqual(payload["sandbox"], "danger-full-access" if os.name == "nt" else "read-only")
                self.assertEqual(payload["unexpected_mutations"], [])

    def test_plan_reports_file_and_empty_directory_mutations(self):
        stages = default_stages()
        stages["plan"].update(executor="codex", model="workbuddy/glm-5.3")
        (self.workdir / "source.py").write_text("original", encoding="utf-8")
        saved, planned = self.exchange(
            call("codex_save_routing", stages=stages), self.stage_call("plan"),
            behavior={"writes": {"source.py": "changed", ".pipeline/empty/temporary": "removed"},
                      "deletes": [".pipeline/empty/temporary"]},
        )
        self.result_payload(saved)
        payload = self.result_payload(planned, is_error=True)
        self.assertEqual(payload["unexpected_mutations"], [".pipeline", ".pipeline/empty", "source.py"])
        self.assertEqual(payload["model"], "workbuddy/glm-5.3")

    def test_execution_inherits_routing_timeout(self):
        stages = default_stages()
        stages["implement"]["timeout_sec"] = 1
        saved, timed_out, ping = self.exchange(
            call("codex_save_routing", stages=stages), self.stage_call("implement"), request("ping", 2),
            behavior={"sleep": True},
        )
        self.result_payload(saved)
        payload = self.result_payload(timed_out, is_error=True)
        self.assertIs(payload["timed_out"], True)
        self.assertEqual(payload["error"], "Codex timed out after 1s.")
        self.assertEqual(ping["result"], {})

    def test_bridge_does_not_import_http_clients(self):
        banned = {"urllib", "urllib3", "http", "httpx", "requests", "aiohttp", "httplib", "httplib2", "pycurl"}
        tree = ast.parse(SERVER.read_text(encoding="utf-8"))
        imports = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imports.update(alias.name.split(".")[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                imports.add(node.module.split(".")[0])
        self.assertFalse(banned & imports, f"HTTP client imports: {banned & imports}")

    def test_malformed_ndjson_replies_before_next_request(self):
        with self.stream() as (send, receive):
            for line in (b"foo: bar", b"{broken"):
                send(line)
                self.assertEqual(receive(), bridge.rpc_error(-32700, "Parse error"))
            send(request("ping", 2))
            self.assertEqual(receive(), {"jsonrpc": "2.0", "id": 2, "result": {}})

    def test_parse_errors_do_not_break_either_framing(self):
        for separator in (None, b"\r\n"):
            with self.subTest(separator=separator):
                replies = self.exchange(b"{broken", b"\xff", request("ping", 1), separator=separator)
                self.assertEqual([reply["id"] for reply in replies], [None, None, 1])
                self.assertEqual([reply["error"]["code"] for reply in replies[:2]], [-32700, -32700])
                self.assertEqual(replies[2]["result"], {})

    def test_health_with_codex_override(self):
        (self.codex_home / "config.toml").write_text("", encoding="utf-8")
        (self.codex_home / "magpie-models.json").write_text(
            '{"models": [{"slug": "ag/gpt-6.2-sol"}, {"slug": "ag/gpt-6.2-astra"}]}', encoding="utf-8",
        )
        response, = self.exchange(call("codex_health"))
        payload = self.result_payload(response)
        self.assertEqual(payload["codex_bin"], str(self.binary))
        self.assertEqual(payload["version"], "codex 1.2.3 测试")
        self.assertIs(payload["config_exists"], True)
        self.assertIsInstance(payload["gateway_reachable"], bool)
        self.assertEqual(payload["models"], {"ag/gpt-6.2-sol": True, "ag/gpt-6.2-astra": True})
        self.assertEqual(payload["diagnostics"], [])

    def test_health_checks_only_models_routed_to_codex(self):
        stages = default_stages()
        stages["plan"].update(executor="codex", model="workbuddy/glm-5.3")
        stages["implement"].update(executor="agy", model="agy/local")
        stages["review"]["model"] = "removed/model"
        (self.codex_home / "magpie-models.json").write_text(json.dumps({"models": [
            {"id": "workbuddy/glm-5.3", "description": "removed/model"},
            {"slug": "agy/local", "removed/model": True},
        ]}), encoding="utf-8")
        saved, checked = self.exchange(call("codex_save_routing", stages=stages, custom_models=["removed/model"]),
                                       call("codex_health"))
        self.result_payload(saved)
        payload = self.result_payload(checked)
        self.assertEqual(payload["models"], {"workbuddy/glm-5.3": True, "removed/model": False})
        self.assertEqual(payload["routing_summary"], {
            "plan": {"executor": "codex", "model": "workbuddy/glm-5.3"},
            "implement": {"executor": "agy", "model": "agy/local"},
            "review": {"executor": "codex", "model": "removed/model"},
        })
        self.assertEqual(payload["diagnostics"], [])
        self.assertEqual([json.loads(line) for line in self.launch_log.read_text(encoding="utf-8").splitlines()],
                         [["--version"]])

    def test_health_reports_config_and_local_catalog_failures(self):
        (self.codex_home / "config.toml").mkdir()
        (self.codex_home / "magpie-models.json").write_text("{invalid", encoding="utf-8")
        response, = self.exchange(call("codex_health"))
        payload = self.result_payload(response)
        self.assertEqual(payload["version"], "codex 1.2.3 测试")
        self.assertIs(payload["config_exists"], False)
        self.assertEqual(payload["models"], {"ag/gpt-6.2-sol": False, "ag/gpt-6.2-astra": False})
        config_error, model_error = payload["diagnostics"]
        self.assertEqual(config_error, "config.toml: not a regular file.")
        self.assertIn("magpie-models.json 无法读取或格式不合法", model_error)

    @unittest.skipUnless(os.name == "nt", "POSIX can find a home directory via the account database")
    def test_health_without_home_still_checks_configured_binary(self):
        no_home = dict.fromkeys(("HOME", "USERPROFILE", "HOMEDRIVE", "HOMEPATH"))
        for data_dir in (str(self.data_dir), "~/data"):
            with self.subTest(data_dir=data_dir):
                response, = self.exchange(call("codex_health"), overrides={**no_home, "CODEX_DISPATCH_DATA_DIR": data_dir})
                payload = self.result_payload(response)
                self.assertEqual(payload["codex_bin"], str(self.binary))
                self.assertEqual(payload["version"], "codex 1.2.3 测试")
                self.assertIs(payload["config_exists"], False)
                self.assertIsInstance(payload["gateway_reachable"], bool)
                self.assertEqual(payload["models"], {"ag/gpt-6.2-sol": False, "ag/gpt-6.2-astra": False})
                self.assertTrue(any("User home directory is unavailable" in entry for entry in payload["diagnostics"]))
                if data_dir.startswith("~"):
                    self.assertTrue(any("数据目录无法解析" in entry for entry in payload["diagnostics"]))

    def test_health_with_missing_codex(self):
        for override in (None, str(self.workdir / "missing.exe")):
            with self.subTest(override=override):
                response, = self.exchange(call("codex_health"), overrides={"CODEX_BIN": override})
                payload = self.result_payload(response, is_error=True)
                self.assertIsNone(payload["codex_bin"])
                self.assertIsNone(payload["version"])
                self.assertIs(payload["config_exists"], False)
                self.assertEqual(payload["models"], {"ag/gpt-6.2-sol": False, "ag/gpt-6.2-astra": False})
                self.assertEqual(payload["diagnostics"], ["未找到本地模型清单 magpie-models.json。"])

    @unittest.skipUnless(os.name == "nt", "WindowsApps discovery is Windows-only")
    def test_resolve_skips_windowsapps_without_program_files_env(self):
        binary = Path(self.env["PROGRAMFILES"]) / "WindowsApps/OpenAI.Codex_1.2.3_x64/app/resources/codex.exe"
        self.install_native_python(binary)
        response, = self.exchange(call("codex_health"), overrides={"CODEX_BIN": None})
        self.assertEqual(self.result_payload(response)["codex_bin"], str(binary))
        response, = self.exchange(
            call("codex_health"), overrides={"CODEX_BIN": None, "PROGRAMFILES": None, "PROGRAMW6432": None},
        )
        self.assertIsNone(self.result_payload(response, is_error=True)["codex_bin"])

    @unittest.skipUnless(os.name == "nt", "WindowsApps and registry discovery are Windows-only")
    def test_desktop_probe_reports_read_errors_without_duplicate_diagnostics(self):
        import winreg

        key_path = fr"Software\codex_tri_model_test_{os.getpid()}_{uuid4().hex}"
        windows_apps = Path(self.env["PROGRAMFILES"]) / "WindowsApps"
        diagnostics = []
        with mock.patch.dict(os.environ, self.env):
            self.assertIsNone(bridge.resolve_desktop_codex(diagnostics, packages_key=key_path))
            self.assertEqual(diagnostics, [])

        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, key_path):
            self.addCleanup(winreg.DeleteKey, winreg.HKEY_CURRENT_USER, key_path)
        powershell = bridge.windows_system_executable("WindowsPowerShell/v1.0/powershell.exe")
        self.assertIsNotNone(powershell)
        acl_script = r"""
$ErrorActionPreference = 'Stop'
$rights = [System.Security.AccessControl.RegistryRights]::ReadPermissions -bor [System.Security.AccessControl.RegistryRights]::ChangePermissions
$key = [Microsoft.Win32.Registry]::CurrentUser.OpenSubKey(
    $env:CODEX_TEST_REGISTRY_KEY, [Microsoft.Win32.RegistryKeyPermissionCheck]::ReadWriteSubTree, $rights)
try {
    $acl = $key.GetAccessControl()
    $sid = [System.Security.Principal.WindowsIdentity]::GetCurrent().User
    $acl.AddAccessRule([System.Security.AccessControl.RegistryAccessRule]::new($sid, 'EnumerateSubKeys', 'Deny'))
    $key.SetAccessControl($acl)
} finally { $key.Dispose() }
"""
        applied = subprocess.run(
            [str(powershell), "-NoProfile", "-NonInteractive", "-Command", acl_script],
            env={**os.environ, "CODEX_TEST_REGISTRY_KEY": key_path}, capture_output=True, timeout=10,
        )
        self.assertEqual(applied.returncode, 0, applied.stderr)
        windows_apps.write_text("not a directory", encoding="utf-8")
        with mock.patch.dict(os.environ, self.env):
            self.assertIsNone(bridge.resolve_desktop_codex(diagnostics, packages_key=key_path))
        directory_warning, registry_warning = diagnostics
        self.assertIn(f"无法读取 Codex 桌面端安装目录 {windows_apps}", directory_warning)
        self.assertIn(f"无法打开 Codex 桌面端注册表项 HKCU\\{key_path}", registry_warning)

        response, = self.exchange(call("codex_get_routing"), overrides={"CODEX_BIN": None})
        payload = self.result_payload(response)
        self.assertIsNone(payload["codex_runtimes"]["desktop"])
        self.assertEqual(payload["warnings"].count(directory_warning), 1)

    @unittest.skipUnless(os.name == "nt", "Registry enumeration is Windows-only")
    def test_desktop_probe_distinguishes_registry_enum_end_from_failure(self):
        import winreg

        key_path = fr"Software\codex_tri_model_test_{os.getpid()}_{uuid4().hex}"
        windows_apps = Path(self.env["PROGRAMFILES"]) / "WindowsApps"
        package_root = windows_apps / "OpenAI.Codex_1.2.3_x64"
        diagnostics = []
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, key_path) as key:
            self.addCleanup(winreg.DeleteKey, winreg.HKEY_CURRENT_USER, key_path)
            self.assertEqual(bridge._desktop_registry_bins(key, windows_apps, diagnostics), [])
            self.assertEqual(diagnostics, [])
            with winreg.CreateKey(key, package_root.name) as package:
                self.addCleanup(winreg.DeleteKey, winreg.HKEY_CURRENT_USER, f"{key_path}\\{package_root.name}")
                winreg.SetValueEx(package, "PackageRootFolder", 0, winreg.REG_SZ, str(package_root))
            self.assertEqual(bridge._desktop_registry_bins(key, windows_apps, diagnostics),
                             [package_root / "app/resources/codex.exe"])
            self.assertEqual(diagnostics, [])

        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key_path, 0, winreg.KEY_QUERY_VALUE) as key:
            self.assertEqual(bridge._desktop_registry_bins(key, windows_apps, diagnostics), [])
        warning, = diagnostics
        self.assertIn("无法枚举 Codex 桌面端注册表包", warning)

    @unittest.skipUnless(os.name == "nt", "WindowsApps and registry discovery are Windows-only")
    def test_desktop_probe_omits_windowsapps_access_warning_on_registry_hit(self):
        import winreg

        key_path = fr"Software\codex_tri_model_test_{os.getpid()}_{uuid4().hex}"
        windows_apps = Path(self.env["PROGRAMFILES"]) / "WindowsApps"
        package_root = windows_apps / "OpenAI.Codex_1.2.3_x64"
        binary = package_root / "app/resources/codex.exe"
        self.install_native_python(binary)
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, key_path) as key:
            self.addCleanup(winreg.DeleteKey, winreg.HKEY_CURRENT_USER, key_path)
            with winreg.CreateKey(key, package_root.name) as package:
                self.addCleanup(winreg.DeleteKey, winreg.HKEY_CURRENT_USER, f"{key_path}\\{package_root.name}")
                winreg.SetValueEx(package, "PackageRootFolder", 0, winreg.REG_SZ, str(package_root))

        access_denied = PermissionError(13, "Access is denied", str(windows_apps), 5)
        diagnostics = []
        with mock.patch.dict(os.environ, self.env), mock.patch.object(Path, "iterdir", side_effect=access_denied):
            self.assertEqual(bridge.resolve_desktop_codex(diagnostics, packages_key=key_path), binary)
        self.assertEqual(diagnostics, [])

    def test_batch_file_override_is_rejected_cleanly(self):
        for suffix in (".cmd", ".BAT"):
            with self.subTest(suffix=suffix):
                batch = self.binary.with_suffix(suffix)
                batch.write_bytes(b"@echo off\r\n")
                replies = self.exchange(
                    call("codex_implement", workdir=str(self.workdir), task_brief="Task"),
                    call("codex_health"), request("ping", 2), overrides={"CODEX_BIN": str(batch)},
                )
                for response in replies[:2]:
                    payload = self.result_payload(response, is_error=True)
                    self.assertEqual(payload["error"], "Codex binary not found.")
                    self.assertIn("CODEX_BIN cannot point to a .cmd or .bat file", payload["diagnostics"][0])
                self.assertEqual(replies[2]["result"], {})

    def test_batch_override_does_not_hide_native_path_fallback(self):
        batch = self.binary.with_name("codex.cmd")
        batch.write_bytes(b'@echo off\r\necho ran > "%~dp0executed.txt"\r\n')
        binary = self.workdir.parent / "native tools" / ("codex.exe" if os.name == "nt" else "codex")
        self.install_native_python(binary)
        response, = self.exchange(call("codex_health"), overrides={
            "CODEX_BIN": str(batch), "PATH": os.pathsep.join(map(str, (batch.parent, binary.parent))),
        })
        payload = self.result_payload(response)
        self.assertEqual(payload["codex_bin"], str(binary))
        self.assertTrue(payload["version"].startswith("Python 3."))
        self.assertIn("CODEX_BIN cannot point to a .cmd or .bat file", payload["diagnostics"][0])
        self.assertFalse(batch.with_name("executed.txt").exists())

    def test_non_executable_override_does_not_hide_native_path_fallback(self):
        text = self.binary.with_suffix(".txt")
        text.write_text("Not an executable", encoding="utf-8")
        text.chmod(0o644)
        binary = self.workdir.parent / "native tools" / ("codex.exe" if os.name == "nt" else "codex")
        self.install_native_python(binary)
        response, = self.exchange(call("codex_health"), overrides={"CODEX_BIN": str(text), "PATH": str(binary.parent)})
        payload = self.result_payload(response)
        self.assertEqual(Path(payload["codex_bin"]), binary)
        self.assertTrue(payload["version"].startswith("Python 3."))
        self.assertTrue(any("CODEX_BIN is not executable" in entry and str(text) in entry
                            for entry in payload["diagnostics"]))

    @unittest.skipUnless(os.name == "nt", "Windows batch discovery is Windows-only")
    def test_path_prefers_valid_native_binary_and_skips_batch_file(self):
        batch = self.binary.with_name("codex.cmd")
        batch.write_bytes(b'@echo off\r\necho ran > "%~dp0executed.txt"\r\n')
        binary = batch.with_suffix(".exe")
        overrides = {"CODEX_BIN": None, "PATH": str(batch.parent), "PATHEXT": ".CMD;.EXE;.COM;.BAT"}
        for native in ("missing", "invalid", "valid"):
            with self.subTest(native=native):
                if native == "invalid":
                    binary.touch()
                elif native == "valid":
                    self.install_native_python(binary)
                response, = self.exchange(call("codex_health"), overrides=overrides)
                payload = self.result_payload(response, is_error=native != "valid")
                diagnostics = payload["diagnostics"]
                skipped = f"Found batch file on PATH; skipping it for safety: {batch}"
                self.assertTrue(any("magpie-models.json" in warning for warning in diagnostics))
                if native == "valid":
                    self.assertEqual(payload["codex_bin"], str(binary))
                    self.assertTrue(payload["version"].startswith("Python 3."))
                    self.assertNotIn(skipped, diagnostics)
                else:
                    self.assertIsNone(payload["codex_bin"])
                    self.assertIsNone(payload["version"])
                    self.assertEqual(diagnostics.count(skipped), 1)
                if native == "invalid":
                    self.assertTrue(any("无法识别为可用的 Windows 可执行文件" in warning
                                        for warning in diagnostics))
                self.assertFalse(batch.with_name("executed.txt").exists())

    @unittest.skipUnless(os.name == "nt", "Windows executable image validation is Windows-only")
    def test_path_skips_text_and_truncated_images_before_valid_native_binary(self):
        binary = self.workdir / "valid native tools/codex.exe"
        self.install_native_python(binary)
        with binary.open("rb") as image:
            header = image.read(4096)
        corrupt = []
        for directory, content in (
            ("text", b"Nonempty plain text"),
            ("truncated DOS header", header[:64]),
            ("truncated PE headers", header[:512]),
            ("truncated PE sections", header),
        ):
            candidate = self.workdir / directory / "codex.exe"
            candidate.parent.mkdir()
            candidate.write_bytes(content)
            corrupt.append(candidate)

        path_dirs = [str(candidate.parent) for candidate in corrupt]
        for extra in ([], [str(binary.parent)]):
            with self.subTest(valid_binary_on_path=bool(extra)):
                response, = self.exchange(call("codex_health"), overrides={
                    "CODEX_BIN": None, "PATH": os.pathsep.join(path_dirs + extra),
                })
                payload = self.result_payload(response, is_error=not extra)
                self.assertEqual(payload["codex_bin"], str(binary) if extra else None)
                if extra:
                    self.assertTrue(payload["version"].startswith("Python 3."))
                for candidate in corrupt:
                    self.assertTrue(any(str(candidate) in entry and "无法识别为可用的 Windows 可执行文件" in entry
                                        for entry in payload["diagnostics"]), payload["diagnostics"])

    @unittest.skipUnless(os.name == "nt", "Windows npm shims are Windows-only")
    def test_resolve_cli_codex_probes_global_npm_shim_layouts(self):
        batch = self.binary.with_name("codex.cmd")
        batch.write_bytes(b"@echo off\r\n")
        npm_dir = batch.parent / "node_modules" / "@openai"
        packaged_paths = (
            "codex/vendor/x86_64-pc-windows-msvc/codex/codex.exe",
            "codex/node_modules/@openai/codex-win32-x64/vendor/x86_64-pc-windows-msvc/codex/codex.exe",
            "codex-win32-arm64/vendor/aarch64-pc-windows-msvc/codex/codex.exe",
            "codex/bin/codex.exe",
        )
        with mock.patch.dict(os.environ, {"PATH": str(batch.parent)}):
            for packaged_path in packaged_paths:
                with self.subTest(packaged_path=packaged_path):
                    binary = npm_dir / packaged_path
                    self.install_native_python(binary)
                    diagnostics = []
                    self.assertEqual(bridge.resolve_cli_codex(diagnostics), binary)
                    self.assertEqual(diagnostics, [])
                    binary.unlink()
            diagnostics = []
            self.assertIsNone(bridge.resolve_cli_codex(diagnostics))
            self.assertEqual(diagnostics, [f"Found batch file on PATH; skipping it for safety: {batch}"])

    @unittest.skipUnless(os.name == "nt", "Windows npm shims are Windows-only")
    def test_path_resolves_project_npm_shim_after_skipping_earlier_empty_shim(self):
        first_shim = self.binary.with_name("codex.cmd")
        first_shim.write_bytes(b"@echo off\r\n")
        npm_dir = self.workdir / "node_modules"
        project_shim = npm_dir / ".bin" / "codex.bat"
        project_shim.parent.mkdir(parents=True)
        project_shim.write_bytes(b"@echo off\r\n")
        binary = npm_dir / "@openai/codex-win32-x64/vendor/x86_64-pc-windows-msvc/codex/codex.exe"
        self.install_native_python(binary)

        for path_dirs in ((project_shim.parent,), (first_shim.parent, project_shim.parent)):
            with self.subTest(path_dirs=path_dirs):
                response, = self.exchange(call("codex_get_routing"), overrides={
                    "CODEX_BIN": None, "PATH": os.pathsep.join(map(str, path_dirs)),
                })
                payload = self.result_payload(response)
                self.assertEqual(payload["codex_runtimes"]["cli"], str(binary))
                self.assertEqual(payload["codex_runtimes"]["active"], str(binary))
                skipped = [warning for warning in payload["warnings"]
                           if warning.startswith("Found batch file on PATH; skipping it for safety: ")]
                expected = [f"Found batch file on PATH; skipping it for safety: {first_shim}"]
                self.assertEqual(skipped, expected if len(path_dirs) == 2 else [])
                self.assertFalse(self.launch_log.exists())

    def test_python_override_preserves_literal_shell_metacharacters_in_workdir(self):
        workdir = self.workdir / "spaces & echo marker %COMSPEC% 中文"
        workdir.mkdir()
        response, = self.exchange(call("codex_implement", workdir=str(workdir), task_brief="Task"))
        payload = self.result_payload(response)
        argv = json.loads(payload["last_message"])["argv"]
        self.assertEqual(argv[argv.index("-C") + 1], str(workdir.resolve()))

    def test_implement_allows_owned_edits_and_passes_exact_cli_arguments(self):
        brief = "实现功能，并保留中文输入。\n第二行"
        response, = self.exchange(
            call("codex_implement", workdir=str(self.workdir), task_brief=brief, files_owned=[r".\src\nested", "README.md"]),
            behavior={"writes": {"src/nested/代码.txt": "中文", "README.md": "readme", "src/.mypy_cache/state": "ignored"}},
        )
        payload = self.result_payload(response)
        self.assertEqual(payload["model"], "ag/gpt-6.2-sol")
        self.assertEqual(payload["returncode"], 0)
        self.assertEqual(payload["stderr_tail"], "诊断\n")
        self.assertEqual(payload["changed_files"], ["README.md", "src/nested/代码.txt"])
        self.assertEqual(payload["boundary_violations"], [])
        self.assertEqual((self.workdir / "src/nested/代码.txt").read_text(encoding="utf-8"), "中文")
        report = json.loads(payload["last_message"])
        self.assertEqual(report["prompt"], brief)
        sandbox = "danger-full-access" if os.name == "nt" else "workspace-write"
        self.assertEqual(payload["sandbox"], sandbox)
        output = report["argv"][-2]
        self.assertFalse(Path(output).exists())
        self.assertEqual(report["argv"], [
            "exec", "-m", "ag/gpt-6.2-sol", "--skip-git-repo-check", "--ephemeral", "--color", "never",
            "-C", str(self.workdir), "-s", sandbox, "-c", 'model_reasoning_effort="high"',
            "-c", 'web_search="disabled"', "-o", output, "-",
        ])

    def test_implement_reports_out_of_scope_edits_and_deletions(self):
        (self.workdir / "removed.txt").write_text("original", encoding="utf-8")
        (self.workdir / "modified.txt").write_text("original", encoding="utf-8")
        response, = self.exchange(
            call("codex_implement", workdir=str(self.workdir), task_brief="Implement", files_owned=["src"]),
            behavior={"writes": {"src/allowed.txt": "allowed", "src-other/added.txt": "new", "modified.txt": "changed"},
                      "deletes": ["removed.txt"]},
        )
        payload = self.result_payload(response, is_error=True)
        self.assertEqual(payload["changed_files"], ["modified.txt", "removed.txt", "src-other/added.txt", "src/allowed.txt"])
        self.assertEqual(payload["boundary_violations"], ["modified.txt", "removed.txt", "src-other/added.txt"])

    def test_implement_reports_unowned_empty_directory(self):
        response, = self.exchange(
            self.stage_call("implement", files_owned=["owned"]),
            behavior={"mkdirs": ["outside/empty", "owned/empty", ".venv"]},
        )
        payload = self.result_payload(response, is_error=True)
        self.assertEqual(payload["returncode"], 0)
        self.assertEqual(payload["changed_files"], ["outside/empty", "owned/empty"])
        self.assertEqual(payload["boundary_violations"], ["outside/empty"])

    @unittest.skipUnless(os.name == "nt", "Windows directory case matching is Windows-only")
    def test_files_owned_matches_case_in_verified_insensitive_directories(self):
        nested = self.workdir / "Nested"
        nested.mkdir()
        (nested / "Removed.txt").write_text("original", encoding="utf-8")
        response, = self.exchange(
            call("codex_implement", workdir=str(self.workdir), task_brief="Task",
                 files_owned=["nested/removed.TXT", "nested/added.TXT"]),
            behavior={"deletes": ["Nested/Removed.txt"], "writes": {"Nested/Added.txt": "new"}},
        )
        payload = self.result_payload(response)
        self.assertEqual(payload["changed_files"], ["Nested/Added.txt", "Nested/Removed.txt"])
        self.assertEqual(payload["boundary_violations"], [])

    @unittest.skipUnless(os.name == "nt", "Windows directory case sensitivity is Windows-only")
    def test_files_owned_distinguishes_case_in_case_sensitive_windows_directory(self):
        nested = self.workdir / "Nested"
        nested.mkdir()
        self.enable_windows_case_sensitivity(nested)
        (nested / "File.txt").write_text("original upper", encoding="utf-8")
        (nested / "file.txt").write_text("original lower", encoding="utf-8")
        response, = self.exchange(
            call("codex_implement", workdir=str(self.workdir), task_brief="Task", files_owned=["nested/File.txt"]),
            behavior={"writes": {"Nested/File.txt": "upper", "Nested/file.txt": "lower"}},
        )
        payload = self.result_payload(response, is_error=True)
        self.assertEqual(payload["changed_files"], ["Nested/File.txt", "Nested/file.txt"])
        self.assertEqual(payload["boundary_violations"], ["Nested/file.txt"])

    def test_files_owned_fails_closed_when_case_sensitivity_is_unknown(self):
        owned = {("Nested", "File.txt")}
        self.assertTrue(bridge.is_owned("Nested/File.txt", owned, set()))
        self.assertFalse(bridge.is_owned("Nested/file.txt", owned, set()))
        self.assertFalse(bridge.is_owned("nested/File.txt", owned, set()))

    def test_review_prepends_directive_and_uses_default_model(self):
        brief = "检查所有修改，不要写入。"
        response, = self.exchange(
            call("codex_review", workdir=str(self.workdir), review_brief=brief, sandbox="read-only",
                 reasoning_effort="xhigh", enable_web_search=True),
            behavior={"writes": {(".PIPELINE" if os.name == "nt" else ".pipeline") + "/cached.txt": "ignored"}},
            separator=b"\r\n",
        )
        payload = self.result_payload(response)
        self.assertEqual(payload["model"], "ag/gpt-6.2-astra")
        self.assertEqual(payload["sandbox"], "read-only")
        self.assertEqual(payload["returncode"], 0)
        self.assertEqual(payload["stderr_tail"], "诊断\n")
        self.assertGreaterEqual(payload["duration_sec"], 0)
        self.assertEqual(payload["unexpected_mutations"], [])
        report = json.loads(payload["last_message"])
        argv = report["argv"]
        self.assertEqual(argv[argv.index("-m") + 1], "ag/gpt-6.2-astra")
        self.assertEqual(argv[argv.index("-s") + 1], "read-only")
        self.assertIn("--ephemeral", argv)
        self.assertIn('model_reasoning_effort="xhigh"', argv)
        self.assertIn('web_search="live"', argv)
        self.assertEqual(report["prompt"], (
            "【只读冷启动审验铁律】你处于零历史上下文独立审验模式：严禁在工作目录内新建、修改或删除任何文件或目录；"
            "请直接检查真实文件与 git diff，实跑验证命令，按阻断/重要/轻微列出问题表，并在末尾输出 VERDICT: PASS 或 VERDICT: FAIL。"
            "\n\n" + brief
        ))

    def test_review_flags_mutations(self):
        (self.workdir / "source.py").write_text("original", encoding="utf-8")
        response, = self.exchange(
            call("codex_review", workdir=str(self.workdir), review_brief="Review"),
            behavior={"writes": {"source.py": "modified", "nested/new.txt": "new"}, "mkdirs": ["empty"]},
        )
        payload = self.result_payload(response, is_error=True)
        self.assertEqual(payload["returncode"], 0)
        self.assertEqual(payload["unexpected_mutations"], ["empty", "nested/new.txt", "source.py"])
        self.assertEqual(payload["sandbox"], "danger-full-access" if os.name == "nt" else "read-only")

    def test_review_flags_mutations_to_file_named_like_ignored_directory(self):
        (self.workdir / "node_modules").write_text("original", encoding="utf-8")
        response, = self.exchange(
            call("codex_review", workdir=str(self.workdir), review_brief="Review"),
            behavior={"writes": {"node_modules": "modified"}},
        )
        payload = self.result_payload(response, is_error=True)
        self.assertEqual(payload["returncode"], 0)
        self.assertEqual(payload["unexpected_mutations"], ["node_modules"])

    def test_audits_do_not_ignore_uppercase_source_in_case_sensitive_directory(self):
        nested = self.workdir / "Nested"
        nested.mkdir()
        if os.name == "nt":
            self.enable_windows_case_sensitivity(nested)
        uppercase = "Nested/NODE_MODULES/source.py"
        lowercase = "Nested/node_modules/cache.py"
        for name in (uppercase, lowercase):
            path = self.workdir / name
            path.parent.mkdir()
            path.write_text("original", encoding="utf-8")
        for name, options, field in (
            ("codex_review", {"review_brief": "Review"}, "unexpected_mutations"),
            ("codex_implement", {"task_brief": "Task", "files_owned": ["allowed.py"]}, "boundary_violations"),
        ):
            with self.subTest(tool=name):
                response, = self.exchange(
                    call(name, workdir=str(self.workdir), **options),
                    behavior={"writes": {uppercase: name, lowercase: name}},
                )
                payload = self.result_payload(response, is_error=True)
                self.assertEqual(payload["returncode"], 0)
                self.assertEqual(payload[field], [uppercase])
                if name == "codex_implement":
                    self.assertEqual(payload["changed_files"], [uppercase])

    def test_output_file_errors_do_not_hide_workspace_mutations(self):
        source = self.workdir / "source.py"
        for name, options, field in (
            ("codex_review", {"review_brief": "Review"}, "unexpected_mutations"),
            ("codex_implement", {"task_brief": "Task", "files_owned": ["allowed.py"]}, "boundary_violations"),
        ):
            with self.subTest(tool=name), self.stream({
                "writes": {"source.py": "modified"}, "replace_output_with_directory": True,
            }) as (send, receive):
                source.write_text("original", encoding="utf-8")
                send(call(name, workdir=str(self.workdir), **options))
                payload = self.result_payload(receive(), is_error=True)
                output_directory, = self.messages.iterdir()
                output_directory.rmdir()
                self.assertEqual(payload["returncode"], 0)
                self.assertEqual(payload["last_message"], "")
                for action in ("read", "clean up"):
                    message = f"Could not {action} Codex output file"
                    self.assertIn(message, payload["output_error"])
                    self.assertTrue(any(entry.startswith(message) for entry in payload["diagnostics"]))
                self.assertEqual(payload[field], ["source.py"])
                if name == "codex_implement":
                    self.assertEqual(payload["changed_files"], ["source.py"])

    def test_missing_output_file_does_not_hide_workspace_mutations(self):
        (self.workdir / "source.py").write_text("original", encoding="utf-8")
        response, = self.exchange(
            call("codex_review", workdir=str(self.workdir), review_brief="Review"),
            behavior={"writes": {"source.py": "modified"}, "remove_output": True},
        )
        payload = self.result_payload(response, is_error=True)
        self.assertEqual(payload["returncode"], 0)
        self.assertIn("Could not read Codex output file", payload["output_error"])
        self.assertEqual(payload["unexpected_mutations"], ["source.py"])

    def test_launch_error_does_not_skip_workspace_audit(self):
        binary = self.binary.with_suffix(".exe")
        if os.name == "nt":
            self.install_native_python(binary)
            image = bytearray(binary.read_bytes())
            pe_offset, = struct.unpack_from("<I", image, 0x3C)
            # CreateProcess rejects Native subsystem images after PE discovery succeeds.
            image_subsystem_native = 1
            struct.pack_into("<H", image, pe_offset + 24 + 68, image_subsystem_native)
            binary.write_bytes(image)
        else:
            binary.write_text("Invalid executable format", encoding="utf-8")
            binary.chmod(0o755)
        self.assertEqual(bridge.executable_file(binary), binary)
        review, implement = self.exchange(
            call("codex_review", workdir=str(self.workdir), review_brief="Review"),
            call("codex_implement", workdir=str(self.workdir), task_brief="Task", files_owned=["allowed.py"]),
            overrides={"CODEX_BIN": str(binary)},
        )
        review_payload = self.result_payload(review, is_error=True)
        self.assertRegex(review_payload["error"], r"^\[(?:WinError|Errno) \d+\]")
        self.assertEqual(review_payload["unexpected_mutations"], [])
        implement_payload = self.result_payload(implement, is_error=True)
        self.assertRegex(implement_payload["error"], r"^\[(?:WinError|Errno) \d+\]")
        self.assertEqual(implement_payload["changed_files"], [])
        self.assertEqual(implement_payload["boundary_violations"], [])

    def test_review_reports_all_deletions_when_workdir_disappears(self):
        for files in (["first.txt", "second.txt"], []):
            with self.subTest(files=files):
                self.workdir.mkdir(exist_ok=True)
                for name in files:
                    (self.workdir / name).write_text("original", encoding="utf-8")
                response, ping = self.exchange(
                    call("codex_review", workdir=str(self.workdir), review_brief="Review"), request("ping", 2),
                    behavior={"deletes": files, "remove_workdir": True},
                )
                payload = self.result_payload(response, is_error=True)
                self.assertFalse(self.workdir.exists())
                self.assertEqual(payload["returncode"], 0)
                self.assertEqual(payload["unexpected_mutations"], files)
                self.assertIn("Workdir disappeared", payload["error"])
                self.assertEqual(payload["stderr_tail"], "诊断\n")
                self.assertEqual(ping["result"], {})

    def test_review_reports_incomplete_audit_when_workdir_cannot_be_scanned(self):
        response, = self.exchange(
            call("codex_review", workdir=str(self.workdir), review_brief="Review"),
            behavior={"remove_workdir": True, "replace_workdir_with_file": True},
        )
        payload = self.result_payload(response, is_error=True)
        self.assertIn("Workspace audit incomplete", payload["audit_error"])
        self.assertIn("Workdir root was replaced", payload["audit_error"])
        self.assertEqual(payload["error"], payload["audit_error"])
        self.assertNotIn("unexpected_mutations", payload)
        self.assertEqual(payload["returncode"], 0)
        self.assertEqual(payload["stderr_tail"], "诊断\n")
        self.assertIn("Review", json.loads(payload["last_message"])["prompt"])

    def test_review_rejects_recreated_root_with_identical_files(self):
        files = {"source.py": "identical contents"}
        source = self.workdir / "source.py"
        source.write_text(files[source.name], encoding="utf-8")
        response, = self.exchange(
            call("codex_review", workdir=str(self.workdir), review_brief="Review"),
            behavior={"recreate_workdir": files},
        )
        payload = self.result_payload(response, is_error=True)
        self.assertEqual(payload["returncode"], 0)
        self.assertIn("Workdir root was replaced", payload["audit_error"])
        self.assertNotIn("unexpected_mutations", payload)
        self.assertEqual(source.read_text(encoding="utf-8"), files[source.name])

    def test_review_rejects_root_replaced_with_directory_link(self):
        response, = self.exchange(
            call("codex_review", workdir=str(self.workdir), review_brief="Review"),
            behavior={"remove_workdir": True, "replace_workdir_with_link": str(self.home)},
        )
        payload = self.result_payload(response, is_error=True)
        self.assertEqual(payload["returncode"], 0)
        self.assertIn("Workdir root was replaced", payload["audit_error"])
        self.assertNotIn("unexpected_mutations", payload)
        self.assertEqual(self.workdir.resolve(), self.home)

    @unittest.skipUnless(os.name == "nt", "Win32 file indices are Windows-only")
    def test_win32_root_identity_changes_after_directory_recreation(self):
        identity = bridge.windows_workdir_identity(self.workdir)
        self.assertNotEqual(identity[1], 0)
        self.assertEqual(bridge.windows_workdir_identity(self.workdir), identity)
        self.workdir.rmdir()
        self.workdir.mkdir()
        self.assertNotEqual(bridge.windows_workdir_identity(self.workdir), identity)

    def test_review_flags_read_only_mutations(self):
        source = self.workdir / "source.py"
        source.write_text("unchanged", encoding="utf-8")
        source.chmod(0o644)
        self.addCleanup(source.chmod, 0o644)
        response, = self.exchange(
            call("codex_review", workdir=str(self.workdir), review_brief="Review"),
            behavior={"chmod": {"source.py": 0o444}},
        )
        payload = self.result_payload(response, is_error=True)
        self.assertEqual(payload["returncode"], 0)
        self.assertEqual(payload["unexpected_mutations"], ["source.py"])
        self.assertEqual(source.read_text(encoding="utf-8"), "unchanged")
        self.assertFalse(source.stat().st_mode & stat.S_IWRITE)

    def test_timeout_stops_child_and_server_still_answers_ping(self):
        payload = self.assert_timeout_and_ping({"sleep": True})
        self.assertIn("Child started without reading stdin.", payload["stderr_tail"])
        self.assertNotEqual(payload["returncode"], 0)

    def test_timeout_kills_pipe_holding_grandchild_after_launcher_exits(self):
        with socket.create_server(("127.0.0.1", 0)) as listener:
            listener.settimeout(3)
            payload = self.assert_timeout_and_ping({"grandchild_port": listener.getsockname()[1]})
            connection, _ = listener.accept()
            with connection:
                connection.settimeout(3)
                try:
                    received = connection.recv(1)
                except ConnectionResetError:
                    received = b""
                self.assertEqual(received, b"")
        self.assertIn("Launcher exited without waiting for its child.", payload["stderr_tail"])
        self.assertEqual(payload["returncode"], 0)

    def assert_timeout_and_ping(self, behavior):
        with self.stream(behavior) as (send, receive):
            started = time.monotonic()
            send(call("codex_implement", workdir=str(self.workdir), task_brief="Sleep " * 32768, timeout_sec=1))
            payload = self.result_payload(receive(timeout=8), is_error=True)
            self.assertLess(time.monotonic() - started, 8)
            self.assertIs(payload["timed_out"], True)
            self.assertIn("timed out after 1s", payload["error"])
            self.assertEqual(list(self.messages.iterdir()), [])
            send(request("ping", 2))
            self.assertEqual(receive(), {"jsonrpc": "2.0", "id": 2, "result": {}})
        return payload

    def test_bad_workdir_returns_tool_error_and_server_stays_up(self):
        for name, brief in (("codex_implement", "task_brief"), ("codex_review", "review_brief")):
            with self.subTest(tool=name):
                response, ping = self.exchange(
                    call(name, workdir=str(self.workdir / "missing"), **{brief: "Inspect"}), request("ping", 2),
                )
                self.assertIn("workdir", self.result_payload(response, is_error=True)["error"])
                self.assertEqual(ping["result"], {})

    def test_invalid_execution_arguments_are_rejected(self):
        for options in ({"files_owned": ["src/../../outside"]}, {"files_owned": [""]},
                        {"sandbox": "read-only"}, {"reasoning_effort": "ultra"}, {"timeout_sec": True},
                        {"timeout_sec": 0}, {"timeout_sec": 3601}, {"model": " "}, {"enable_web_search": 1}):
            with self.subTest(options=options):
                response, = self.exchange(call("codex_implement", workdir=str(self.workdir), task_brief="Task", **options))
                self.result_payload(response, is_error=True)
        replies = self.exchange(
            request("tools/call", 2, name="no_such_tool"),
            request("tools/call", 3, name="codex_health", arguments=[]),
        )
        self.assertEqual([reply["error"]["code"] for reply in replies], [-32602, -32602])

    def test_files_owned_rejects_traversal_root_and_anchored_paths(self):
        for paths in (["a/../", "."], ["a/../"], ["."], ["./"], [""], [r"a\..\file"],
                      ["/absolute"], [r"\absolute"], [r"C:\absolute"], ["C:relative"], [r"\\host\share"]):
            with self.subTest(paths=paths):
                response, = self.exchange(call(
                    "codex_implement", workdir=str(self.workdir), task_brief="Task", files_owned=paths,
                ))
                self.assertIn("files_owned", self.result_payload(response, is_error=True)["error"])

    def test_nonzero_returncode_is_error_without_mutations(self):
        response, = self.exchange(
            call("codex_implement", workdir=str(self.workdir), task_brief="Task"),
            behavior={"returncode": 7},
        )
        payload = self.result_payload(response, is_error=True)
        self.assertEqual(payload["returncode"], 7)
        self.assertEqual(payload["boundary_violations"], [])
        self.assertIs(payload["timed_out"], False)
        self.assertIn("Codex 执行失败；若所选模型已下线，请在模型调度面板更换模型或切回 AGY 直接执行。",
                      payload["diagnostics"])
        self.assertEqual(len(self.launch_log.read_text(encoding="utf-8").splitlines()), 1)

    def test_runtime_selection_and_custom_validation(self):
        stages = bridge.default_routing()["stages"]
        # custom 模式缺少路径应报错
        bad_resp, = self.exchange(
            call("codex_save_routing", stages=stages, codex_runtime="custom", codex_custom_path="   "),
        )
        self.assertIn("codex_custom_path", self.result_payload(bad_resp, is_error=True)["error"])

        relative_path = self.binary.relative_to(self.workdir.parent)
        for custom_path in (str(relative_path), r"~\foo.exe", "~/foo.exe"):
            with self.subTest(custom_path=custom_path):
                bad_resp, = self.exchange(call(
                    "codex_save_routing", stages=stages, codex_runtime="custom", codex_custom_path=custom_path,
                ))
                self.assertIn("必须填写完整绝对路径", self.result_payload(bad_resp, is_error=True)["error"])
                self.assertFalse((self.data_dir / "routing.json").exists())

        # 指定 custom 可执行脚本应被保存并在 resolve_codex 中选中
        custom_bin = self.home / "custom_codex.py"
        custom_bin.write_text("print('ok')\n", encoding="utf-8")
        save_resp, get_resp = self.exchange(
            call(
                "codex_save_routing",
                stages=stages,
                codex_runtime="custom",
                codex_custom_path=str(custom_bin),
                sync_codex_config=False,
            ),
            call("codex_get_routing"),
        )
        saved = self.result_payload(save_resp)
        self.assertEqual(saved["routing"]["codex_runtime"], "custom")
        self.assertEqual(saved["routing"]["codex_custom_path"], str(custom_bin))
        fetched = self.result_payload(get_resp)
        self.assertEqual(fetched["routing"]["codex_runtime"], "custom")
        self.assertIn("codex_runtimes", fetched)
        with mock.patch.dict(os.environ, {"CODEX_BIN": ""}):
            diagnostics = []
            resolved = bridge.resolve_codex(diagnostics, "custom", str(custom_bin))
            self.assertEqual(resolved, custom_bin.absolute())

    def test_resolve_custom_runtime_rejects_tilde_before_expansion(self):
        (self.home / "good.py").touch()
        with mock.patch.dict(os.environ, self.env):
            for custom_path in (r"~\good.py", "~/good.py"):
                with self.subTest(custom_path=custom_path):
                    diagnostics = []
                    self.assertIsNone(bridge.resolve_selected_runtime_binary("custom", custom_path, diagnostics))
                    warning, = diagnostics
                    self.assertIn("必须填写完整绝对路径", warning)

    def test_sync_codex_toml_updates_top_level_and_preserves_sections(self):
        codex_dir = self.home / ".codex"
        codex_dir.mkdir(parents=True, exist_ok=True)
        cfg = codex_dir / "config.toml"
        cfg.write_text(
            '  model\t=  \'old#model\'  # model comment\n'
            'review_model = "old/review"\n'
            'model_reasoning_effort = "low"\n'
            '# magpie comment\n'
            '"untouched" = [nan, -nan]\n'
            'openai_base_url = "http://127.0.0.1:3425/backend-api/codex"\n'
            '\n'
            '[desktop]\n'
            'model = "must-not-change"\n'
            'notes = """\n'
            'model = "example inside a string"\n'
            '"""\n'
            'appearanceTheme = "dark"\n',
            encoding="utf-8",
        )
        routing = bridge.default_routing()
        routing["stages"]["implement"]["model"] = "workbuddy-ai/deepseek-v4.1-flash"
        routing["stages"]["implement"]["reasoning_effort"] = "high"
        routing["stages"]["review"]["model"] = "ag/gpt-6.2-astra"
        routing["sync_codex_config"] = True
        warnings = []
        synced = bridge.sync_codex_toml(codex_dir, routing, warnings)
        self.assertTrue(synced)
        self.assertEqual(warnings, [])
        updated = cfg.read_text(encoding="utf-8")
        self.assertIn('  model\t=  "workbuddy-ai/deepseek-v4.1-flash"  # model comment\n', updated)
        self.assertIn('review_model = "ag/gpt-6.2-astra"\n', updated)
        self.assertIn('model_reasoning_effort = "high"\n', updated)
        self.assertIn('openai_base_url = "http://127.0.0.1:3425/backend-api/codex"\n', updated)
        self.assertIn('[desktop]\nmodel = "must-not-change"\n', updated)
        self.assertIn('"untouched" = [nan, -nan]\n', updated)
        self.assertEqual(tomllib.loads(updated)["desktop"]["notes"], 'model = "example inside a string"\n')

        routing["stages"]["review"]["model"] = "new/review"
        response, = self.exchange(call(
            "codex_save_routing", stages=routing["stages"], sync_codex_config=True,
        ))
        self.assertIs(self.result_payload(response)["synced_codex_config"], True)
        self.assertEqual(cfg.read_text(encoding="utf-8"), updated.replace("ag/gpt-6.2-astra", "new/review"))

    def test_sync_same_values_preserves_original_toml_lines(self):
        toml_path = self.codex_home / "config.toml"
        original = (
            b"  model\t= 'ag/gpt-6.2-sol'  # model comment\r\n"
            b'model_reasoning_effort = "high"\t# effort comment\r\n'
            b'review_model="ag/gpt-6.2-astra" # review comment'
        )
        toml_path.write_bytes(original)
        previous = self.home / "previous config.toml"
        os.link(toml_path, previous)

        response, = self.exchange(call("codex_save_routing", stages=default_stages(), sync_codex_config=True))
        self.assertIs(self.result_payload(response)["synced_codex_config"], True)
        self.assertEqual(toml_path.read_bytes(), original)
        self.assertTrue(toml_path.samefile(previous))

    @unittest.skipUnless(os.name == "nt", "The Windows read-only attribute blocks replacement")
    def test_sync_readonly_toml_blocks_routing_save(self):
        routing_path = self.data_dir / "routing.json"
        bridge.write_routing(routing_path, bridge.default_routing())
        previous_routing = routing_path.read_bytes()
        toml_path = self.codex_home / "config.toml"
        original = b'model = "old/model"\r\n'
        toml_path.write_bytes(original)
        toml_path.chmod(stat.S_IREAD)
        self.addCleanup(toml_path.chmod, stat.S_IREAD | stat.S_IWRITE)

        response, = self.exchange(call("codex_save_routing", stages=default_stages(), sync_codex_config=True))
        payload = self.result_payload(response, is_error=True)
        self.assertIn("无法同步写入 config.toml", payload["error"])
        self.assertIn("已取消保存 routing.json", payload["error"])
        self.assertEqual(payload["warnings"], [])
        self.assertEqual(toml_path.read_bytes(), original)
        self.assertEqual(routing_path.read_bytes(), previous_routing)
        self.assertEqual(list(self.codex_home.iterdir()), [toml_path])
        self.assertEqual(list(self.data_dir.iterdir()), [routing_path])

    def test_routing_replace_failure_rolls_back_toml_unless_externally_changed(self):
        routing_path = self.data_dir / "routing.json"
        bridge.write_routing(routing_path, bridge.default_routing())
        previous_routing = routing_path.read_bytes()
        toml_path = self.codex_home / "config.toml"
        original = 'model = "old/model"  # 原注释\r\n'.encode("utf-8")
        external = b'model = "external/model"\n'
        stages = default_stages()
        real_replace = os.replace

        for concurrent_edit in (False, True):
            with self.subTest(concurrent_edit=concurrent_edit):
                toml_path.write_bytes(original)

                def fail_routing_replace(source, destination):
                    if destination != routing_path:
                        return real_replace(source, destination)
                    self.assertEqual(tomllib.loads(toml_path.read_text(encoding="utf-8"))["model"],
                                     stages["implement"]["model"])
                    if concurrent_edit:
                        toml_path.write_bytes(external)
                    raise PermissionError("routing replacement denied")

                with mock.patch.dict(os.environ, self.env), mock.patch.object(os, "replace", side_effect=fail_routing_replace):
                    response = bridge.handle_request(call("codex_save_routing", stages=stages, sync_codex_config=True))
                error = self.result_payload(response, is_error=True)["error"]
                self.assertIn("无法保存 routing.json", error)
                self.assertIn("恢复原 config.toml 失败" if concurrent_edit else "已恢复原 config.toml", error)
                self.assertEqual(toml_path.read_bytes(), external if concurrent_edit else original)
                self.assertEqual(routing_path.read_bytes(), previous_routing)
                self.assertEqual(list(self.codex_home.iterdir()), [toml_path])
                self.assertEqual(list(self.data_dir.iterdir()), [routing_path])

    def test_sync_rejects_toml_modified_during_staging(self):
        routing_path = self.data_dir / "routing.json"
        bridge.write_routing(routing_path, bridge.default_routing())
        previous_routing = routing_path.read_bytes()
        toml_path = self.codex_home / "config.toml"
        toml_path.write_bytes(b'model = "old/model"\n')
        external = b'model = "external/model"\n'
        named_temporary_file = tempfile.NamedTemporaryFile

        def edit_during_staging(*args, **kwargs):
            if kwargs.get("prefix") == ".config-":
                toml_path.write_bytes(external)
            return named_temporary_file(*args, **kwargs)

        with (
            mock.patch.dict(os.environ, self.env),
            mock.patch.object(tempfile, "NamedTemporaryFile", side_effect=edit_during_staging),
        ):
            response = bridge.handle_request(call(
                "codex_save_routing", stages=default_stages(), sync_codex_config=True,
            ))
        payload = self.result_payload(response, is_error=True)
        self.assertIn("并发修改冲突", payload["error"])
        self.assertEqual(payload["warnings"], [])
        self.assertEqual(toml_path.read_bytes(), external)
        self.assertEqual(routing_path.read_bytes(), previous_routing)
        self.assertEqual(list(self.codex_home.iterdir()), [toml_path])
        self.assertEqual(list(self.data_dir.iterdir()), [routing_path])

    def test_sync_config_read_failure_preserves_existing_routing(self):
        config = self.data_dir / "routing.json"
        bridge.write_routing(config, bridge.default_routing())
        original = config.read_bytes()
        toml_path = self.codex_home / "config.toml"
        invalid = b'model = "\xff"\n'
        toml_path.write_bytes(invalid)
        stages = default_stages()
        stages["review"]["model"] = "new/review"

        invalid_toml = b'model = "old/model"\nmodel = "duplicate"\n'
        for failure, diagnostic in (
            ("invalid_utf8", "无法以 UTF-8 读取"),
            ("invalid_toml", "TOML 格式不合法"),
            ("unreadable_file", "无法以 UTF-8 读取"),
        ):
            with self.subTest(failure=failure):
                if failure == "invalid_toml":
                    toml_path.write_bytes(invalid_toml)
                elif failure == "unreadable_file":
                    toml_path.unlink()
                    toml_path.mkdir()
                response, ping = self.exchange(
                    call("codex_save_routing", stages=stages, sync_codex_config=True), request("ping", 2),
                )
                payload = self.result_payload(response, is_error=True)
                self.assertIn(diagnostic, payload["error"])
                self.assertIn("已取消保存并保留原 routing.json", payload["error"])
                self.assertIn(str(toml_path), payload["error"])
                self.assertEqual(payload["warnings"], [])
                self.assertEqual(config.read_bytes(), original)
                self.assertEqual(list(self.data_dir.iterdir()), [config])
                self.assertEqual(ping["result"], {})

                warnings = []
                self.assertIs(bridge.sync_codex_toml(self.codex_home, bridge.default_routing(), warnings), False)
                warning, = warnings
                self.assertIn("已跳过同步", warning)
                if failure == "invalid_utf8":
                    self.assertEqual(toml_path.read_bytes(), invalid)
                elif failure == "invalid_toml":
                    self.assertEqual(toml_path.read_bytes(), invalid_toml)

    def test_sync_rejects_unsafe_rewrites_of_valid_toml_and_preserves_both_files(self):
        routing_path = self.data_dir / "routing.json"
        bridge.write_routing(routing_path, bridge.default_routing())
        previous_routing = routing_path.read_bytes()
        toml_path = self.codex_home / "config.toml"
        routing = bridge.default_routing()
        routing["stages"]["review"]["model"] = "new/review"

        for label, text, model, diagnostic in (
            ("quoted key", '"model" = "old/model"\r\n[desktop]\r\nmodel = "nested"\r\n', "new/implement",
             "生成的 TOML 格式不合法"),
            ("model-like line in a multiline string", 'notes = """\nmodel = "example"\n"""\n', "new/implement",
             "顶层模型设置与预期不符"),
            ("real model key and a multiline string", 'model = "old/model"\nnotes = \'\'\'\nmodel = "example"\n\'\'\'\n',
             "new/implement", "生成的 TOML 会更改其他设置"),
            ("unpaired surrogate", 'model = "old/model"\n', "new/\ud800", "生成的内容无法编码为 UTF-8"),
        ):
            with self.subTest(fixture=label):
                self.assertTrue(tomllib.loads(text))
                original = text.encode("utf-8")
                toml_path.write_bytes(original)
                routing["stages"]["implement"]["model"] = model
                message = call("codex_save_routing", stages=routing["stages"], sync_codex_config=True)
                response, = self.exchange(json.dumps(message).encode("ascii"))
                error = self.result_payload(response, is_error=True)["error"]
                self.assertIn(f"无法安全改写 {toml_path}", error)
                self.assertIn(diagnostic, error)
                self.assertEqual(toml_path.read_bytes(), original)
                self.assertEqual(routing_path.read_bytes(), previous_routing)

                warnings = []
                self.assertIs(bridge.sync_codex_toml(self.codex_home, routing, warnings), False)
                warning, = warnings
                self.assertIn(diagnostic, warning)
                self.assertEqual(toml_path.read_bytes(), original)
                self.assertEqual(list(self.data_dir.iterdir()), [routing_path])
                self.assertEqual(list(self.codex_home.iterdir()), [toml_path])

    def test_sync_missing_config_blocks_save_for_each_codex_stage(self):
        routing_path = self.data_dir / "routing.json"
        bridge.write_routing(routing_path, bridge.default_routing())
        original = routing_path.read_bytes()
        toml_path = self.codex_home / "config.toml"
        for codex_stage in ("implement", "review"):
            with self.subTest(codex_stage=codex_stage):
                stages = default_stages()
                for stage, route in stages.items():
                    route["executor"] = "codex" if stage == codex_stage else "agy"
                response, = self.exchange(call("codex_save_routing", stages=stages, sync_codex_config=True))
                error = self.result_payload(response, is_error=True)["error"]
                self.assertIn(f"未找到待同步的 Codex 配置文件 {toml_path}", error)
                self.assertEqual(routing_path.read_bytes(), original)
                self.assertFalse(toml_path.exists())
                self.assertEqual(list(self.data_dir.iterdir()), [routing_path])

    def test_save_skips_sync_preflight_when_no_models_will_be_synced(self):
        toml_path = self.codex_home / "config.toml"
        invalid = b'model = "\xff"\n'
        stages = default_stages()
        for stage in stages.values():
            stage["executor"] = "agy"

        for exists in (False, True):
            with self.subTest(config_exists=exists):
                if exists:
                    toml_path.write_bytes(invalid)
                response, = self.exchange(call("codex_save_routing", stages=stages, sync_codex_config=True))
                payload = self.result_payload(response)
                self.assertIs(payload["synced_codex_config"], False)
                self.assertEqual(payload["routing"]["stages"], stages)
                if exists:
                    self.assertEqual(toml_path.read_bytes(), invalid)
                else:
                    self.assertFalse(toml_path.exists())

    def run_hook(self, conversation_id, overrides=None):
        hook_script = SERVER.parents[1] / "hooks" / "sync_routing_hook.py"
        _, env = self.bridge_args(None, {"PYTHONIOENCODING": "utf-8", **(overrides or {})})
        proc = subprocess.run(
            [sys.executable, str(hook_script)], input=json.dumps({"conversationId": conversation_id}),
            encoding="utf-8", capture_output=True, env=env, timeout=10, check=True,
        )
        return json.loads(proc.stdout)

    def test_pre_invocation_hook_injects_only_on_change(self):
        routing_file = self.data_dir / "routing.json"
        routing = bridge.default_routing()
        routing["stages"]["review"]["model"] = "ag/gpt-6.2-astra"
        bridge.write_routing(routing_file, routing)

        first = self.run_hook("conv-live-test")
        self.assertIn("injectSteps", first)
        msg1 = first["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn("ag/gpt-6.2-astra", msg1)
        self.assertIn("三省台实时路由已更新", msg1)

        # 配置未变化，应返回空对象，避免浪费上下文
        second = self.run_hook("conv-live-test")
        self.assertEqual(second, {})

        # 改写 routing.json 后应立刻再次注入新配置
        routing["stages"]["review"]["model"] = "workbuddy-ai/deepseek-v4.1-flash"
        routing["codex_runtime"] = "cli"
        bridge.write_routing(routing_file, routing)
        third = self.run_hook("conv-live-test")
        self.assertIn("injectSteps", third)
        msg3 = third["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn("workbuddy-ai/deepseek-v4.1-flash", msg3)
        self.assertIn("独立 Codex CLI (PATH)", msg3)

    def test_pre_invocation_hook_injects_omp_and_handoff_threshold_changes(self):
        routing_file = self.data_dir / "routing.json"

        def notice(result):
            return result["injectSteps"][0]["systemMessage"]["systemMessage"]

        routing = bridge.default_routing()
        routing.pop("omp_custom_path")
        routing.pop("handoff")
        routing["stages"]["implement"].update(
            executor="omp", model="local/omp-write", reasoning_effort="xhigh", timeout_sec=750,
            enable_web_search=True,
        )
        bridge.write_routing(routing_file, routing)
        legacy = notice(self.run_hook("omp-handoff"))
        self.assertIn(
            "写码 (implement): executor=omp, model=local/omp-write, reasoning_effort=xhigh, timeout=750s", legacy,
        )
        self.assertIn("规划 (plan): executor=agy", legacy)
        self.assertIn(
            "审验 (review): executor=codex, model=ag/gpt-6.2-astra, reasoning_effort=high, web_search=关,", legacy,
        )
        self.assertNotIn("web_search=", next(line for line in legacy.splitlines() if "executor=omp" in line))
        self.assertIn("OMP 执行端：自动探测", legacy)
        self.assertIn("低额度交接（OMP）：开启，阈值 <3%", legacy)
        self.assertIn("模型=继承 OMP 写码模型或使用 OMP 默认，推理=high，超时=1800s", legacy)

        omp_path = str(self.home / "自定义工具" / "omp.exe")
        routing["omp_custom_path"] = omp_path
        routing["handoff"] = {
            "enabled": False, "threshold_percent": 8, "model": "local/omp-resume",
            "thinking": "medium", "timeout_sec": 1200,
        }
        routing["stages"]["implement"]["enable_web_search"] = False
        bridge.write_routing(routing_file, routing)
        configured = notice(self.run_hook("omp-handoff"))
        self.assertNotIn("web_search=", next(line for line in configured.splitlines() if "executor=omp" in line))
        self.assertIn(f"OMP 执行端：自定义路径 ({omp_path})", configured)
        self.assertIn(
            "低额度交接（OMP）：关闭，阈值 <8%，模型=local/omp-resume，推理=medium，超时=1200s",
            configured,
        )

        routing["handoff"]["threshold_percent"] = 17
        bridge.write_routing(routing_file, routing)
        changed = notice(self.run_hook("omp-handoff"))
        self.assertIn("阈值 <17%", changed)
        self.assertNotIn("阈值 <8%", changed)
        self.assertEqual(self.run_hook("omp-handoff"), {})

    def test_hook_reports_implement_model_tier(self):
        routing_file = self.data_dir / "routing.json"
        routing = bridge.default_routing()
        bridge.write_routing(routing_file, routing)
        strong_notice = self.run_hook("tier-strong")["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn("- 写码模型档位：强模型（标准任务书）", strong_notice)

        routing["stages"]["implement"]["model"] = "workbuddy-ai/deepseek-v4.1-flash"
        bridge.write_routing(routing_file, routing)
        auto_weak = self.run_hook("tier-auto-weak")["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn(
            "- 写码模型档位：弱模型（执行器型）——规划书与任务书必须写得极其详尽"
            "（逐文件改动、函数签名、边界条件、禁改范围、逐条验收命令）。",
            auto_weak,
        )

        routing["stages"]["implement"]["model"] = "ag/gpt-6.2-sol"
        routing["implement_model_tier"] = "weak"
        bridge.write_routing(routing_file, routing)
        manual_weak = self.run_hook("tier-manual-weak")["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn("- 写码模型档位：弱模型（执行器型）", manual_weak)

        routing["implement_model_tier"] = "strong"
        bridge.write_routing(routing_file, routing)
        manual_strong = self.run_hook("tier-manual-strong")["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn("- 写码模型档位：强模型（标准任务书）", manual_strong)

    def test_hook_rejects_invalid_handoff_thresholds(self):
        routing = bridge.default_routing()
        for threshold, expected in ((0, 3), (51, 3), (True, 3), (False, 3), (8.0, 3), ("8", 3),
                                    (None, 3), (1, 1), (50, 50)):
            with self.subTest(threshold=threshold):
                routing["handoff"]["threshold_percent"] = threshold
                bridge.write_routing(self.data_dir / "routing.json", routing)
                result = self.run_hook("threshold-validation")
                self.assertIn(f"阈值 <{expected}%", result["injectSteps"][0]["systemMessage"]["systemMessage"])

    def test_hook_and_server_fall_back_to_full_defaults_for_invalid_threshold(self):
        routing_file = self.data_dir / "routing.json"
        routing = bridge.default_routing()
        bridge.write_routing(routing_file, routing)
        default_notice = self.run_hook("invalid-threshold")
        self.assertIn("injectSteps", default_notice)

        routing["stages"]["implement"].update(executor="omp", model="local/omp-write")
        routing["stages"]["review"]["model"] = "local/custom-review"
        routing["handoff"].update(enabled=False, threshold_percent=51, model="local/omp-resume")
        bridge.write_routing(routing_file, routing)

        reply, = self.exchange(call("codex_get_routing"))
        effective = self.result_payload(reply)
        self.assertEqual(effective["routing"], bridge.default_routing())
        self.assertTrue(any("handoff.threshold_percent" in warning for warning in effective["warnings"]))
        self.assertEqual(self.run_hook("invalid-threshold"), default_notice)
        self.assertEqual(self.run_hook("invalid-threshold"), {})

    def test_hook_and_server_use_same_data_dir_environment_priority(self):
        plugin_dir = self.data_dir.with_name("plugin data")
        default_dir = self.home / ".gemini/antigravity/plugin_data/codex-tri-model-dispatch"
        models = {self.data_dir: "marker/override", plugin_dir: "marker/plugin", default_dir: "marker/default"}
        for directory, model in models.items():
            routing = bridge.default_routing()
            routing["stages"]["review"]["model"] = model
            bridge.write_routing(directory / "routing.json", routing)

        cases = (
            (str(self.data_dir), str(plugin_dir), self.data_dir),
            (None, str(plugin_dir), plugin_dir),
            ("${UNRESOLVED}", f" {plugin_dir} ", plugin_dir),
            (" ", "${UNRESOLVED}", default_dir),
        )
        for index, (override, plugin, expected) in enumerate(cases):
            with self.subTest(override=override, plugin=plugin):
                env = {"CODEX_DISPATCH_DATA_DIR": override, "PLUGIN_DATA": plugin}
                reply, = self.exchange(call("codex_get_routing"), overrides=env)
                self.assertEqual(Path(self.result_payload(reply)["config_path"]), expected / "routing.json")
                hook = self.run_hook(f"data-dir-{index}", env)
                self.assertIn(models[expected], hook["injectSteps"][0]["systemMessage"]["systemMessage"])

    def test_hook_and_server_use_same_data_dir_with_mcp_config_arg(self):
        plugin_dir = self.data_dir.with_name("plugin data")
        routing = bridge.default_routing()
        routing["stages"]["review"]["model"] = "marker/plugin"
        bridge.write_routing(plugin_dir / "routing.json", routing)
        routing["stages"]["review"]["model"] = "marker/override"
        bridge.write_routing(self.data_dir / "routing.json", routing)

        plugin_root = SERVER.parents[1]
        config = json.loads((plugin_root / "mcp_config.json").read_text(encoding="utf-8"))
        data_arg = next(arg for arg in config["mcpServers"]["bridge"]["args"] if arg.startswith("--data-dir="))
        expanded_arg = data_arg.replace("${PLUGIN_DATA}", str(plugin_dir))
        cases = [(data_arg, str(self.data_dir)), (expanded_arg, str(self.data_dir))]
        if self.data_dir.drive.casefold() == plugin_root.drive.casefold():
            cases.append((expanded_arg, os.path.relpath(self.data_dir, plugin_root)))
        for index, (arg, override) in enumerate(cases):
            with self.subTest(arg=arg, override=override):
                env = {"CODEX_DISPATCH_DATA_DIR": override, "PLUGIN_DATA": str(plugin_dir)}
                reply, = self.exchange(call("codex_get_routing"), overrides=env, cli=(arg,))
                effective = self.result_payload(reply)
                self.assertEqual(Path(effective["config_path"]).resolve(), self.data_dir / "routing.json")
                self.assertEqual(effective["routing"], routing)
                hook = self.run_hook(f"mcp-data-dir-{index}", env)
                self.assertIn("marker/override", hook["injectSteps"][0]["systemMessage"]["systemMessage"])

    def test_panel_html_csp_hashes_match_inline_assets(self):
        import base64
        import hashlib
        import re
        html_path = Path(bridge.__file__).resolve().parent / "ui" / "routing_panel.html"
        html = html_path.read_bytes().decode("utf-8").replace("\r\n", "\n").replace("\r", "\n")
        style_m = re.search(r"<style>(.*?)</style>", html, re.S)
        script_m = re.search(r"<script>(.*?)</script>", html, re.S)
        policy_m = re.search(r'<meta http-equiv="Content-Security-Policy" content="([^"]+)">', html)
        self.assertIsNotNone(style_m)
        self.assertIsNotNone(script_m)
        self.assertIsNotNone(policy_m)
        expected_style = base64.b64encode(hashlib.sha256(style_m.group(1).encode("utf-8")).digest()).decode("ascii")
        expected_script = base64.b64encode(hashlib.sha256(script_m.group(1).encode("utf-8")).digest()).decode("ascii")
        self.assertIn(f"style-src 'sha256-{expected_style}'", policy_m.group(1))
        self.assertIn(f"script-src 'sha256-{expected_script}'", policy_m.group(1))
        self.assertIn("Codex 执行端与全局同步", html)
        self.assertIn("sync_codex_config", html)

    def test_panel_runtime_handlers_snapshot_events_and_render_error_boundary(self):
        html = (SERVER.parent / "ui" / "routing_panel.html").read_text(encoding="utf-8")
        identifier = r"[$A-Za-z_][$\w]*"
        for field, prop in (
            ("codex_runtime", "value"),
            ("codex_custom_path", "value"),
            ("sync_codex_config", "checked"),
        ):
            with self.subTest(field=field):
                self.assertRegex(
                    html,
                    rf"\bonChange:\s*(?P<event>{identifier})\s*=>\s*\{{\s*"
                    rf"const\s+(?P<snapshot>{identifier})\s*=\s*(?P=event)\.currentTarget\.{prop}\s*;\s*"
                    rf"{identifier}\(\s*(?P<previous>{identifier})\s*=>\s*\(\{{\s*"
                    rf"\.\.\.(?P=previous),\s*{field}\s*:\s*(?P=snapshot)\s*\}}\)\s*\)",
                )
        self.assertRegex(html, rf"class\s+PanelErrorBoundary\s+extends\s+{identifier}\.Component\b")
        self.assertRegex(html, rf"\.render\(\(0,\s*{identifier}\.jsx\)\(PanelErrorBoundary\b")
        self.assertIn("重新载入面板", html)
        self.assertIn(
            'className:"agy-note",children:"此处选择 MCP 后台调用的 Codex 内核；'
            '勾选下方同步项后，保存时会把模型一并写入 ~/.codex/config.toml 供桌面端与 CLI 共用。"',
            html,
        )


class OmpBridgeTests(BridgeTestCase):
    def setUp(self):
        super().setUp()
        self.omp = self.binary.with_name("假 omp.py")
        self.omp.write_text(FAKE_OMP, encoding="utf-8")
        self.omp_log = self.launch_log.with_name("omp launches.jsonl")
        self.env["BRIDGE_FAKE_OMP_LOG"] = str(self.omp_log)
        self.catalog = self.home / ".omp/agent/models.yml"
        self.catalog.parent.mkdir(parents=True)
        self.config = self.data_dir / "routing.json"

    def store_routing(self, stages=None, **options):
        bridge.write_routing(self.config, {
            **bridge.default_routing(), "stages": stages or default_stages(),
            "omp_custom_path": str(self.omp), **options,
        })

    def run_omp(self, *messages, behavior=None):
        return self.exchange(*messages, overrides={"BRIDGE_FAKE_OMP_BEHAVIOR": json.dumps(behavior or {})})

    def handoff_call(self, **options):
        return call("codex_handoff_to_omp", **{
            "workdir": str(self.workdir), "task_goal": "完成中文交接",
            "completed_summary": "已实现第一步", "remaining_tasks": ["检查代码", "运行验证"],
            **options,
        })

    def test_mcp_exposes_omp_route_and_handoff_schema(self):
        reply = bridge.handle_request(request("tools/list", 1))
        schemas = {tool["name"]: tool["inputSchema"] for tool in reply["result"]["tools"]}
        save = schemas["codex_save_routing"]["properties"]
        for stage in save["stages"]["properties"].values():
            self.assertEqual(stage["properties"]["executor"]["enum"], ["agy", "codex", "omp"])
        self.assertEqual(save["implement_model_tier"]["enum"], ["auto", "strong", "weak"])
        self.assertEqual(save["omp_custom_path"]["type"], "string")
        self.assertEqual(save["handoff"]["properties"].keys(), DEFAULT_HANDOFF.keys())
        threshold = save["handoff"]["properties"]["threshold_percent"]
        self.assertEqual((threshold["minimum"], threshold["maximum"]), (1, 50))
        schema = schemas["codex_handoff_to_omp"]
        self.assertEqual(set(schema["required"]), {"workdir", "task_goal", "completed_summary", "remaining_tasks"})
        self.assertFalse(schema["additionalProperties"])
        self.assertEqual(schema["properties"]["handoff_file"]["default"], ".pipeline/handoff_omp.md")
        self.assertFalse(schema["properties"]["overwrite"]["default"])
        self.assertFalse(schema["properties"]["execute_now"]["default"])

    def test_legacy_routing_defaults_and_inherited_optional_fields(self):
        old = {
            "version": 1, "stages": default_stages(), "custom_models": ["old/model"],
            "codex_runtime": "custom", "codex_custom_path": str(self.binary), "sync_codex_config": False,
        }
        bridge.write_routing(self.config, old)
        loaded, = self.exchange(call("codex_get_routing"))
        self.assertEqual(self.result_payload(loaded)["routing"], {
            **old, "omp_custom_path": "", "implement_model_tier": "auto", "handoff": DEFAULT_HANDOFF,
        })
        self.assertEqual(json.loads(self.config.read_bytes()), old)

        stages = default_stages()
        stages["plan"]["executor"] = "omp"
        configured = {"enabled": False, "threshold_percent": 50, "model": "omp/handoff",
                      "thinking": "max", "timeout_sec": 3600}
        saved, inherited, updated, readback = self.exchange(
            call("codex_save_routing", stages=stages, omp_custom_path=f"  {self.omp}  ", handoff=configured),
            call("codex_save_routing", stages=stages),
            call("codex_save_routing", stages=stages, handoff={"model": "", "threshold_percent": 1}),
            call("codex_get_routing"),
        )
        expected = {
            **old, "stages": stages, "omp_custom_path": str(self.omp),
            "implement_model_tier": "auto", "handoff": configured,
        }
        for response in (saved, inherited):
            self.assertEqual(self.result_payload(response)["routing"], expected)
        expected["handoff"] = {**configured, "model": "", "threshold_percent": 1}
        for response in (updated, readback):
            self.assertEqual(self.result_payload(response)["routing"], expected)
        self.assertEqual(json.loads(self.config.read_bytes()), expected)

    def test_invalid_omp_routing_options_leave_saved_file_intact(self):
        self.store_routing()
        original = self.config.read_bytes()
        cases = [("omp_custom_path", None), ("handoff", None), ("handoff", []),
                 ("handoff", {"target_executor": "omp"})]
        handoff_cases = [
            ("enabled", 1), ("threshold_percent", True), ("threshold_percent", 0), ("threshold_percent", 51),
            ("threshold_percent", 1.0), ("model", False), ("thinking", "ultra"),
            ("timeout_sec", True), ("timeout_sec", 1.0), ("timeout_sec", 0), ("timeout_sec", 3601),
        ]
        stages = default_stages()
        replies = self.exchange(
            *(call("codex_save_routing", stages=stages, **{key: value}) for key, value in cases),
            *(call("codex_save_routing", stages=stages, handoff={key: value}) for key, value in handoff_cases),
        )
        for reply, (key, value) in zip(replies, cases + handoff_cases, strict=True):
            with self.subTest(key=key, value=value):
                self.assertIn(key, self.result_payload(reply, is_error=True)["error"])
        self.assertEqual(self.config.read_bytes(), original)
        self.assertFalse(self.omp_log.exists())

    def test_partial_handoff_save_requires_reading_existing_values(self):
        self.store_routing(handoff={"enabled": False, "threshold_percent": 15})
        original = self.config.read_bytes()
        arguments = bridge.default_routing()
        del arguments["version"]
        arguments["handoff"] = {"model": "new/model"}
        with mock.patch.dict(os.environ, self.env, clear=True), mock.patch.object(
            Path, "read_text", side_effect=PermissionError("routing is unreadable"),
        ):
            rejected = bridge.handle_request(call("codex_save_routing", **arguments), str(self.data_dir))
        self.assertIn("无法继承未提交的字段", self.result_payload(rejected, is_error=True)["error"])
        self.assertEqual(self.config.read_bytes(), original)

    def test_sync_codex_toml_only_updates_codex_write_and_review_routes(self):
        toml_path = self.codex_home / "config.toml"
        original = (
            'model = "original/write"\nmodel_reasoning_effort = "low"\nreview_model = "original/review"\n'
            '[other]\nmodel = "keep/section"\n'
        )
        for implement, review in (("codex", "omp"), ("omp", "codex"), ("omp", "omp")):
            with self.subTest(implement=implement, review=review):
                toml_path.write_text(original, encoding="utf-8")
                before = toml_path.read_bytes()
                stages = default_stages()
                stages["plan"]["executor"] = "codex"
                stages["implement"].update(executor=implement, model="selected/write", reasoning_effort="medium")
                stages["review"].update(executor=review, model="selected/review")
                saved, = self.exchange(call(
                    "codex_save_routing", stages=stages, sync_codex_config=True, omp_custom_path=str(self.omp),
                ))
                payload = self.result_payload(saved)
                self.assertIs(payload["synced_codex_config"], "codex" in (implement, review))
                expected = tomllib.loads(original)
                if implement == "codex":
                    expected.update(model="selected/write", model_reasoning_effort="medium")
                if review == "codex":
                    expected["review_model"] = "selected/review"
                self.assertEqual(tomllib.loads(toml_path.read_text(encoding="utf-8")), expected)
                if implement == review == "omp":
                    self.assertEqual(toml_path.read_bytes(), before)

    def test_runtime_validation_only_blocks_relevant_routes(self):
        missing = str(self.omp.with_name("missing.py"))
        stages = {stage: {**route, "executor": "agy"} for stage, route in default_stages().items()}
        self.store_routing(stages, omp_custom_path=missing, codex_runtime="cli", sync_codex_config=True)
        omp_stages = {**stages, "plan": {**stages["plan"], "executor": "omp"}}
        codex_stages = {**stages, "plan": {**stages["plan"], "executor": "codex"}}
        inherited, explicit, omp_route, omp_auto, codex_route, mixed = self.exchange(
            call("codex_save_routing", stages=stages),
            call("codex_save_routing", stages=stages, omp_custom_path=missing),
            call("codex_save_routing", stages=omp_stages),
            call("codex_save_routing", stages=omp_stages, omp_custom_path=""),
            call("codex_save_routing", stages=codex_stages),
            call("codex_save_routing", stages=omp_stages, omp_custom_path=str(self.omp)),
        )
        for reply in (inherited, explicit):
            route = self.result_payload(reply)
            self.assertEqual(route["routing"]["omp_custom_path"], missing)
            self.assertFalse(route["synced_codex_config"])
        for reply in (omp_route, omp_auto):
            self.assertIn("OMP 执行端不可用", self.result_payload(reply, is_error=True)["error"])
        self.assertIn("Codex 执行端（cli）不可用", self.result_payload(codex_route, is_error=True)["error"])
        route = self.result_payload(mixed)
        self.assertEqual(route["routing"]["codex_runtime"], "cli")
        self.assertTrue(route["routing"]["sync_codex_config"])
        self.assertFalse(route["synced_codex_config"])
        self.assertFalse((self.codex_home / "config.toml").exists())

        with mock.patch.dict(os.environ, self.env, clear=True), mock.patch.object(
            bridge.shutil, "which", return_value=str(self.omp),
        ):
            before = self.config.read_bytes()
            rejected = bridge.handle_request(
                call("codex_save_routing", stages=stages, omp_custom_path=missing), str(self.data_dir),
            )
            self.assertIn("omp_custom_path", self.result_payload(rejected, is_error=True)["error"])
            self.assertEqual(self.config.read_bytes(), before)
            accepted = bridge.handle_request(
                call("codex_save_routing", stages=omp_stages, omp_custom_path=""), str(self.data_dir),
            )
            self.assertEqual(self.result_payload(accepted)["omp_runtime"]["source"], "path")

    def test_save_non_omp_panel_payload_with_unchanged_unavailable_omp_path(self):
        stale_path = str(self.omp.with_name("removed omp.py"))
        for executor in ("agy", "codex"):
            with self.subTest(executor=executor):
                stages = {stage: {**route, "executor": executor} for stage, route in default_stages().items()}
                self.store_routing(stages, omp_custom_path=stale_path)
                loaded, = self.exchange(call("codex_get_routing"))
                saved = self.result_payload(loaded)
                self.assertFalse(saved["omp_runtime"]["available"])
                previous = saved["routing"]
                panel_payload = {
                    "stages": previous["stages"], "custom_models": previous["custom_models"],
                    "codex_runtime": previous["codex_runtime"], "codex_custom_path": previous["codex_custom_path"],
                    "sync_codex_config": previous["sync_codex_config"], "omp_custom_path": previous["omp_custom_path"],
                    "implement_model_tier": previous["implement_model_tier"],
                    "handoff": {**previous["handoff"], "threshold_percent": 5},
                }
                reply, = self.exchange(call("codex_save_routing", **panel_payload))
                self.assertEqual(self.result_payload(reply)["routing"], {"version": 1, **panel_payload})
                self.assertEqual(json.loads(self.config.read_bytes()), {"version": 1, **panel_payload})

    def test_resolve_omp_prefers_custom_then_path_then_localappdata(self):
        installed = Path(self.env["LOCALAPPDATA"]) / "omp/omp.exe"
        self.install_native_python(installed)
        on_path = self.omp.with_name("on path.py")
        on_path.touch()
        batch = self.omp.with_name("omp.cmd")
        batch.touch()
        missing = self.omp.with_name("missing.py")
        with mock.patch.dict(os.environ, self.env, clear=True), mock.patch.object(
            bridge.shutil, "which", return_value=str(on_path),
        ) as which:
            diagnostics = []
            self.assertEqual(bridge.resolve_omp(diagnostics, str(self.omp)), (self.omp, "custom"))
            which.assert_not_called()
            self.assertEqual(bridge.resolve_omp(diagnostics, str(missing)), (on_path, "path"))
            which.assert_called_once_with("omp")
            self.assertIn("omp_custom_path", diagnostics[0])
            which.return_value = str(batch)
            self.assertEqual(bridge.resolve_omp(diagnostics), (installed, "localappdata"))
            self.assertIn(".cmd", diagnostics[-1])
            which.return_value = None
            self.assertEqual(bridge.resolve_omp([]), (installed, "localappdata"))
            installed.unlink()
            self.assertEqual(bridge.resolve_omp([]), (None, None))

    def test_get_routing_and_health_only_use_local_omp_probes(self):
        stages = default_stages()
        stages["implement"].update(executor="omp", model="omp/local")
        self.store_routing(stages)
        self.catalog.write_text("providers:\n  local:\n    models:\n      - id: omp/local\n", encoding="utf-8")
        (self.codex_home / "magpie-models.json").write_text('[{"id":"ag/gpt-6.2-astra"}]', encoding="utf-8")
        with mock.patch.dict(os.environ, self.env, clear=True), mock.patch.object(
            bridge.socket, "create_connection",
        ) as probe:
            routing = bridge.handle_request(call("codex_get_routing"), str(self.data_dir))
            probe.assert_not_called()
            health = bridge.handle_request(call("codex_health"), str(self.data_dir))
            probe.assert_called_once_with(("127.0.0.1", 3425), timeout=2)
        for response in (routing, health):
            payload = self.result_payload(response)
            self.assertEqual(payload["omp_runtime"], {
                "available": True, "path": str(self.omp), "version": "omp 19.4.11 测试", "source": "custom",
            })
            self.assertEqual(payload["omp_models"], ["omp/local"])
        payload = self.result_payload(health)
        self.assertEqual(payload["models"], {"ag/gpt-6.2-astra": True})
        self.assertTrue(payload["gateway_reachable"])
        self.assertEqual(payload["routing_summary"]["implement"], {"executor": "omp", "model": "omp/local"})
        self.assertEqual(self.omp_log.read_text(encoding="utf-8").splitlines(), ['["--version"]'] * 2)
        self.assertEqual(self.launch_log.read_text(encoding="utf-8").splitlines(), ['["--version"]'])

    def test_omp_runtime_reports_missing_and_version_probe_failures(self):
        with mock.patch.dict(os.environ, self.env, clear=True), mock.patch.object(bridge, "run_command") as run:
            self.assertEqual(bridge.detect_omp_runtime([]), {
                "available": False, "path": None, "version": None, "source": None,
            })
            run.assert_not_called()
            for result, detail in (((7, b"", b"sensitive stderr", False), "退出码 7"),
                                   ((None, b"partial output", b"", True), "超过 10 秒"),
                                   (OSError("sensitive stderr"), "无法启动")):
                with self.subTest(detail=detail):
                    run.side_effect = result if isinstance(result, OSError) else None
                    run.return_value = result
                    diagnostics = []
                    payload = bridge.detect_omp_runtime(diagnostics, str(self.omp))
                    self.assertEqual(payload, {"available": True, "path": str(self.omp), "version": None, "source": "custom"})
                    self.assertIn(detail, diagnostics[0])
                    self.assertNotIn("sensitive", str(diagnostics))
                    run.assert_called_with([sys.executable, str(self.omp), "--version"], 10)

    def test_omp_models_follow_indentation_and_environment_overrides(self):
        self.catalog.write_text(
            """--- # local config
id: root/ignored
other:
- id: root/list/ignored
"providers": # unmatched " in a comment
  "first provider":
    apiKey: &fixture !!str 'fixture''s # key'
    displayName: Provider's label
    settings: {filters: ["test", 'test''s alias']}
    scopes:
    - ignored-scalar
    nested:
      id: ignored
      models:
        - id: ignored/nested-list
    'models':
      - name: display
        id: "vendor/a#tag" # comment
        metadata:
          id: ignored/nested
      - id: 'vendor/b''s # tag' # comment
      - # model with a bare dash
        "id": vendor/plain#tag # comment
      - metadata:
          id: ignored/no-id
    profiles:
      - id: ignored/profile
  second:
    models:
    - id: vendor/a#tag
    - id: "vendor/\\"quoted\\""
    extras:
      id: ignored/extra
  empty:
    models: [] # no models
outside:
  models:
    - id: ignored/outside
""", encoding="utf-8-sig",
        )
        omp_home = self.home / "override home"
        agent_dir = self.home / "override agent"
        for directory, model in ((omp_home / "agent", "home/model"), (agent_dir, "agent/model")):
            directory.mkdir(parents=True)
            (directory / "models.yml").write_text(f"providers:\n  p:\n    models:\n    - id: {model}\n", encoding="utf-8")
        with mock.patch.dict(os.environ, self.env, clear=True):
            warnings = []
            self.assertEqual(bridge.read_omp_models(warnings), [
                "vendor/a#tag", "vendor/b's # tag", "vendor/plain#tag", 'vendor/"quoted"',
            ])
            with mock.patch.dict(os.environ, {"OMP_HOME": str(omp_home)}):
                self.assertEqual(bridge.read_omp_models(warnings), ["home/model"])
                with mock.patch.dict(os.environ, {"OMP_AGENT_DIR": str(agent_dir)}):
                    self.assertEqual(bridge.read_omp_models(warnings), ["agent/model"])
            self.assertEqual(warnings, [])

    def test_omp_models_accept_multiline_quoted_scalars(self):
        self.catalog.write_text(
            r"""providers:
  first:
    apiKey: "first line with an escaped \"
      # continuation inside the scalar"
    models:
      - id: 'vendor/first
          model''s'
        aliases: [
          'first
            alias',
          "second
            alias"
          ]
      - id: "vendor/sec\
          ond"
  next:
    models:
      - id: vendor/third
""", encoding="utf-8",
        )
        warnings = []
        with mock.patch.dict(os.environ, self.env, clear=True):
            self.assertEqual(bridge.read_omp_models(warnings), ["vendor/first model's", "vendor/second", "vendor/third"])
        self.assertEqual(warnings, [])

    def test_unclosed_quote_in_multiline_omp_list_discards_models_and_redacts_warning(self):
        secret = "provider-key-fixture-do-not-emit"
        catalog = "providers:\n  p:\n    models:\n      - id: valid/model\n        aliases: [\n"
        with mock.patch.dict(os.environ, self.env, clear=True):
            for quote in ("'", '"'):
                with self.subTest(quote=quote):
                    sensitive_line = f"          valid-alias, {quote}{secret}"
                    self.catalog.write_text(f"{catalog}{sensitive_line}\n          still open\n          ]\n", encoding="utf-8")
                    warnings = []
                    self.assertEqual(bridge.read_omp_models(warnings), [])
                    self.assertEqual(warnings, ["OMP 本地模型清单 models.yml 无法读取或格式不合法。"])
                    self.assertNotIn(sensitive_line.strip(), warnings[0])
                    self.assertNotIn(secret, warnings[0])

    def test_bad_or_unreadable_omp_catalog_discarded_with_redacted_warning(self):
        secret = "fixture-secret-do-not-emit"
        prefix = f"providers:\n  p:\n    apiKey: {secret}\n    models:\n"
        cases = [
            b"\xff" + secret.encode(),
            f"providers: [broken, {secret}\n".encode(),
            (prefix + f'      - id: good\n      - id: "{secret}\n').encode(),
            (prefix + f"      id: {secret}\n").encode(),
            (prefix + f"      - id: [{secret}]\n").encode(),
            (prefix + f"\t- id: {secret}\n").encode(),
            f"providers:\n  p:\n    models: []\n    - id: {secret}\n".encode(),
            f'ignored: {{name:["{secret}]}}\n{prefix}      - id: good\n'.encode(),
        ]
        with mock.patch.dict(os.environ, self.env, clear=True):
            self.assertEqual(bridge.read_omp_models([]), [])
            for bad in cases:
                self.catalog.write_bytes(bad)
                warnings = []
                self.assertEqual(bridge.read_omp_models(warnings), [])
                self.assertEqual(warnings, ["OMP 本地模型清单 models.yml 无法读取或格式不合法。"])
                self.assertNotIn(secret, warnings[0])
            with mock.patch.object(Path, "read_text", side_effect=PermissionError(secret)):
                warnings = []
                self.assertEqual(bridge.read_omp_models(warnings), [])
                self.assertNotIn(secret, warnings[0])

    def test_unclosed_omp_api_key_quotes_discard_models_without_leaking_credentials(self):
        secret = "fixture-api-key-do-not-emit"
        catalog = "providers:\n  valid:\n    models:\n      - id: valid/model\n  broken:\n"
        with mock.patch.dict(os.environ, self.env, clear=True):
            malformed_values = (f'"{secret}', f"'{secret}", f"'{secret}''", f'"{secret}\\"',
                                f'&api_key !!str "{secret}')
            for index, value in enumerate(malformed_values):
                with self.subTest(case=index):
                    api_key_line = f"    apiKey: {value}"
                    self.catalog.write_text(f"{catalog}{api_key_line}\n", encoding="utf-8")
                    warnings = []
                    self.assertEqual(bridge.read_omp_models(warnings), [])
                    self.assertEqual(warnings, ["OMP 本地模型清单 models.yml 无法读取或格式不合法。"])
                    self.assertNotIn(api_key_line.strip(), warnings[0])
                    self.assertNotIn(secret, warnings[0])

    def store_omp_stages(self):
        stages = default_stages()
        for stage, route in stages.items():
            route.update(executor="omp", model=f"local/{stage}", reasoning_effort="xhigh", timeout_sec=75)
        self.store_routing(stages)

    def test_omp_dispatch_sends_exact_arguments_and_stage_prompts_over_utf8_stdin(self):
        self.store_omp_stages()
        read_only_tools = ["--no-tools", "--tools=read,grep,find,ls"]
        cases = (
            ("plan", "read-only", read_only_tools),
            ("plan", "danger-full-access", read_only_tools),
            ("review", "read-only", read_only_tools),
            ("review", "danger-full-access", ["--approval-mode", "yolo"]),
            ("implement", "workspace-write", ["--approval-mode", "yolo"]),
            ("implement", "danger-full-access", ["--approval-mode", "yolo"]),
        )
        overrides = {"model": " 本地/模型 ", "reasoning_effort": "low", "timeout_sec": 23, "enable_web_search": True}
        replies = self.run_omp(
            self.stage_call("plan", sandbox=cases[0][1], **overrides),
            *(self.stage_call(stage, sandbox=sandbox) for stage, sandbox, _ in cases[1:]),
        )
        for index, ((stage, sandbox, tools), reply) in enumerate(zip(cases, replies, strict=True)):
            with self.subTest(stage=stage, sandbox=sandbox):
                payload = self.result_payload(reply)
                model, effort, timeout = ("本地/模型", "low", "23") if index == 0 else (f"local/{stage}", "xhigh", "75")
                report = json.loads(payload["last_message"])
                self.assertEqual(report["argv"], [
                    "-p", "--no-session", "--mode", "text", "--cwd", str(self.workdir), "--model", model,
                    "--thinking", effort, "--max-time", timeout, *tools,
                ])
                if tools == read_only_tools:
                    self.assertNotIn("--approval-mode", report["argv"])
                directive = {"plan": bridge.PLAN_DIRECTIVE, "review": bridge.AUDIT_DIRECTIVE}.get(stage)
                self.assertEqual(report["prompt"], f"{directive}\n\n检查工作区。" if directive else "检查工作区。")
                self.assertEqual(payload["executor"], "omp")
                self.assertEqual(payload["model"], model)
                self.assertEqual(payload["sandbox"], sandbox)
                self.assertEqual(payload["stderr_tail"], "OMP 诊断\n")
                self.assertEqual(payload["returncode"], 0)
                self.assertFalse(payload["timed_out"])
                if directive:
                    self.assertEqual(payload["unexpected_mutations"], [])
                else:
                    self.assertEqual(payload["changed_files"], [])
                    self.assertEqual(payload["boundary_violations"], [])
        self.assertFalse(self.launch_log.exists())

    def test_omp_plan_and_review_audit_even_ignored_files_and_empty_directories(self):
        self.store_omp_stages()
        (self.workdir / ".pipeline").mkdir()
        for index, (stage, sandbox) in enumerate((
            ("plan", "danger-full-access"), ("review", "read-only"), ("review", "danger-full-access"),
        )):
            with self.subTest(stage=stage, sandbox=sandbox):
                (self.workdir / "deleted.txt").write_bytes(b"original")
                changed, empty = f".pipeline/changed{index}.txt", f"empty{index}"
                reply, = self.run_omp(self.stage_call(stage, sandbox=sandbox), behavior={
                    "writes": {changed: "变更"}, "mkdirs": [empty], "deletes": ["deleted.txt"],
                })
                payload = self.result_payload(reply, is_error=True)
                self.assertEqual(payload["returncode"], 0)
                self.assertEqual(payload["unexpected_mutations"], [changed, "deleted.txt", empty])

    def test_omp_implement_reports_changes_with_and_without_owned_paths(self):
        self.store_omp_stages()
        (self.workdir / "deleted.txt").write_bytes(b"original")
        reply, = self.run_omp(self.stage_call("implement"), behavior={
            "writes": {".pipeline/audited.txt": "new", "new.txt": "new"},
            "deletes": ["deleted.txt"],
        })
        payload = self.result_payload(reply)
        self.assertEqual(payload["changed_files"], [".pipeline/audited.txt", "deleted.txt", "new.txt"])
        self.assertEqual(payload["boundary_violations"], [])

        reply, = self.run_omp(self.stage_call("implement", files_owned=["owned/new.py", "new.txt"]), behavior={
            "writes": {".pipeline/audited.txt": "outside", "owned/new.py": "allowed", "outside/stray.txt": "outside"},
            "mkdirs": ["empty"],
            "deletes": ["new.txt"],
        })
        payload = self.result_payload(reply, is_error=True)
        self.assertEqual(
            payload["changed_files"], [".pipeline/audited.txt", "empty", "new.txt", "outside/stray.txt", "owned/new.py"],
        )
        self.assertEqual(payload["boundary_violations"], [".pipeline/audited.txt", "empty", "outside/stray.txt"])

    def test_omp_failures_retain_audit_results_and_server_remains_responsive(self):
        self.store_omp_stages()
        nonzero, = self.run_omp(self.stage_call("review"), behavior={
            "returncode": 7, "writes": {"failed.txt": "unexpected"},
        })
        payload = self.result_payload(nonzero, is_error=True)
        self.assertEqual(payload["returncode"], 7)
        self.assertEqual(payload["unexpected_mutations"], ["failed.txt"])
        self.assertIn("OMP 执行失败。", payload["diagnostics"])
        timed_out, ping = self.run_omp(self.stage_call("implement", timeout_sec=1), request("ping", 2), behavior={
            "writes": {"before-timeout.txt": "changed"}, "sleep": True,
        })
        payload = self.result_payload(timed_out, is_error=True)
        self.assertTrue(payload["timed_out"])
        self.assertEqual(payload["error"], "OMP timed out after 1s.")
        self.assertEqual(payload["changed_files"], ["before-timeout.txt"])
        self.assertEqual(ping["result"], {})

        self.omp.unlink()
        missing, = self.exchange(self.stage_call("implement"))
        payload = self.result_payload(missing, is_error=True)
        self.assertEqual(payload["executor"], "omp")
        self.assertEqual(payload["error"], "OMP binary not found.")

    def test_handoff_default_writes_utf8_package_and_returns_command_without_launch(self):
        self.store_routing(handoff={"enabled": False})
        reply, rejected = self.exchange(
            self.handoff_call(key_files=["代码.py", "test.py"], constraints="保留原接口"),
            self.handoff_call(task_goal="修改交接包", execute_now=True),
        )
        payload = self.result_payload(reply)
        target = self.workdir / ".pipeline/handoff_omp.md"
        self.assertEqual(payload["handoff_file"], str(target))
        self.assertEqual(payload["stdin_file"], str(target))
        self.assertEqual(payload["executor"], "omp")
        self.assertIsNone(payload["model"])
        self.assertFalse(payload["executed"])
        self.assertEqual(payload["command"], [
            sys.executable, str(self.omp), "-p", "--no-session", "--mode", "text", "--cwd", str(self.workdir),
            "--thinking", "high", "--max-time", "1800", "--approval-mode", "yolo",
        ])
        self.assertEqual(target.read_text(encoding="utf-8"), (
            "# OMP 任务交接\n\n请依据以下交接信息，在当前工作目录接续剩余任务。\n\n"
            "## 任务目标\n\n完成中文交接\n\n## 已完成的工作\n\n已实现第一步\n\n"
            "## 剩余任务\n\n- 检查代码\n- 运行验证\n\n## 关键文件\n\n- 代码.py\n- test.py\n\n## 约束\n\n保留原接口\n"
        ))
        self.assertIn("overwrite=True", self.result_payload(rejected, is_error=True)["error"])
        self.assertFalse(self.omp_log.exists())
        self.assertFalse(self.launch_log.exists())

    def test_handoff_execute_now_feeds_the_saved_package_to_omp(self):
        self.store_routing(handoff={"model": "configured/model", "thinking": "low", "timeout_sec": 51})
        reply, = self.run_omp(self.handoff_call(
            execute_now=True, model=" selected/model ", thinking="max", timeout_sec=12,
            handoff_file=r"notes\交接.md",
        ), behavior={"writes": {"done.txt": "接管完成"}})
        payload = self.result_payload(reply)
        self.assertTrue(payload["executed"])
        self.assertFalse(payload["timed_out"])
        self.assertEqual(payload["returncode"], 0)
        self.assertEqual(payload["model"], "selected/model")
        self.assertEqual(payload["stderr_tail"], "OMP 诊断\n")
        report = json.loads(payload["last_message"])
        target = self.workdir / "notes/交接.md"
        self.assertEqual(payload["handoff_file"], str(target))
        self.assertEqual(report["prompt"].encode("utf-8"), target.read_bytes())
        self.assertEqual(report["argv"], payload["command"][2:])
        self.assertEqual(report["argv"][-8:], [
            "--model", "selected/model", "--thinking", "max", "--max-time", "12", "--approval-mode", "yolo",
        ])
        self.assertEqual((self.workdir / "done.txt").read_text(encoding="utf-8"), "接管完成")
        self.assertEqual(len(self.omp_log.read_text(encoding="utf-8").splitlines()), 1)

    def test_returned_handoff_command_passes_literal_arguments_and_exact_file_bytes(self):
        self.store_routing()
        model = 'local/planner\'s & "model"'
        reply, = self.exchange(self.handoff_call(handoff_file="planner's & work/交接.md", model=model))
        payload = self.result_payload(reply)
        self.assertFalse(self.omp_log.exists())
        command_line = payload["command_line"]
        if os.name == "nt":
            shell = bridge.windows_system_executable("WindowsPowerShell/v1.0/powershell.exe")
            encoded = base64.b64encode(command_line.encode("utf-16-le")).decode("ascii")
            command = [str(shell), "-NoProfile", "-NonInteractive", "-EncodedCommand", encoded]
        else:
            command = [shutil.which("sh"), "-c", command_line]
        completed = subprocess.run(command, capture_output=True, env=self.env, timeout=10)
        self.assertEqual(completed.returncode, 0, completed.stderr)
        report = json.loads(completed.stdout.decode("utf-8"))
        self.assertEqual(report["argv"], payload["command"][2:])
        self.assertIn(model, report["argv"])
        self.assertEqual(report["prompt"].encode("utf-8"), Path(payload["stdin_file"]).read_bytes())

    def test_handoff_model_fallback_order_including_omp_default(self):
        stages = default_stages()
        for implement, configured, supplied, expected in (
            ("omp", "config/model", {"model": "argument/model"}, "argument/model"),
            ("omp", "config/model", {"model": " "}, "config/model"),
            ("omp", "", {}, "implement/model"),
            ("codex", "", {}, None),
        ):
            with self.subTest(implement=implement, configured=configured, supplied=supplied):
                stages["implement"].update(executor=implement, model="implement/model")
                self.store_routing(stages, handoff={"model": configured, "thinking": "medium", "timeout_sec": 1})
                reply, = self.exchange(self.handoff_call(handoff_file="handoff.md", overwrite=True, **supplied))
                payload = self.result_payload(reply)
                self.assertEqual(payload["model"], expected)
                self.assertEqual(payload["command"][8:], [
                    *(["--model", expected] if expected else []),
                    "--thinking", "medium", "--max-time", "1", "--approval-mode", "yolo",
                ])
        self.assertFalse(self.omp_log.exists())

    def test_handoff_argument_validation_leaves_workspace_untouched(self):
        self.store_routing()
        invalid = (
            ("workdir", str(self.workdir / "missing")), ("task_goal", ""), ("task_goal", None),
            ("completed_summary", " \n"), ("remaining_tasks", []), ("remaining_tasks", "task"),
            ("remaining_tasks", ["task", 1]), ("remaining_tasks", [" "]), ("key_files", "file"),
            ("key_files", [None]), ("constraints", False), ("handoff_file", " "),
            ("overwrite", 0), ("execute_now", "false"), ("model", True), ("thinking", "ultra"),
            ("timeout_sec", False), ("timeout_sec", 3601),
        )
        *replies, unknown, ping = self.exchange(
            *(self.handoff_call(**{key: value}) for key, value in invalid),
            self.handoff_call(target_executor="omp"), request("ping", 2),
        )
        for reply, (key, value) in zip(replies, invalid, strict=True):
            with self.subTest(key=key, value=value):
                self.assertIn(key, self.result_payload(reply, is_error=True)["error"])
        self.assertEqual(unknown["error"]["code"], -32602)
        self.assertEqual(ping["result"], {})
        self.assertEqual(list(self.workdir.iterdir()), [])
        self.assertFalse(self.omp_log.exists())

    def test_handoff_rejects_absolute_drive_unc_and_parent_traversal_paths(self):
        paths = [
            str(self.workdir / "absolute.md"), "/absolute.md", r"\rooted.md", "C:relative.md",
            r"D:\absolute.md", r"\\server\share\file.md", "//server/share/file.md",
            "../outside.md", r"notes\..\file.md", "a/D:escape.md", ".", "directory/",
            "not\x00a-path.md",
        ]
        if os.name == "nt":
            paths += ["dir/.. /escape.md", "base.md:stream", "dir/NUL"]
        replies = self.exchange(*(self.handoff_call(handoff_file=path, execute_now=True) for path in paths))
        for reply, path in zip(replies, paths, strict=True):
            with self.subTest(path=path):
                self.assertIn("handoff_file", self.result_payload(reply, is_error=True)["error"])
        self.assertEqual(list(self.workdir.iterdir()), [])
        self.assertFalse(self.omp_log.exists())

    def test_handoff_refuses_to_escape_through_directory_link_or_windows_junction(self):
        outside = self.workdir.parent / "outside"
        outside.mkdir()
        existing = outside / "handoff_omp.md"
        existing.write_bytes(b"original")
        link = self.workdir / ".pipeline"
        if os.name == "nt":
            import _winapi
            _winapi.CreateJunction(str(outside), str(link))
        else:
            link.symlink_to(outside, target_is_directory=True)
        replies = self.exchange(
            self.handoff_call(), self.handoff_call(overwrite=True),
            self.handoff_call(handoff_file=".pipeline/sub/new.md"),
            self.handoff_call(handoff_file=".pipeline", overwrite=True),
        )
        for reply in replies:
            self.assertIn("必须位于工作目录内", self.result_payload(reply, is_error=True)["error"])
        self.assertEqual(list(outside.iterdir()), [existing])
        self.assertEqual(existing.read_bytes(), b"original")

    def test_handoff_refuses_to_overwrite_an_in_workspace_file_symlink(self):
        target = self.workdir / "alias.md"
        original = self.workdir / "original.md"
        original.write_bytes(b"original")
        link_metadata = nullcontext()
        try:
            target.symlink_to(original)
        except OSError as exc:
            if getattr(exc, "winerror", None) != 1314:
                raise
            # This Windows account can create junctions but lacks the file symlink privilege.
            target.write_bytes(b"original")
            lstat = Path.lstat
            link_metadata = mock.patch.object(Path, "lstat", autospec=True, side_effect=lambda path: (
                SimpleNamespace(st_mode=stat.S_IFLNK) if path == target else lstat(path)
            ))
        with mock.patch.dict(os.environ, self.env, clear=True), link_metadata:
            reply = bridge.handle_request(self.handoff_call(handoff_file=target.name, overwrite=True), str(self.data_dir))
        self.assertIn("不能覆盖符号链接", self.result_payload(reply, is_error=True)["error"])
        self.assertEqual(original.read_bytes(), b"original")
        self.assertEqual(target.read_bytes(), b"original")

    def test_handoff_exclusive_create_detects_race_and_overwrite_is_atomic(self):
        target = self.workdir / "handoff.md"
        open_original = os.open

        def create_concurrently(path, flags, mode=0o777, *, dir_fd=None):
            if flags & os.O_CREAT:
                self.assertEqual(path, target if os.name == "nt" else target.name)
                self.assertEqual(dir_fd is None, os.name == "nt")
                required_flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
                self.assertEqual(flags & required_flags, required_flags)
                target.write_bytes(b"concurrent handoff")
            return open_original(path, flags, mode, dir_fd=dir_fd)

        def deny_replace(source, destination, *, src_dir_fd=None, dst_dir_fd=None):
            self.assertEqual(src_dir_fd, dst_dir_fd)
            if os.name == "nt":
                self.assertIsNone(src_dir_fd)
                self.assertEqual(source.parent, target.parent)
                self.assertEqual(destination, target)
            else:
                self.assertNotIn("/", source)
                self.assertEqual(destination, target.name)
                info = os.fstat(src_dir_fd)
                self.assertEqual((info.st_dev, info.st_ino), bridge.workdir_identity(target.parent))
            raise PermissionError("could not replace")

        message = self.handoff_call(handoff_file=target.name)
        overwrite = self.handoff_call(handoff_file=target.name, overwrite=True)
        with mock.patch.dict(os.environ, self.env, clear=True):
            with mock.patch.object(bridge.os, "open", side_effect=create_concurrently):
                reply = bridge.handle_request(message, str(self.data_dir))
            self.assertIn("已存在", self.result_payload(reply, is_error=True)["error"])
            self.assertEqual(target.read_bytes(), b"concurrent handoff")
            with mock.patch.object(bridge.os, "replace", side_effect=deny_replace):
                failed = bridge.handle_request(overwrite, str(self.data_dir))
            self.assertIn("could not replace", self.result_payload(failed, is_error=True)["error"])
            self.assertEqual(list(self.workdir.iterdir()), [target])
            self.assertEqual(target.read_bytes(), b"concurrent handoff")
            previous = self.workdir / "previous.md"
            os.link(target, previous)
            self.result_payload(bridge.handle_request(overwrite, str(self.data_dir)))
        self.assertEqual(previous.read_bytes(), b"concurrent handoff")
        self.assertIn("完成中文交接", target.read_text(encoding="utf-8"))
        self.assertCountEqual(self.workdir.iterdir(), [target, previous])

    def test_handoff_rejects_parent_replaced_after_validation(self):
        identity_original = bridge.workdir_identity
        for overwrite in (False, True):
            with self.subTest(overwrite=overwrite):
                parent = self.workdir / f"parent-{overwrite}"
                displaced = parent.with_name(f"{parent.name}-displaced")
                parent.mkdir()
                target = parent / "handoff.md"
                if overwrite:
                    target.write_bytes(b"original")

                def replace_parent(directory):
                    identity = identity_original(directory)
                    if directory == parent and not displaced.exists():
                        parent.rename(displaced)
                        parent.mkdir()
                        target.write_bytes(b"replacement directory")
                    return identity

                message = self.handoff_call(
                    handoff_file=f"{parent.name}/{target.name}", overwrite=overwrite, execute_now=True,
                )
                with mock.patch.dict(os.environ, self.env, clear=True), mock.patch.object(
                    bridge, "workdir_identity", side_effect=replace_parent,
                ):
                    reply = bridge.handle_request(message, str(self.data_dir))
                self.assertIn("父目录在写入期间发生了变化", self.result_payload(reply, is_error=True)["error"])
                self.assertEqual(list(parent.iterdir()), [target])
                self.assertEqual(target.read_bytes(), b"replacement directory")
                if overwrite:
                    self.assertEqual(list(displaced.iterdir()), [displaced / target.name])
                    self.assertEqual((displaced / target.name).read_bytes(), b"original")
                else:
                    self.assertEqual(list(displaced.iterdir()), [])
        self.assertFalse(self.omp_log.exists())

    def test_handoff_pins_parent_during_creation_and_replacement(self):
        open_original, replace_original = os.open, os.replace
        outside = self.workdir.parent / "outside workspace"
        outside.mkdir()
        outside_file = outside / "handoff.md"
        outside_file.write_bytes(b"outside")
        for overwrite in (False, True):
            with self.subTest(overwrite=overwrite):
                parent = self.workdir / f"pinned-{overwrite}"
                parent.mkdir()
                displaced = parent.with_name(f"{parent.name}-displaced")
                target = parent / outside_file.name
                if overwrite:
                    target.write_bytes(b"original")
                parent_identity = bridge.workdir_identity(parent)

                def race_at_create(path, flags, mode=0o777, *, dir_fd=None):
                    if flags & os.O_EXCL:
                        if os.name == "nt":
                            with self.assertRaises(PermissionError):
                                parent.rename(displaced)
                        else:
                            info = os.fstat(dir_fd)
                            self.assertEqual((info.st_dev, info.st_ino), parent_identity)
                            parent.rename(displaced)
                            parent.symlink_to(outside, target_is_directory=True)
                    return open_original(path, flags, mode, dir_fd=dir_fd)

                def race_at_replace(source, destination, **directory_fds):
                    with self.assertRaises(PermissionError):
                        parent.rename(displaced)
                    return replace_original(source, destination, **directory_fds)

                message = self.handoff_call(handoff_file=f"{parent.name}/{target.name}", overwrite=overwrite)
                with mock.patch.dict(os.environ, self.env, clear=True), mock.patch.object(
                    bridge.os, "open", side_effect=race_at_create,
                ), mock.patch.object(bridge.os, "replace", side_effect=race_at_replace) as replace:
                    reply = bridge.handle_request(message, str(self.data_dir))
                if os.name == "nt":
                    self.result_payload(reply)
                    self.assertEqual(replace.call_count, int(overwrite))
                    self.assertEqual(list(parent.iterdir()), [target])
                    self.assertIn("完成中文交接", target.read_text(encoding="utf-8"))
                    parent.rename(displaced)
                else:
                    self.assertIn("父目录在写入期间发生了变化", self.result_payload(reply, is_error=True)["error"])
                    replace.assert_not_called()
                    original = displaced / target.name
                    self.assertEqual(list(displaced.iterdir()), [original] if overwrite else [])
                    if overwrite:
                        self.assertEqual(original.read_bytes(), b"original")
                self.assertEqual(list(outside.iterdir()), [outside_file])
                self.assertEqual(outside_file.read_bytes(), b"outside")

    @unittest.skipUnless(os.name == "posix", "Requires POSIX directory descriptors")
    def test_handoff_overwrite_aborts_when_parent_moves_at_commit(self):
        original_stat = os.stat
        for recreate in (False, True):
            with self.subTest(recreate=recreate):
                parent = self.workdir / f"commit-parent-{recreate}"
                displaced = self.workdir.parent / f"displaced-{recreate}"
                parent.mkdir()
                target = parent / "handoff.md"
                target.write_bytes(b"original")

                def move_parent_at_target_check(path, *, dir_fd=None, follow_symlinks=True):
                    info = original_stat(path, dir_fd=dir_fd, follow_symlinks=follow_symlinks)
                    if dir_fd is not None and path == target.name and any(
                        name.startswith(".handoff-") for name in os.listdir(dir_fd)
                    ):
                        parent.rename(displaced)
                        if recreate:
                            parent.mkdir()
                            target.write_bytes(b"replacement")
                    return info

                message = self.handoff_call(handoff_file=f"{parent.name}/{target.name}", overwrite=True)
                with mock.patch.dict(os.environ, self.env, clear=True), mock.patch.object(
                    bridge.os, "stat", side_effect=move_parent_at_target_check,
                ), mock.patch.object(bridge.os, "replace") as replace:
                    reply = bridge.handle_request(message, str(self.data_dir))
                self.assertIn("父目录在写入期间发生了变化", self.result_payload(reply, is_error=True)["error"])
                replace.assert_not_called()
                original = displaced / target.name
                self.assertEqual(list(displaced.iterdir()), [original])
                self.assertEqual(original.read_bytes(), b"original")
                if recreate:
                    self.assertEqual(list(parent.iterdir()), [target])
                    self.assertEqual(target.read_bytes(), b"replacement")

    def test_handoff_without_available_omp_still_writes_a_resume_package(self):
        dry, immediate = self.exchange(self.handoff_call(), self.handoff_call(handoff_file="next.md", execute_now=True))
        for response, execute_now in ((dry, False), (immediate, True)):
            payload = self.result_payload(response, is_error=execute_now)
            self.assertEqual(payload["command"][:2], ["omp", "-p"])
            self.assertFalse(payload["executed"])
            self.assertTrue(Path(payload["handoff_file"]).is_file())
        self.assertEqual(self.result_payload(immediate, is_error=True)["error"], "OMP binary not found.")
        self.assertFalse(self.omp_log.exists())

    def test_handoff_exec_failure_keeps_package_and_reports_process_status(self):
        self.store_routing()
        negative, = self.run_omp(self.handoff_call(execute_now=True), behavior={"returncode": 7})
        payload = self.result_payload(negative, is_error=True)
        self.assertTrue(payload["executed"])
        self.assertEqual(payload["returncode"], 7)
        self.assertTrue(Path(payload["handoff_file"]).is_file())
        message = self.handoff_call(execute_now=True, handoff_file="retry.md", timeout_sec=1)
        with mock.patch.dict(os.environ, self.env, clear=True), mock.patch.object(bridge, "run_command") as run:
            run.side_effect = OSError("launch error")
            rejected = bridge.handle_request(message, str(self.data_dir))
            payload = self.result_payload(rejected, is_error=True)
            self.assertFalse(payload["executed"])
            self.assertEqual(payload["error"], "launch error")
            target = Path(payload["handoff_file"])
            self.assertTrue(target.is_file())
            run.side_effect = None
            run.return_value = (None, b"partial", b"", True)
            message["params"]["arguments"]["overwrite"] = True
            timed_out = bridge.handle_request(message, str(self.data_dir))
            payload = self.result_payload(timed_out, is_error=True)
            self.assertTrue(payload["executed"])
            self.assertTrue(payload["timed_out"])
            self.assertEqual(payload["error"], "OMP timed out after 1s.")
            self.assertEqual(payload["last_message"], "partial")
            run.assert_called_with(payload["command"], 1, target.read_bytes())


if __name__ == "__main__":
    unittest.main()
