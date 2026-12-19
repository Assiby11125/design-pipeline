import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

SERVER_DIR = Path(__file__).resolve().parents[1]
TOOLKIT_PATH = SERVER_DIR / "toolkit.py"
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))

import toolkit  # noqa: E402


def _init_git_repo(repo: Path) -> None:
    toolkit._run_git(repo, ["init"])
    toolkit._run_git(repo, ["config", "user.name", "Toolkit Tester"])
    toolkit._run_git(repo, ["config", "user.email", "toolkit@example.com"])
    toolkit._run_git(repo, ["config", "core.autocrlf", "false"])
    toolkit._run_git(repo, ["config", "core.safecrlf", "false"])


def _git(repo: Path, *args: str) -> str:
    proc = toolkit._run_git(repo, list(args))
    if proc.returncode != 0:
        raise AssertionError(
            f"git {' '.join(args)} failed: {proc.stderr}\n{proc.stdout}"
        )
    return proc.stdout.strip()


class CodeMapTests(unittest.TestCase):
    def test_build_code_map_python_symbols_and_markdown(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "pkg").mkdir()
            (root / "pkg" / "app.py").write_text(
                "class Worker:\n"
                "    def run(self, task, retries=3):\n"
                "        return task\n"
                "\n"
                "    async def stop(self):\n"
                "        pass\n"
                "\n"
                "\n"
                "def main(argv, verbose=False):\n"
                "    return Worker()\n"
                "\n"
                "\n"
                "async def fetch(url):\n"
                "    return url\n",
                encoding="utf-8",
            )
            data = toolkit.build_code_map(root)
            self.assertEqual(data["root"], str(root.resolve()))
            self.assertEqual(data["file_count"], 1)
            self.assertFalse(data["truncated"])
            entry = data["files"][0]
            self.assertEqual(entry["path"], "pkg/app.py")
            self.assertEqual(entry["lines"], 14)
            self.assertIsNone(entry["parse_error"])
            symbols = entry["symbols"]
            self.assertEqual(
                [(s["kind"], s["name"], s["signature"], s["line"]) for s in symbols],
                [
                    ("class", "Worker", "()", 1),
                    ("method", "Worker.run", "(self, task, retries)", 2),
                    ("method", "Worker.stop", "(self)", 5),
                    ("function", "main", "(argv, verbose)", 9),
                    ("function", "fetch", "(url)", 13),
                ],
            )
            self.assertEqual(symbols[0]["end_line"], 6)
            self.assertEqual(symbols[1]["end_line"], 3)

            markdown = toolkit.format_code_map_markdown(data)
            self.assertIn("pkg/app.py", markdown)
            self.assertIn("L2 method Worker.run(self, task, retries)", markdown)
            self.assertIn("L9 function main(argv, verbose)", markdown)
            self.assertNotIn("已截断", markdown)

    def test_syntax_error_python_file_does_not_crash(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "broken.py").write_text(
                "def ok():\n    return 1\n\ndef broken(:\n    pass\n",
                encoding="utf-8",
            )
            (root / "empty.js").write_text("\n", encoding="utf-8")
            data = toolkit.build_code_map(root)
            entries = {item["path"]: item for item in data["files"]}
            broken = entries["broken.py"]
            self.assertIsNotNone(broken["parse_error"])
            self.assertEqual(broken["symbols"], [])
            empty = entries["empty.js"]
            self.assertEqual(empty["symbols"], [])
            self.assertEqual(empty["lines"], 1)
            markdown = toolkit.format_code_map_markdown(data)
            self.assertIn("broken.py", markdown)
            self.assertIn("empty.js", markdown)
            self.assertNotIn("\n  L", markdown)

    def test_javascript_symbols(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "web.js").write_text(
                "export class Panel {\n"
                "  render() { return 1; }\n"
                "}\n"
                "\n"
                "async function loadData(url, options = {}) {\n"
                "  return options;\n"
                "}\n"
                "\n"
                "const parseValue = (raw) => raw.trim();\n"
                "function* streamItems() {}\n",
                encoding="utf-8",
            )
            data = toolkit.build_code_map(root)
            entry = data["files"][0]
            self.assertEqual(entry["path"], "web.js")
            self.assertIsNone(entry["parse_error"])
            found = [(s["kind"], s["name"], s["line"]) for s in entry["symbols"]]
            self.assertIn(("class", "Panel", 1), found)
            self.assertIn(("function", "loadData", 5), found)
            self.assertIn(("function", "parseValue", 9), found)
            self.assertIn(("function", "streamItems", 10), found)
            load = next(s for s in entry["symbols"] if s["name"] == "loadData")
            self.assertIn("url", load["signature"])
            self.assertIn("options", load["signature"])

    def test_ignores_directories_and_truncates_sorted_paths(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "node_modules").mkdir()
            (root / ".pipeline").mkdir()
            (root / "src").mkdir()
            (root / "node_modules" / "vendor.js").write_text(
                "function vendor() {}\n", encoding="utf-8"
            )
            (root / ".pipeline" / "cache.py").write_text(
                "def cache():\n    pass\n", encoding="utf-8"
            )
            (root / "b.py").write_text("def b():\n    pass\n", encoding="utf-8")
            (root / "src" / "a.py").write_text(
                "def a():\n    pass\n", encoding="utf-8"
            )
            (root / "src" / "c.ts").write_text(
                "export function c() {}\n", encoding="utf-8"
            )
            (root / "notes.md").write_text("not code\n", encoding="utf-8")

            full = toolkit.build_code_map(root)
            self.assertEqual(
                [item["path"] for item in full["files"]],
                ["b.py", "src/a.py", "src/c.ts"],
            )
            self.assertEqual(full["file_count"], 3)
            self.assertFalse(full["truncated"])

            truncated = toolkit.build_code_map(root, max_files=2)
            self.assertTrue(truncated["truncated"])
            self.assertEqual(truncated["file_count"], 2)
            self.assertEqual(
                [item["path"] for item in truncated["files"]],
                ["b.py", "src/a.py"],
            )
            markdown = toolkit.format_code_map_markdown(truncated)
            self.assertIn("已截断", markdown)

    def test_missing_directory_raises(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            missing = Path(tmp) / "does-not-exist"
            with self.assertRaises(FileNotFoundError):
                toolkit.build_code_map(missing)


class CondenseLogTests(unittest.TestCase):
    def test_strips_ansi_dedupes_and_extracts_errors_and_locations(self) -> None:
        raw = (
            "\x1b[32mstarting\x1b[0m\r\n"
            "\r\n"
            "line one\n"
            "line one\n"
            "  File \"src\\app.py\", line 42, in run\n"
            "    raise ValueError('boom')\n"
            "\x1b[31mValueError: boom\x1b[0m\n"
            "at web/main.js:17\n"
            "src\\app.py:42\n"
            "fail: final\n"
        )
        result = toolkit.condense_log(raw, max_lines=40)
        self.assertEqual(result["total_lines"], 10)
        self.assertEqual(result["kept_lines"], len(result["condensed_text"].splitlines()))
        self.assertNotIn("\x1b[", result["condensed_text"])
        self.assertIn("ValueError: boom", result["error_lines"])
        self.assertIn("fail: final", result["error_lines"])
        self.assertIn("src\\app.py:42", result["locations"])
        self.assertIn("web/main.js:17", result["locations"])
        self.assertEqual(
            result["condensed_text"].splitlines().count("line one"), 1
        )

    def test_long_log_is_strictly_bounded(self) -> None:
        lines = ["noise line"] + [f"noise {i}" for i in range(250)]
        lines[120] = "  File \"pkg/job.py\", line 88, in worker"
        lines[121] = "ValueError: invalid payload"
        lines.append("ERRNO something broke")
        raw = "\n".join(lines)
        result = toolkit.condense_log(raw, max_lines=12)
        self.assertGreaterEqual(result["total_lines"], 250)
        self.assertLessEqual(result["kept_lines"], 12)
        kept = result["condensed_text"].splitlines()
        self.assertLessEqual(len(kept), 12)
        self.assertIn("ValueError: invalid payload", result["condensed_text"])
        self.assertIn("ERRNO something broke", result["condensed_text"])
        self.assertIn("pkg/job.py:88", result["locations"])

    def test_empty_input_and_small_limit(self) -> None:
        result = toolkit.condense_log("", max_lines=40)
        self.assertEqual(result["total_lines"], 0)
        self.assertEqual(result["kept_lines"], 0)
        self.assertEqual(result["error_lines"], [])
        self.assertEqual(result["locations"], [])
        self.assertEqual(result["condensed_text"], "")

        tiny = toolkit.condense_log("a\nb\nc\n", max_lines=0)
        self.assertEqual(tiny["kept_lines"], 1)
        self.assertLessEqual(len(tiny["condensed_text"].splitlines()), 1)


class SnapshotTests(unittest.TestCase):
    def test_snapshot_list_and_rollback_restore_dirty_state(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _init_git_repo(repo)
            (repo / "tracked.txt").write_text("base\n", encoding="utf-8")
            (repo / "obsolete.txt").write_text("old\n", encoding="utf-8")
            _git(repo, "add", "tracked.txt", "obsolete.txt")
            _git(repo, "commit", "-m", "initial")
            head_sha = _git(repo, "rev-parse", "HEAD")
            gitignore_before = None

            (repo / "tracked.txt").write_text(
                "base\nlocal-change\n", encoding="utf-8"
            )
            created = toolkit.create_snapshot(repo, label="dirty work")
            self.assertTrue(created["has_dirty"])
            self.assertNotEqual(created["ref"], head_sha)
            self.assertEqual(created["head_sha"], head_sha)
            self.assertEqual(created["label"], "dirty work")
            self.assertRegex(
                created["id"], r"^snap-\d{8}-\d{6}-[0-9a-f]{4}$"
            )

            exclude_path = repo / ".git" / "info" / "exclude"
            exclude_text = exclude_path.read_text(encoding="utf-8")
            self.assertIn(".pipeline/", exclude_text)
            self.assertFalse((repo / ".gitignore").exists())
            self.assertIsNone(gitignore_before)
            self.assertFalse(toolkit.ensure_pipeline_excluded(repo))

            (repo / "tracked.txt").write_text("sabotage\n", encoding="utf-8")
            (repo / "obsolete.txt").write_text("sabotage\n", encoding="utf-8")
            (repo / "junk.tmp").write_text("garbage\n", encoding="utf-8")
            (repo / "nested").mkdir()
            (repo / "nested" / "junk.txt").write_text("garbage\n", encoding="utf-8")

            snapshots = toolkit.list_snapshots(repo)
            self.assertEqual(snapshots, [created])

            restored = toolkit.rollback_snapshot(repo)
            self.assertEqual(restored["restored_id"], created["id"])
            self.assertEqual(restored["head_sha"], head_sha)
            self.assertTrue(restored["has_dirty"])
            self.assertEqual(restored["label"], "dirty work")
            self.assertEqual(
                (repo / "tracked.txt").read_text(encoding="utf-8"),
                "base\nlocal-change\n",
            )
            self.assertEqual(
                (repo / "obsolete.txt").read_text(encoding="utf-8"), "old\n"
            )
            self.assertFalse((repo / "junk.tmp").exists())
            self.assertFalse((repo / "nested").exists())
            state_path = repo / ".pipeline" / "state" / "snapshots.json"
            self.assertTrue(state_path.is_file())

    def test_clean_snapshot_and_multiple_snapshots(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _init_git_repo(repo)
            (repo / "file.txt").write_text("v1\n", encoding="utf-8")
            _git(repo, "add", "file.txt")
            _git(repo, "commit", "-m", "v1")
            first = toolkit.create_snapshot(repo)
            self.assertFalse(first["has_dirty"])
            self.assertEqual(first["ref"], first["head_sha"])

            time.sleep(1.1)
            (repo / "file.txt").write_text("v2\n", encoding="utf-8")
            _git(repo, "add", "file.txt")
            _git(repo, "commit", "-m", "v2")
            second = toolkit.create_snapshot(repo, label="second")
            self.assertNotEqual(first["id"], second["id"])

            result = toolkit.rollback_snapshot(repo, snapshot_id=first["id"])
            self.assertEqual(result["restored_id"], first["id"])
            self.assertEqual(
                (repo / "file.txt").read_text(encoding="utf-8"), "v1\n"
            )
            self.assertEqual(len(toolkit.list_snapshots(repo)), 2)

            with self.assertRaises(ValueError):
                toolkit.rollback_snapshot(repo, snapshot_id="snap-missing")

    def test_non_git_directory_and_empty_snapshots(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            with self.assertRaises(RuntimeError):
                toolkit.ensure_pipeline_excluded(repo)
            with self.assertRaises(RuntimeError):
                toolkit.create_snapshot(repo)
            self.assertEqual(toolkit.list_snapshots(repo), [])
            with self.assertRaises(ValueError):
                toolkit.rollback_snapshot(repo)


class LocalGateTests(unittest.TestCase):
    def test_clean_repository_passes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _init_git_repo(repo)
            (repo / "safe.txt").write_text("hello world\n", encoding="utf-8")
            _git(repo, "add", "safe.txt")
            _git(repo, "commit", "-m", "initial")
            toolkit.ensure_pipeline_excluded(repo)

            result = toolkit.run_local_gate(repo)
            self.assertTrue(result["ok"])
            self.assertEqual(result["issues"], [])
            self.assertIsNone(result["test_result"])
            self.assertEqual({c["id"] for c in result["checks"]}, {"A", "B"})

    def test_forbidden_personal_path_is_blocked_without_echoing_secret(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _init_git_repo(repo)
            forbidden = "C:\\Users\\Alice\\private"
            secret = "sk-" + "A1b2C3d4E5" * 3
            (repo / "config.txt").write_text(
                f"path={forbidden}\ntoken={secret}\n", encoding="utf-8"
            )
            result = toolkit.run_local_gate(repo, extra_forbidden=[forbidden])
            self.assertFalse(result["ok"])
            rules = [issue["rule"] for issue in result["issues"]]
            self.assertIn("forbidden", rules)
            self.assertIn("secret_sk", rules)
            rendered = json.dumps(result, ensure_ascii=False)
            self.assertNotIn(secret, rendered)
            self.assertNotIn(forbidden, rendered)
            for issue in result["issues"]:
                self.assertEqual(issue["path"], "config.txt")
                self.assertEqual(issue["line"], 1 if issue["rule"] == "forbidden" else 2)
                self.assertTrue(issue["prefix"].endswith("..."))

    def test_gitignore_pipeline_rule_is_blocked(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _init_git_repo(repo)
            (repo / ".gitignore").write_text(".pipeline/\n", encoding="utf-8")
            result = toolkit.run_local_gate(repo)
            self.assertFalse(result["ok"])
            self.assertTrue(
                any(
                    issue["rule"] == "pipeline_in_gitignore"
                    and issue["path"] == ".gitignore"
                    for issue in result["issues"]
                )
            )

    def test_tracked_pipeline_file_is_blocked(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _init_git_repo(repo)
            (repo / ".pipeline").mkdir()
            (repo / ".pipeline" / "tracked.txt").write_text(
                "state\n", encoding="utf-8"
            )
            _git(repo, "add", "-f", ".pipeline/tracked.txt")
            _git(repo, "commit", "-m", "bad state")
            result = toolkit.run_local_gate(repo)
            self.assertFalse(result["ok"])
            self.assertTrue(
                any(issue["rule"] == "pipeline_tracked" for issue in result["issues"])
            )

    def test_failing_test_command_reports_condensed_log(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _init_git_repo(repo)
            failing_script = (
                "import sys\n"
                "print('running checks')\n"
                "print('ValueError: broken thing', file=sys.stderr)\n"
                "sys.exit(3)\n"
            )
            result = toolkit.run_local_gate(
                repo, test_cmd=[sys.executable, "-X", "utf8=0", "-c", failing_script]
            )
            self.assertFalse(result["ok"])
            self.assertIsNotNone(result["test_result"])
            self.assertEqual(result["test_result"]["returncode"], 3)
            self.assertFalse(result["test_result"]["ok"])
            self.assertIn(
                "ValueError: broken thing",
                result["test_result"]["condensed"]["condensed_text"],
            )
            issue = next(
                item for item in result["issues"] if item["rule"] == "test_command_failed"
            )
            self.assertIn("ValueError: broken thing", issue["condensed_text"])

    def test_passing_test_command_succeeds(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _init_git_repo(repo)
            result = toolkit.run_local_gate(
                repo, test_cmd=[sys.executable, "-c", "print('ok')"]
            )
            self.assertTrue(result["ok"])
            self.assertEqual(result["test_result"]["returncode"], 0)
            self.assertTrue(result["test_result"]["ok"])


class CliTests(unittest.TestCase):
    def _run_cli(self, *args: str, cwd: Path | None = None, stdin: str | None = None):
        env = dict(os.environ)
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        env["PYTHONIOENCODING"] = "utf-8"
        return subprocess.run(
            [sys.executable, "-X", "utf8=0", str(TOOLKIT_PATH), *args],
            cwd=str(cwd) if cwd is not None else None,
            input=stdin,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
            check=False,
            timeout=60,
        )

    def test_map_json_cli(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "demo.py").write_text(
                "class Demo:\n    def go(self, x):\n        return x\n",
                encoding="utf-8",
            )
            proc = self._run_cli("map", "--dir", str(root), "--json")
            self.assertEqual(proc.returncode, 0, proc.stderr)
            data = json.loads(proc.stdout)
            self.assertEqual(data["file_count"], 1)
            self.assertEqual(
                data["files"][0]["symbols"][1]["name"], "Demo.go"
            )

    def test_condense_log_json_cli_from_stdin(self) -> None:
        raw = (
            "\x1b[31mValueError: nope\x1b[0m\n"
            "  File \"app.py\", line 9, in run\n"
        )
        proc = self._run_cli("condense-log", "--json", stdin=raw)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        data = json.loads(proc.stdout)
        self.assertEqual(data["error_lines"], ["ValueError: nope"])
        self.assertIn("app.py:9", data["locations"])

    def test_gate_json_cli_pass_and_fail(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _init_git_repo(repo)
            toolkit.ensure_pipeline_excluded(repo)
            clean = self._run_cli("gate", "--repo", str(repo), "--json")
            self.assertEqual(clean.returncode, 0, clean.stderr)
            clean_data = json.loads(clean.stdout)
            self.assertTrue(clean_data["ok"])

            forbidden = "secret/personal/path"
            (repo / "notes.txt").write_text(
                f"see {forbidden}\n", encoding="utf-8"
            )
            dirty = self._run_cli(
                "gate",
                "--repo",
                str(repo),
                "--forbid",
                forbidden,
                "--json",
            )
            self.assertEqual(dirty.returncode, 1)
            dirty_data = json.loads(dirty.stdout)
            self.assertFalse(dirty_data["ok"])
            self.assertNotIn(forbidden, dirty.stdout)

    def test_gate_json_cli_runs_test_command_with_dash_flags(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _init_git_repo(repo)
            toolkit.ensure_pipeline_excluded(repo)
            proc = self._run_cli(
                "gate",
                "--repo",
                str(repo),
                "--test-cmd",
                sys.executable,
                "-c",
                "import sys; print('boom', file=sys.stderr); sys.exit(2)",
                "--json",
            )
            self.assertEqual(proc.returncode, 1)
            data = json.loads(proc.stdout)
            self.assertFalse(data["ok"])
            self.assertIsNotNone(data["test_result"])
            self.assertEqual(data["test_result"]["returncode"], 2)
            self.assertIn("boom", data["test_result"]["condensed_text"])

    def test_cli_failures_return_one_with_chinese_error(self) -> None:
        proc = self._run_cli("map", "--dir", str(Path(tempfile.gettempdir()) / "missing-toolkit-dir"))
        self.assertEqual(proc.returncode, 1)
        self.assertIn("错误", proc.stderr)

        bad_args = self._run_cli("map")
        self.assertEqual(bad_args.returncode, 1)
        self.assertIn("错误", bad_args.stderr)


if __name__ == "__main__":
    unittest.main()
