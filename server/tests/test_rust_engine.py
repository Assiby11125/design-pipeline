import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
def _make_junction(link, target):
    try:
        import _winapi
        _winapi.CreateJunction(str(target), str(link))
        return
    except (ImportError, AttributeError, OSError):
        subprocess.run(["cmd", "/C", "mklink", "/J", str(link), str(target)], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
def _default_stages():
    return {
        "plan": {"executor": "codex", "model": "ag/plan", "reasoning_effort": "high", "timeout_sec": 60, "enable_web_search": False},
        "implement": {"executor": "codex", "model": "ag/work", "reasoning_effort": "high", "timeout_sec": 60, "enable_web_search": False},
        "review": {"executor": "codex", "model": "ag/review", "reasoning_effort": "high", "timeout_sec": 60, "enable_web_search": False},
    }
ROOT = Path(__file__).resolve().parents[2]
SANSHENG = ROOT / "rust" / "target" / "release" / "sansheng.exe"
PANEL_URI = "ui://codex-dispatch/routing-panel.html"
def encode_frame(message, separator=None):
    body = json.dumps(message, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if separator is None:
        return body + b"\n"
    return (
        f"Content-Length: {len(body)}".encode("ascii")
        + separator
        + b"Content-Type: application/vscode-jsonrpc; charset=utf-8"
        + separator
        + separator
        + body
    )
class RustEngineTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="sansheng test ")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.home = self.root / "home"
        self.workdir = self.root / "workspace"
        self.data_dir = self.root / "data"
        for directory in (self.home, self.workdir, self.data_dir):
            directory.mkdir(parents=True, exist_ok=True)
        self.env = dict(
            os.environ,
            HOME=str(self.home),
            USERPROFILE=str(self.home),
            CODEX_DISPATCH_DATA_DIR=str(self.data_dir),
            PYTHONDONTWRITEBYTECODE="1",
        )
        self.env.pop("CODEX_DISPATCH_UI_HTML", None)
        self.env.pop("CODEX_BIN", None)
        self.env.pop("OMP_AGENT_DIR", None)
        self.env.pop("OMP_HOME", None)
        self.env.pop("PLUGIN_DATA", None)
    def run_cli(self, *args, input_bytes=None, env=None, timeout=20):
        return subprocess.run(
            [str(SANSHENG), *args],
            input=input_bytes,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            cwd=self.root,
            env=env or self.env,
            timeout=timeout,
        )
    def mcp_exchange(self, *messages, separator=None, env=None, cli=()):
        payload = b"".join(encode_frame(message, separator) for message in messages)
        completed = subprocess.run(
            [str(SANSHENG), "mcp", *cli],
            input=payload,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            cwd=self.root,
            env=env or self.env,
            timeout=30,
        )
        self.assertEqual(completed.returncode, 0, completed.stderr.decode("utf-8", "replace"))
        replies = []
        if separator is not None:
            output = completed.stdout
            offset = 0
            while offset < len(output):
                header_end = output.index(b"\r\n\r\n", offset)
                header = output[offset:header_end].decode("ascii")
                key, _, value = header.partition(":")
                self.assertEqual(key.lower(), "content-length")
                length = int(value.strip())
                body_start = header_end + 4
                body = output[body_start:body_start + length]
                self.assertEqual(len(body), length)
                replies.append(json.loads(body.decode("utf-8")))
                offset = body_start + length
        else:
            for line in completed.stdout.splitlines():
                replies.append(json.loads(line.decode("utf-8")))
        return replies
    def result_payload(self, response, is_error=False):
        result = response["result"]
        self.assertIs(result["isError"], is_error)
        return result["structuredContent"]
    def test_cli_version_hook_radar_toolkit(self):
        version = self.run_cli("--version")
        self.assertEqual(version.returncode, 0)
        self.assertIn("sansheng 4.0.0", version.stdout.decode("utf-8"))
        routing = {
            "version": 1,
            "stages": {
                "plan": {"executor": "agy", "model": "x", "reasoning_effort": "high", "timeout_sec": 600, "enable_web_search": False},
                "implement": {"executor": "codex", "model": "x", "reasoning_effort": "high", "timeout_sec": 900, "enable_web_search": False},
                "review": {"executor": "codex", "model": "y", "reasoning_effort": "high", "timeout_sec": 600, "enable_web_search": False},
            },
            "handoff": {"enabled": True, "threshold_percent": 3},
            "implement_model_tier": "auto",
        }
        (self.data_dir / "routing.json").write_text(json.dumps(routing, ensure_ascii=False), encoding="utf-8")
        hook_input = b'{"conversationId":"rust-e2e"}'
        first = self.run_cli("hook", input_bytes=hook_input)
        self.assertEqual(first.returncode, 0)
        notice = first.stdout.decode("utf-8")
        self.assertIn("injectSteps", notice)
        self.assertLess(len(notice.encode("utf-8")), 260)
        started = time.perf_counter()
        second = self.run_cli("hook", input_bytes=hook_input)
        elapsed_ms = (time.perf_counter() - started) * 1000
        self.assertEqual(json.loads(second.stdout.decode("utf-8")), {})
        self.assertLess(elapsed_ms, 80)
        radar = self.run_cli("radar", "--list-windows")
        self.assertEqual(radar.returncode, 0)
        radar_data = json.loads(radar.stdout.decode("utf-8"))
        self.assertIsInstance(radar_data.get("windows"), list)
        self.assertEqual(len(radar_data.get("screen", [])), 2)
        source_dir = self.root / "source"
        source_dir.mkdir()
        (source_dir / "demo.py").write_text("def hello(name: str):\n    return name\n", encoding="utf-8")
        mapped = self.run_cli("map", "--dir", str(source_dir), "--json")
        self.assertEqual(mapped.returncode, 0)
        mapped_data = json.loads(mapped.stdout.decode("utf-8"))
        self.assertEqual(mapped_data["file_count"], 1)
        self.assertEqual(mapped_data["files"][0]["symbols"][0]["name"], "hello")
        log_file = self.root / "build.log"
        log_file.write_text("noise\nValueError: boom\n", encoding="utf-8")
        condensed = self.run_cli("condense-log", "--file", str(log_file), "--json")
        self.assertEqual(condensed.returncode, 0)
        condensed_data = json.loads(condensed.stdout.decode("utf-8"))
        self.assertIn("ValueError: boom", condensed_data["condensed_text"])
        repo = self.root / "repo"
        repo.mkdir()
        for command in (
            ["git", "init"],
            ["git", "config", "user.name", "Sansheng Tester"],
            ["git", "config", "user.email", "tester@example.com"],
        ):
            subprocess.run(command, cwd=repo, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        (repo / "notes.txt").write_text("base\n", encoding="utf-8")
        subprocess.run(["git", "add", "notes.txt"], cwd=repo, check=True)
        subprocess.run(["git", "commit", "-m", "base"], cwd=repo, check=True, stdout=subprocess.DEVNULL)
        (repo / "notes.txt").write_text("dirty\n", encoding="utf-8")
        snap = self.run_cli("snapshot", "--repo", str(repo), "--label", "e2e", "--json")
        self.assertEqual(snap.returncode, 0)
        snap_data = json.loads(snap.stdout.decode("utf-8"))
        (repo / "notes.txt").write_text("changed\n", encoding="utf-8")
        rollback = self.run_cli("rollback", "--repo", str(repo), "--id", snap_data["id"], "--json")
        self.assertEqual(rollback.returncode, 0)
        self.assertEqual((repo / "notes.txt").read_text(encoding="utf-8"), "dirty\n")
        gate_clean = self.run_cli("gate", "--repo", str(repo), "--json", "--", sys.executable, "-c", "raise SystemExit(0)")
        self.assertEqual(gate_clean.returncode, 0)
        self.assertTrue(json.loads(gate_clean.stdout.decode("utf-8"))["ok"])
        (repo / "secret.txt").write_text("token=sk-" + "A1b2C3d4E5" * 3 + "\n", encoding="utf-8")
        gate_fail = self.run_cli("gate", "--repo", str(repo), "--json")
        self.assertNotEqual(gate_fail.returncode, 0)
        gate_payload = json.loads(gate_fail.stdout.decode("utf-8"))
        self.assertFalse(gate_payload["ok"])
    def test_mcp_protocol_routing_and_framing(self):
        initialize = {
            "jsonrpc": "2.0", "id": 1, "method": "initialize",
            "params": {"protocolVersion": "2025-03-26", "capabilities": {}, "clientInfo": {"name": "tester", "version": "1"}},
        }
        tools_request = {"jsonrpc": "2.0", "id": 2, "method": "tools/list"}
        panel_request = {"jsonrpc": "2.0", "id": 3, "method": "resources/read", "params": {"uri": PANEL_URI}}
        routing_request = {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "codex_get_routing", "arguments": {}}}
        compact_request = {"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {"name": "codex_get_routing", "arguments": {"compact": True}}}
        (self.home / ".codex").mkdir(parents=True, exist_ok=True)
        (self.home / ".codex" / "magpie-models.json").write_text(
            json.dumps([{"id": f"provider/model-{i}"} for i in range(25)]),
            encoding="utf-8",
        )
        replies = self.mcp_exchange(
            initialize, tools_request, panel_request, routing_request, compact_request,
            env=dict(self.env, CODEX_DISPATCH_UI_HTML=str(ROOT / "server/ui/routing_panel.html")),
        )
        self.assertEqual(replies[0]["result"]["serverInfo"], {"name": "codex-tri-model-dispatch", "version": "4.0.0"})
        tools = replies[1]["result"]["tools"]
        self.assertEqual(len(tools), 8)
        self.assertIn("compact", next(tool for tool in tools if tool["name"] == "codex_get_routing")["inputSchema"]["properties"])
        self.assertIn("<title>", replies[2]["result"]["contents"][0]["text"])
        normal = replies[3]["result"]
        compact = replies[4]["result"]
        normal_bytes = len(normal["content"][0]["text"].encode("utf-8"))
        compact_bytes = len(compact["content"][0]["text"].encode("utf-8"))
        self.assertLess(compact_bytes, 320)
        self.assertGreater((1 - compact_bytes / normal_bytes) * 100, 85)
        compact_text = json.loads(compact["content"][0]["text"])
        self.assertEqual(compact_text["implement_tier"], compact["structuredContent"]["implement_tier_info"]["effective"])
        self.assertEqual(compact_text["handoff"], {
            "enabled": compact["structuredContent"]["routing"]["handoff"]["enabled"],
            "threshold_percent": compact["structuredContent"]["routing"]["handoff"]["threshold_percent"],
        })
        self.assertIn("local_models", normal["structuredContent"])
        self.assertIn("codex_runtimes", normal["structuredContent"])
        warm = self.mcp_exchange(compact_request, compact_request)
        self.assertEqual([reply["id"] for reply in warm], [5, 5])
        self.assertEqual(warm[0]["result"]["content"][0]["text"], warm[1]["result"]["content"][0]["text"])
        started = time.perf_counter()
        fresh = self.mcp_exchange(compact_request)
        elapsed_ms = (time.perf_counter() - started) * 1000
        self.assertEqual(fresh[0]["id"], 5)
        self.assertLess(elapsed_ms, 80)
        framed = self.mcp_exchange(
            {"jsonrpc": "2.0", "id": "frame", "method": "ping"},
            separator=b"\r\n",
        )
        self.assertEqual(framed, [{"jsonrpc": "2.0", "id": "frame", "result": {}}])
    def test_mcp_save_routing_implementation_and_handoff(self):
        fake_codex = self.root / "fake_codex.py"
        fake_codex.write_text(
            "import json, os, sys\n"
            "from pathlib import Path\n"
            "args = sys.argv[1:]\n"
            "if args == ['--version']:\n"
            "    print('codex 9.9.9')\n"
            "    raise SystemExit(0)\n"
            "prompt = sys.stdin.buffer.read().decode('utf-8')\n"
            "workdir = Path(args[args.index('-C') + 1])\n"
            "output = Path(args[args.index('-o') + 1])\n"
            "behavior = json.loads(os.environ.get('FAKE_CODEX_BEHAVIOR', '{}'))\n"
            "for name, text in behavior.get('writes', {}).items():\n"
            "    path = workdir / name\n"
            "    path.parent.mkdir(parents=True, exist_ok=True)\n"
            "    path.write_text(text, encoding='utf-8')\n"
            "output.write_text(json.dumps({'prompt': prompt}, ensure_ascii=False), encoding='utf-8')\n",
            encoding="utf-8",
        )
        stages = {
            "plan": {"executor": "codex", "model": "ag/plan", "reasoning_effort": "high", "timeout_sec": 60, "enable_web_search": False},
            "implement": {"executor": "codex", "model": "ag/work", "reasoning_effort": "high", "timeout_sec": 60, "enable_web_search": False},
            "review": {"executor": "codex", "model": "ag/review", "reasoning_effort": "high", "timeout_sec": 60, "enable_web_search": False},
        }
        save = {
            "jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": "codex_save_routing", "arguments": {"stages": stages, "codex_runtime": "custom", "codex_custom_path": str(fake_codex)}},
        }
        safe_write = {
            "jsonrpc": "2.0", "id": 2, "method": "tools/call",
            "params": {"name": "codex_implement", "arguments": {"workdir": str(self.workdir), "task_brief": "write allowed", "files_owned": ["src/allowed.py"]}},
        }
        escape_write = {
            "jsonrpc": "2.0", "id": 3, "method": "tools/call",
            "params": {"name": "codex_implement", "arguments": {"workdir": str(self.workdir), "task_brief": "write escape", "files_owned": ["src/allowed.py"]}},
        }
        env = dict(self.env, CODEX_BIN=str(fake_codex), FAKE_CODEX_BEHAVIOR=json.dumps({"writes": {"src/allowed.py": "ok"}}))
        replies = self.mcp_exchange(save, safe_write, env=env)
        self.assertEqual(replies[0]["result"]["structuredContent"]["routing"]["codex_runtime"], "custom")
        safe_payload = self.result_payload(replies[1])
        self.assertEqual(safe_payload["changed_files"], ["src/allowed.py"])
        self.assertEqual(safe_payload["boundary_violations"], [])
        env_escape = dict(env, FAKE_CODEX_BEHAVIOR=json.dumps({"writes": {"outside.txt": "bad"}}))
        replies = self.mcp_exchange(escape_write, env=env_escape)
        escape_payload = self.result_payload(replies[0], is_error=True)
        self.assertEqual(escape_payload["changed_files"], ["outside.txt"])
        self.assertEqual(escape_payload["boundary_violations"], ["outside.txt"])
        handoff = {
            "jsonrpc": "2.0", "id": 4, "method": "tools/call",
            "params": {"name": "codex_handoff_to_omp", "arguments": {
                "workdir": str(self.workdir),
                "task_goal": "接续任务",
                "completed_summary": "已完成",
                "remaining_tasks": ["检查"],
            }},
        }
        replies = self.mcp_exchange(handoff, env=env)
        payload = self.result_payload(replies[0])
        target = Path(payload["handoff_file"])
        self.assertTrue(target.is_file())
        self.assertIn("接续任务", target.read_text(encoding="utf-8"))
        self.assertFalse(payload["executed"])
    def test_mcp_rejects_junction_escape_and_handles_large_timeout_and_blank_lines(self):
        if os.name == "nt":
            outside = self.root / "outside"
            outside.mkdir()
            (outside / "secret.txt").write_text("outside", encoding="utf-8")
            junction = self.workdir / "escape"
            _make_junction(junction, outside)
            self.addCleanup(lambda: junction.exists() and subprocess.run(
                ["cmd", "/C", "rmdir", str(junction)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
            ))
            stages = _default_stages()
            fake = self.root / "fake_timeout.py"
            fake.write_text(
                "import sys, time, subprocess\n"
                "if sys.argv[1:] == ['--version']:\n"
                "    print('codex 9.9.9')\n"
                "    raise SystemExit(0)\n"
                "subprocess.Popen([sys.executable, \"-c\", \"import time; time.sleep(30)\"])\n"
                "time.sleep(5)\n",
                encoding="utf-8",
            )
            save = {
                "jsonrpc": "2.0", "id": 1, "method": "tools/call",
                "params": {"name": "codex_save_routing", "arguments": {
                    "stages": stages, "codex_runtime": "custom", "codex_custom_path": str(fake),
                }},
            }
            env = dict(self.env, CODEX_BIN=str(fake))
            replies = self.mcp_exchange(save, env=env)
            self.assertEqual(self.result_payload(replies[0])["routing"]["codex_runtime"], "custom")
            escape_call = {
                "jsonrpc": "2.0", "id": 2, "method": "tools/call",
                "params": {"name": "codex_implement", "arguments": {
                    "workdir": str(self.workdir), "task_brief": "escape",
                    "files_owned": ["escape/secret.txt"],
                }},
            }
            replies = self.mcp_exchange(escape_call, env=env)
            error = self.result_payload(replies[0], is_error=True)["error"]
            self.assertIn("escapes workdir", error)
            brief = "x" * (256 * 1024)
            plan_call = {
                "jsonrpc": "2.0", "id": 3, "method": "tools/call",
                "params": {"name": "codex_plan", "arguments": {
                    "workdir": str(self.workdir), "plan_brief": brief, "timeout_sec": 1,
                }},
            }
            started = time.perf_counter()
            replies = self.mcp_exchange(plan_call, env=env)
            elapsed = time.perf_counter() - started
            payload = self.result_payload(replies[0], is_error=True)
            self.assertTrue(payload["timed_out"])
            self.assertLess(elapsed, 3.5)

        self.assertTrue((ROOT / "server" / "ui" / "routing_panel.html").is_file())

    def test_mcp_blank_jsonl_lines_and_panel_from_external_cwd(self):
        panel_request = {
            "jsonrpc": "2.0", "id": 1, "method": "resources/read",
            "params": {"uri": PANEL_URI},
        }
        payload = b"\n\r\n" + json.dumps(panel_request).encode("utf-8") + b"\n\n"
        external = self.root / "external"
        external.mkdir()
        env = dict(self.env)
        env.pop("CODEX_DISPATCH_UI_HTML", None)
        completed = subprocess.run(
            [str(SANSHENG), "mcp"], input=payload, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            cwd=external, env=env, timeout=20,
        )
        self.assertEqual(completed.returncode, 0, completed.stderr.decode("utf-8", "replace"))
        replies = [json.loads(line) for line in completed.stdout.splitlines() if line.strip()]
        self.assertEqual(len(replies), 1)
        self.assertIn("<title>", replies[0]["result"]["contents"][0]["text"])
if __name__ == "__main__":
    unittest.main()
