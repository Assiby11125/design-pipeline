import ast
import io
import json
import os
import queue
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from contextlib import contextmanager
from pathlib import Path

import codex_bridge_mcp as bridge


SERVER = Path(__file__).resolve().parents[1] / "codex_bridge_mcp.py"
PANEL_URI = "ui://codex-dispatch/routing-panel.html"
PANEL_MIME = "text/html;profile=mcp-app"
STAGE_BRIEFS = {"plan": "plan_brief", "implement": "task_brief", "review": "review_brief"}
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


class BridgeTests(unittest.TestCase):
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
            TMPDIR=str(self.messages), TMP=str(self.messages), TEMP=str(self.messages),
        )
        self.env.pop("CODEX_DISPATCH_UI_HTML", None)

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
                        "codex_plan", "codex_implement", "codex_review",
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
            **shared, "name": "模型调度面板", "description": "自由切换规划、写代码与冷启动审验的执行方与模型。",
        }]})
        expected_html = (SERVER.parent / "ui" / "routing_panel.html").read_bytes().decode("utf-8")
        self.assertIn('lang="zh-CN"', expected_html)
        self.assertIn("<title>模型调度面板</title>", expected_html)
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
        self.assertEqual(panel["title"], "模型调度面板")
        self.assertEqual(panel["inputSchema"], {"type": "object", "properties": {}, "additionalProperties": False})
        self.assertEqual(panel["_meta"], {
            "ui": {"resourceUri": PANEL_URI},
            "com.google.antigravity/ui": {"entrypoints": [
                {"type": "aux_pane", "title": "模型调度面板"}, {"type": "global", "title": "模型调度面板"},
            ]},
        })
        self.assertNotIn("ui", tools["codex_get_routing"].get("_meta", {}))
        self.assertEqual(tools["codex_save_routing"]["_meta"], {"ui": {"visibility": ["app", "model"]}})
        self.assertEqual(self.result_payload(opened), self.result_payload(queried))
        self.assertEqual(self.result_payload(queried), {
            "routing": {"version": 1, "stages": default_stages(), "custom_models": []},
            "local_models": ["workbuddy/glm-5.3", "模型甲", "模型乙"],
            "config_path": str(self.data_dir / "routing.json"), "warnings": [],
        })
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

    def test_save_reports_replace_failure_and_cleans_temporary_file(self):
        config = self.data_dir / "routing.json"
        config.mkdir(parents=True)
        existing = config / "existing.txt"
        existing.write_text("保留内容", encoding="utf-8")
        failed, ping = self.exchange(call("codex_save_routing", stages=default_stages()), request("ping", 2))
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
                self.assertEqual(payload["routing"], {"version": 1, "stages": default_stages(), "custom_models": []})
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

    @unittest.skipUnless(os.name == "nt", "PATHEXT batch discovery is Windows-only")
    def test_path_skips_batch_file_and_falls_back_to_native_binary(self):
        batch = self.binary.with_name("codex.cmd")
        batch.write_bytes(b'@echo off\r\necho ran > "%~dp0executed.txt"\r\n')
        binary = batch.with_suffix(".exe")
        overrides = {"CODEX_BIN": None, "PATH": str(batch.parent), "PATHEXT": ".CMD;.EXE;.COM;.BAT"}
        for native_exists in (False, True):
            with self.subTest(native_exists=native_exists):
                if native_exists:
                    self.install_native_python(binary)
                response, = self.exchange(call("codex_health"), overrides=overrides)
                payload = self.result_payload(response, is_error=not native_exists)
                self.assertEqual(payload["codex_bin"], str(binary) if native_exists else None)
                if native_exists:
                    self.assertTrue(payload["version"].startswith("Python 3."))
                else:
                    self.assertIsNone(payload["version"])
                diagnostic, catalog_warning = payload["diagnostics"]
                self.assertIn("magpie-models.json", catalog_warning)
                prefix = "Found batch file on PATH; skipping it for safety: "
                self.assertTrue(diagnostic.startswith(prefix), diagnostic)
                self.assertEqual(Path(diagnostic.removeprefix(prefix)), batch)
                self.assertFalse(batch.with_name("executed.txt").exists())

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
            behavior={"writes": {"source.py": "modified", "nested/new.txt": "new"}},
        )
        payload = self.result_payload(response, is_error=True)
        self.assertEqual(payload["returncode"], 0)
        self.assertEqual(payload["unexpected_mutations"], ["nested/new.txt", "source.py"])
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
        binary.write_text("Invalid executable format", encoding="utf-8")
        binary.chmod(0o755)
        review, implement = self.exchange(
            call("codex_review", workdir=str(self.workdir), review_brief="Review"),
            call("codex_implement", workdir=str(self.workdir), task_brief="Task", files_owned=["allowed.py"]),
            overrides={"CODEX_BIN": str(binary)},
        )
        review_payload = self.result_payload(review, is_error=True)
        self.assertTrue(review_payload["error"])
        self.assertEqual(review_payload["unexpected_mutations"], [])
        implement_payload = self.result_payload(implement, is_error=True)
        self.assertTrue(implement_payload["error"])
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


if __name__ == "__main__":
    unittest.main()
