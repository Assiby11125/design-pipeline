use regex::Regex;
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use sha2::{Digest, Sha256};
use std::collections::HashSet;
use std::fs;
use std::io::{self, Read};
use std::path::{Path, PathBuf};
use std::process::Command;

const IGNORED_DIRS: &[&str] = &[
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
];

const CODE_EXTENSIONS: &[&str] = &[
    ".py", ".js", ".mjs", ".cjs", ".ts", ".tsx", ".rs", ".go", ".java", ".c", ".cpp", ".h",
    ".hpp",
];

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct Symbol {
    pub kind: String,
    pub name: String,
    pub signature: String,
    pub line: usize,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub end_line: Option<usize>,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct FileMap {
    pub path: String,
    pub lines: usize,
    pub symbols: Vec<Symbol>,
    pub parse_error: Option<String>,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct CodeMap {
    pub root: String,
    pub file_count: usize,
    pub truncated: bool,
    pub files: Vec<FileMap>,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct LogInsights {
    pub total_lines: usize,
    pub kept_lines: usize,
    pub error_lines: Vec<String>,
    pub locations: Vec<String>,
    pub condensed_text: String,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct Snapshot {
    pub id: String,
    pub label: String,
    pub created_at: String,
    pub head_sha: String,
    #[serde(rename = "ref")]
    pub snapshot_ref: String,
    pub has_dirty: bool,
}

fn normalize_text(text: &str) -> String {
    text.replace("\r\n", "\n").replace('\r', "\n")
}

fn is_code_file(path: &Path) -> bool {
    path.extension()
        .and_then(|ext| ext.to_str())
        .map(|ext| CODE_EXTENSIONS.contains(&format!(".{}", ext.to_lowercase()).as_str()))
        .unwrap_or(false)
}

fn walk_code_files(root: &Path) -> Result<Vec<PathBuf>, String> {
    let mut files = Vec::new();
    let mut stack = vec![root.to_path_buf()];
    while let Some(dir) = stack.pop() {
        let entries = fs::read_dir(&dir)
            .map_err(|err| format!("读取目录失败 {}：{}", dir.display(), err))?;
        let mut children: Vec<_> = entries.filter_map(Result::ok).collect();
        children.sort_by_key(|entry| entry.file_name());
        for entry in children {
            let path = entry.path();
            let Some(name) = path.file_name().and_then(|value| value.to_str()) else {
                continue;
            };
            if path.is_dir() {
                if !IGNORED_DIRS.contains(&name) {
                    stack.push(path);
                }
            } else if is_code_file(&path) {
                files.push(path);
            }
        }
    }
    files.sort_by(|left, right| {
        let left_rel = left.strip_prefix(root).unwrap_or(left).to_string_lossy().replace('\\', "/");
        let right_rel = right.strip_prefix(root).unwrap_or(right).to_string_lossy().replace('\\', "/");
        left_rel.cmp(&right_rel)
    });
    Ok(files)
}

fn find_balanced_paren(text: &str, open_index: usize) -> Option<usize> {
    let bytes = text.as_bytes();
    let mut depth = 0usize;
    let mut quote: Option<u8> = None;
    let mut escaped = false;
    let mut index = open_index;
    while index < bytes.len() {
        let byte = bytes[index];
        if let Some(active) = quote {
            if escaped {
                escaped = false;
            } else if byte == b'\\' {
                escaped = true;
            } else if byte == active {
                quote = None;
            }
            index += 1;
            continue;
        }
        match byte {
            b'\'' | b'"' | b'`' => quote = Some(byte),
            b'(' => depth += 1,
            b')' => {
                if depth == 0 {
                    return None;
                }
                depth -= 1;
                if depth == 0 {
                    return Some(index);
                }
            }
            _ => {}
        }
        index += 1;
    }
    None
}

fn normalize_signature(signature: &str) -> String {
    let compact = Regex::new(r"\s+")
        .expect("valid regex")
        .replace_all(signature.trim(), " ")
        .to_string();
    if compact.starts_with('(') && compact.ends_with(')') {
        compact
    } else {
        format!("({})", compact)
    }
}

fn extract_python_symbols(text: &str) -> Vec<Symbol> {
    let mut symbols = Vec::new();
    let lines: Vec<&str> = text.lines().collect();
    let class_re = Regex::new(r"^\s*class\s+([A-Za-z_]\w*)\s*(?:\([^)]*\))?\s*:").expect("valid");
    let def_re = Regex::new(r"^\s*(?:async\s+)?def\s+([A-Za-z_]\w*)\s*\(").expect("valid");
    let mut current_class: Option<(String, usize)> = None;
    for (index, line) in lines.iter().enumerate() {
        let line_no = index + 1;
        if let Some(captures) = class_re.captures(line) {
            let name = captures[1].to_string();
            let indent = line.chars().take_while(|ch| ch.is_whitespace()).count();
            symbols.push(Symbol {
                kind: "class".to_string(),
                name: name.clone(),
                signature: "()".to_string(),
                line: line_no,
                end_line: None,
            });
            current_class = Some((name, indent));
            continue;
        }
        let Some(captures) = def_re.captures(line) else {
            continue;
        };
        let indent = line.chars().take_while(|ch| ch.is_whitespace()).count();
        if let Some((_, class_indent)) = &current_class {
            if indent <= *class_indent {
                current_class = None;
            }
        }
        let name = captures[1].to_string();
        let name_pos = line.find(&name).unwrap_or(0);
        let Some(open_rel) = line[name_pos + name.len()..].find('(') else {
            continue;
        };
        let open = name_pos + name.len() + open_rel;
        let Some(close) = find_balanced_paren(line, open) else {
            continue;
        };
        let signature = normalize_signature(&line[open..=close]);
        let (kind, symbol_name) = match &current_class {
            Some((class_name, _)) => ("method".to_string(), format!("{}.{}", class_name, name)),
            None => ("function".to_string(), name),
        };
        symbols.push(Symbol {
            kind,
            name: symbol_name,
            signature,
            line: line_no,
            end_line: None,
        });
    }
    symbols
}

fn extract_non_python_symbols(text: &str) -> Vec<Symbol> {
    let mut symbols = Vec::new();
    let class_re = Regex::new(
        r"^\s*(?:(?:export|default|abstract|public|private|protected|static|final|sealed|open)\s+)*class\s+([A-Za-z_$][\w$]*)\b",
    )
    .expect("valid");
    let struct_re = Regex::new(
        r"^\s*(?:(?:pub|typedef|public|private|protected)\s+)*struct\s+([A-Za-z_]\w*)\b",
    )
    .expect("valid");
    let type_struct_re = Regex::new(r"^\s*type\s+([A-Za-z_]\w*)\s+struct\b").expect("valid");
    let function_re = Regex::new(
        r"^\s*(?:export\s+)?(?:default\s+)?(?:async\s+)?function\s*\*?\s*([A-Za-z_$][\w$]*)\s*\(",
    )
    .expect("valid");
    let arrow_re = Regex::new(
        r"^\s*(?:export\s+)?(?:default\s+)?(?:async\s+)?(?:const|let|var)\s+([A-Za-z_$][\w$]*)\s*(?::[^=]+)?=\s*(?:async\s*)?\(",
    )
    .expect("valid");
    let rust_re = Regex::new(
        r"^\s*(?:pub(?:\([^)]*\))?\s+)?(?:async\s+)?(?:unsafe\s+)?fn\s+([A-Za-z_]\w*)\s*(?:<[^>{}]*>)?\s*\(",
    )
    .expect("valid");
    let go_re = Regex::new(
        r"^\s*func\s+(?:\([^)]*\)\s*)?([A-Za-z_]\w*)\s*(?:\[[^\]]*\])?\s*\(",
    )
    .expect("valid");
    let py_re = Regex::new(r"^\s*def\s+([A-Za-z_]\w*)\s*\(").expect("valid");
    let c_like_re = Regex::new(
        r"^\s*(?:[A-Za-z_][\w:<>,\[\]\*&]*\s+)+\s*[\*&]*\s*([A-Za-z_]\w*(?:::\w+)*)\s*\(",
    )
    .expect("valid");
    let control_words = [
        "return", "throw", "new", "delete", "if", "else", "for", "while", "switch", "catch",
        "do", "case", "sizeof", "typeof", "await", "yield", "import", "export", "package",
        "using", "namespace", "function", "class", "struct",
    ];

    for (index, line) in text.lines().enumerate() {
        let stripped = line.trim();
        if stripped.is_empty() {
            continue;
        }
        let first_word = stripped
            .split_whitespace()
            .next()
            .unwrap_or("")
            .trim_matches(|ch: char| !ch.is_alphanumeric() && ch != '_');
        let mut matched: Option<(&str, String, usize)> = None;
        if let Some(caps) = class_re.captures(line) {
            matched = Some(("class", caps[1].to_string(), 0));
        } else if let Some(caps) = struct_re
            .captures(line)
            .or_else(|| type_struct_re.captures(line))
        {
            matched = Some(("struct", caps[1].to_string(), 0));
        } else {
            for (kind, regex) in [
                ("function", &function_re),
                ("function", &arrow_re),
                ("function", &rust_re),
                ("function", &go_re),
                ("function", &py_re),
            ] {
                if let Some(caps) = regex.captures(line) {
                    matched = Some((kind, caps[1].to_string(), 0));
                    break;
                }
            }
            if matched.is_none() && !control_words.contains(&first_word) {
                if let Some(caps) = c_like_re.captures(line) {
                    let name = caps[1].to_string();
                    if !control_words.contains(&name.as_str()) {
                        matched = Some(("function", name, 0));
                    }
                }
            }
        }
        let Some((kind, name, _)) = matched else {
            continue;
        };
        let mut signature = "()".to_string();
        if kind == "function" {
            if let Some(open) = line.find('(') {
                if let Some(close) = find_balanced_paren(line, open) {
                    signature = normalize_signature(&line[open..=close]);
                }
            }
        }
        symbols.push(Symbol {
            kind: kind.to_string(),
            name,
            signature,
            line: index + 1,
            end_line: None,
        });
    }
    symbols
}

pub fn build_code_map(root_dir: &str, max_files: usize) -> Result<CodeMap, String> {
    let root = Path::new(root_dir);
    if !root.exists() || !root.is_dir() {
        return Err(format!("目录不存在：{}", root.display()));
    }
    let resolved = fs::canonicalize(root).unwrap_or_else(|_| root.to_path_buf());
    let all_paths = walk_code_files(&resolved)?;
    let truncated = all_paths.len() > max_files;
    let selected = all_paths.into_iter().take(max_files);
    let mut files = Vec::new();
    for path in selected {
        let rel = path
            .strip_prefix(&resolved)
            .unwrap_or(&path)
            .to_string_lossy()
            .replace('\\', "/");
        let text = match fs::read(&path) {
            Ok(bytes) => String::from_utf8_lossy(&bytes).to_string(),
            Err(error) => {
                files.push(FileMap {
                    path: rel,
                    lines: 0,
                    symbols: Vec::new(),
                    parse_error: Some(error.to_string()),
                });
                continue;
            }
        };
        let normalized = normalize_text(&text);
        let lines = normalized.lines().count();
        let ext = path
            .extension()
            .and_then(|value| value.to_str())
            .unwrap_or("")
            .to_lowercase();
        let (symbols, parse_error) = if ext == "py" {
            (extract_python_symbols(&normalized), None)
        } else {
            (extract_non_python_symbols(&normalized), None)
        };
        files.push(FileMap {
            path: rel,
            lines,
            symbols,
            parse_error,
        });
    }
    Ok(CodeMap {
        root: resolved.to_string_lossy().to_string(),
        file_count: files.len(),
        truncated,
        files,
    })
}

pub fn format_code_map_markdown(data: &CodeMap) -> String {
    let mut output = String::new();
    output.push_str("# 代码地图\n");
    output.push_str(&format!("根目录: {}\n", data.root));
    output.push_str(&format!("文件数: {}\n\n", data.file_count));
    for file in &data.files {
        output.push_str(&format!("## {} ({} 行)\n", file.path, file.lines));
        for symbol in &file.symbols {
            output.push_str(&format!(
                "  L{} {} {}{}\n",
                symbol.line, symbol.kind, symbol.name, symbol.signature
            ));
        }
    }
    if data.truncated {
        output.push_str("\n> 已截断：仅包含前部分文件。\n");
    }
    output
}

fn extract_locations(lines: &[String]) -> Vec<String> {
    let traceback = Regex::new(r#"File "([^"]+)", line (\d+)"#).expect("valid");
    let compact = Regex::new(r"([\w./\\-]+\.(?:py|js|mjs|ts|rs|go)):(\d+)").expect("valid");
    let mut seen = HashSet::new();
    let mut locations = Vec::new();
    for line in lines {
        for captures in traceback.captures_iter(line) {
            let location = format!("{}:{}", &captures[1], &captures[2]);
            if seen.insert(location.clone()) {
                locations.push(location);
            }
        }
        for captures in compact.captures_iter(line) {
            let location = format!("{}:{}", &captures[1], &captures[2]);
            if seen.insert(location.clone()) {
                locations.push(location);
            }
        }
    }
    locations
}

pub fn condense_log(raw_text: &str, max_lines: usize) -> LogInsights {
    let ansi = Regex::new(r"\x1b\[[0-9;]*[A-Za-z]").expect("valid");
    let error_re = Regex::new(
        r"(?i)error|exception|traceback|assertionerror|fail|failed|panic:|syntaxerror|typeerror|valueerror|errno",
    )
    .expect("valid");
    let normalized = ansi.replace_all(raw_text, "").to_string();
    let normalized = normalize_text(&normalized);
    let raw_lines: Vec<&str> = normalized.lines().collect();
    let total_lines = raw_lines.len();
    let mut deduped: Vec<String> = Vec::new();
    for line in raw_lines {
        let trimmed = line.trim_end().to_string();
        if trimmed.trim().is_empty() {
            continue;
        }
        if deduped.last().map(|last| last == &trimmed).unwrap_or(false) {
            continue;
        }
        deduped.push(trimmed);
    }
    let mut seen_errors = HashSet::new();
    let mut error_lines = Vec::new();
    for line in &deduped {
        if error_re.is_match(line) && seen_errors.insert(line.clone()) {
            error_lines.push(line.clone());
        }
    }
    let locations = extract_locations(&deduped);
    let limit = max_lines.max(1);
    let condensed: Vec<String> = if deduped.len() <= limit {
        deduped
    } else {
        let error_indices: Vec<usize> = deduped
            .iter()
            .enumerate()
            .filter_map(|(index, line)| error_re.is_match(line).then_some(index))
            .collect();
        let mut selected: HashSet<usize> = HashSet::new();
        if error_indices.len() >= limit {
            for index in error_indices.iter().rev().take(limit) {
                selected.insert(*index);
            }
        } else {
            for index in &error_indices {
                selected.insert(*index);
            }
            for index in &error_indices {
                for candidate in [index.saturating_sub(1), index + 1] {
                    if candidate < deduped.len()
                        && !selected.contains(&candidate)
                        && selected.len() < limit
                    {
                        selected.insert(candidate);
                    }
                }
            }
            for index in (0..deduped.len()).rev() {
                if selected.len() >= limit {
                    break;
                }
                selected.insert(index);
            }
        }
        let mut indices: Vec<usize> = selected.into_iter().collect();
        indices.sort_unstable();
        indices
            .into_iter()
            .take(limit)
            .map(|index| deduped[index].clone())
            .collect()
    };
    LogInsights {
        total_lines,
        kept_lines: condensed.len(),
        error_lines,
        locations,
        condensed_text: condensed.join("\n"),
    }
}

fn run_git(repo: &Path, args: &[&str]) -> Result<(i32, String, String), String> {
    let output = Command::new("git")
        .args(args)
        .current_dir(repo)
        .output()
        .map_err(|err| format!("执行 git 失败：{}", err))?;
    Ok((
        output.status.code().unwrap_or(1),
        String::from_utf8_lossy(&output.stdout).to_string(),
        String::from_utf8_lossy(&output.stderr).to_string(),
    ))
}

fn ensure_pipeline_excluded(repo: &Path) -> Result<bool, String> {
    if !repo.join(".git").is_dir() {
        return Err("目标目录不是有效的 Git 仓库".to_string());
    }
    let exclude_path = repo.join(".git").join("info").join("exclude");
    if let Some(parent) = exclude_path.parent() {
        fs::create_dir_all(parent)
            .map_err(|err| format!("创建 .git/info 失败：{}", err))?;
    }
    let content = fs::read_to_string(&exclude_path).unwrap_or_default();
    if content.lines().any(|line| line.trim() == ".pipeline/") {
        return Ok(false);
    }
    let prefix = if content.is_empty() || content.ends_with('\n') || content.ends_with('\r') {
        ""
    } else {
        "\n"
    };
    fs::write(&exclude_path, format!("{}{}.pipeline/\n", content, prefix))
        .map_err(|err| format!("写入 .git/info/exclude 失败：{}", err))?;
    Ok(true)
}

fn snapshots_path(repo: &Path) -> PathBuf {
    repo.join(".pipeline").join("state").join("snapshots.json")
}

fn list_snapshots(repo: &Path) -> Vec<Snapshot> {
    let path = snapshots_path(repo);
    let Ok(text) = fs::read_to_string(path) else {
        return Vec::new();
    };
    serde_json::from_str(&text).unwrap_or_default()
}

fn now_utc_iso() -> String {
    let duration = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .unwrap_or_default();
    let (year, month, day, hour, minute, second) = utc_from_epoch(duration.as_secs() as i64);
    format!(
        "{:04}-{:02}-{:02}T{:02}:{:02}:{:02}Z",
        year, month, day, hour, minute, second
    )
}

fn utc_from_epoch(epoch: i64) -> (i64, i64, i64, i64, i64, i64) {
    let days = epoch.div_euclid(86400);
    let seconds = epoch.rem_euclid(86400);
    let (year, month, day) = civil_from_days(days);
    (
        year,
        month,
        day,
        seconds / 3600,
        (seconds % 3600) / 60,
        seconds % 60,
    )
}

fn civil_from_days(days: i64) -> (i64, i64, i64) {
    let z = days + 719468;
    let era = z.div_euclid(146097);
    let doe = z - era * 146097;
    let yoe = (doe - doe / 1460 + doe / 36524 - doe / 146096) / 365;
    let year = yoe + era * 400;
    let doy = doe - (365 * yoe + yoe / 4 - yoe / 100);
    let mp = (5 * doy + 2) / 153;
    let day = doy - (153 * mp + 2) / 5 + 1;
    let month = mp + if mp < 10 { 3 } else { -9 };
    (year + i64::from(month <= 2), month, day)
}

pub fn create_snapshot(repo_dir: &str, label: &str) -> Result<Snapshot, String> {
    let repo = Path::new(repo_dir);
    ensure_pipeline_excluded(repo)?;
    let (head_code, head_out, head_err) = run_git(repo, &["rev-parse", "HEAD"])?;
    let head_sha = head_out.trim().to_string();
    if head_code != 0 || head_sha.is_empty() {
        return Err(if head_err.trim().is_empty() {
            "当前仓库尚无提交，无法创建快照".to_string()
        } else {
            format!("当前仓库尚无提交，无法创建快照：{}", head_err.trim())
        });
    }
    let (stash_code, stash_out, stash_err) = run_git(repo, &["stash", "create"])?;
    if stash_code != 0 {
        return Err(format!(
            "创建快照失败：git stash create 退出码 {}：{}",
            stash_code,
            stash_err.trim()
        ));
    }
    let stash_sha = stash_out.trim().to_string();
    let (snapshot_ref, has_dirty) = if stash_sha.is_empty() {
        (head_sha.clone(), false)
    } else {
        (stash_sha, true)
    };
    let mut snapshots = list_snapshots(repo);
    let now = now_utc_iso();
    let mut seed = format!("{}:{}:{}", now, head_sha, snapshots.len());
    let id = loop {
        let digest = format!("{:x}", Sha256::digest(seed.as_bytes()));
        let candidate = format!(
            "snap-{}-{}",
            now.chars()
                .filter(|ch| ch.is_ascii_digit())
                .take(14)
                .collect::<String>(),
            &digest[..4]
        );
        if !snapshots.iter().any(|item| item.id == candidate) {
            break candidate;
        }
        seed.push('x');
    };
    let snapshot = Snapshot {
        id,
        label: label.to_string(),
        created_at: now,
        head_sha,
        snapshot_ref,
        has_dirty,
    };
    snapshots.push(snapshot.clone());
    let path = snapshots_path(repo);
    if let Some(parent) = path.parent() {
        fs::create_dir_all(parent)
            .map_err(|err| format!("创建快照状态目录失败：{}", err))?;
    }
    let text = serde_json::to_string_pretty(&snapshots)
        .map_err(|err| format!("序列化快照失败：{}", err))?;
    fs::write(&path, text).map_err(|err| format!("写入快照状态失败：{}", err))?;
    Ok(snapshot)
}

pub fn rollback_snapshot(repo_dir: &str, snapshot_id: Option<&str>) -> Result<Value, String> {
    let repo = Path::new(repo_dir);
    let snapshots = list_snapshots(repo);
    if snapshots.is_empty() {
        return Err("没有可用的历史快照".to_string());
    }
    let snapshot = match snapshot_id {
        Some(id) => snapshots
            .iter()
            .find(|item| item.id == id)
            .cloned()
            .ok_or_else(|| format!("未找到指定快照：{}", id))?,
        None => snapshots
            .last()
            .cloned()
            .ok_or_else(|| "没有可用的历史快照".to_string())?,
    };
    let (code, _, err) = run_git(repo, &["reset", "--hard", &snapshot.head_sha])?;
    if code != 0 {
        return Err(format!("回滚失败：git reset --hard 执行失败：{}", err.trim()));
    }
    let (code, _, err) = run_git(repo, &["clean", "-fd", "-e", ".pipeline/"])?;
    if code != 0 {
        return Err(format!("回滚失败：git clean 执行失败：{}", err.trim()));
    }
    if snapshot.has_dirty {
        let (code, _, err) = run_git(
            repo,
            &["stash", "apply", "--index", &snapshot.snapshot_ref],
        )?;
        if code != 0 {
            let (retry_code, _, retry_err) =
                run_git(repo, &["stash", "apply", &snapshot.snapshot_ref])?;
            if retry_code != 0 {
                return Err(format!(
                    "回滚失败：无法恢复未提交修改：{} / {}",
                    err.trim(),
                    retry_err.trim()
                ));
            }
        }
    }
    Ok(json!({
        "restored_id": snapshot.id,
        "head_sha": snapshot.head_sha,
        "has_dirty": snapshot.has_dirty,
        "label": snapshot.label
    }))
}

fn masked_prefix(value: &str) -> String {
    if value.chars().count() <= 4 {
        let first = value.chars().next().map(|ch| ch.to_string()).unwrap_or_default();
        return format!("{}...", first);
    }
    let chars: Vec<char> = value.chars().collect();
    let prefix_len = (chars.len() / 4).clamp(2, 6).min(chars.len());
    format!("{}...", chars[..prefix_len].iter().collect::<String>())
}

fn scan_hygiene(repo: &Path) -> (Vec<Value>, Vec<Value>) {
    let mut issues = Vec::new();
    if repo.join(".git").exists() {
        match run_git(repo, &["ls-files"]) {
            Ok((code, out, _err)) if code == 0 => {
                for tracked in out.lines() {
                    if tracked.starts_with(".pipeline/") {
                        issues.push(json!({
                            "check": "A",
                            "rule": "pipeline_tracked",
                            "path": tracked,
                            "line": Value::Null,
                            "message": "检测到被 Git 追踪的 .pipeline 文件"
                        }));
                    }
                }
            }
            Ok((_, _, err)) => issues.push(json!({
                "check": "A",
                "rule": "git_ls_files_failed",
                "path": Value::Null,
                "line": Value::Null,
                "message": format!("git ls-files 执行失败：{}", err.trim())
            })),
            Err(err) => issues.push(json!({
                "check": "A",
                "rule": "git_ls_files_failed",
                "path": Value::Null,
                "line": Value::Null,
                "message": err
            })),
        }
    }
    let gitignore = repo.join(".gitignore");
    if let Ok(content) = fs::read_to_string(gitignore) {
        for (index, line) in content.lines().enumerate() {
            if line.contains(".pipeline") {
                issues.push(json!({
                    "check": "A",
                    "rule": "pipeline_in_gitignore",
                    "path": ".gitignore",
                    "line": index + 1,
                    "message": "根目录 .gitignore 含 .pipeline 规则，请改用 .git/info/exclude"
                }));
            }
        }
    }
    let checks = vec![json!({
        "id": "A",
        "name": "pipeline_hygiene",
        "ok": issues.is_empty()
    })];
    (checks, issues)
}

fn scan_secrets_and_forbidden(repo: &Path, forbidden_terms: &[String]) -> (Vec<Value>, Vec<Value>, usize) {
    let patterns = [
        ("secret_sk", Regex::new(r"sk-[A-Za-z0-9]{20,}").expect("valid")),
        ("secret_ghp", Regex::new(r"ghp_[A-Za-z0-9]{20,}").expect("valid")),
        (
            "secret_google",
            Regex::new(r"AIza[0-9A-Za-z\-_]{30,}").expect("valid"),
        ),
    ];
    let mut issues = Vec::new();
    let mut files_scanned = 0usize;
    let max_bytes = 2 * 1024 * 1024;
    let mut stack = vec![repo.to_path_buf()];
    while let Some(dir) = stack.pop() {
        let Ok(entries) = fs::read_dir(&dir) else {
            continue;
        };
        let mut children: Vec<_> = entries.filter_map(Result::ok).collect();
        children.sort_by_key(|entry| entry.file_name());
        for entry in children {
            let path = entry.path();
            let Some(name) = path.file_name().and_then(|value| value.to_str()) else {
                continue;
            };
            if path.is_dir() {
                if !IGNORED_DIRS.contains(&name) {
                    stack.push(path);
                }
                continue;
            }
            let Ok(metadata) = entry.metadata() else {
                continue;
            };
            if !metadata.is_file() || metadata.len() > max_bytes {
                continue;
            }
            let Ok(raw) = fs::read(&path) else {
                continue;
            };
            if raw.contains(&0) {
                continue;
            }
            files_scanned += 1;
            let text = String::from_utf8_lossy(&raw);
            let rel = path
                .strip_prefix(repo)
                .unwrap_or(&path)
                .to_string_lossy()
                .replace('\\', "/");
            for (line_no, line) in text.lines().enumerate() {
                for (rule_name, pattern) in &patterns {
                    for mat in pattern.find_iter(line) {
                        let prefix = masked_prefix(mat.as_str());
                        issues.push(json!({
                            "check": "B",
                            "rule": rule_name,
                            "path": rel,
                            "line": line_no + 1,
                            "prefix": prefix,
                            "message": format!("疑似敏感密钥（脱敏前缀：{}）", prefix)
                        }));
                    }
                }
                for forbidden in forbidden_terms {
                    if forbidden.is_empty() || !line.contains(forbidden) {
                        continue;
                    }
                    let prefix = masked_prefix(forbidden);
                    let mut positions = Vec::new();
                    let mut start = 0usize;
                    while let Some(offset) = line[start..].find(forbidden) {
                        let position = start + offset;
                        positions.push(position);
                        start = position + forbidden.len().max(1);
                    }
                    for _ in positions {
                        issues.push(json!({
                            "check": "B",
                            "rule": "forbidden",
                            "path": rel,
                            "line": line_no + 1,
                            "prefix": prefix,
                            "message": format!("命中禁用内容（脱敏前缀：{}）", prefix)
                        }));
                    }
                }
            }
        }
    }
    let checks = vec![json!({
        "id": "B",
        "name": "secret_scan",
        "ok": issues.is_empty(),
        "files_scanned": files_scanned
    })];
    (checks, issues, files_scanned)
}

pub fn run_local_gate(
    repo_dir: &str,
    test_cmd: Option<&[String]>,
    extra_forbidden: &[String],
) -> Result<Value, String> {
    let repo = Path::new(repo_dir);
    if !repo.exists() || !repo.is_dir() {
        return Err(format!("目录不存在：{}", repo.display()));
    }
    let resolved = fs::canonicalize(repo).unwrap_or_else(|_| repo.to_path_buf());
    let mut checks = Vec::new();
    let mut issues = Vec::new();
    let (hygiene_checks, hygiene_issues) = scan_hygiene(&resolved);
    checks.extend(hygiene_checks);
    issues.extend(hygiene_issues);
    let (secret_checks, secret_issues, _) = scan_secrets_and_forbidden(&resolved, extra_forbidden);
    checks.extend(secret_checks);
    issues.extend(secret_issues);
    let mut test_result = Value::Null;
    if let Some(command) = test_cmd.filter(|cmd| !cmd.is_empty()) {
        let output = Command::new(&command[0])
            .args(&command[1..])
            .current_dir(&resolved)
            .output();
        let (returncode, stdout, stderr) = match output {
            Ok(result) => (
                result.status.code().unwrap_or(1),
                String::from_utf8_lossy(&result.stdout).to_string(),
                String::from_utf8_lossy(&result.stderr).to_string(),
            ),
            Err(error) => (127, String::new(), error.to_string()),
        };
        let combined = format!("{}\n{}", stdout, stderr);
        let condensed = condense_log(&combined, 40);
        let test_ok = returncode == 0;
        let condensed_value = serde_json::to_value(&condensed)
            .map_err(|err| format!("测试日志序列化失败：{}", err))?;
        test_result = json!({
            "cmd": command,
            "returncode": returncode,
            "ok": test_ok,
            "condensed": condensed_value,
            "condensed_log": condensed_value,
            "condensed_text": condensed.condensed_text
        });
        checks.push(json!({"id": "C", "name": "test_command", "ok": test_ok}));
        if !test_ok {
            issues.push(json!({
                "check": "C",
                "rule": "test_command_failed",
                "path": Value::Null,
                "line": Value::Null,
                "returncode": returncode,
                "message": format!("测试命令失败（退出码 {}）", returncode),
                "condensed": condensed_value,
                "condensed_log": condensed_value,
                "condensed_text": condensed.condensed_text
            }));
        }
    }
    Ok(json!({
        "ok": issues.is_empty(),
        "checks": checks,
        "issues": issues,
        "test_result": test_result
    }))
}

pub fn run_cli(argv: &[String]) -> Result<i32, String> {
    let Some(command) = argv.first().map(String::as_str) else {
        return Err("缺少工具子命令".to_string());
    };
    match command {
        "map" => run_map(&argv[1..]),
        "condense-log" => run_condense(&argv[1..]),
        "snapshot" => run_snapshot(&argv[1..]),
        "rollback" => run_rollback(&argv[1..]),
        "gate" => run_gate(&argv[1..]),
        other => Err(format!("未知工具子命令：{}", other)),
    }
}

fn require_value(args: &[String], index: &mut usize, flag: &str) -> Result<String, String> {
    *index += 1;
    args.get(*index)
        .cloned()
        .ok_or_else(|| format!("参数 {} 缺少取值", flag))
}

fn run_map(args: &[String]) -> Result<i32, String> {
    let mut dir = None;
    let mut max_files = 200usize;
    let mut as_json = false;
    let mut index = 0;
    while index < args.len() {
        match args[index].as_str() {
            "--dir" => dir = Some(require_value(args, &mut index, "--dir")?),
            "--max-files" => {
                let raw = require_value(args, &mut index, "--max-files")?;
                max_files = raw
                    .parse()
                    .map_err(|_| format!("--max-files 需要非负整数：{}", raw))?;
            }
            "--json" => as_json = true,
            other => return Err(format!("未知参数：{}", other)),
        }
        index += 1;
    }
    let dir = dir.ok_or_else(|| "缺少 --dir 参数".to_string())?;
    let data = build_code_map(&dir, max_files)?;
    if as_json {
        println!(
            "{}",
            serde_json::to_string_pretty(&data)
                .map_err(|err| format!("序列化代码地图失败：{}", err))?
        );
    } else {
        print!("{}", format_code_map_markdown(&data));
    }
    Ok(0)
}

fn run_condense(args: &[String]) -> Result<i32, String> {
    let mut file = None;
    let mut max_lines = 40usize;
    let mut as_json = false;
    let mut index = 0;
    while index < args.len() {
        match args[index].as_str() {
            "--file" => file = Some(require_value(args, &mut index, "--file")?),
            "--max-lines" => {
                let raw = require_value(args, &mut index, "--max-lines")?;
                max_lines = raw
                    .parse()
                    .map_err(|_| format!("--max-lines 需要非负整数：{}", raw))?;
            }
            "--json" => as_json = true,
            other => return Err(format!("未知参数：{}", other)),
        }
        index += 1;
    }
    let raw_text = match file {
        Some(path) => fs::read(&path)
            .map(|bytes| String::from_utf8_lossy(&bytes).to_string())
            .map_err(|err| format!("读取日志失败 {}：{}", path, err))?,
        None => {
            let mut text = String::new();
            io::stdin()
                .read_to_string(&mut text)
                .map_err(|err| format!("读取 stdin 失败：{}", err))?;
            text
        }
    };
    let data = condense_log(&raw_text, max_lines);
    if as_json {
        println!(
            "{}",
            serde_json::to_string_pretty(&data)
                .map_err(|err| format!("序列化日志摘要失败：{}", err))?
        );
    } else {
        print!("{}", data.condensed_text);
        if !data.condensed_text.is_empty() && !data.condensed_text.ends_with('\n') {
            println!();
        }
    }
    Ok(0)
}

fn run_snapshot(args: &[String]) -> Result<i32, String> {
    let mut repo = None;
    let mut label = "auto".to_string();
    let mut as_json = false;
    let mut index = 0;
    while index < args.len() {
        match args[index].as_str() {
            "--repo" => repo = Some(require_value(args, &mut index, "--repo")?),
            "--label" => label = require_value(args, &mut index, "--label")?,
            "--json" => as_json = true,
            other => return Err(format!("未知参数：{}", other)),
        }
        index += 1;
    }
    let repo = repo.ok_or_else(|| "缺少 --repo 参数".to_string())?;
    let snapshot = create_snapshot(&repo, &label)?;
    if as_json {
        println!(
            "{}",
            serde_json::to_string_pretty(&snapshot)
                .map_err(|err| format!("序列化快照失败：{}", err))?
        );
    } else {
        let state = if snapshot.has_dirty {
            "含未提交修改"
        } else {
            "工作区干净"
        };
        println!(
            "快照已创建: {} ({}, {})",
            snapshot.id, snapshot.label, state
        );
    }
    Ok(0)
}

fn run_rollback(args: &[String]) -> Result<i32, String> {
    let mut repo = None;
    let mut id = None;
    let mut as_json = false;
    let mut index = 0;
    while index < args.len() {
        match args[index].as_str() {
            "--repo" => repo = Some(require_value(args, &mut index, "--repo")?),
            "--id" => id = Some(require_value(args, &mut index, "--id")?),
            "--json" => as_json = true,
            other => return Err(format!("未知参数：{}", other)),
        }
        index += 1;
    }
    let repo = repo.ok_or_else(|| "缺少 --repo 参数".to_string())?;
    let result = rollback_snapshot(&repo, id.as_deref())?;
    if as_json {
        println!(
            "{}",
            serde_json::to_string_pretty(&result)
                .map_err(|err| format!("序列化回滚结果失败：{}", err))?
        );
    } else {
        println!(
            "已回滚到快照: {} ({})",
            result["restored_id"].as_str().unwrap_or(""),
            result["label"].as_str().unwrap_or("")
        );
    }
    Ok(0)
}

fn run_gate(args: &[String]) -> Result<i32, String> {
    run_gate_with(args, |line| println!("{}", line))
}

fn run_gate_with<F>(args: &[String], mut emit: F) -> Result<i32, String>
where
    F: FnMut(&str),
{
    let mut repo = None;
    let mut forbidden: Vec<String> = Vec::new();
    let mut test_cmd: Option<Vec<String>> = None;
    let mut as_json = false;
    let mut index = 0;
    while index < args.len() {
        match args[index].as_str() {
            "--repo" => repo = Some(require_value(args, &mut index, "--repo")?),
            "--forbid" => {
                let value = require_value(args, &mut index, "--forbid")?;
                if !value.is_empty() {
                    forbidden.push(value);
                }
            }
            "--test-cmd" => {
                let mut command = Vec::new();
                while index + 1 < args.len() {
                    let next = args[index + 1].as_str();
                    if matches!(next, "--repo" | "--forbid" | "--json" | "--test-cmd") {
                        break;
                    }
                    command.push(args[index + 1].clone());
                    index += 1;
                }
                if command.is_empty() {
                    return Err("--test-cmd 缺少要执行的命令".to_string());
                }
                test_cmd = Some(command);
            }
            "--json" => as_json = true,
            "--" => {
                let command: Vec<String> = args[index + 1..].to_vec();
                if command.is_empty() {
                    return Err("-- 后缺少测试命令".to_string());
                }
                test_cmd = Some(command);
                break;
            }
            other => return Err(format!("未知参数：{}", other)),
        }
        index += 1;
    }
    let repo = repo.ok_or_else(|| "缺少 --repo 参数".to_string())?;
    let result = run_local_gate(&repo, test_cmd.as_deref(), &forbidden)?;
    if as_json {
        emit(&emit_gate_json(&result)?);
    } else {
        let ok = result["ok"].as_bool().unwrap_or(false);
        emit(&format!("门禁结果: {}", if ok { "通过" } else { "未通过" }));
    }
    if result["ok"].as_bool().unwrap_or(false) {
        Ok(0)
    } else {
        let issues = result["issues"].as_array().map(Vec::len).unwrap_or(0);
        eprintln!("门禁未通过：共 {} 项问题", issues);
        Ok(1)
    }
}

fn emit_gate_json(result: &Value) -> Result<String, String> {
    serde_json::to_string_pretty(result)
        .map_err(|err| format!("序列化门禁结果失败：{}", err))
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::time::{SystemTime, UNIX_EPOCH};

    fn temp_dir(name: &str) -> PathBuf {
        let unique = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .expect("time")
            .as_nanos();
        let dir = std::env::temp_dir().join(format!("sansheng-toolkit-{}-{}", name, unique));
        fs::create_dir_all(&dir).expect("create temp dir");
        dir
    }

    fn git(repo: &Path, args: &[&str]) -> String {
        let (code, out, err) = run_git(repo, args).expect("git command");
        if code != 0 {
            panic!("git {:?} failed: {}\n{}", args, err, out);
        }
        out
    }

    fn init_git_repo(repo: &Path) {
        git(repo, &["init"]);
        git(repo, &["config", "user.name", "Sansheng Tester"]);
        git(repo, &["config", "user.email", "tester@example.com"]);
        git(repo, &["config", "core.autocrlf", "false"]);
        git(repo, &["config", "core.safecrlf", "false"]);
    }

    #[test]
    fn code_map_balances_parentheses_in_defaults() {
        let dir = temp_dir("map");
        let source = "export function foo(a = bar(baz()), c = (1 + 2)) {\n  return a;\n}\n";
        fs::write(dir.join("demo.js"), source).expect("write");
        let data = build_code_map(dir.to_str().expect("utf8"), 200).expect("map");
        let symbol = &data.files[0].symbols[0];
        assert_eq!(symbol.kind, "function");
        assert_eq!(symbol.name, "foo");
        assert_eq!(symbol.signature, "(a = bar(baz()), c = (1 + 2))");
        let _ = fs::remove_dir_all(dir);
    }

    #[test]
    fn condense_log_respects_line_limit_boundary() {
        let mut lines = vec!["noise".to_string()];
        lines.extend((0..80).map(|index| format!("noise {}", index)));
        lines[40] = "ValueError: invalid payload".to_string();
        lines.push("ERRNO broken".to_string());
        let result = condense_log(&lines.join("\n"), 5);
        assert!(result.kept_lines <= 5);
        assert!(result.condensed_text.lines().count() <= 5);
        assert!(result.condensed_text.contains("ValueError: invalid payload"));
        assert!(result.condensed_text.contains("ERRNO broken"));
        let tiny = condense_log("a\nb\nc\n", 0);
        assert_eq!(tiny.kept_lines, 1);
    }

    #[test]
    fn snapshot_and_rollback_restore_dirty_worktree() {
        let repo = temp_dir("snap");
        init_git_repo(&repo);
        fs::write(repo.join("tracked.txt"), "base\n").expect("write");
        fs::write(repo.join("obsolete.txt"), "old\n").expect("write");
        git(&repo, &["add", "tracked.txt", "obsolete.txt"]);
        git(&repo, &["commit", "-m", "initial"]);
        fs::write(repo.join("tracked.txt"), "base\nlocal-change\n").expect("write");
        let created = create_snapshot(repo.to_str().expect("utf8"), "dirty work").expect("snapshot");
        assert!(created.has_dirty);
        let exclude = fs::read_to_string(repo.join(".git/info/exclude")).expect("exclude");
        assert!(exclude.contains(".pipeline/"));
        fs::write(repo.join("tracked.txt"), "sabotage\n").expect("write");
        fs::write(repo.join("junk.tmp"), "garbage\n").expect("write");
        assert!(!ensure_pipeline_excluded(&repo).expect("exclude again"));
        let restored = rollback_snapshot(repo.to_str().expect("utf8"), None).expect("rollback");
        assert_eq!(restored["restored_id"], created.id);
        assert_eq!(
            fs::read_to_string(repo.join("tracked.txt")).expect("read"),
            "base\nlocal-change\n"
        );
        assert!(!repo.join("junk.tmp").exists());
        assert!(repo.join(".pipeline/state/snapshots.json").is_file());
        let _ = fs::remove_dir_all(repo);
    }

    #[test]
    fn gate_blocks_secrets_and_accepts_dash_separated_test_command() {
        let repo = temp_dir("gate");
        init_git_repo(&repo);
        ensure_pipeline_excluded(&repo).expect("exclude");
        let secret = format!("sk-{}", "A1b2C3d4E5".repeat(3));
        fs::write(repo.join("config.txt"), format!("token={}\n", secret)).expect("write");
        let result = run_local_gate(repo.to_str().expect("utf8"), None, &[]).expect("gate");
        assert!(!result["ok"].as_bool().unwrap_or(true));
        assert_eq!(result["issues"][0]["rule"], "secret_sk");
        assert!(!result.to_string().contains(&secret));
        let _ = fs::remove_file(repo.join("config.txt"));
        let command = vec![
            "cmd".to_string(),
            "/C".to_string(),
            "exit".to_string(),
            "0".to_string(),
        ];
        let result = run_local_gate(repo.to_str().expect("utf8"), Some(&command), &[])
            .expect("gate test cmd");
        assert!(result["ok"].as_bool().unwrap_or(false));
        assert_eq!(result["test_result"]["returncode"], 0);
        let args = vec![
            "gate".to_string(),
            "--repo".to_string(),
            repo.to_string_lossy().to_string(),
            "--json".to_string(),
            "--".to_string(),
            "cmd".to_string(),
            "/C".to_string(),
            "exit".to_string(),
            "0".to_string(),
        ];
        let mut output = String::new();
        assert_eq!(
            run_gate_with(&args[1..], |line| output.push_str(line)).expect("cli"),
            0
        );
        let payload: Value = serde_json::from_str(&output).expect("parse gate json");
        assert_eq!(payload["ok"], true);
        let _ = fs::remove_dir_all(repo);
    }
}
