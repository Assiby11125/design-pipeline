from __future__ import annotations

import argparse
import ast
import json
import os
import re
import secrets
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path


IGNORED_DIRS: set[str] = {
    ".git",
    ".pipeline",
    "node_modules",
    "__pycache__",
    ".venv",
    "venv",
    "dist",
    "build",
    ".mypy_cache",
    ".pytest_cache",
    ".ruff_cache",
    "target",
}

CODE_EXTENSIONS: set[str] = {
    ".py",
    ".js",
    ".mjs",
    ".cjs",
    ".ts",
    ".tsx",
    ".rs",
    ".go",
    ".java",
    ".c",
    ".cpp",
    ".h",
    ".hpp",
}

ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
ERROR_LINE_RE = re.compile(
    r"error|exception|traceback|assertionerror|fail|failed|panic:|syntaxerror|typeerror|valueerror|errno",
    re.IGNORECASE,
)
TRACEBACK_LOCATION_RE = re.compile(r'File "([^"]+)", line (\d+)')
COMPACT_LOCATION_RE = re.compile(r'([\w./\\-]+\.(?:py|js|mjs|ts|rs|go)):(\d+)')

SECRET_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("secret_sk", re.compile(r"sk-[A-Za-z0-9]{20,}")),
    ("secret_ghp", re.compile(r"ghp_[A-Za-z0-9]{20,}")),
    ("secret_google", re.compile(r"AIza[0-9A-Za-z\-_]{30,}")),
]

CONTROL_WORDS = {
    "return",
    "throw",
    "new",
    "delete",
    "if",
    "else",
    "for",
    "while",
    "switch",
    "catch",
    "do",
    "case",
    "sizeof",
    "typeof",
    "await",
    "yield",
    "import",
    "export",
    "package",
    "using",
    "namespace",
    "function",
    "class",
    "struct",
}

# (kind, regex, c_like_declaration)
# regex groups: (name, signature?) where signature is optional.
NON_PYTHON_DEFINITION_PATTERNS: list[tuple[str, re.Pattern[str], bool]] = [
    (
        "class",
        re.compile(
            r"^\s*(?:(?:export|default|abstract|public|private|protected|static|final|sealed|open)\s+)*"
            r"class\s+([A-Za-z_$][\w$]*)\b"
        ),
        False,
    ),
    (
        "struct",
        re.compile(
            r"^\s*(?:(?:pub|typedef|public|private|protected)\s+)*struct\s+([A-Za-z_]\w*)\b"
        ),
        False,
    ),
    (
        "struct",
        re.compile(r"^\s*type\s+([A-Za-z_]\w*)\s+struct\b"),
        False,
    ),
    (
        "function",
        re.compile(
            r"^\s*(?:export\s+)?(?:default\s+)?(?:async\s+)?function\s*\*?\s*"
            r"([A-Za-z_$][\w$]*)\s*(\([^)]*\))"
        ),
        False,
    ),
    (
        "function",
        re.compile(
            r"^\s*(?:export\s+)?(?:default\s+)?(?:async\s+)?(?:const|let|var)\s+"
            r"([A-Za-z_$][\w$]*)\s*(?::[^=]+)?=\s*(?:async\s*)?(\([^)]*\))\s*=>"
        ),
        False,
    ),
    (
        "function",
        re.compile(
            r"^\s*(?:pub(?:\([^)]*\))?\s+)?(?:async\s+)?(?:unsafe\s+)?fn\s+"
            r"([A-Za-z_]\w*)\s*(?:<[^>{}]*>)?\s*(\([^)]*\))"
        ),
        False,
    ),
    (
        "function",
        re.compile(
            r"^\s*func\s+(?:\([^)]*\)\s*)?([A-Za-z_]\w*)\s*"
            r"(?:\[[^\]]*\])?\s*(\([^)]*\))"
        ),
        False,
    ),
    (
        "function",
        re.compile(r"^\s*def\s+([A-Za-z_]\w*)\s*(\([^)]*\))"),
        False,
    ),
    (
        "function",
        re.compile(
            r"^\s*(?:[A-Za-z_][\w:<>,\[\]\*&]*\s+)+\s*[\*&]*\s*"
            r"([A-Za-z_]\w*(?:::\w+)*)\s*(\([^;{}]*\))\s*"
            r"(?:const\s*)?(?:override\s*)?(?:noexcept\s*)?(?:\{|;)"
        ),
        True,
    ),
]


def _python_signature(node: ast.AST) -> str:
    args = node.args
    names: list[str] = []
    names.extend(arg.arg for arg in getattr(args, "posonlyargs", []))
    names.extend(arg.arg for arg in args.args)
    if args.vararg is not None:
        names.append(args.vararg.arg)
    names.extend(arg.arg for arg in args.kwonlyargs)
    if args.kwarg is not None:
        names.append(args.kwarg.arg)
    return "(" + ", ".join(names) + ")"


def _python_symbol(kind: str, name: str, signature: str, node: ast.AST) -> dict:
    line = getattr(node, "lineno", 0)
    end_line = getattr(node, "end_lineno", line)
    return {
        "kind": kind,
        "name": name,
        "signature": signature,
        "line": line,
        "end_line": end_line,
    }


def _extract_python_symbols(tree: ast.AST) -> list[dict]:
    symbols: list[dict] = []
    for node in getattr(tree, "body", []):
        if isinstance(node, ast.ClassDef):
            symbols.append(_python_symbol("class", node.name, "()", node))
            for child in node.body:
                if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    symbols.append(
                        _python_symbol(
                            "method",
                            f"{node.name}.{child.name}",
                            _python_signature(child),
                            child,
                        )
                    )
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            symbols.append(
                _python_symbol("function", node.name, _python_signature(node), node)
            )
    return symbols


def _normalize_non_python_signature(signature: str | None) -> str:
    if not signature:
        return "()"
    normalized = re.sub(r"\s+", " ", signature).strip()
    if not normalized.startswith("(") or not normalized.endswith(")"):
        return f"({normalized})"
    return normalized


def _extract_non_python_symbols(text: str) -> list[dict]:
    symbols: list[dict] = []
    for line_no, line in enumerate(text.splitlines(), start=1):
        stripped = line.strip()
        if not stripped:
            continue
        first_word_match = re.match(r"([A-Za-z_]\w*)", stripped)
        first_word = first_word_match.group(1) if first_word_match else ""
        for kind, pattern, c_like in NON_PYTHON_DEFINITION_PATTERNS:
            match = pattern.match(line)
            if not match:
                continue
            if c_like and first_word in CONTROL_WORDS:
                continue
            name = match.group(1)
            if c_like and name in CONTROL_WORDS:
                continue
            signature = match.group(2) if match.lastindex and match.lastindex >= 2 else None
            symbols.append(
                {
                    "kind": kind,
                    "name": name,
                    "signature": _normalize_non_python_signature(signature),
                    "line": line_no,
                }
            )
            break
    return symbols


def build_code_map(root_dir: str | Path, max_files: int = 200) -> dict:
    root = Path(root_dir)
    if not root.exists() or not root.is_dir():
        raise FileNotFoundError(f"目录不存在：{root}")
    resolved_root = root.resolve()

    all_paths: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(resolved_root):
        dirnames[:] = sorted(d for d in dirnames if d not in IGNORED_DIRS)
        current = Path(dirpath)
        for filename in filenames:
            file_path = current / filename
            if file_path.suffix.lower() in CODE_EXTENSIONS:
                all_paths.append(file_path)

    all_paths.sort(key=lambda p: p.relative_to(resolved_root).as_posix())
    limit = max(0, int(max_files))
    truncated = len(all_paths) > limit
    selected_paths = all_paths[:limit]

    files: list[dict] = []
    for file_path in selected_paths:
        rel_posix = file_path.relative_to(resolved_root).as_posix()
        entry: dict = {
            "path": rel_posix,
            "lines": 0,
            "symbols": [],
            "parse_error": None,
        }
        try:
            text = file_path.read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            entry["parse_error"] = str(exc)
            files.append(entry)
            continue

        entry["lines"] = len(text.splitlines())
        if file_path.suffix.lower() == ".py":
            try:
                tree = ast.parse(text, filename=rel_posix)
                entry["symbols"] = _extract_python_symbols(tree)
            except (SyntaxError, ValueError) as exc:
                entry["parse_error"] = str(exc)
                entry["symbols"] = []
        else:
            entry["symbols"] = _extract_non_python_symbols(text)
        files.append(entry)

    return {
        "root": str(resolved_root),
        "file_count": len(files),
        "truncated": truncated,
        "files": files,
    }


def format_code_map_markdown(data: dict) -> str:
    files = data.get("files", [])
    lines: list[str] = [
        "# 代码地图",
        f"根目录: {data.get('root', '')}",
        f"文件数: {data.get('file_count', len(files))}",
        "",
    ]
    for file_entry in files:
        path = file_entry.get("path", "")
        line_count = file_entry.get("lines", 0)
        lines.append(f"## {path} ({line_count} 行)")
        for symbol in file_entry.get("symbols", []):
            line_no = symbol.get("line", 0)
            kind = symbol.get("kind", "")
            name = symbol.get("name", "")
            signature = symbol.get("signature", "") or ""
            lines.append(f"  L{line_no} {kind} {name}{signature}")
    if data.get("truncated"):
        lines.append("")
        lines.append("> 已截断：仅包含前部分文件。")
    return "\n".join(lines) + "\n"


def _masked_prefix(value: str) -> str:
    if len(value) <= 4:
        return value[:1] + "..."
    prefix_len = min(6, max(2, len(value) // 4))
    return value[:prefix_len] + "..."


def _extract_locations(lines: list[str]) -> list[str]:
    locations: list[str] = []
    seen: set[str] = set()
    for line in lines:
        for match in TRACEBACK_LOCATION_RE.finditer(line):
            loc = f"{match.group(1)}:{match.group(2)}"
            if loc not in seen:
                seen.add(loc)
                locations.append(loc)
        for match in COMPACT_LOCATION_RE.finditer(line):
            loc = f"{match.group(1)}:{match.group(2)}"
            if loc not in seen:
                seen.add(loc)
                locations.append(loc)
    return locations


def condense_log(raw_text: str, max_lines: int = 40) -> dict:
    normalized = ANSI_ESCAPE_RE.sub("", raw_text or "")
    normalized = normalized.replace("\r\n", "\n").replace("\r", "\n")
    raw_lines = normalized.splitlines()
    total_lines = len(raw_lines)

    deduped: list[str] = []
    for raw_line in raw_lines:
        line = raw_line.rstrip()
        if not line.strip():
            continue
        if deduped and deduped[-1] == line:
            continue
        deduped.append(line)

    error_lines: list[str] = []
    seen_errors: set[str] = set()
    for line in deduped:
        if ERROR_LINE_RE.search(line) and line not in seen_errors:
            seen_errors.add(line)
            error_lines.append(line)

    locations = _extract_locations(deduped)
    limit = max(1, int(max_lines))

    if total_lines <= limit or len(deduped) <= limit:
        condensed_lines = deduped
    else:
        error_indices = [
            index for index, line in enumerate(deduped) if ERROR_LINE_RE.search(line)
        ]
        selected: set[int] = set()
        if len(error_indices) >= limit:
            selected.update(error_indices[-limit:])
        else:
            selected.update(error_indices)
            for index in error_indices:
                for candidate in (index - 1, index + 1):
                    if (
                        0 <= candidate < len(deduped)
                        and candidate not in selected
                        and len(selected) < limit
                    ):
                        selected.add(candidate)
            for index in range(len(deduped) - 1, -1, -1):
                if len(selected) >= limit:
                    break
                selected.add(index)
        condensed_lines = [deduped[index] for index in sorted(selected)]

    return {
        "total_lines": total_lines,
        "kept_lines": len(condensed_lines),
        "error_lines": error_lines,
        "locations": locations,
        "condensed_text": "\n".join(condensed_lines),
    }


def _run_git(repo_dir: Path, args: list[str]) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", *args],
        cwd=str(repo_dir),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )


def ensure_pipeline_excluded(repo_dir: str | Path) -> bool:
    repo = Path(repo_dir)
    if not (repo / ".git").is_dir():
        raise RuntimeError("目标目录不是有效的 Git 仓库")
    exclude_path = repo / ".git" / "info" / "exclude"
    content = ""
    if exclude_path.is_file():
        content = exclude_path.read_text(encoding="utf-8", errors="replace")
    if any(line.strip() == ".pipeline/" for line in content.splitlines()):
        return False
    exclude_path.parent.mkdir(parents=True, exist_ok=True)
    prefix = "" if not content or content.endswith(("\n", "\r")) else "\n"
    with exclude_path.open("a", encoding="utf-8", newline="\n") as handle:
        handle.write(prefix + ".pipeline/\n")
    return True


def list_snapshots(repo_dir: str | Path) -> list[dict]:
    state_path = Path(repo_dir) / ".pipeline" / "state" / "snapshots.json"
    if not state_path.is_file():
        return []
    return json.loads(state_path.read_text(encoding="utf-8"))


def create_snapshot(repo_dir: str | Path, label: str = "auto") -> dict:
    repo = Path(repo_dir)
    ensure_pipeline_excluded(repo)

    head_proc = _run_git(repo, ["rev-parse", "HEAD"])
    head_sha = head_proc.stdout.strip()
    if head_proc.returncode != 0 or not head_sha:
        raise RuntimeError("当前仓库尚无提交，无法创建快照")

    stash_sha = _run_git(repo, ["stash", "create"]).stdout.strip()
    if stash_sha:
        ref = stash_sha
        has_dirty = True
    else:
        ref = head_sha
        has_dirty = False

    snapshots = list_snapshots(repo)
    existing_ids = {
        snap.get("id") for snap in snapshots if isinstance(snap, dict)
    }
    now = datetime.now(timezone.utc)
    snapshot_id = ""
    while True:
        snapshot_id = (
            f"snap-{now.strftime('%Y%m%d-%H%M%S')}-{secrets.token_hex(2)}"
        )
        if snapshot_id not in existing_ids:
            break

    snapshot = {
        "id": snapshot_id,
        "label": label,
        "created_at": now.isoformat(),
        "head_sha": head_sha,
        "ref": ref,
        "has_dirty": has_dirty,
    }
    snapshots.append(snapshot)

    state_path = repo / ".pipeline" / "state" / "snapshots.json"
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(
        json.dumps(snapshots, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    return snapshot


def rollback_snapshot(
    repo_dir: str | Path, snapshot_id: str | None = None
) -> dict:
    repo = Path(repo_dir)
    snapshots = list_snapshots(repo)
    if not snapshots:
        raise ValueError("没有可用的历史快照")

    if snapshot_id is None:
        snap = snapshots[-1]
    else:
        snap = next(
            (
                item
                for item in snapshots
                if isinstance(item, dict) and item.get("id") == snapshot_id
            ),
            None,
        )
        if snap is None:
            raise ValueError(f"未找到指定快照：{snapshot_id}")

    head_proc = _run_git(repo, ["reset", "--hard", snap["head_sha"]])
    if head_proc.returncode != 0:
        raise RuntimeError(
            f"回滚失败：git reset --hard 执行失败：{head_proc.stderr.strip()}"
        )

    clean_proc = _run_git(repo, ["clean", "-fd", "-e", ".pipeline/"])
    if clean_proc.returncode != 0:
        raise RuntimeError(
            f"回滚失败：git clean 执行失败：{clean_proc.stderr.strip()}"
        )

    if snap.get("has_dirty"):
        ref = snap["ref"]
        apply_proc = _run_git(repo, ["stash", "apply", "--index", ref])
        if apply_proc.returncode != 0:
            apply_proc = _run_git(repo, ["stash", "apply", ref])
            if apply_proc.returncode != 0:
                raise RuntimeError(
                    f"回滚失败：无法恢复未提交修改：{apply_proc.stderr.strip()}"
                )

    return {
        "restored_id": snap["id"],
        "head_sha": snap["head_sha"],
        "has_dirty": snap["has_dirty"],
        "label": snap["label"],
    }


def _check_pipeline_hygiene(repo: Path) -> tuple[list[dict], list[dict]]:
    issues: list[dict] = []
    if (repo / ".git").exists():
        ls_proc = _run_git(repo, ["ls-files"])
        if ls_proc.returncode != 0:
            issues.append(
                {
                    "check": "A",
                    "rule": "git_ls_files_failed",
                    "path": None,
                    "line": None,
                    "message": f"git ls-files 执行失败：{ls_proc.stderr.strip()}",
                }
            )
        else:
            for tracked in ls_proc.stdout.splitlines():
                if tracked.startswith(".pipeline/"):
                    issues.append(
                        {
                            "check": "A",
                            "rule": "pipeline_tracked",
                            "path": tracked,
                            "line": None,
                            "message": "检测到被 Git 追踪的 .pipeline 文件",
                        }
                    )

    gitignore = repo / ".gitignore"
    if gitignore.is_file():
        try:
            content = gitignore.read_text(encoding="utf-8", errors="replace")
        except OSError:
            content = ""
        for line_no, line in enumerate(content.splitlines(), start=1):
            if ".pipeline" in line:
                issues.append(
                    {
                        "check": "A",
                        "rule": "pipeline_in_gitignore",
                        "path": ".gitignore",
                        "line": line_no,
                        "message": "根目录 .gitignore 含 .pipeline 规则，请改用 .git/info/exclude",
                    }
                )

    checks = [
        {
            "id": "A",
            "name": "pipeline_hygiene",
            "ok": not issues,
        }
    ]
    return checks, issues


def _scan_secrets_and_forbidden(
    repo: Path, extra_forbidden: list[str]
) -> tuple[list[dict], list[dict], int]:
    issues: list[dict] = []
    files_scanned = 0
    max_bytes = 2 * 1024 * 1024

    for dirpath, dirnames, filenames in os.walk(repo):
        dirnames[:] = sorted(d for d in dirnames if d not in IGNORED_DIRS)
        current = Path(dirpath)
        for filename in sorted(filenames):
            file_path = current / filename
            try:
                if file_path.stat().st_size > max_bytes:
                    continue
                raw = file_path.read_bytes()
            except OSError:
                continue
            if b"\x00" in raw:
                continue
            files_scanned += 1
            text = raw.decode("utf-8", errors="replace")
            rel_path = file_path.relative_to(repo).as_posix()
            for line_no, line in enumerate(text.splitlines(), start=1):
                for rule_name, pattern in SECRET_PATTERNS:
                    for match in pattern.finditer(line):
                        prefix = _masked_prefix(match.group(0))
                        issues.append(
                            {
                                "check": "B",
                                "rule": rule_name,
                                "path": rel_path,
                                "line": line_no,
                                "prefix": prefix,
                                "message": f"疑似敏感密钥（脱敏前缀：{prefix}）",
                            }
                        )
                for forbidden in extra_forbidden:
                    if not forbidden:
                        continue
                    start = 0
                    while True:
                        position = line.find(forbidden, start)
                        if position < 0:
                            break
                        prefix = _masked_prefix(forbidden)
                        issues.append(
                            {
                                "check": "B",
                                "rule": "forbidden",
                                "path": rel_path,
                                "line": line_no,
                                "prefix": prefix,
                                "message": f"命中禁用内容（脱敏前缀：{prefix}）",
                            }
                        )
                        start = position + max(1, len(forbidden))

    checks = [
        {
            "id": "B",
            "name": "secret_scan",
            "ok": not issues,
            "files_scanned": files_scanned,
        }
    ]
    return checks, issues, files_scanned


def run_local_gate(
    repo_dir: str | Path,
    test_cmd: list[str] | None = None,
    extra_forbidden: list[str] | None = None,
) -> dict:
    repo = Path(repo_dir)
    if not repo.exists() or not repo.is_dir():
        raise FileNotFoundError(f"目录不存在：{repo}")
    repo = repo.resolve()

    forbidden = list(extra_forbidden or [])
    checks: list[dict] = []
    issues: list[dict] = []

    hygiene_checks, hygiene_issues = _check_pipeline_hygiene(repo)
    checks.extend(hygiene_checks)
    issues.extend(hygiene_issues)

    secret_checks, secret_issues, _ = _scan_secrets_and_forbidden(repo, forbidden)
    checks.extend(secret_checks)
    issues.extend(secret_issues)

    test_result = None
    if test_cmd:
        command = [str(part) for part in test_cmd]
        try:
            proc = subprocess.run(
                command,
                cwd=str(repo),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=False,
            )
            returncode = proc.returncode
            stdout = proc.stdout or ""
            stderr = proc.stderr or ""
        except (OSError, subprocess.SubprocessError) as exc:
            returncode = 127
            stdout = ""
            stderr = str(exc)
        combined = stdout + "\n" + stderr
        condensed = condense_log(combined)
        test_ok = returncode == 0
        test_result = {
            "cmd": command,
            "returncode": returncode,
            "ok": test_ok,
            "condensed": condensed,
            "condensed_log": condensed,
            "condensed_text": condensed["condensed_text"],
        }
        checks.append(
            {
                "id": "C",
                "name": "test_command",
                "ok": test_ok,
            }
        )
        if not test_ok:
            issues.append(
                {
                    "check": "C",
                    "rule": "test_command_failed",
                    "path": None,
                    "line": None,
                    "returncode": returncode,
                    "message": f"测试命令失败（退出码 {returncode}）",
                    "condensed": condensed,
                    "condensed_log": condensed,
                    "condensed_text": condensed["condensed_text"],
                }
            )

    return {
        "ok": len(issues) == 0,
        "checks": checks,
        "issues": issues,
        "test_result": test_result,
    }


def _read_stdin_text() -> str:
    if hasattr(sys.stdin, "buffer"):
        return sys.stdin.buffer.read().decode("utf-8", errors="replace")
    return sys.stdin.read()


def _extract_test_cmd(
    argv: list[str],
) -> tuple[list[str], dict[str, list[str]]]:
    processed: list[str] = []
    command_map: dict[str, list[str]] = {}
    option_boundaries = {
        "--json",
        "--repo",
        "--forbid",
        "--test-cmd",
        "--help",
        "-h",
    }
    index = 0
    while index < len(argv):
        token = argv[index]
        if token == "--test-cmd":
            index += 1
            command: list[str] = []
            while index < len(argv) and argv[index] not in option_boundaries:
                command.append(argv[index])
                index += 1
            if not command:
                raise ValueError("--test-cmd 缺少要执行的命令")
            placeholder = f"__TOOLKIT_TEST_CMD_{len(command_map)}__"
            command_map[placeholder] = command
            processed.extend(["--test-cmd", placeholder])
            continue
        processed.append(token)
        index += 1
    return processed, command_map


class _ToolkitArgumentParser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        raise ValueError(f"参数解析失败：{message}")


def _build_parser() -> argparse.ArgumentParser:
    parser = _ToolkitArgumentParser(
        prog="toolkit",
        description="铁甲三省台零 Token 辅助工具",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    map_parser = subparsers.add_parser("map", help="生成代码地图")
    map_parser.add_argument("--dir", dest="dir_path", required=True)
    map_parser.add_argument("--max-files", type=int, default=200)
    map_parser.add_argument("--json", action="store_true")

    condense_parser = subparsers.add_parser("condense-log", help="压缩日志输出")
    condense_parser.add_argument("--file", dest="file_path", default=None)
    condense_parser.add_argument("--max-lines", type=int, default=40)
    condense_parser.add_argument("--json", action="store_true")

    snapshot_parser = subparsers.add_parser("snapshot", help="创建 Git 快照")
    snapshot_parser.add_argument("--repo", required=True)
    snapshot_parser.add_argument("--label", default="auto")
    snapshot_parser.add_argument("--json", action="store_true")

    rollback_parser = subparsers.add_parser("rollback", help="回滚到 Git 快照")
    rollback_parser.add_argument("--repo", required=True)
    rollback_parser.add_argument("--id", dest="snapshot_id", default=None)
    rollback_parser.add_argument("--json", action="store_true")

    gate_parser = subparsers.add_parser("gate", help="运行本地硬门禁")
    gate_parser.add_argument("--repo", required=True)
    gate_parser.add_argument("--forbid", action="append", nargs="+", default=[])
    gate_parser.add_argument("--test-cmd", nargs="+", default=None)
    gate_parser.add_argument("--json", action="store_true")

    return parser


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    try:
        processed_argv = raw_argv
        command_map: dict[str, list[str]] = {}
        if raw_argv and raw_argv[0] == "gate":
            processed_argv, command_map = _extract_test_cmd(raw_argv)

        parser = _build_parser()
        args = parser.parse_args(processed_argv)

        if args.command == "map":
            data = build_code_map(args.dir_path, max_files=args.max_files)
            if args.json:
                print(json.dumps(data, ensure_ascii=False, indent=2))
            else:
                sys.stdout.write(format_code_map_markdown(data))
            return 0

        if args.command == "condense-log":
            if args.file_path:
                raw_text = Path(args.file_path).read_text(
                    encoding="utf-8", errors="replace"
                )
            else:
                raw_text = _read_stdin_text()
            data = condense_log(raw_text, max_lines=args.max_lines)
            if args.json:
                print(json.dumps(data, ensure_ascii=False, indent=2))
            else:
                sys.stdout.write(data["condensed_text"])
                if data["condensed_text"] and not data["condensed_text"].endswith("\n"):
                    sys.stdout.write("\n")
            return 0

        if args.command == "snapshot":
            snapshot = create_snapshot(args.repo, label=args.label)
            if args.json:
                print(json.dumps(snapshot, ensure_ascii=False, indent=2))
            else:
                state = "含未提交修改" if snapshot["has_dirty"] else "工作区干净"
                print(
                    f"快照已创建: {snapshot['id']} "
                    f"({snapshot['label']}, {state})"
                )
            return 0

        if args.command == "rollback":
            result = rollback_snapshot(args.repo, snapshot_id=args.snapshot_id)
            if args.json:
                print(json.dumps(result, ensure_ascii=False, indent=2))
            else:
                print(
                    f"已回滚到快照: {result['restored_id']} "
                    f"({result['label']})"
                )
            return 0

        if args.command == "gate":
            test_cmd = args.test_cmd
            if test_cmd:
                resolved: list[str] = []
                for token in test_cmd:
                    if token in command_map:
                        resolved.extend(command_map[token])
                    else:
                        resolved.append(token)
                test_cmd = resolved
            forbidden = [
                term for group in args.forbid for term in group
            ]
            result = run_local_gate(
                args.repo,
                test_cmd=test_cmd,
                extra_forbidden=forbidden,
            )
            if args.json:
                print(json.dumps(result, ensure_ascii=False, indent=2))
            else:
                print("门禁结果: 通过" if result["ok"] else "门禁结果: 未通过")
                for check in result["checks"]:
                    mark = "通过" if check.get("ok") else "未通过"
                    print(f"- {check.get('name')}: {mark}")
                if result["issues"]:
                    print(f"问题数: {len(result['issues'])}")
                    for issue in result["issues"]:
                        location = issue.get("path") or "-"
                        if issue.get("line") is not None:
                            location = f"{location}:{issue['line']}"
                        print(
                            f"  [{issue.get('rule')}] {location} "
                            f"{issue.get('message', '')}"
                        )
                if (
                    result.get("test_result")
                    and result["test_result"].get("condensed_text")
                ):
                    print("测试日志摘要:")
                    print(result["test_result"]["condensed_text"])
            if not result["ok"]:
                print(
                    f"门禁未通过：共 {len(result['issues'])} 项问题",
                    file=sys.stderr,
                )
                return 1
            return 0

        print(f"错误：未知子命令：{args.command}", file=sys.stderr)
        return 1
    except Exception as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
