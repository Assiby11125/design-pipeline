use regex::Regex;
use serde_json::{json, Map, Value};
use sha2::{Digest, Sha256};
use std::collections::{HashMap, HashSet};
use std::env;
use std::fs::{self, OpenOptions};
use std::io::{self, BufRead, BufReader, Read, Seek, SeekFrom, Write};
use std::net::TcpStream;
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::sync::Mutex;
use std::thread;
use std::time::{Duration, Instant, SystemTime};

const PROTOCOL_VERSIONS: &[&str] = &["2025-03-26", "2024-11-05"];
const REASONING_EFFORTS: &[&str] = &["low", "medium", "high", "xhigh", "max"];
const CODEX_RUNTIMES: &[&str] = &["auto", "desktop", "appserver", "cli", "custom"];
const MODEL_TIERS: &[&str] = &["auto", "strong", "weak"];
const WEAK_MODEL_KEYWORDS: &[&str] = &[
    "deepseek", "flash", "mini", "lite", "turbo", "fast", "efficient", "haiku", "small", "free",
];
const IGNORED_NAMES: &[&str] = &[
    ".git",
    ".pipeline",
    ".venv",
    "__pycache__",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    "node_modules",
];
const HANDOFF_FILE: &str = ".pipeline/handoff_omp.md";
const PANEL_URI: &str = "ui://codex-dispatch/routing-panel.html";
const PANEL_TITLE: &str = "三省台";
const PANEL_DESCRIPTION: &str = "自由切换规划、写代码与冷启动审验的执行方与模型。";
const PANEL_SIZE_LIMIT: usize = 10 * 1024 * 1024;
const MAX_FRAME_LENGTH: usize = 16 * 1024 * 1024;
const PLAN_DIRECTIVE: &str =
    "【只读规划铁律】严禁在工作目录内新建、修改或删除任何文件或目录；只检查现有资料并输出实施计划，不执行文件改动。";
const AUDIT_DIRECTIVE: &str =
    "【只读冷启动审验铁律】你处于零历史上下文独立审验模式：严禁在工作目录内新建、修改或删除任何文件或目录；请直接检查真实文件与 git diff，实跑验证命令，按阻断/重要/轻微列出问题表，并在末尾输出 VERDICT: PASS 或 VERDICT: FAIL。";
const WEAK_IMPLEMENT_DIRECTIVE: &str =
    "【执行器级严格落实铁律】当前写码模型已标记为弱模型/执行器档位：请严格逐条按任务书的文件路径、函数签名与边界要求实现，禁止擅自重构无关代码或省略边界处理，完成后必须逐条执行验收命令并如实报告结果。";
const AGY_EXECUTOR_ERROR: &str = "当前环节已配置为留在 Antigravity 由 Gemini 直接执行；如需改由 Codex 执行，请在模型调度面板切换。";

static CACHE: Mutex<Option<CacheState>> = Mutex::new(None);

#[derive(Default)]
struct CacheState {
    routing: Option<(PathBuf, SystemTime, u64, Value)>,
    local_models: Option<(PathBuf, SystemTime, u64, Vec<String>, Vec<String>)>,
    omp_models: Option<(PathBuf, SystemTime, u64, Vec<String>, Vec<String>)>,
    versions: HashMap<(PathBuf, SystemTime, u64, String), VersionResult>,
}

#[derive(Clone)]
struct VersionResult {
    version: Option<String>,
    error: Option<String>,
    diagnostics: Vec<String>,
}

#[derive(Clone, Debug)]
struct Stage {
    executor: String,
    model: String,
    reasoning_effort: String,
    timeout_sec: i64,
    enable_web_search: bool,
}

impl Stage {
    fn to_value(&self) -> Value {
        json!({
            "executor": self.executor,
            "model": self.model,
            "reasoning_effort": self.reasoning_effort,
            "timeout_sec": self.timeout_sec,
            "enable_web_search": self.enable_web_search,
        })
    }
}

#[derive(Clone, Debug)]
struct Handoff {
    enabled: bool,
    threshold_percent: i64,
    model: String,
    thinking: String,
    timeout_sec: i64,
}

impl Handoff {
    fn to_value(&self) -> Value {
        json!({
            "enabled": self.enabled,
            "threshold_percent": self.threshold_percent,
            "model": self.model,
            "thinking": self.thinking,
            "timeout_sec": self.timeout_sec,
        })
    }
}

#[derive(Clone, Debug)]
struct Routing {
    stages: [Stage; 3],
    custom_models: Vec<String>,
    codex_runtime: String,
    codex_custom_path: String,
    sync_codex_config: bool,
    omp_custom_path: String,
    implement_model_tier: String,
    handoff: Handoff,
}

impl Routing {
    fn default_routing() -> Self {
        Self {
            stages: [
                Stage {
                    executor: "agy".to_string(),
                    model: "ag/gpt-6.2-sol".to_string(),
                    reasoning_effort: "high".to_string(),
                    timeout_sec: 600,
                    enable_web_search: false,
                },
                Stage {
                    executor: "codex".to_string(),
                    model: "ag/gpt-6.2-sol".to_string(),
                    reasoning_effort: "high".to_string(),
                    timeout_sec: 900,
                    enable_web_search: false,
                },
                Stage {
                    executor: "codex".to_string(),
                    model: "ag/gpt-6.2-astra".to_string(),
                    reasoning_effort: "high".to_string(),
                    timeout_sec: 600,
                    enable_web_search: false,
                },
            ],
            custom_models: Vec::new(),
            codex_runtime: "auto".to_string(),
            codex_custom_path: String::new(),
            sync_codex_config: false,
            omp_custom_path: String::new(),
            implement_model_tier: "auto".to_string(),
            handoff: Handoff {
                enabled: true,
                threshold_percent: 3,
                model: String::new(),
                thinking: "high".to_string(),
                timeout_sec: 1800,
            },
        }
    }

    fn stage(&self, name: &str) -> Option<&Stage> {
        match name {
            "plan" => Some(&self.stages[0]),
            "implement" => Some(&self.stages[1]),
            "review" => Some(&self.stages[2]),
            _ => None,
        }
    }

    fn stage_mut(&mut self, name: &str) -> Option<&mut Stage> {
        match name {
            "plan" => Some(&mut self.stages[0]),
            "implement" => Some(&mut self.stages[1]),
            "review" => Some(&mut self.stages[2]),
            _ => None,
        }
    }

    fn to_value(&self) -> Value {
        json!({
            "version": 1,
            "stages": {
                "plan": self.stages[0].to_value(),
                "implement": self.stages[1].to_value(),
                "review": self.stages[2].to_value(),
            },
            "custom_models": self.custom_models,
            "codex_runtime": self.codex_runtime,
            "codex_custom_path": self.codex_custom_path,
            "sync_codex_config": self.sync_codex_config,
            "omp_custom_path": self.omp_custom_path,
            "implement_model_tier": self.implement_model_tier,
            "handoff": self.handoff.to_value(),
        })
    }
}

fn parse_stage(stage_name: &str, value: &Value) -> Result<Stage, String> {
    let object = value
        .as_object()
        .ok_or_else(|| format!("环节 {} 必须包含且仅包含全部规定字段。", stage_name))?;
    let expected = ["executor", "model", "reasoning_effort", "enable_web_search", "timeout_sec"];
    if object.len() != expected.len() || !expected.iter().all(|key| object.contains_key(*key)) {
        return Err(format!(
            "环节 {} 必须包含且仅包含全部规定字段：executor, model, reasoning_effort, enable_web_search, timeout_sec。",
            stage_name
        ));
    }
    let executor = object
        .get("executor")
        .and_then(Value::as_str)
        .filter(|value| ["agy", "codex", "omp"].contains(value))
        .ok_or_else(|| format!("环节 {} 的 executor 必须为 agy、codex、omp 之一。", stage_name))?;
    let model_raw = object
        .get("model")
        .and_then(Value::as_str)
        .ok_or_else(|| format!("环节 {} 的 model 必须是非空字符串。", stage_name))?;
    let model = model_raw.trim();
    if model.is_empty() {
        return Err(format!("环节 {} 的 model 必须是非空字符串。", stage_name));
    }
    let effort = object
        .get("reasoning_effort")
        .and_then(Value::as_str)
        .filter(|value| REASONING_EFFORTS.contains(value))
        .ok_or_else(|| {
            format!(
                "环节 {} 的 reasoning_effort 必须为 low、medium、high、xhigh、max 之一。",
                stage_name
            )
        })?;
    let timeout = object
        .get("timeout_sec")
        .and_then(Value::as_i64)
        .filter(|value| (1..=3600).contains(value))
        .ok_or_else(|| format!("环节 {} 的 timeout_sec 必须是一至三千六百之间的整数。", stage_name))?;
    let web = object
        .get("enable_web_search")
        .and_then(Value::as_bool)
        .ok_or_else(|| format!("环节 {} 的 enable_web_search 必须是布尔值。", stage_name))?;
    Ok(Stage {
        executor: executor.to_string(),
        model: model.to_string(),
        reasoning_effort: effort.to_string(),
        timeout_sec: timeout,
        enable_web_search: web,
    })
}

fn parse_handoff(value: &Value) -> Result<Handoff, String> {
    let object = value
        .as_object()
        .ok_or_else(|| "handoff 必须是仅包含规定字段的对象。".to_string())?;
    let allowed = ["enabled", "threshold_percent", "model", "thinking", "timeout_sec"];
    if object.keys().any(|key| !allowed.contains(&key.as_str())) {
        return Err("handoff 必须是仅包含规定字段的对象。".to_string());
    }
    let mut handoff = Handoff {
        enabled: true,
        threshold_percent: 3,
        model: String::new(),
        thinking: "high".to_string(),
        timeout_sec: 1800,
    };
    if let Some(value) = object.get("enabled") {
        handoff.enabled = value
            .as_bool()
            .ok_or_else(|| "handoff.enabled 必须是布尔值。".to_string())?;
    }
    if let Some(value) = object.get("threshold_percent") {
        handoff.threshold_percent = value
            .as_i64()
            .filter(|value| (1..=50).contains(value))
            .ok_or_else(|| "handoff.threshold_percent 必须是一至五十之间的整数。".to_string())?;
    }
    if let Some(value) = object.get("model") {
        handoff.model = value
            .as_str()
            .ok_or_else(|| "handoff.model 必须是字符串。".to_string())?
            .trim()
            .to_string();
    }
    if let Some(value) = object.get("thinking") {
        handoff.thinking = value
            .as_str()
            .filter(|value| REASONING_EFFORTS.contains(value))
            .ok_or_else(|| "handoff.thinking 必须为 low、medium、high、xhigh、max 之一。".to_string())?
            .to_string();
    }
    if let Some(value) = object.get("timeout_sec") {
        handoff.timeout_sec = value
            .as_i64()
            .filter(|value| (1..=3600).contains(value))
            .ok_or_else(|| "handoff.timeout_sec 必须是一至三千六百之间的整数。".to_string())?;
    }
    Ok(handoff)
}

fn dedupe_strings(items: impl Iterator<Item = String>) -> Vec<String> {
    let mut seen = HashSet::new();
    let mut result = Vec::new();
    for item in items {
        if seen.insert(item.clone()) {
            result.push(item);
        }
    }
    result
}

fn parse_routing_value(document: &Value) -> Result<Routing, String> {
    let object = document
        .as_object()
        .ok_or_else(|| "配置格式或版本不受支持。".to_string())?;
    let allowed = [
        "version",
        "stages",
        "custom_models",
        "codex_runtime",
        "codex_custom_path",
        "sync_codex_config",
        "omp_custom_path",
        "implement_model_tier",
        "handoff",
    ];
    if object.keys().any(|key| !allowed.contains(&key.as_str()))
        || object.get("version").and_then(Value::as_i64) != Some(1)
    {
        return Err("配置格式或版本不受支持。".to_string());
    }
    let stages_value = object
        .get("stages")
        .and_then(Value::as_object)
        .ok_or_else(|| "stages 必须包含且仅包含 plan、implement、review 三个完整环节。".to_string())?;
    if stages_value.len() != 3
        || !["plan", "implement", "review"]
            .iter()
            .all(|key| stages_value.contains_key(*key))
    {
        return Err("stages 必须包含且仅包含 plan、implement、review 三个完整环节。".to_string());
    }
    let stages = [
        parse_stage("plan", &stages_value["plan"])?,
        parse_stage("implement", &stages_value["implement"])?,
        parse_stage("review", &stages_value["review"])?,
    ];
    let custom_models = match object.get("custom_models") {
        Some(value) => {
            let items = value
                .as_array()
                .ok_or_else(|| "custom_models 必须是字符串数组。".to_string())?;
            let mut models = Vec::new();
            for item in items {
                let text = item
                    .as_str()
                    .ok_or_else(|| "custom_models 必须是字符串数组。".to_string())?;
                let trimmed = text.trim();
                if !trimmed.is_empty() {
                    models.push(trimmed.to_string());
                }
            }
            dedupe_strings(models.into_iter())
        }
        None => Vec::new(),
    };
    let codex_runtime = match object.get("codex_runtime") {
        Some(value) => value
            .as_str()
            .filter(|value| CODEX_RUNTIMES.contains(value))
            .ok_or_else(|| "codex_runtime 必须为 auto、desktop、appserver、cli、custom 之一。".to_string())?
            .to_string(),
        None => "auto".to_string(),
    };
    let codex_custom_path = match object.get("codex_custom_path") {
        Some(value) => value
            .as_str()
            .ok_or_else(|| "codex_custom_path 必须是字符串。".to_string())?
            .trim()
            .to_string(),
        None => String::new(),
    };
    let sync_codex_config = match object.get("sync_codex_config") {
        Some(value) => value
            .as_bool()
            .ok_or_else(|| "sync_codex_config 必须是布尔值。".to_string())?,
        None => false,
    };
    let omp_custom_path = match object.get("omp_custom_path") {
        Some(value) => value
            .as_str()
            .ok_or_else(|| "omp_custom_path 必须是字符串。".to_string())?
            .trim()
            .to_string(),
        None => String::new(),
    };
    let implement_model_tier = match object.get("implement_model_tier") {
        Some(value) => value
            .as_str()
            .filter(|value| MODEL_TIERS.contains(value))
            .ok_or_else(|| "implement_model_tier 必须为 auto、strong、weak 之一。".to_string())?
            .to_string(),
        None => "auto".to_string(),
    };
    let handoff = match object.get("handoff") {
        Some(value) => parse_handoff(value)?,
        None => Routing::default_routing().handoff,
    };
    let routing = Routing {
        stages,
        custom_models,
        codex_runtime,
        codex_custom_path,
        sync_codex_config,
        omp_custom_path,
        implement_model_tier,
        handoff,
    };
    validate_routing(&routing)?;
    Ok(routing)
}

fn validate_routing(routing: &Routing) -> Result<(), String> {
    if routing.codex_runtime == "custom"
        && routing.stages.iter().any(|stage| stage.executor == "codex")
    {
        if routing.codex_custom_path.is_empty() {
            return Err("选择自定义 Codex 执行端时，codex_custom_path 不能为空。".to_string());
        }
        if !Path::new(&routing.codex_custom_path).is_absolute() {
            return Err("选择自定义 Codex 执行端时，codex_custom_path 必须填写完整绝对路径。".to_string());
        }
    }
    Ok(())
}

fn has_placeholder(value: &str) -> bool {
    Regex::new(r"\$\{[^}]*\}")
        .map(|regex| regex.is_match(value))
        .unwrap_or(true)
}

fn home_dir() -> Option<PathBuf> {
    env::var_os("HOME")
        .or_else(|| env::var_os("USERPROFILE"))
        .map(PathBuf::from)
        .filter(|path| !path.as_os_str().is_empty())
}

fn expand_tilde(value: &str) -> PathBuf {
    if value == "~" {
        if let Some(home) = home_dir() {
            return home;
        }
    } else if let Some(rest) = value.strip_prefix("~/").or_else(|| value.strip_prefix("~\\")) {
        if let Some(home) = home_dir() {
            return home.join(rest);
        }
    }
    PathBuf::from(value)
}

fn routing_path(cli_data_dir: Option<&str>, warnings: &mut Vec<String>) -> Option<PathBuf> {
    let plugin_data = env::var("PLUGIN_DATA").unwrap_or_default().trim().to_string();
    let env_data = env::var("CODEX_DISPATCH_DATA_DIR")
        .unwrap_or_default()
        .trim()
        .to_string();
    let sources = [
        ("--data-dir", cli_data_dir.unwrap_or("").trim()),
        ("CODEX_DISPATCH_DATA_DIR", env_data.as_str()),
        ("PLUGIN_DATA", plugin_data.as_str()),
    ];
    for (source, value) in sources {
        if value.is_empty() {
            continue;
        }
        if has_placeholder(value) {
            warnings.push(format!("{} 包含未展开的占位符，已忽略此数据目录。", source));
            continue;
        }
        if source == "--data-dir" && !plugin_data.is_empty() && value == plugin_data {
            continue;
        }
        let expanded = expand_tilde(value);
        let directory = if source == "--data-dir" || expanded.is_absolute() {
            expanded
        } else {
            env::current_dir()
                .unwrap_or_else(|_| PathBuf::from("."))
                .join(expanded)
        };
        let absolute = if directory.is_absolute() {
            directory
        } else {
            env::current_dir()
                .unwrap_or_else(|_| PathBuf::from("."))
                .join(directory)
        };
        return Some(absolute.join("routing.json"));
    }
    home_dir().map(|home| {
        home.join(".gemini")
            .join("antigravity")
            .join("plugin_data")
            .join("codex-tri-model-dispatch")
            .join("routing.json")
    })
}

fn file_key(path: &Path) -> Option<(PathBuf, SystemTime, u64)> {
    let resolved = fs::canonicalize(path).unwrap_or_else(|_| path.to_path_buf());
    let metadata = fs::metadata(&resolved).ok()?;
    if !metadata.is_file() {
        return None;
    }
    let modified = metadata.modified().unwrap_or(SystemTime::UNIX_EPOCH);
    Some((resolved, modified, metadata.len()))
}

fn cached_routing(path: Option<&Path>, warnings: &mut Vec<String>) -> Routing {
    let Some(path) = path else {
        return Routing::default_routing();
    };
    let Some((resolved, modified, size)) = file_key(path) else {
        if path.exists() {
            warnings.push(
                "routing.json 无法读取或格式不合法，已使用默认配置：不是普通文件。".to_string(),
            );
        }
        return Routing::default_routing();
    };
    if let Ok(guard) = CACHE.lock() {
        if let Some(state) = guard.as_ref() {
            if let Some((cached_path, cached_mtime, cached_size, value)) = &state.routing {
                if cached_path == &resolved && *cached_mtime == modified && *cached_size == size {
                    if let Ok(routing) = parse_routing_value(value) {
                        return routing;
                    }
                }
            }
        }
    }
    let raw = match fs::read(&resolved) {
        Ok(raw) => raw,
        Err(err) => {
            warnings.push(format!(
                "routing.json 无法读取或格式不合法，已使用默认配置：{}",
                err
            ));
            return Routing::default_routing();
        }
    };
    let parsed: Value = match serde_json::from_slice(&raw) {
        Ok(value) => value,
        Err(err) => {
            warnings.push(format!(
                "routing.json 无法读取或格式不合法，已使用默认配置：{}",
                err
            ));
            return Routing::default_routing();
        }
    };
    match parse_routing_value(&parsed) {
        Ok(routing) => {
            if let Ok(mut guard) = CACHE.lock() {
                let state = guard.get_or_insert_with(CacheState::default);
                state.routing = Some((resolved, modified, size, parsed));
            }
            routing
        }
        Err(err) => {
            warnings.push(format!(
                "routing.json 无法读取或格式不合法，已使用默认配置：{}",
                err
            ));
            Routing::default_routing()
        }
    }
}

fn load_existing_routing_for_save(path: &Path, warnings: &mut Vec<String>) -> Result<Routing, String> {
    match fs::read(path) {
        Ok(raw) => match serde_json::from_slice::<Value>(&raw) {
            Ok(parsed) => match parse_routing_value(&parsed) {
                Ok(routing) => Ok(routing),
                Err(err) => {
                    warnings.push(format!(
                        "routing.json 无法读取或格式不合法，已使用默认配置：{}",
                        err
                    ));
                    Ok(Routing::default_routing())
                }
            },
            Err(err) => {
                warnings.push(format!(
                    "routing.json 无法读取或格式不合法，已使用默认配置：{}",
                    err
                ));
                Ok(Routing::default_routing())
            }
        },
        Err(err) if err.kind() == io::ErrorKind::NotFound => Ok(Routing::default_routing()),
        Err(err) => Err(err.to_string()),
    }
}

fn is_weak_model_name(model: &str) -> bool {
    let lowered = model.to_lowercase();
    WEAK_MODEL_KEYWORDS
        .iter()
        .any(|keyword| lowered.contains(keyword))
}

fn resolve_implement_tier(routing: &Routing) -> Value {
    let implement = &routing.stages[1];
    let configured = routing.implement_model_tier.as_str();
    let auto_weak = implement.executor != "agy" && is_weak_model_name(&implement.model);
    let effective = if configured == "auto" {
        if auto_weak {
            "weak"
        } else {
            "strong"
        }
    } else {
        configured
    };
    json!({
        "configured": configured,
        "effective": effective,
        "auto_detected_weak": auto_weak,
    })
}

fn is_batch_file(path: &Path) -> bool {
    path.file_name()
        .and_then(|name| name.to_str())
        .map(|name| {
            let trimmed = name.trim_end_matches([' ', '.']).to_lowercase();
            trimmed.ends_with(".cmd") || trimmed.ends_with(".bat")
        })
        .unwrap_or(false)
}

fn existing_file(path: &Path) -> Option<PathBuf> {
    let metadata = fs::metadata(path).ok()?;
    if metadata.is_file() {
        Some(fs::canonicalize(path).unwrap_or_else(|_| path.to_path_buf()))
    } else {
        None
    }
}

fn executable_file(
    path: &Path,
    mut diagnostics: Option<&mut Vec<String>>,
    source: &str,
) -> Option<PathBuf> {
    let Some(candidate) = existing_file(path) else {
        if let Some(diag) = diagnostics.as_deref_mut() {
            if path.is_absolute() {
                diag.push(format!("{} is not executable: {}", source, path.display()));
            }
        }
        return None;
    };
    let suffix = candidate
        .extension()
        .and_then(|ext| ext.to_str())
        .unwrap_or("")
        .to_ascii_lowercase();
    if suffix == "py" {
        return Some(candidate);
    }
    if cfg!(windows) {
        if suffix == "exe" || suffix == "com" {
            return Some(candidate);
        }
        if let Some(diag) = diagnostics.as_deref_mut() {
            diag.push(format!(
                "无法识别为可用的 Windows 可执行文件：{}",
                candidate.display()
            ));
        }
        return None;
    }
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        if fs::metadata(&candidate)
            .map(|meta| meta.permissions().mode() & 0o111 != 0)
            .unwrap_or(false)
        {
            return Some(candidate);
        }
    }
    if let Some(diag) = diagnostics.as_deref_mut() {
        diag.push(format!(
            "{} is not executable: {}",
            source,
            candidate.display()
        ));
    }
    None
}

fn find_in_path(name: &str) -> Option<PathBuf> {
    let path = env::var_os("PATH")?;
    for directory in env::split_paths(&path) {
        let names = if cfg!(windows) {
            vec![
                format!("{}.exe", name),
                format!("{}.com", name),
                name.to_string(),
            ]
        } else {
            vec![name.to_string()]
        };
        for candidate_name in names {
            if let Some(file) = executable_file(&directory.join(candidate_name), None, name) {
                return Some(file);
            }
        }
    }
    None
}

fn codex_home(warnings: &mut Vec<String>) -> Option<PathBuf> {
    match home_dir() {
        Some(home) => Some(home.join(".codex")),
        None => {
            let warning = "User home directory is unavailable.".to_string();
            if !warnings.contains(&warning) {
                warnings.push(warning);
            }
            None
        }
    }
}

fn resolve_desktop_codex(diagnostics: &mut Vec<String>) -> Option<PathBuf> {
    if !cfg!(windows) {
        return None;
    }
    let program_files = env::var("ProgramW6432")
        .ok()
        .or_else(|| env::var("ProgramFiles").ok())?;
    let windows_apps = PathBuf::from(program_files).join("WindowsApps");
    let Ok(entries) = fs::read_dir(&windows_apps) else {
        return None;
    };
    let mut candidates: Vec<PathBuf> = entries
        .filter_map(Result::ok)
        .filter(|entry| {
            entry
                .file_name()
                .to_string_lossy()
                .to_ascii_lowercase()
                .starts_with("openai.codex_")
        })
        .map(|entry| {
            entry
                .path()
                .join("app")
                .join("resources")
                .join("codex.exe")
        })
        .collect();
    candidates.sort();
    candidates.reverse();
    for candidate in candidates {
        if let Some(file) = executable_file(&candidate, Some(diagnostics), "Codex") {
            return Some(file);
        }
    }
    None
}

fn resolve_appserver_codex(diagnostics: &mut Vec<String>) -> Option<PathBuf> {
    let home = codex_home(diagnostics)?;
    let candidates = [
        home.join("plugins").join(".plugin-appserver").join("codex.exe"),
        home.join(".sandbox-bin").join("codex.exe"),
    ];
    for candidate in candidates {
        if let Some(file) = executable_file(&candidate, Some(diagnostics), "Codex") {
            return Some(file);
        }
    }
    None
}

fn expand_glob(base: &Path, pattern: &str) -> Vec<PathBuf> {
    let mut current = vec![base.to_path_buf()];
    for segment in pattern.split('/') {
        let mut next = Vec::new();
        for root in &current {
            if let Some((prefix, suffix)) = segment.split_once('*') {
                let Ok(entries) = fs::read_dir(root) else {
                    continue;
                };
                for entry in entries.flatten() {
                    let name = entry.file_name();
                    let text = name.to_string_lossy();
                    if text.starts_with(prefix) && text.ends_with(suffix) {
                        next.push(entry.path());
                    }
                }
            } else {
                let candidate = root.join(segment);
                if candidate.exists() {
                    next.push(candidate);
                }
            }
        }
        current = next;
    }
    current
}

fn resolve_cli_codex(diagnostics: &mut Vec<String>) -> Option<PathBuf> {
    if !cfg!(windows) {
        let candidate = find_in_path("codex")?;
        return executable_file(&candidate, Some(diagnostics), "Codex");
    }
    let path = env::var_os("PATH")?;
    let patterns = [
        "@openai/codex/vendor/*-pc-windows-msvc/codex/codex.exe",
        "@openai/codex/node_modules/@openai/codex-win32-*/vendor/*-pc-windows-msvc/codex/codex.exe",
        "@openai/codex-win32-*/vendor/*-pc-windows-msvc/codex/codex.exe",
        "@openai/codex/bin/codex.exe",
    ];
    for directory in env::split_paths(&path) {
        for name in ["codex.exe", "codex.com"] {
            if let Some(file) = executable_file(&directory.join(name), None, "Codex") {
                return Some(file);
            }
        }
        for shim_name in ["codex.cmd", "codex.bat"] {
            let shim = directory.join(shim_name);
            if let Some(shim_file) = existing_file(&shim) {
                let parent = shim_file.parent().unwrap_or_else(|| Path::new("."));
                let mut npm_roots = vec![parent.join("node_modules")];
                if parent
                    .file_name()
                    .and_then(|value| value.to_str())
                    .map(|value| value.eq_ignore_ascii_case(".bin"))
                    .unwrap_or(false)
                    && parent
                        .parent()
                        .and_then(Path::file_name)
                        .and_then(|value| value.to_str())
                        .map(|value| value.eq_ignore_ascii_case("node_modules"))
                        .unwrap_or(false)
                {
                    if let Some(grandparent) = parent.parent() {
                        npm_roots.push(grandparent.to_path_buf());
                    }
                }
                for root in npm_roots {
                    for pattern in patterns {
                        for candidate in expand_glob(&root, pattern) {
                            if let Some(file) = executable_file(&candidate, None, "Codex") {
                                return Some(file);
                            }
                        }
                    }
                }
                diagnostics.push(format!(
                    "Found batch file on PATH; skipping it for safety: {}",
                    shim_file.display()
                ));
            }
        }
    }
    None
}

fn resolve_selected_runtime_binary(
    runtime: &str,
    custom_path: &str,
    diagnostics: &mut Vec<String>,
) -> Option<PathBuf> {
    match runtime {
        "desktop" => {
            let result = resolve_desktop_codex(diagnostics);
            if result.is_none() {
                diagnostics.push("未检测到 Codex 桌面端内核（WindowsApps\\OpenAI.Codex_*）。".to_string());
            }
            result
        }
        "appserver" => {
            let result = resolve_appserver_codex(diagnostics);
            if result.is_none() {
                diagnostics.push(
                    "未检测到 Codex AppServer 内核（~/.codex/plugins/.plugin-appserver/codex.exe）。"
                        .to_string(),
                );
            }
            result
        }
        "cli" => {
            let result = resolve_cli_codex(diagnostics);
            if result.is_none() {
                diagnostics.push(
                    "未在系统 PATH 中检测到独立的原生 codex CLI 可执行文件。".to_string(),
                );
            }
            result
        }
        "custom" => {
            let cleaned = custom_path.trim();
            if cleaned.is_empty() {
                diagnostics.push("未配置自定义 Codex 可执行文件路径。".to_string());
                return None;
            }
            let path = PathBuf::from(cleaned);
            if !path.is_absolute() {
                diagnostics.push("自定义 Codex 路径必须填写完整绝对路径。".to_string());
                return None;
            }
            if is_batch_file(&path) {
                diagnostics.push("自定义 Codex 路径不能指向 .cmd 或 .bat 批处理文件。".to_string());
                return None;
            }
            let result = executable_file(&path, Some(diagnostics), "Codex");
            if result.is_none() {
                diagnostics.push(format!("自定义 Codex 路径不存在或不可执行：{}", cleaned));
            }
            result
        }
        _ => None,
    }
}

fn resolve_codex(
    diagnostics: &mut Vec<String>,
    runtime: &str,
    custom_path: &str,
) -> Option<PathBuf> {
    if let Ok(override_path) = env::var("CODEX_BIN") {
        let path = PathBuf::from(override_path);
        if is_batch_file(&path) {
            diagnostics.push(
                "CODEX_BIN cannot point to a .cmd or .bat file; ignoring the override.".to_string(),
            );
        } else if let Some(candidate) = executable_file(&path, Some(diagnostics), "CODEX_BIN") {
            return Some(candidate);
        }
    }
    if runtime != "auto" && CODEX_RUNTIMES.contains(&runtime) {
        return resolve_selected_runtime_binary(runtime, custom_path, diagnostics);
    }
    if let Some(candidate) = resolve_desktop_codex(diagnostics) {
        return Some(candidate);
    }
    if let Some(candidate) = resolve_appserver_codex(diagnostics) {
        return Some(candidate);
    }
    resolve_cli_codex(diagnostics)
}

fn detect_codex_runtimes(
    diagnostics: &mut Vec<String>,
    runtime: &str,
    custom_path: &str,
) -> Value {
    let desktop = resolve_desktop_codex(diagnostics);
    let appserver = resolve_appserver_codex(diagnostics);
    let cli = resolve_cli_codex(diagnostics);
    let active = if env::var_os("CODEX_BIN").is_none() {
        match runtime {
            "auto" => desktop
                .clone()
                .or_else(|| appserver.clone())
                .or_else(|| cli.clone()),
            "desktop" => desktop
                .clone()
                .or_else(|| resolve_selected_runtime_binary(runtime, custom_path, diagnostics)),
            "appserver" => appserver
                .clone()
                .or_else(|| resolve_selected_runtime_binary(runtime, custom_path, diagnostics)),
            "cli" => cli
                .clone()
                .or_else(|| resolve_selected_runtime_binary(runtime, custom_path, diagnostics)),
            _ => resolve_codex(diagnostics, runtime, custom_path),
        }
    } else {
        resolve_codex(diagnostics, runtime, custom_path)
    };
    let mut seen = HashSet::new();
    diagnostics.retain(|item| seen.insert(item.clone()));
    json!({
        "desktop": desktop.as_ref().map(|path| path.to_string_lossy().to_string()),
        "appserver": appserver.as_ref().map(|path| path.to_string_lossy().to_string()),
        "cli": cli.as_ref().map(|path| path.to_string_lossy().to_string()),
        "custom": if custom_path.is_empty() { None } else { Some(custom_path.to_string()) },
        "active": active.as_ref().map(|path| path.to_string_lossy().to_string()),
    })
}

fn check_omp_candidate(path: &Path, diagnostics: &mut Vec<String>) -> Option<PathBuf> {
    if is_batch_file(path) {
        diagnostics.push(format!(
            "OMP 路径不能指向 .cmd 或 .bat 批处理文件：{}",
            path.display()
        ));
        return None;
    }
    executable_file(path, Some(diagnostics), "OMP")
}

fn resolve_omp(diagnostics: &mut Vec<String>, custom_path: &str) -> (Option<PathBuf>, Option<String>) {
    if !custom_path.is_empty() {
        if let Some(binary) = check_omp_candidate(Path::new(custom_path), diagnostics) {
            return (Some(binary), Some("custom".to_string()));
        }
        diagnostics.push(format!("omp_custom_path 不存在或不可执行：{}", custom_path));
    }
    if let Some(path) = find_in_path("omp") {
        if let Some(binary) = check_omp_candidate(&path, diagnostics) {
            return (Some(binary), Some("path".to_string()));
        }
    }
    if let Ok(local) = env::var("LOCALAPPDATA") {
        let candidate = PathBuf::from(local).join("omp").join("omp.exe");
        if let Some(binary) = check_omp_candidate(&candidate, diagnostics) {
            return (Some(binary), Some("localappdata".to_string()));
        }
    }
    (None, None)
}

fn executable_command(binary: &Path, arguments: &[String]) -> Vec<String> {
    let mut command = Vec::new();
    if binary
        .extension()
        .and_then(|ext| ext.to_str())
        .map(|ext| ext.eq_ignore_ascii_case("py"))
        .unwrap_or(false)
    {
        command.push(env::var("PYTHON").unwrap_or_else(|_| "python".to_string()));
    }
    command.push(binary.to_string_lossy().to_string());
    command.extend(arguments.iter().cloned());
    command
}

fn version_probe(binary: &Path, kind: &str) -> VersionResult {
    let Some((resolved, modified, size)) = file_key(binary) else {
        return VersionResult {
            version: None,
            error: None,
            diagnostics: Vec::new(),
        };
    };
    let cache_key = (
        resolved.clone(),
        modified,
        size,
        format!("{}:--version", kind),
    );
    if let Ok(guard) = CACHE.lock() {
        if let Some(state) = guard.as_ref() {
            if let Some(result) = state.versions.get(&cache_key) {
                return result.clone();
            }
        }
    }
    let command = executable_command(&resolved, &["--version".to_string()]);
    let result = match Command::new(&command[0])
        .args(&command[1..])
        .stdin(Stdio::null())
        .output()
    {
        Ok(output) if output.status.success() => VersionResult {
            version: Some(String::from_utf8_lossy(&output.stdout).trim().to_string()),
            error: None,
            diagnostics: Vec::new(),
        },
        Ok(output) => {
            let message = String::from_utf8_lossy(&output.stderr).trim().to_string();
            VersionResult {
                version: None,
                error: Some(if message.is_empty() {
                    format!(
                        "{} version check failed (exit {}).",
                        kind,
                        output.status.code().unwrap_or(1)
                    )
                } else {
                    message
                }),
                diagnostics: Vec::new(),
            }
        }
        Err(err) => VersionResult {
            version: None,
            error: Some(err.to_string()),
            diagnostics: vec![format!("无法启动 {} 进行本地版本检查。", kind)],
        },
    };
    if let Ok(mut guard) = CACHE.lock() {
        let state = guard.get_or_insert_with(CacheState::default);
        state.versions.insert(cache_key, result.clone());
    }
    result
}

fn detect_omp_runtime(
    diagnostics: &mut Vec<String>,
    custom_path: &str,
    probe_version: bool,
) -> Value {
    let (binary, source) = resolve_omp(diagnostics, custom_path);
    let available = binary.is_some();
    let path = binary
        .as_ref()
        .map(|binary| binary.to_string_lossy().to_string());
    let mut version = None;
    if probe_version {
        if let Some(binary) = binary {
            let probe = version_probe(&binary, "OMP");
            diagnostics.extend(probe.diagnostics);
            if probe.error.is_some() {
                diagnostics.push("OMP 本地版本检查失败。".to_string());
            }
            version = probe.version;
        }
    }
    json!({
        "available": available,
        "path": path,
        "version": version,
        "source": source,
    })
}

fn read_local_models(codex_home: Option<&Path>, warnings: &mut Vec<String>) -> Vec<String> {
    let Some(home) = codex_home else {
        return Vec::new();
    };
    let path = home.join("magpie-models.json");
    let Some((resolved, modified, size)) = file_key(&path) else {
        if !path.exists() {
            warnings.push("未找到本地模型清单 magpie-models.json。".to_string());
        } else {
            warnings.push(
                "本地模型清单 magpie-models.json 无法读取或格式不合法：不是普通文件。".to_string(),
            );
        }
        return Vec::new();
    };
    if let Ok(guard) = CACHE.lock() {
        if let Some(state) = guard.as_ref() {
            if let Some((cached_path, cached_mtime, cached_size, models, cached_warnings)) =
                &state.local_models
            {
                if cached_path == &resolved && *cached_mtime == modified && *cached_size == size {
                    warnings.extend(cached_warnings.iter().cloned());
                    return models.clone();
                }
            }
        }
    }
    let mut result = Vec::new();
    let mut new_warnings = Vec::new();
    match fs::read_to_string(&resolved)
        .ok()
        .and_then(|text| serde_json::from_str::<Value>(&text).ok())
    {
        Some(document) => {
            let entries = document.get("models").cloned().unwrap_or_else(|| document.clone());
            match entries.as_array() {
                Some(array) => {
                    let mut seen = HashSet::new();
                    for entry in array {
                        let Some(object) = entry.as_object() else {
                            continue;
                        };
                        for key in ["slug", "id"] {
                            if let Some(value) = object.get(key).and_then(Value::as_str) {
                                let trimmed = value.trim();
                                if !trimmed.is_empty() && seen.insert(trimmed.to_string()) {
                                    result.push(trimmed.to_string());
                                }
                            }
                        }
                    }
                }
                None => new_warnings.push(
                    "本地模型清单 magpie-models.json 无法读取或格式不合法：本地清单缺少模型数组。"
                        .to_string(),
                ),
            }
        }
        None => new_warnings.push(
            "本地模型清单 magpie-models.json 无法读取或格式不合法：解析失败。".to_string(),
        ),
    }
    warnings.extend(new_warnings.iter().cloned());
    if let Ok(mut guard) = CACHE.lock() {
        let state = guard.get_or_insert_with(CacheState::default);
        state.local_models = Some((resolved, modified, size, result.clone(), new_warnings));
    }
    result
}

fn omp_models_path() -> Option<PathBuf> {
    if let Ok(agent_dir) = env::var("OMP_AGENT_DIR") {
        if !agent_dir.trim().is_empty() {
            return Some(expand_tilde(agent_dir.trim()).join("models.yml"));
        }
    }
    if let Ok(omp_home) = env::var("OMP_HOME") {
        if !omp_home.trim().is_empty() {
            return Some(
                expand_tilde(omp_home.trim())
                    .join("agent")
                    .join("models.yml"),
            );
        }
    }
    home_dir().map(|home| home.join(".omp").join("agent").join("models.yml"))
}

fn unquote_yaml(value: &str) -> String {
    let without_comment = Regex::new(r"[ \t]+#.*$")
        .map(|regex| regex.replace(value, "").to_string())
        .unwrap_or_else(|_| value.to_string());
    let trimmed = without_comment.trim();
    if trimmed.len() >= 2 && trimmed.starts_with('\'') && trimmed.ends_with('\'') {
        trimmed[1..trimmed.len() - 1].replace("''", "'")
    } else if trimmed.len() >= 2 && trimmed.starts_with('"') && trimmed.ends_with('"') {
        serde_json::from_str::<String>(trimmed).unwrap_or_else(|_| trimmed[1..trimmed.len() - 1].to_string())
    } else {
        trimmed.to_string()
    }
}

fn parse_omp_models_yaml(text: &str) -> Result<Vec<String>, String> {
    let mut result = Vec::new();
    let mut seen = HashSet::new();
    let mut in_providers = false;
    let mut provider_indent: Option<usize> = None;
    let mut in_provider = false;
    let mut settings_indent: Option<usize> = None;
    let mut in_models = false;
    let mut models_indent: Option<usize> = None;
    let mut item_indent: Option<usize> = None;
    for raw_line in text.lines() {
        let line = raw_line.trim_end_matches(['\r', '\n', ' ', '\t']);
        let trimmed = line.trim_start();
        if trimmed.is_empty() || trimmed.starts_with('#') {
            continue;
        }
        if trimmed.starts_with('\t') {
            return Err("Invalid indentation".to_string());
        }
        let indent = line.len() - trimmed.len();
        if indent == 0 {
            if trimmed == "---" || trimmed.starts_with("--- ") {
                continue;
            }
            in_providers = trimmed.starts_with("providers:");
            provider_indent = None;
            in_provider = false;
            settings_indent = None;
            in_models = false;
            models_indent = None;
            item_indent = None;
            continue;
        }
        if !in_providers {
            continue;
        }
        if provider_indent.is_none() {
            provider_indent = Some(indent);
        }
        if !in_provider || Some(indent) <= provider_indent {
            if Some(indent) == provider_indent && !trimmed.starts_with('-') {
                if !trimmed.contains(':') {
                    return Err("Expected a mapping".to_string());
                }
                in_provider = true;
                settings_indent = None;
                in_models = false;
                models_indent = None;
                item_indent = None;
                if trimmed.starts_with("models:") {
                    settings_indent = Some(indent);
                    in_models = true;
                    models_indent = Some(indent + 2);
                }
            }
            continue;
        }
        if settings_indent.is_none() {
            if trimmed.starts_with('-') {
                return Err("Expected provider settings".to_string());
            }
            settings_indent = Some(indent);
        }
        if !in_models && Some(indent) == settings_indent && !trimmed.starts_with('-') {
            if trimmed.starts_with("models:") {
                in_models = true;
                models_indent = Some(indent + 2);
                item_indent = None;
            }
            continue;
        }
        if in_models {
            if item_indent.is_none() && trimmed.starts_with('-') {
                item_indent = Some(indent);
                models_indent = Some(indent);
            }
            if indent >= models_indent.unwrap_or(indent) {
                let remainder = if trimmed.starts_with('-') {
                    trimmed[1..].trim_start()
                } else {
                    trimmed
                };
                if let Some(value) = remainder.strip_prefix("id:") {
                    let model = unquote_yaml(value);
                    if !model.is_empty()
                        && !model.starts_with(['[', '{', '!', '&', '*', '|', '>'])
                        && seen.insert(model.clone())
                    {
                        result.push(model);
                    }
                }
            }
        }
    }
    Ok(result)
}

fn read_omp_models(warnings: &mut Vec<String>) -> Vec<String> {
    let Some(path) = omp_models_path() else {
        return Vec::new();
    };
    let Some((resolved, modified, size)) = file_key(&path) else {
        return Vec::new();
    };
    if let Ok(guard) = CACHE.lock() {
        if let Some(state) = guard.as_ref() {
            if let Some((cached_path, cached_mtime, cached_size, models, cached_warnings)) =
                &state.omp_models
            {
                if cached_path == &resolved && *cached_mtime == modified && *cached_size == size {
                    warnings.extend(cached_warnings.iter().cloned());
                    return models.clone();
                }
            }
        }
    }
    let mut result = Vec::new();
    let mut new_warnings = Vec::new();
    match fs::read_to_string(&resolved)
        .map_err(|err| err.to_string())
        .and_then(|text| parse_omp_models_yaml(text.trim_start_matches('\u{feff}')))
    {
        Ok(models) => result = models,
        Err(_) => new_warnings.push("OMP 本地模型清单 models.yml 无法读取或格式不合法。".to_string()),
    }
    warnings.extend(new_warnings.iter().cloned());
    if let Ok(mut guard) = CACHE.lock() {
        let state = guard.get_or_insert_with(CacheState::default);
        state.omp_models = Some((resolved, modified, size, result.clone(), new_warnings));
    }
    result
}

fn panel_resource() -> Value {
    json!({
        "uri": PANEL_URI,
        "mimeType": "text/html;profile=mcp-app",
        "_meta": {"ui": {"prefersBorder": false}},
        "name": PANEL_TITLE,
        "description": PANEL_DESCRIPTION,
    })
}

fn stage_schema() -> Value {
    json!({
        "type": "object",
        "properties": {
            "executor": {
                "type": "string",
                "enum": ["agy", "codex", "omp"],
                "description": "选择当前环节的执行方。"
            },
            "model": {
                "type": "string",
                "minLength": 1,
                "description": "指定模型标识。"
            },
            "reasoning_effort": {
                "type": "string",
                "enum": REASONING_EFFORTS,
                "description": "指定模型的推理强度。"
            },
            "enable_web_search": {
                "type": "boolean",
                "description": "是否启用实时网页搜索。"
            },
            "timeout_sec": {
                "type": "integer",
                "minimum": 1,
                "maximum": 3600,
                "description": "执行超时秒数，取值为一至三千六百。"
            }
        },
        "required": ["executor", "model", "reasoning_effort", "enable_web_search", "timeout_sec"],
        "additionalProperties": false
    })
}

fn execution_schema(brief: &str, brief_description: &str, restricted_sandbox: &str) -> Value {
    let mut properties = Map::new();
    properties.insert(
        "workdir".to_string(),
        json!({"type": "string", "minLength": 1, "description": "已存在的工作目录路径。"}),
    );
    properties.insert(
        brief.to_string(),
        json!({"type": "string", "minLength": 1, "description": brief_description}),
    );
    properties.insert(
        "sandbox".to_string(),
        json!({
            "type": "string",
            "enum": [restricted_sandbox, "danger-full-access"],
            "default": if cfg!(windows) { "danger-full-access" } else { restricted_sandbox },
            "description": "选择受限的沙箱模式或不受沙箱限制的模式。"
        }),
    );
    properties.insert(
        "model".to_string(),
        json!({"type": "string", "minLength": 1, "description": "指定模型标识。未指定时使用环节配置。"}),
    );
    properties.insert(
        "reasoning_effort".to_string(),
        json!({"type": "string", "enum": REASONING_EFFORTS, "description": "指定模型的推理强度。未指定时使用环节配置。"}),
    );
    properties.insert(
        "enable_web_search".to_string(),
        json!({"type": "boolean", "description": "是否启用实时网页搜索。未指定时使用环节配置。"}),
    );
    properties.insert(
        "timeout_sec".to_string(),
        json!({"type": "integer", "minimum": 1, "maximum": 3600, "description": "执行超时秒数，取值为一至三千六百。未指定时使用环节配置。"}),
    );
    json!({
        "type": "object",
        "properties": properties,
        "required": ["workdir", brief],
        "additionalProperties": false
    })
}

fn tools() -> Vec<Value> {
    let empty_schema = json!({"type": "object", "properties": {}, "additionalProperties": false});
    let stage_schema = stage_schema();
    let mut save_properties = Map::new();
    save_properties.insert(
        "stages".to_string(),
        json!({
            "type": "object",
            "description": "规划、实现和审验三个环节的完整配置。",
            "properties": {
                "plan": stage_schema,
                "implement": stage_schema,
                "review": stage_schema
            },
            "required": ["plan", "implement", "review"],
            "additionalProperties": false
        }),
    );
    save_properties.insert(
        "custom_models".to_string(),
        json!({"type": "array", "items": {"type": "string"}, "description": "可选的自定义模型标识清单。"}),
    );
    save_properties.insert(
        "codex_runtime".to_string(),
        json!({
            "type": "string",
            "enum": CODEX_RUNTIMES,
            "description": "可选：指定 Codex 执行端（auto 自动、desktop 桌面端内核、appserver 插件内核、cli 系统 PATH、custom 自定义路径）。"
        }),
    );
    save_properties.insert(
        "codex_custom_path".to_string(),
        json!({"type": "string", "description": "可选：当 codex_runtime 为 custom 时指定的 codex.exe 完整路径。"}),
    );
    save_properties.insert(
        "sync_codex_config".to_string(),
        json!({"type": "boolean", "description": "可选：保存时是否同步更新 ~/.codex/config.toml 的默认 model、review_model 与推理强度。"}),
    );
    save_properties.insert(
        "implement_model_tier".to_string(),
        json!({
            "type": "string",
            "enum": MODEL_TIERS,
            "description": "写码模型强弱档位（auto 自动识别、strong 强模型标准任务书、weak 弱模型保姆级详尽任务书）。"
        }),
    );
    save_properties.insert(
        "omp_custom_path".to_string(),
        json!({"type": "string", "description": "指定 OMP 可执行文件路径，留空时自动探测。"}),
    );
    save_properties.insert(
        "handoff".to_string(),
        json!({
            "type": "object",
            "description": "低额度交接设置，省略的字段继承已有配置。",
            "properties": {
                "enabled": {"type": "boolean", "description": "是否启用低额度交接。"},
                "threshold_percent": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 50,
                    "description": "触发低额度交接的剩余额度百分比。"
                },
                "model": {"type": "string", "description": "指定交接模型标识，留空时按交接配置回退。"},
                "thinking": {"type": "string", "enum": REASONING_EFFORTS, "description": "指定模型的推理强度。"},
                "timeout_sec": {"type": "integer", "minimum": 1, "maximum": 3600, "description": "执行超时秒数，取值为一至三千六百。"}
            },
            "additionalProperties": false
        }),
    );
    let mut implement_schema = execution_schema(
        "task_brief",
        "说明要实现的任务、约束和验收要求。",
        "workspace-write",
    );
    if let Some(properties) = implement_schema
        .get_mut("properties")
        .and_then(Value::as_object_mut)
    {
        properties.insert(
            "files_owned".to_string(),
            json!({
                "type": "array",
                "items": {"type": "string", "minLength": 1},
                "description": "允许修改的工作目录相对路径；指定目录时，也允许修改其下的文件和子目录。"
            }),
        );
    }
    let mut properties_value = Map::new();
    for (key, value) in [
        (
            "codex_health",
            json!({
                "name": "codex_health",
                "description": "检查本地执行程序及版本、配置文件、网关端口和当前模型是否列在本地清单中。",
                "inputSchema": empty_schema
            }),
        ),
        (
            "codex_open_routing_panel",
            json!({
                "name": "codex_open_routing_panel",
                "title": PANEL_TITLE,
                "description": "打开模型调度面板，可视化切换规划、写代码与冷启动审验的执行方与模型（严格零探针）。",
                "inputSchema": empty_schema,
                "_meta": {
                    "ui": {"resourceUri": PANEL_URI},
                    "com.google.antigravity/ui": {"entrypoints": [
                        {"type": "aux_pane", "title": PANEL_TITLE},
                        {"type": "global", "title": PANEL_TITLE}
                    ]}
                }
            }),
        ),
        (
            "codex_get_routing",
            json!({
                "name": "codex_get_routing",
                "description": "静默读取当前环节配置和本地模型清单，不打开面板。",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "compact": {
                            "type": "boolean",
                            "description": "为 true 时仅在文本内容返回精简路由摘要以节省上下文 Token。"
                        }
                    },
                    "additionalProperties": false
                }
            }),
        ),
        (
            "codex_save_routing",
            json!({
                "name": "codex_save_routing",
                "description": "保存三个完整环节的调度配置和可选的自定义模型清单。",
                "inputSchema": {
                    "type": "object",
                    "properties": save_properties,
                    "required": ["stages"],
                    "additionalProperties": false
                },
                "_meta": {"ui": {"visibility": ["app", "model"]}}
            }),
        ),
        (
            "codex_plan",
            json!({
                "name": "codex_plan",
                "description": "按环节配置执行只读规划，并检查工作区是否有改动。",
                "inputSchema": execution_schema(
                    "plan_brief",
                    "说明要规划的任务和约束。",
                    "read-only"
                )
            }),
        ),
        (
            "codex_implement",
            json!({
                "name": "codex_implement",
                "description": "按环节配置实现任务，并根据指定的文件范围报告越界改动。",
                "inputSchema": implement_schema
            }),
        ),
        (
            "codex_review",
            json!({
                "name": "codex_review",
                "description": "按环节配置进行无历史上下文的只读独立审验，并报告工作区文件改动。",
                "inputSchema": execution_schema(
                    "review_brief",
                    "说明要独立审验的范围和验证要求。",
                    "read-only"
                )
            }),
        ),
        (
            "codex_handoff_to_omp",
            json!({
                "name": "codex_handoff_to_omp",
                "description": "写入 OMP 交接包并返回可复制的接管命令，或显式请求立即执行。",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "workdir": {"type": "string", "minLength": 1, "description": "已存在的工作目录路径。"},
                        "task_goal": {"type": "string", "minLength": 1, "description": "说明任务目标。"},
                        "completed_summary": {"type": "string", "minLength": 1, "description": "总结已完成的工作。"},
                        "remaining_tasks": {
                            "type": "array",
                            "minItems": 1,
                            "items": {"type": "string", "minLength": 1},
                            "description": "列出需要接续的任务。"
                        },
                        "key_files": {
                            "type": "array",
                            "items": {"type": "string"},
                            "description": "列出接管时需要查看的关键文件。"
                        },
                        "constraints": {"type": "string", "description": "说明接管时需要遵守的约束。"},
                        "handoff_file": {
                            "type": "string",
                            "minLength": 1,
                            "default": HANDOFF_FILE,
                            "description": "交接包在工作目录内的相对路径。"
                        },
                        "overwrite": {"type": "boolean", "default": false, "description": "允许原子替换已有交接包。"},
                        "execute_now": {"type": "boolean", "default": false, "description": "写入交接包后立即启动 OMP。"},
                        "model": {"type": "string", "description": "指定交接模型标识，留空时按交接配置回退。"},
                        "thinking": {"type": "string", "enum": REASONING_EFFORTS, "description": "指定模型的推理强度。"},
                        "timeout_sec": {"type": "integer", "minimum": 1, "maximum": 3600, "description": "执行超时秒数，取值为一至三千六百。"}
                    },
                    "required": ["workdir", "task_goal", "completed_summary", "remaining_tasks"],
                    "additionalProperties": false
                }
            }),
        ),
    ] {
        properties_value.insert(key.to_string(), value);
    }
    vec![
        properties_value.remove("codex_health").expect("present"),
        properties_value
            .remove("codex_open_routing_panel")
            .expect("present"),
        properties_value
            .remove("codex_get_routing")
            .expect("present"),
        properties_value
            .remove("codex_save_routing")
            .expect("present"),
        properties_value.remove("codex_plan").expect("present"),
        properties_value
            .remove("codex_implement")
            .expect("present"),
        properties_value.remove("codex_review").expect("present"),
        properties_value
            .remove("codex_handoff_to_omp")
            .expect("present"),
    ]
}

fn compact_json(value: &Value) -> String {
    serde_json::to_string(value).unwrap_or_else(|_| "null".to_string())
}

fn tool_result(payload: Value, is_error: bool) -> Value {
    json!({
        "content": [{"type": "text", "text": compact_json(&payload)}],
        "structuredContent": payload,
        "isError": is_error,
    })
}

fn compact_routing_text(payload: &Value) -> String {
    let stages = payload
        .get("routing")
        .and_then(|value| value.get("stages"))
        .and_then(Value::as_object)
        .map(|stages| {
            let mut result = Map::new();
            for key in ["plan", "implement", "review"] {
                let value = stages.get(key);
                let executor = value
                    .and_then(|stage| stage.get("executor"))
                    .and_then(Value::as_str)
                    .unwrap_or("");
                let model = value
                    .and_then(|stage| stage.get("model"))
                    .and_then(Value::as_str)
                    .unwrap_or("");
                let stage_text = if executor == "agy" {
                    "agy".to_string()
                } else {
                    format!("{}:{}", executor, model)
                };
                result.insert(
                    key.to_string(),
                    Value::String(stage_text),
                );
            }
            Value::Object(result)
        })
        .unwrap_or(Value::Null);
    let implement_tier = payload
        .get("implement_tier_info")
        .and_then(|value| value.get("effective"))
        .cloned()
        .unwrap_or(Value::Null);
    let handoff = payload
        .get("routing")
        .and_then(|value| value.get("handoff"))
        .map(|value| {
            json!({
                "enabled": value.get("enabled").cloned().unwrap_or(Value::Bool(false)),
                "threshold_percent": value.get("threshold_percent").cloned().unwrap_or_else(|| json!(3)),
            })
        })
        .unwrap_or(Value::Null);
    let warnings = payload
        .get("warnings")
        .and_then(Value::as_array)
        .map(|items| {
            Value::Array(
                items
                    .iter()
                    .filter(|item| {
                        item.as_str()
                            .map(|warning| warning.contains("routing.json"))
                            .unwrap_or(false)
                    })
                    .cloned()
                    .collect(),
            )
        })
        .unwrap_or_else(|| json!([]));
    compact_json(&json!({
        "stages": stages,
        "implement_tier": implement_tier,
        "handoff": handoff,
        "warnings": warnings,
    }))
}

fn read_panel() -> Result<Value, String> {
    let candidates: Vec<PathBuf> = if let Ok(override_path) = env::var("CODEX_DISPATCH_UI_HTML") {
        vec![PathBuf::from(override_path)]
    } else {
        let exe_dir = env::current_exe()
            .ok()
            .and_then(|path| path.parent().map(Path::to_path_buf))
            .unwrap_or_else(|| env::current_dir().unwrap_or_else(|_| PathBuf::from(".")));
        let cwd = env::current_dir().unwrap_or_else(|_| PathBuf::from("."));
        let mut candidates: Vec<PathBuf> = exe_dir
            .ancestors()
            .take(5)
            .map(|ancestor| ancestor.join("server").join("ui").join("routing_panel.html"))
            .collect();
        candidates.push(cwd.join("server").join("ui").join("routing_panel.html"));
        candidates
    };
    let mut error = "未找到模型调度面板文件。".to_string();
    for path in candidates {
        let metadata = match fs::metadata(&path) {
            Ok(metadata) => metadata,
            Err(err) => {
                if err.kind() != io::ErrorKind::NotFound {
                    error = err.to_string();
                }
                continue;
            }
        };
        if !metadata.is_file() {
            error = "模型调度面板资源不是普通文件。".to_string();
            continue;
        }
        if metadata.len() == 0 || metadata.len() as usize >= PANEL_SIZE_LIMIT {
            error = "模型调度面板文件为空或达到大小上限。".to_string();
            continue;
        }
        match fs::read_to_string(&path) {
            Ok(text) => {
                return Ok(json!({
                    "contents": [{
                        "uri": PANEL_URI,
                        "mimeType": "text/html;profile=mcp-app",
                        "_meta": {"ui": {"prefersBorder": false}},
                        "text": text
                    }]
                }));
            }
            Err(err) => error = err.to_string(),
        }
    }
    Err(error)
}

fn rpc_error(code: i64, message: &str, id: Value) -> Value {
    json!({"jsonrpc": "2.0", "id": id, "error": {"code": code, "message": message}})
}

fn valid_id(id: &Value) -> bool {
    match id {
        Value::String(_) => true,
        Value::Number(number) => number.is_i64() || number.is_u64(),
        _ => false,
    }
}

fn parse_tool_name(name: &str) -> bool {
    [
        "codex_health",
        "codex_open_routing_panel",
        "codex_get_routing",
        "codex_save_routing",
        "codex_plan",
        "codex_implement",
        "codex_review",
        "codex_handoff_to_omp",
    ]
    .contains(&name)
}

fn handle_request(message: &Value, cli_data_dir: Option<&str>) -> Value {
    let Some(object) = message.as_object() else {
        return rpc_error(-32600, "Invalid Request", Value::Null);
    };
    let has_id = object.contains_key("id");
    let id = object.get("id").cloned().unwrap_or(Value::Null);
    if has_id && !valid_id(&id) {
        return rpc_error(-32600, "Invalid Request", Value::Null);
    }
    let method = object.get("method").and_then(Value::as_str).unwrap_or("");
    if object.get("jsonrpc").and_then(Value::as_str) != Some("2.0") || method.is_empty() {
        return rpc_error(
            -32600,
            "Invalid Request",
            if has_id { id } else { Value::Null },
        );
    }
    if !has_id {
        let known = [
            "initialize",
            "ping",
            "tools/list",
            "tools/call",
            "resources/list",
            "resources/read",
        ];
        if known.contains(&method) {
            return Value::Null;
        }
    }
    dispatch_request(method, object.get("params"), id, has_id, cli_data_dir)
}

fn dispatch_request(
    method: &str,
    params: Option<&Value>,
    id: Value,
    has_id: bool,
    cli_data_dir: Option<&str>,
) -> Value {
    let known = [
        "initialize",
        "ping",
        "tools/list",
        "tools/call",
        "resources/list",
        "resources/read",
    ];
    if !known.contains(&method) {
        return if has_id {
            rpc_error(-32601, "Method not found", id)
        } else {
            Value::Null
        };
    }
    let default_params = Value::Object(Map::new());
    let params = params.unwrap_or(&default_params);
    let Some(params_object) = params.as_object() else {
        return rpc_error(-32602, "Invalid params", id);
    };
    let result = match method {
        "initialize" => {
            let version = params_object.get("protocolVersion").and_then(Value::as_str);
            let capabilities = params_object.get("capabilities").and_then(Value::as_object);
            let client_info = params_object.get("clientInfo").and_then(Value::as_object);
            let valid = version.map(|value| !value.is_empty()).unwrap_or(false)
                && capabilities.is_some()
                && client_info
                    .and_then(|info| {
                        let name = info.get("name").and_then(Value::as_str)?;
                        let version = info.get("version").and_then(Value::as_str)?;
                        Some(!name.is_empty() && !version.is_empty())
                    })
                    .unwrap_or(false);
            if !valid {
                return rpc_error(-32602, "Invalid initialize params", id);
            }
            let negotiated = version
                .filter(|value| PROTOCOL_VERSIONS.contains(value))
                .unwrap_or(PROTOCOL_VERSIONS[0]);
            json!({
                "protocolVersion": negotiated,
                "capabilities": {
                    "tools": {"listChanged": false},
                    "resources": {"subscribe": false, "listChanged": false}
                },
                "serverInfo": {"name": "codex-tri-model-dispatch", "version": "4.0.0"}
            })
        }
        "ping" => json!({}),
        "tools/list" | "resources/list" => {
            if let Some(cursor) = params_object.get("cursor") {
                if !cursor.is_string() {
                    return rpc_error(-32602, &format!("Invalid {} cursor", method), id);
                }
            }
            if method == "tools/list" {
                json!({"tools": tools()})
            } else {
                json!({"resources": [panel_resource()]})
            }
        }
        "resources/read" => {
            if params_object.get("uri").and_then(Value::as_str) != Some(PANEL_URI) {
                return rpc_error(-32602, "无效的模型调度面板资源地址。", id);
            }
            match read_panel() {
                Ok(result) => result,
                Err(error) => {
                    return rpc_error(-32603, &format!("无法读取模型调度面板：{}", error), id)
                }
            }
        }
        "tools/call" => {
            let Some(name) = params_object.get("name").and_then(Value::as_str) else {
                return rpc_error(-32602, "Invalid tool name or arguments", id);
            };
            if !parse_tool_name(name) {
                return rpc_error(-32602, "Invalid tool name or arguments", id);
            }
            let arguments = params_object
                .get("arguments")
                .cloned()
                .unwrap_or_else(|| Value::Object(Map::new()));
            let Some(arguments_object) = arguments.as_object() else {
                return rpc_error(-32602, "Invalid tool name or arguments", id);
            };
            let allowed: &[&str] = match name {
                "codex_get_routing" => &["compact"],
                "codex_save_routing" => &[
                    "stages",
                    "custom_models",
                    "codex_runtime",
                    "codex_custom_path",
                    "sync_codex_config",
                    "implement_model_tier",
                    "omp_custom_path",
                    "handoff",
                ],
                "codex_plan" => &[
                    "workdir",
                    "plan_brief",
                    "sandbox",
                    "model",
                    "reasoning_effort",
                    "enable_web_search",
                    "timeout_sec",
                ],
                "codex_implement" => &[
                    "workdir",
                    "task_brief",
                    "sandbox",
                    "model",
                    "reasoning_effort",
                    "enable_web_search",
                    "timeout_sec",
                    "files_owned",
                ],
                "codex_review" => &[
                    "workdir",
                    "review_brief",
                    "sandbox",
                    "model",
                    "reasoning_effort",
                    "enable_web_search",
                    "timeout_sec",
                ],
                "codex_handoff_to_omp" => &[
                    "workdir",
                    "task_goal",
                    "completed_summary",
                    "remaining_tasks",
                    "key_files",
                    "constraints",
                    "handoff_file",
                    "overwrite",
                    "execute_now",
                    "model",
                    "thinking",
                    "timeout_sec",
                ],
                _ => &[],
            };
            if arguments_object
                .keys()
                .any(|key| !allowed.contains(&key.as_str()))
            {
                return rpc_error(-32602, "Unknown tool arguments", id);
            }
            match name {
                "codex_health" => codex_health(cli_data_dir),
                "codex_get_routing" => routing_tool_get(&arguments, cli_data_dir),
                "codex_open_routing_panel" => {
                    routing_tool_get(&Value::Object(Map::new()), cli_data_dir)
                }
                "codex_save_routing" => routing_tool_save(&arguments, cli_data_dir),
                "codex_plan" => execute_tool("codex_plan", &arguments, cli_data_dir),
                "codex_implement" => execute_tool("codex_implement", &arguments, cli_data_dir),
                "codex_review" => execute_tool("codex_review", &arguments, cli_data_dir),
                "codex_handoff_to_omp" => handoff_tool(&arguments, cli_data_dir),
                _ => tool_result(json!({"error": "Invalid tool name or arguments"}), true),
            }
        }
        _ => return rpc_error(-32601, "Method not found", id),
    };
    if has_id {
        json!({"jsonrpc": "2.0", "id": id, "result": result})
    } else {
        Value::Null
    }
}

fn routing_tool_get(arguments: &Value, cli_data_dir: Option<&str>) -> Value {
    let mut warnings = Vec::new();
    let path = routing_path(cli_data_dir, &mut warnings);
    let routing = cached_routing(path.as_deref(), &mut warnings);
    let codex = codex_home(&mut warnings);
    let local_models = read_local_models(codex.as_deref(), &mut warnings);
    let codex_runtimes =
        detect_codex_runtimes(&mut warnings, &routing.codex_runtime, &routing.codex_custom_path);
    let compact = arguments.get("compact").and_then(Value::as_bool) == Some(true);
    let omp_runtime =
        detect_omp_runtime(&mut warnings, &routing.omp_custom_path, !compact);
    let omp_models = read_omp_models(&mut warnings);
    let payload = json!({
        "routing": routing.to_value(),
        "implement_tier_info": resolve_implement_tier(&routing),
        "local_models": local_models,
        "codex_runtimes": codex_runtimes,
        "omp_runtime": omp_runtime,
        "omp_models": omp_models,
        "synced_codex_config": false,
        "config_path": path.as_ref().map(|path| path.to_string_lossy().to_string()),
        "warnings": warnings,
    });
    if compact {
        let text = compact_routing_text(&payload);
        json!({
            "content": [{"type": "text", "text": text}],
            "structuredContent": payload,
            "isError": false,
        })
    } else {
        tool_result(payload, false)
    }
}

fn atomic_write(path: &Path, bytes: &[u8], prefix: &str) -> Result<(), String> {
    let parent = path.parent().unwrap_or_else(|| Path::new("."));
    fs::create_dir_all(parent).map_err(|err| err.to_string())?;
    let mut temporary = None;
    for attempt in 0..100u32 {
        let candidate = parent.join(format!("{}{}-{}.tmp", prefix, std::process::id(), attempt));
        match OpenOptions::new().write(true).create_new(true).open(&candidate) {
            Ok(mut file) => {
                if let Err(err) = file.write_all(bytes) {
                    let _ = fs::remove_file(&candidate);
                    return Err(err.to_string());
                }
                temporary = Some(candidate);
                break;
            }
            Err(err) if err.kind() == io::ErrorKind::AlreadyExists => continue,
            Err(err) => return Err(err.to_string()),
        }
    }
    let Some(temporary) = temporary else {
        return Err("无法创建临时文件。".to_string());
    };
    match fs::rename(&temporary, path) {
        Ok(()) => Ok(()),
        Err(err) => {
            let _ = fs::remove_file(&temporary);
            Err(err.to_string())
        }
    }
}

fn sync_codex_toml(home: Option<&Path>, routing: &Routing) -> Result<bool, String> {
    let Some(home) = home else {
        return Err("无法定位 ~/.codex/config.toml".to_string());
    };
    let path = home.join("config.toml");
    let original = fs::read_to_string(&path)
        .map_err(|err| format!("无法以 UTF-8 读取 {}：{}", path.display(), err))?;
    let original_value: toml::Value = toml::from_str(&original)
        .map_err(|err| format!("原文件 {} 的 TOML 格式不合法：{}", path.display(), err))?;
    let _ = crate::hook::validate_toml_config(&original)?;
    let implement = &routing.stages[1];
    let review = &routing.stages[2];
    let mut updates: Vec<(&str, String)> = Vec::new();
    if implement.executor == "codex" {
        updates.push(("model", implement.model.clone()));
        updates.push(("model_reasoning_effort", implement.reasoning_effort.clone()));
    }
    if review.executor == "codex" {
        updates.push(("review_model", review.model.clone()));
    }
    if updates.is_empty() {
        return Ok(false);
    }
    let newline = if original.contains("\r\n") { "\r\n" } else { "\n" };
    let mut lines: Vec<String> = original.split_inclusive('\n').map(str::to_string).collect();
    let header_index = lines
        .iter()
        .position(|line| line.trim_start().starts_with('['))
        .unwrap_or(lines.len());
    let mut seen = HashSet::new();
    for line in &mut lines[..header_index] {
        for (key, value) in &updates {
            let assignment = Regex::new(&format!(r#"^[ \t]*{}[ \t]*=[ \t]*"#, regex::escape(key)))
                .expect("valid");
            if let Some(found) = assignment.find(line) {
                let prefix_len = found.end();
                let suffix_start = line
                    .rfind(|ch: char| !matches!(ch, ' ' | '\t' | '\r' | '\n'))
                    .map(|index| index + 1)
                    .unwrap_or(prefix_len);
                let quoted = format!(
                    "\"{}\"",
                    value.replace('\\', "\\\\").replace('"', "\\\"")
                );
                *line = format!("{}{}{}", &line[..prefix_len], quoted, &line[suffix_start..]);
                seen.insert((*key).to_string());
                break;
            }
        }
    }
    let mut missing = Vec::new();
    for (key, value) in &updates {
        if !seen.contains(*key) {
            missing.push(format!(
                "{} = \"{}\"{}",
                key,
                value.replace('\\', "\\\\").replace('"', "\\\""),
                newline
            ));
        }
    }
    let mut new_content = missing.join("");
    for line in lines {
        new_content.push_str(&line);
    }
    let parsed_new: toml::Value = toml::from_str(&new_content).map_err(|err| {
        format!(
            "无法安全改写 {}，生成的 TOML 格式不合法：{}",
            path.display(),
            err
        )
    })?;
    for (key, value) in &updates {
        if parsed_new.get(*key).and_then(toml::Value::as_str) != Some(value.as_str()) {
            return Err(format!(
                "无法安全改写 {}，生成的顶层模型设置与预期不符",
                path.display()
            ));
        }
    }
    let expected_keys: HashSet<&str> = updates.iter().map(|(key, _)| *key).collect();
    let original_other: Vec<_> = original_value
        .as_table()
        .into_iter()
        .flat_map(|table| table.iter())
        .filter(|(key, _)| !expected_keys.contains(key.as_str()))
        .collect();
    let new_other: Vec<_> = parsed_new
        .as_table()
        .into_iter()
        .flat_map(|table| table.iter())
        .filter(|(key, _)| !expected_keys.contains(key.as_str()))
        .collect();
    if original_other != new_other {
        return Err(format!(
            "无法安全改写 {}，生成的 TOML 会更改其他设置",
            path.display()
        ));
    }
    if new_content != original {
        atomic_write(&path, new_content.as_bytes(), ".config-")?;
    }
    Ok(true)
}

fn routing_tool_save(arguments: &Value, cli_data_dir: Option<&str>) -> Value {
    let mut warnings = Vec::new();
    let Some(arguments_object) = arguments.as_object() else {
        return tool_result(json!({"error": "保存路由的参数必须是对象。"}), true);
    };
    let allowed = [
        "stages",
        "custom_models",
        "codex_runtime",
        "codex_custom_path",
        "sync_codex_config",
        "implement_model_tier",
        "omp_custom_path",
        "handoff",
    ];
    let mut unknown: Vec<&str> = arguments_object
        .keys()
        .filter(|key| !allowed.contains(&key.as_str()))
        .map(String::as_str)
        .collect();
    if !unknown.is_empty() {
        unknown.sort_unstable();
        return tool_result(
            json!({"error": format!("保存路由时收到未知字段：{}。", unknown.join(", "))}),
            true,
        );
    }
    let path = match routing_path(cli_data_dir, &mut warnings) {
        Some(path) => path,
        None => {
            return tool_result(
                json!({"error": "无法确定配置文件的保存位置。", "warnings": warnings}),
                true,
            )
        }
    };
    if path.exists() && file_key(&path).is_none() {
        return tool_result(
            json!({
                "error": "无法保存 routing.json，读取现有配置失败，无法继承未提交的字段：不是普通文件。",
                "warnings": warnings,
            }),
            true,
        );
    }
    let requires_existing = allowed
        .iter()
        .any(|key| *key != "stages" && !arguments_object.contains_key(*key))
        || arguments_object
            .get("handoff")
            .and_then(Value::as_object)
            .map(|handoff| handoff.len() < 5)
            .unwrap_or(false);
    let existing = if requires_existing {
        match load_existing_routing_for_save(&path, &mut warnings) {
            Ok(routing) => routing,
            Err(err) => {
                return tool_result(
                    json!({
                        "error": format!("无法保存 routing.json，读取现有配置失败，无法继承未提交的字段：{}", err),
                        "warnings": warnings,
                    }),
                    true,
                )
            }
        }
    } else {
        cached_routing(Some(&path), &mut warnings)
    };
    let requested_stages = match arguments_object.get("stages").and_then(Value::as_object) {
        Some(stages)
            if stages.len() == 3
                && ["plan", "implement", "review"]
                    .iter()
                    .all(|key| stages.contains_key(*key)) =>
        {
            stages
        }
        _ => {
            return tool_result(
                json!({
                    "error": "stages 必须包含且仅包含 plan、implement、review 三个完整环节。",
                    "warnings": warnings,
                }),
                true,
            )
        }
    };
    let mut routing = existing.clone();
    for stage_name in ["plan", "implement", "review"] {
        match parse_stage(stage_name, &requested_stages[stage_name]) {
            Ok(stage) => {
                if let Some(target) = routing.stage_mut(stage_name) {
                    *target = stage;
                }
            }
            Err(err) => return tool_result(json!({"error": err, "warnings": warnings}), true),
        }
    }
    if let Some(value) = arguments_object.get("custom_models") {
        match value.as_array() {
            Some(items) if items.iter().all(Value::is_string) => {
                routing.custom_models = dedupe_strings(
                    items
                        .iter()
                        .filter_map(Value::as_str)
                        .map(|item| item.trim().to_string())
                        .filter(|item| !item.is_empty()),
                );
            }
            _ => {
                return tool_result(
                    json!({"error": "custom_models 必须是字符串数组。", "warnings": warnings}),
                    true,
                )
            }
        }
    }
    if let Some(value) = arguments_object.get("codex_runtime") {
        match value.as_str().filter(|value| CODEX_RUNTIMES.contains(value)) {
            Some(value) => routing.codex_runtime = value.to_string(),
            None => {
                return tool_result(
                    json!({
                        "error": "codex_runtime 必须为 auto、desktop、appserver、cli、custom 之一。",
                        "warnings": warnings,
                    }),
                    true,
                )
            }
        }
    }
    if let Some(value) = arguments_object.get("codex_custom_path") {
        match value.as_str() {
            Some(value) => routing.codex_custom_path = value.trim().to_string(),
            None => {
                return tool_result(
                    json!({"error": "codex_custom_path 必须是字符串。", "warnings": warnings}),
                    true,
                )
            }
        }
    }
    if let Some(value) = arguments_object.get("sync_codex_config") {
        match value.as_bool() {
            Some(value) => routing.sync_codex_config = value,
            None => {
                return tool_result(
                    json!({"error": "sync_codex_config 必须是布尔值。", "warnings": warnings}),
                    true,
                )
            }
        }
    }
    if let Some(value) = arguments_object.get("omp_custom_path") {
        match value.as_str() {
            Some(value) => routing.omp_custom_path = value.trim().to_string(),
            None => {
                return tool_result(
                    json!({"error": "omp_custom_path 必须是字符串。", "warnings": warnings}),
                    true,
                )
            }
        }
    }
    if let Some(value) = arguments_object.get("implement_model_tier") {
        match value.as_str().filter(|value| MODEL_TIERS.contains(value)) {
            Some(value) => routing.implement_model_tier = value.to_string(),
            None => {
                return tool_result(
                    json!({
                        "error": "implement_model_tier 必须为 auto、strong、weak 之一。",
                        "warnings": warnings,
                    }),
                    true,
                )
            }
        }
    }
    if let Some(value) = arguments_object.get("handoff") {
        let merged = match value.as_object() {
            Some(object) => {
                let mut base = existing.handoff.to_value();
                if let Some(base_object) = base.as_object_mut() {
                    for (key, item) in object {
                        base_object.insert(key.clone(), item.clone());
                    }
                }
                base
            }
            None => value.clone(),
        };
        match parse_handoff(&merged) {
            Ok(handoff) => routing.handoff = handoff,
            Err(err) => return tool_result(json!({"error": err, "warnings": warnings}), true),
        }
    }
    if let Err(err) = validate_routing(&routing) {
        return tool_result(json!({"error": err, "warnings": warnings}), true);
    }
    let executors: HashSet<&str> = routing
        .stages
        .iter()
        .map(|stage| stage.executor.as_str())
        .collect();
    if routing.codex_runtime != "auto" && executors.contains("codex") {
        let mut save_diag = Vec::new();
        if resolve_selected_runtime_binary(
            &routing.codex_runtime,
            &routing.codex_custom_path,
            &mut save_diag,
        )
        .is_none()
        {
            return tool_result(
                json!({
                    "error": format!(
                        "所选的 Codex 执行端（{}）不可用，无法保存配置。{}",
                        routing.codex_runtime,
                        save_diag.join("；")
                    ),
                    "warnings": warnings,
                }),
                true,
            );
        }
    }
    let omp_path_changed = arguments_object.contains_key("omp_custom_path")
        && routing.omp_custom_path != existing.omp_custom_path;
    if executors.contains("omp")
        || (!routing.omp_custom_path.is_empty() && omp_path_changed)
    {
        let mut save_diag = Vec::new();
        let (binary, source) = resolve_omp(&mut save_diag, &routing.omp_custom_path);
        if binary.is_none()
            || (!routing.omp_custom_path.is_empty() && source.as_deref() != Some("custom"))
        {
            return tool_result(
                json!({
                    "error": format!(
                        "所选的 OMP 执行端不可用，无法保存配置。{}",
                        save_diag.join("；")
                    ),
                    "warnings": warnings,
                }),
                true,
            );
        }
    }
    let mut synced_codex_config = false;
    if routing.sync_codex_config {
        match sync_codex_toml(codex_home(&mut warnings).as_deref(), &routing) {
            Ok(synced) => synced_codex_config = synced,
            Err(err) => {
                return tool_result(
                    json!({
                        "error": format!("{}，已取消保存并保留原 routing.json 与 config.toml。", err),
                        "warnings": warnings,
                    }),
                    true,
                )
            }
        }
    }
    let value = routing.to_value();
    let mut bytes = serde_json::to_vec_pretty(&value)
        .unwrap_or_else(|_| compact_json(&value).into_bytes());
    bytes.push(b'\n');
    if let Err(err) = atomic_write(&path, &bytes, ".routing-") {
        return tool_result(
            json!({"error": format!("无法保存 routing.json：{}", err), "warnings": warnings}),
            true,
        );
    }
    let mut payload = routing_tool_get(&Value::Object(Map::new()), cli_data_dir);
    if let Some(object) = payload
        .get_mut("structuredContent")
        .and_then(Value::as_object_mut)
    {
        object.insert(
            "synced_codex_config".to_string(),
            Value::Bool(synced_codex_config),
        );
    }
    let structured = payload.get("structuredContent").cloned();
    if let Some(text) = payload
        .get_mut("content")
        .and_then(Value::as_array_mut)
        .and_then(|items| items.first_mut())
        .and_then(Value::as_object_mut)
    {
        if let Some(structured) = structured {
            text.insert("text".to_string(), Value::String(compact_json(&structured)));
        }
    }
    payload
}

fn codex_health(cli_data_dir: Option<&str>) -> Value {
    let mut warnings = Vec::new();
    let path = routing_path(cli_data_dir, &mut warnings);
    let routing = cached_routing(path.as_deref(), &mut warnings);
    let mut diagnostics = warnings;
    let binary = resolve_codex(
        &mut diagnostics,
        &routing.codex_runtime,
        &routing.codex_custom_path,
    );
    let home = codex_home(&mut diagnostics);
    let config_exists = home
        .as_ref()
        .map(|home| home.join("config.toml").is_file())
        .unwrap_or(false);
    if !config_exists {
        diagnostics.push("config.toml: not a regular file.".to_string());
    }
    let local_models: HashSet<String> =
        read_local_models(home.as_deref(), &mut diagnostics)
            .into_iter()
            .collect();
    let mut models = Map::new();
    for stage in &routing.stages {
        if stage.executor == "codex" {
            models.insert(
                stage.model.clone(),
                Value::Bool(local_models.contains(&stage.model)),
            );
        }
    }
    let routing_summary = json!({
        "plan": {"executor": routing.stages[0].executor, "model": routing.stages[0].model},
        "implement": {"executor": routing.stages[1].executor, "model": routing.stages[1].model},
        "review": {"executor": routing.stages[2].executor, "model": routing.stages[2].model},
    });
    let mut payload = json!({
        "codex_bin": binary.as_ref().map(|path| path.to_string_lossy().to_string()),
        "codex_runtime": routing.codex_runtime,
        "codex_runtimes": detect_codex_runtimes(&mut diagnostics, &routing.codex_runtime, &routing.codex_custom_path),
        "omp_runtime": detect_omp_runtime(&mut diagnostics, &routing.omp_custom_path, true),
        "omp_models": read_omp_models(&mut diagnostics),
        "sync_codex_config": routing.sync_codex_config,
        "version": null,
        "config_exists": config_exists,
        "gateway_reachable": TcpStream::connect_timeout(
            &"127.0.0.1:3425".parse().expect("valid address"),
            Duration::from_millis(500),
        ).is_ok(),
        "models": models,
        "routing_summary": routing_summary,
        "diagnostics": diagnostics,
    });
    if binary.is_none() {
        payload["error"] = json!("Codex binary not found.");
    } else if let Some(binary) = binary {
        let probe = version_probe(&binary, "codex");
        if let Some(version) = probe.version {
            payload["version"] = json!(version);
        } else if let Some(error) = probe.error {
            payload["version_error"] = json!(error);
        }
    }
    let is_error = payload.get("error").is_some();
    tool_result(payload, is_error)
}

fn resolve_workdir(value: Option<&Value>) -> Result<PathBuf, String> {
    let raw = value
        .and_then(Value::as_str)
        .filter(|value| !value.trim().is_empty())
        .ok_or_else(|| "workdir must be an existing directory path.".to_string())?;
    let path = PathBuf::from(raw);
    if !path.is_dir() {
        return Err("workdir must be an existing directory path.".to_string());
    }
    fs::canonicalize(&path).map_err(|err| format!("workdir 无法解析：{}", err))
}

fn normalize_owned(workdir: &Path, paths: Option<&Value>) -> Result<HashSet<Vec<String>>, String> {
    let canonical_workdir =
        fs::canonicalize(workdir).map_err(|err| format!("workdir 无法解析：{}", err))?;
    let list = match paths {
        None | Some(Value::Null) => return Ok(HashSet::new()),
        Some(Value::Array(items)) => items,
        _ => return Err("files_owned must be an array of relative path strings.".to_string()),
    };
    let mut owned = HashSet::new();
    for item in list {
        let raw = item
            .as_str()
            .filter(|value| !value.trim().is_empty())
            .ok_or_else(|| "files_owned entries must be non-empty relative paths.".to_string())?;
        let normalized = raw.replace('\\', "/");
        if normalized.starts_with('/') || normalized.chars().nth(1) == Some(':') {
            return Err(format!("files_owned path must be relative: {:?}", raw));
        }
        let segments: Vec<&str> = normalized.split('/').collect();
        if segments.contains(&"..") {
            return Err(format!("files_owned path must not contain '..': {:?}", raw));
        }
        let parts: Vec<String> = segments
            .into_iter()
            .filter(|part| !part.is_empty() && *part != ".")
            .map(|part| part.to_string())
            .collect();
        if parts.is_empty() || parts.iter().any(|part| part.chars().nth(1) == Some(':')) {
            return Err(format!(
                "files_owned path must name a relative file or directory: {:?}",
                raw
            ));
        }
        let candidate = workdir.join(parts.join("/"));
        if !candidate.starts_with(workdir) {
            return Err(format!("files_owned path escapes workdir: {:?}", raw));
        }
        let mut current = canonical_workdir.clone();
        for part in &parts {
            current.push(part);
            match fs::symlink_metadata(&current) {
                Ok(metadata) => {
                    if metadata.file_type().is_symlink() {
                        return Err(format!("files_owned path escapes workdir: {:?}", raw));
                    }
                    #[cfg(windows)]
                    {
                        use std::os::windows::fs::MetadataExt;
                        if metadata.file_attributes() & 0x400 != 0 {
                            return Err(format!("files_owned path escapes workdir: {:?}", raw));
                        }
                    }
                    let canonical_existing = fs::canonicalize(&current)
                        .map_err(|err| format!("files_owned 路径无法解析：{}", err))?;
                    if !canonical_existing.starts_with(&canonical_workdir) {
                        return Err(format!("files_owned path escapes workdir: {:?}", raw));
                    }
                }
                Err(err) if err.kind() == io::ErrorKind::NotFound => break,
                Err(err) => return Err(format!("files_owned 路径无法检查：{}", err)),
            }
        }
        if candidate.exists() {
            let canonical_existing = fs::canonicalize(&candidate)
                .map_err(|err| format!("files_owned 路径无法解析：{}", err))?;
            if !canonical_existing.starts_with(&canonical_workdir) {
                return Err(format!("files_owned path escapes workdir: {:?}", raw));
            }
        }
        owned.insert(parts);
    }
    Ok(owned)
}

fn snapshot_workdir(workdir: &Path, include_ignored: bool) -> Result<HashMap<String, String>, String> {
    let mut files = HashMap::new();
    let mut stack = vec![workdir.to_path_buf()];
    while let Some(directory) = stack.pop() {
        let entries = fs::read_dir(&directory).map_err(|err| format!("无法扫描工作目录：{}", err))?;
        for entry in entries.flatten() {
            let path = entry.path();
            let name = path.file_name().and_then(|value| value.to_str()).unwrap_or("");
            if !include_ignored && IGNORED_NAMES.contains(&name) {
                continue;
            }
            let relative = path
                .strip_prefix(workdir)
                .unwrap_or(&path)
                .to_string_lossy()
                .replace('\\', "/");
            let metadata = match fs::symlink_metadata(&path) {
                Ok(metadata) => metadata,
                Err(_) => continue,
            };
            if metadata.file_type().is_symlink() || {
                #[cfg(windows)]
                {
                    use std::os::windows::fs::MetadataExt;
                    metadata.file_attributes() & 0x400 != 0
                }
                #[cfg(not(windows))]
                {
                    false
                }
            } {
                let link = fs::read_link(&path)
                    .map(|target| target.to_string_lossy().to_string())
                    .unwrap_or_default();
                files.insert(
                    relative,
                    format!("link:{:x}", Sha256::digest(link.as_bytes())),
                );
            } else if metadata.is_dir() {
                files.insert(relative, "dir".to_string());
                stack.push(path);
            } else if metadata.is_file() {
                let bytes =
                    fs::read(&path).map_err(|err| format!("无法读取工作区文件：{}", err))?;
                files.insert(relative, format!("file:{:x}", Sha256::digest(&bytes)));
            }
        }
    }
    Ok(files)
}

fn is_owned(path: &str, owned: &HashSet<Vec<String>>) -> bool {
    let parts: Vec<String> = path.split('/').map(|part| part.to_string()).collect();
    for allowed in owned {
        if parts.len() < allowed.len() {
            continue;
        }
        let matches = parts.iter().zip(allowed.iter()).all(|(actual, expected)| {
            if cfg!(windows) {
                actual.to_lowercase() == expected.to_lowercase()
            } else {
                actual == expected
            }
        });
        if matches {
            return true;
        }
    }
    false
}

fn omp_command(
    binary: &Path,
    workdir: &Path,
    model: &str,
    thinking: &str,
    timeout: i64,
    read_only: bool,
) -> Vec<String> {
    let mut arguments = vec![
        "-p".to_string(),
        "--no-session".to_string(),
        "--mode".to_string(),
        "text".to_string(),
        "--cwd".to_string(),
        workdir.to_string_lossy().to_string(),
    ];
    if !model.is_empty() {
        arguments.extend(["--model".to_string(), model.to_string()]);
    }
    arguments.extend([
        "--thinking".to_string(),
        thinking.to_string(),
        "--max-time".to_string(),
        timeout.to_string(),
    ]);
    if read_only {
        arguments.extend([
            "--no-tools".to_string(),
            "--tools=read,grep,find,ls".to_string(),
        ]);
    } else {
        arguments.extend(["--approval-mode".to_string(), "yolo".to_string()]);
    }
    executable_command(binary, &arguments)
}

#[cfg(windows)]
struct WindowsJob {
    handle: windows::Win32::Foundation::HANDLE,
}

#[cfg(windows)]
fn create_job_object() -> windows::core::Result<windows::Win32::Foundation::HANDLE> {
    #[link(name = "kernel32")]
    extern "system" {
        fn CreateJobObjectW(
            lp_job_attributes: *const core::ffi::c_void,
            lp_name: *const u16,
        ) -> windows::Win32::Foundation::HANDLE;
    }
    unsafe {
        let handle = CreateJobObjectW(std::ptr::null(), std::ptr::null());
        if handle.is_invalid() {
            return Err(windows::Win32::Foundation::GetLastError().into());
        }
        Ok(handle)
    }
}

#[cfg(windows)]
impl WindowsJob {
    fn new() -> windows::core::Result<Self> {
        use windows::Win32::System::JobObjects::{
            JobObjectExtendedLimitInformation, SetInformationJobObject,
            JOBOBJECT_EXTENDED_LIMIT_INFORMATION, JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE,
        };
        unsafe {
            let handle = create_job_object()?;
            let mut limits = JOBOBJECT_EXTENDED_LIMIT_INFORMATION::default();
            limits.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE;
            if let Err(error) = SetInformationJobObject(
                handle,
                JobObjectExtendedLimitInformation,
                &limits as *const _ as *const core::ffi::c_void,
                std::mem::size_of::<JOBOBJECT_EXTENDED_LIMIT_INFORMATION>() as u32,
            ) {
                let _ = windows::Win32::Foundation::CloseHandle(handle);
                return Err(error);
            }
            Ok(Self { handle })
        }
    }

    fn assign(&self, pid: u32) -> windows::core::Result<()> {
        use windows::Win32::Foundation::{CloseHandle, BOOL};
        use windows::Win32::System::JobObjects::AssignProcessToJobObject;
        use windows::Win32::System::Threading::{
            OpenProcess, PROCESS_SET_QUOTA, PROCESS_SUSPEND_RESUME, PROCESS_TERMINATE,
        };
        unsafe {
            let process = OpenProcess(
                PROCESS_SET_QUOTA | PROCESS_SUSPEND_RESUME | PROCESS_TERMINATE,
                BOOL(0),
                pid,
            )?;
            let result = AssignProcessToJobObject(self.handle, process);
            let _ = CloseHandle(process);
            result
        }
    }

    fn terminate(&self) {
        unsafe {
            let _ = windows::Win32::System::JobObjects::TerminateJobObject(self.handle, 1);
        }
    }
}

#[cfg(windows)]
impl Drop for WindowsJob {
    fn drop(&mut self) {
        unsafe {
            let _ = windows::Win32::Foundation::CloseHandle(self.handle);
        }
    }
}

struct RunResult {
    returncode: Option<i32>,
    stdout: Vec<u8>,
    stderr: Vec<u8>,
    timed_out: bool,
}

fn read_all<R: Read + Send + 'static>(mut reader: R) -> thread::JoinHandle<Vec<u8>> {
    thread::spawn(move || {
        let mut buffer = Vec::new();
        let _ = reader.read_to_end(&mut buffer);
        buffer
    })
}

fn run_command(command: &[String], timeout_sec: i64, prompt: &[u8]) -> Result<RunResult, String> {
    if command.is_empty() {
        return Err("命令为空。".to_string());
    }
    let unique = SystemTime::now()
        .duration_since(SystemTime::UNIX_EPOCH)
        .map(|duration| duration.as_nanos())
        .unwrap_or(0);
    let temp_path = env::temp_dir().join(format!(
        "sansheng-stdin-{}-{}.tmp",
        std::process::id(),
        unique
    ));
    let mut temp_stdin = OpenOptions::new()
        .read(true)
        .write(true)
        .create_new(true)
        .open(&temp_path)
        .map_err(|err| err.to_string())?;
    if let Err(err) = temp_stdin.write_all(prompt).and_then(|_| temp_stdin.seek(SeekFrom::Start(0)).map(|_| ())) {
        let _ = fs::remove_file(&temp_path);
        return Err(err.to_string());
    }
    let mut child = Command::new(&command[0])
        .args(&command[1..])
        .stdin(Stdio::from(temp_stdin))
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .spawn()
        .map_err(|err| {
            let _ = fs::remove_file(&temp_path);
            err.to_string()
        })?;
    let _ = fs::remove_file(&temp_path);
    #[cfg(windows)]
    let job = match WindowsJob::new() {
        Ok(job) => {
            let _ = job.assign(child.id());
            Some(job)
        }
        Err(_) => None,
    };
    let stdout_handle = child.stdout.take().map(read_all);
    let stderr_handle = child.stderr.take().map(read_all);
    let start = Instant::now();
    let mut timed_out = false;
    let returncode = loop {
        match child.try_wait() {
            Ok(Some(status)) => break status.code(),
            Ok(None) => {
                if start.elapsed() >= Duration::from_secs(timeout_sec.max(1) as u64) {
                    timed_out = true;
                    let _ = child.kill();
                    let status = child.wait().ok();
                    break status.and_then(|value| value.code());
                }
                thread::sleep(Duration::from_millis(15));
            }
            Err(err) => return Err(err.to_string()),
        }
    };
    #[cfg(windows)]
    if let Some(job) = job {
        if timed_out {
            job.terminate();
        }
        drop(job);
    }
    let stdout = stdout_handle
        .and_then(|handle| handle.join().ok())
        .unwrap_or_default();
    let stderr = stderr_handle
        .and_then(|handle| handle.join().ok())
        .unwrap_or_default();
    Ok(RunResult {
        returncode,
        stdout,
        stderr,
        timed_out,
    })
}

fn execute_tool(name: &str, arguments: &Value, cli_data_dir: Option<&str>) -> Value {
    let (stage_name, brief_key, directive, read_only) = match name {
        "codex_plan" => ("plan", "plan_brief", Some(PLAN_DIRECTIVE), true),
        "codex_review" => ("review", "review_brief", Some(AUDIT_DIRECTIVE), true),
        _ => ("implement", "task_brief", None, false),
    };
    let mut warnings = Vec::new();
    let path = routing_path(cli_data_dir, &mut warnings);
    let routing = cached_routing(path.as_deref(), &mut warnings);
    let route = routing
        .stage(stage_name)
        .cloned()
        .unwrap_or_else(|| Routing::default_routing().stages[0].clone());
    if route.executor == "agy" {
        return tool_result(
            json!({
                "error": AGY_EXECUTOR_ERROR,
                "stage": stage_name,
                "executor": "agy",
            }),
            true,
        );
    }
    let Some(arguments_object) = arguments.as_object() else {
        return tool_result(json!({"error": "工具参数必须是对象。"}), true);
    };
    let mut selected = route.clone();
    if let Some(value) = arguments_object.get("model") {
        match value.as_str() {
            Some(value) if !value.trim().is_empty() => selected.model = value.trim().to_string(),
            _ => return tool_result(json!({"error": "model 必须是非空字符串。"}), true),
        }
    }
    if let Some(value) = arguments_object.get("reasoning_effort") {
        match value.as_str().filter(|value| REASONING_EFFORTS.contains(value)) {
            Some(value) => selected.reasoning_effort = value.to_string(),
            None => {
                return tool_result(
                    json!({"error": "reasoning_effort 必须为 low、medium、high、xhigh、max 之一。"}),
                    true,
                )
            }
        }
    }
    if let Some(value) = arguments_object.get("timeout_sec") {
        match value.as_i64().filter(|value| (1..=3600).contains(value)) {
            Some(value) => selected.timeout_sec = value,
            None => {
                return tool_result(
                    json!({"error": "timeout_sec 必须是 1-3600 的整数。"}),
                    true,
                )
            }
        }
    }
    if let Some(value) = arguments_object.get("enable_web_search") {
        match value.as_bool() {
            Some(value) => selected.enable_web_search = value,
            None => {
                return tool_result(json!({"error": "enable_web_search 必须是布尔值。"}), true)
            }
        }
    }
    let workdir = match resolve_workdir(arguments_object.get("workdir")) {
        Ok(value) => value,
        Err(err) => return tool_result(json!({"error": err}), true),
    };
    let is_omp = route.executor == "omp";
    let include_ignored_snapshot = stage_name == "plan" || stage_name == "review" || is_omp;
    let brief = match arguments_object.get(brief_key).and_then(Value::as_str) {
        Some(value) if !value.trim().is_empty() => value,
        _ => {
            return tool_result(
                json!({"error": format!("{} must be a non-empty string.", brief_key)}),
                true,
            )
        }
    };
    let allowed_sandboxes: [&str; 2] = if read_only {
        ["read-only", "danger-full-access"]
    } else {
        ["workspace-write", "danger-full-access"]
    };
    let default_sandbox = if cfg!(windows) {
        "danger-full-access"
    } else {
        allowed_sandboxes[0]
    };
    let sandbox = arguments_object
        .get("sandbox")
        .and_then(Value::as_str)
        .unwrap_or(default_sandbox);
    if !allowed_sandboxes.contains(&sandbox) {
        return tool_result(
            json!({"error": format!("Invalid sandbox; expected one of {}.", allowed_sandboxes.join(", "))}),
            true,
        );
    }
    let owned = match normalize_owned(&workdir, arguments_object.get("files_owned")) {
        Ok(value) => value,
        Err(err) => return tool_result(json!({"error": err}), true),
    };
    let runtime_name = if is_omp { "OMP" } else { "Codex" };
    let mut diagnostics = warnings;
    let binary = if is_omp {
        resolve_omp(&mut diagnostics, &routing.omp_custom_path).0
    } else {
        resolve_codex(
            &mut diagnostics,
            &routing.codex_runtime,
            &routing.codex_custom_path,
        )
    };
    let Some(binary) = binary else {
        return tool_result(
            json!({
                "error": format!("{} binary not found.", runtime_name),
                "executor": route.executor,
                "diagnostics": diagnostics,
            }),
            true,
        );
    };
    let prompt_prefix = if stage_name == "implement" {
        let mut tier_routing = routing.clone();
        if let Some(stage) = tier_routing.stage_mut("implement") {
            *stage = selected.clone();
        }
        if resolve_implement_tier(&tier_routing)["effective"].as_str() == Some("weak") {
            WEAK_IMPLEMENT_DIRECTIVE
        } else {
            ""
        }
    } else {
        directive.unwrap_or("")
    };
    let prompt = if prompt_prefix.is_empty() {
        brief.to_string()
    } else {
        format!("{}\n\n{}", prompt_prefix, brief)
    };
    let auditing = is_omp || read_only || !owned.is_empty();
    let strict_snapshot = stage_name == "plan" || (is_omp && read_only);
    let before = if auditing {
        match snapshot_workdir(&workdir, include_ignored_snapshot) {
            Ok(snapshot) => Some(snapshot),
            Err(err) => {
                return tool_result(
                    json!({"error": format!("Workspace audit incomplete: {}", err)}),
                    true,
                )
            }
        }
    } else {
        None
    };
    let output_path = if is_omp {
        None
    } else {
        Some(env::temp_dir().join(format!(
            "codex-bridge-{}-{}.txt",
            std::process::id(),
            SystemTime::now()
                .duration_since(SystemTime::UNIX_EPOCH)
                .map(|duration| duration.as_nanos())
                .unwrap_or(0)
        )))
    };
    let command = if is_omp {
        omp_command(
            &binary,
            &workdir,
            &selected.model,
            &selected.reasoning_effort,
            selected.timeout_sec,
            stage_name == "plan" || sandbox == "read-only",
        )
    } else {
        let web_search = if selected.enable_web_search {
            "live"
        } else {
            "disabled"
        };
        let output = output_path
            .as_ref()
            .map(|path| path.to_string_lossy().to_string())
            .unwrap_or_default();
        executable_command(
            &binary,
            &[
                "exec".to_string(),
                "-m".to_string(),
                selected.model.clone(),
                "--skip-git-repo-check".to_string(),
                "--ephemeral".to_string(),
                "--color".to_string(),
                "never".to_string(),
                "-C".to_string(),
                workdir.to_string_lossy().to_string(),
                "-s".to_string(),
                sandbox.to_string(),
                "-c".to_string(),
                format!("model_reasoning_effort=\"{}\"", selected.reasoning_effort),
                "-c".to_string(),
                format!("web_search=\"{}\"", web_search),
                "-o".to_string(),
                output,
                "-".to_string(),
            ],
        )
    };
    let started = Instant::now();
    let run = run_command(&command, selected.timeout_sec, prompt.as_bytes());
    let duration = (started.elapsed().as_secs_f64() * 1000.0).round() / 1000.0;
    let mut payload = Map::new();
    payload.insert("executor".to_string(), json!(route.executor));
    let mut failed;
    match run {
        Err(err) => {
            payload.insert("error".to_string(), json!(err));
            failed = true;
        }
        Ok(result) => {
            let last_message = if is_omp {
                String::from_utf8_lossy(&result.stdout).to_string()
            } else if let Some(path) = &output_path {
                fs::read_to_string(path).unwrap_or_default()
            } else {
                String::new()
            };
            if let Some(path) = &output_path {
                let _ = fs::remove_file(path);
            }
            let stderr_text = String::from_utf8_lossy(&result.stderr).to_string();
            let stderr_tail: String = stderr_text
                .chars()
                .rev()
                .take(4000)
                .collect::<String>()
                .chars()
                .rev()
                .collect();
            payload.insert("last_message".to_string(), json!(last_message));
            payload.insert("returncode".to_string(), json!(result.returncode));
            payload.insert("stderr_tail".to_string(), json!(stderr_tail));
            payload.insert("duration_sec".to_string(), json!(duration));
            payload.insert("model".to_string(), json!(selected.model));
            payload.insert("sandbox".to_string(), json!(sandbox));
            payload.insert("timed_out".to_string(), json!(result.timed_out));
            if result.timed_out {
                payload.insert(
                    "error".to_string(),
                    json!(format!(
                        "{} timed out after {}s.",
                        runtime_name, selected.timeout_sec
                    )),
                );
            } else if result.returncode != Some(0) {
                diagnostics.push(if is_omp {
                    "OMP 执行失败。".to_string()
                } else {
                    "Codex 执行失败；若所选模型已下线，请在模型调度面板更换模型或切回 AGY 直接执行。"
                        .to_string()
                });
            }
            failed = result.timed_out || result.returncode != Some(0);
        }
    }
    if !diagnostics.is_empty() {
        payload.insert("diagnostics".to_string(), json!(diagnostics));
    }
    let after = if auditing {
        match snapshot_workdir(&workdir, include_ignored_snapshot) {
            Ok(snapshot) => Some(snapshot),
            Err(err) => {
                payload.insert(
                    "audit_error".to_string(),
                    json!(format!(
                        "Workspace audit incomplete: could not scan workdir after execution: {}",
                        err
                    )),
                );
                payload.insert(
                    "error".to_string(),
                    json!(format!(
                        "Workspace audit incomplete: could not scan workdir after execution: {}",
                        err
                    )),
                );
                return tool_result(Value::Object(payload), true);
            }
        }
    } else {
        None
    };
    let mut changed = Vec::new();
    let mut violations = Vec::new();
    if let (Some(before), Some(after)) = (before, after) {
        let mut all_keys: HashSet<String> = before.keys().cloned().collect();
        all_keys.extend(after.keys().cloned());
        for key in all_keys {
            if before.get(&key) != after.get(&key) {
                changed.push(key);
            }
        }
        if !strict_snapshot {
            let parents: HashSet<String> = changed
                .iter()
                .map(|path| path.rsplit_once('/').map(|(parent, _)| parent.to_string()).unwrap_or_default())
                .collect();
            changed.retain(|path| {
                if !parents.contains(path) {
                    return true;
                }
                let before_kind = before.get(path).map(|kind| kind.starts_with("dir"));
                let after_kind = after.get(path).map(|kind| kind.starts_with("dir"));
                !(before_kind != after_kind
                    && (before.get(path).is_none() || after.get(path).is_none()))
            });
        }
        changed.sort();
        if read_only {
            violations = changed.clone();
        } else if !owned.is_empty() {
            violations = changed
                .iter()
                .filter(|path| !is_owned(path, &owned))
                .cloned()
                .collect();
        }
    }
    if read_only {
        payload.insert("unexpected_mutations".to_string(), json!(violations));
    } else {
        payload.insert("changed_files".to_string(), json!(changed));
        payload.insert("boundary_violations".to_string(), json!(violations));
    }
    if !violations.is_empty() {
        failed = true;
    }
    tool_result(Value::Object(payload), failed)
}

fn absolute_safe_handoff(workdir: &Path, relative: &str) -> Result<PathBuf, String> {
    if relative.trim().is_empty() {
        return Err("handoff_file 必须是非空的相对文件路径。".to_string());
    }
    let normalized = relative.replace('\\', "/");
    if normalized.starts_with('/') || normalized.contains('\0') {
        return Err(
            "handoff_file 必须是工作目录内不含盘符或 '..' 的相对文件路径。".to_string(),
        );
    }
    let segments: Vec<&str> = normalized.split('/').collect();
    if segments.iter().any(|segment| *segment == "..")
        || segments
            .last()
            .map(|segment| segment.is_empty() || *segment == ".")
            .unwrap_or(true)
    {
        return Err(
            "handoff_file 必须是工作目录内不含盘符或 '..' 的相对文件路径。".to_string(),
        );
    }
    let parts: Vec<&str> = segments
        .into_iter()
        .filter(|segment| !segment.is_empty() && *segment != ".")
        .collect();
    if parts.is_empty()
        || parts
            .iter()
            .any(|part| part.chars().nth(1) == Some(':'))
    {
        return Err(
            "handoff_file 必须是工作目录内不含盘符或 '..' 的相对文件路径。".to_string(),
        );
    }
    if cfg!(windows) {
        let reserved = [
            "CON", "PRN", "AUX", "NUL", "COM1", "COM2", "COM3", "COM4", "COM5", "COM6",
            "COM7", "COM8", "COM9", "LPT1", "LPT2", "LPT3", "LPT4", "LPT5", "LPT6", "LPT7",
            "LPT8", "LPT9",
        ];
        for part in &parts {
            let upper = part.to_uppercase();
            let stem = upper.split('.').next().unwrap_or("");
            if reserved.contains(&stem)
                || part.ends_with(' ')
                || part.ends_with('.')
                || part.contains(':')
            {
                return Err("handoff_file 包含 Windows 保留文件名或路径组件。".to_string());
            }
        }
    }
    let candidate = workdir.join(parts.join("/"));
    let mut cursor = workdir.to_path_buf();
    for part in &parts[..parts.len() - 1] {
        cursor.push(part);
        if let Ok(metadata) = fs::symlink_metadata(&cursor) {
            if metadata.file_type().is_symlink() {
                return Err("handoff_file 路径必须位于工作目录内。".to_string());
            }
        }
    }
    let parent = candidate.parent().unwrap_or(workdir);
    if parent.exists() {
        let resolved_parent =
            fs::canonicalize(parent).map_err(|_| "handoff_file 路径必须位于工作目录内。".to_string())?;
        if !resolved_parent.starts_with(workdir) || candidate == workdir {
            return Err("handoff_file 路径必须位于工作目录内。".to_string());
        }
    } else if !candidate.starts_with(workdir) || candidate == workdir {
        return Err("handoff_file 路径必须位于工作目录内。".to_string());
    }
    if let Ok(metadata) = fs::symlink_metadata(&candidate) {
        if metadata.file_type().is_symlink() {
            return Err("handoff_file 不能覆盖符号链接或目录联接。".to_string());
        }
        if !metadata.is_file() {
            return Err("handoff_file 只能覆盖普通文件。".to_string());
        }
    }
    Ok(candidate)
}

fn handoff_command_line(command: &[String], target: &Path) -> String {
    let quote = |value: &str| format!("'{}'", value.replace('\'', "''"));
    let args = command[1..]
        .iter()
        .map(|argument| {
            if argument.contains(' ') {
                format!("\"{}\"", argument.replace('"', "\"\""))
            } else {
                argument.clone()
            }
        })
        .collect::<Vec<_>>()
        .join(" ");
    format!(
        "Start-Process -FilePath {} -ArgumentList {} -RedirectStandardInput {} -NoNewWindow -Wait",
        quote(&command[0]),
        quote(&args),
        quote(&target.to_string_lossy())
    )
}

fn handoff_tool(arguments: &Value, cli_data_dir: Option<&str>) -> Value {
    let Some(arguments_object) = arguments.as_object() else {
        return tool_result(json!({"error": "handoff 参数必须是对象。"}), true);
    };
    let workdir = match resolve_workdir(arguments_object.get("workdir")) {
        Ok(value) => value,
        Err(err) => return tool_result(json!({"error": err}), true),
    };
    let goal = match arguments_object.get("task_goal").and_then(Value::as_str) {
        Some(value) if !value.trim().is_empty() => value,
        _ => return tool_result(json!({"error": "task_goal 必须是非空字符串。"}), true),
    };
    let summary = match arguments_object
        .get("completed_summary")
        .and_then(Value::as_str)
    {
        Some(value) if !value.trim().is_empty() => value,
        _ => {
            return tool_result(
                json!({"error": "completed_summary 必须是非空字符串。"}),
                true,
            )
        }
    };
    let remaining = match arguments_object.get("remaining_tasks") {
        Some(Value::Array(items))
            if !items.is_empty()
                && items.iter().all(|item| {
                    item.as_str()
                        .map(|value| !value.trim().is_empty())
                        .unwrap_or(false)
                }) =>
        {
            items
        }
        _ => {
            return tool_result(
                json!({"error": "remaining_tasks 必须是由非空字符串组成的非空数组。"}),
                true,
            )
        }
    };
    let key_files = match arguments_object.get("key_files") {
        None => Vec::new(),
        Some(Value::Array(items)) if items.iter().all(Value::is_string) => {
            items.iter().filter_map(Value::as_str).collect()
        }
        _ => return tool_result(json!({"error": "key_files 必须是字符串数组。"}), true),
    };
    let constraints = match arguments_object.get("constraints") {
        None => "",
        Some(Value::String(text)) => text.as_str(),
        _ => return tool_result(json!({"error": "constraints 必须是字符串。"}), true),
    };
    let overwrite = match arguments_object.get("overwrite") {
        None => false,
        Some(Value::Bool(value)) => *value,
        _ => {
            return tool_result(
                json!({"error": "overwrite 和 execute_now 必须是布尔值。"}),
                true,
            )
        }
    };
    let execute_now = match arguments_object.get("execute_now") {
        None => false,
        Some(Value::Bool(value)) => *value,
        _ => {
            return tool_result(
                json!({"error": "overwrite 和 execute_now 必须是布尔值。"}),
                true,
            )
        }
    };
    let relative = arguments_object
        .get("handoff_file")
        .and_then(Value::as_str)
        .unwrap_or(HANDOFF_FILE);
    let target = match absolute_safe_handoff(&workdir, relative) {
        Ok(path) => path,
        Err(err) => return tool_result(json!({"error": err}), true),
    };
    let mut warnings = Vec::new();
    let path = routing_path(cli_data_dir, &mut warnings);
    let routing = cached_routing(path.as_deref(), &mut warnings);
    let overrides = match parse_handoff(&json!({
        "enabled": routing.handoff.enabled,
        "threshold_percent": routing.handoff.threshold_percent,
        "model": arguments_object.get("model").cloned().unwrap_or_else(|| json!(routing.handoff.model)),
        "thinking": arguments_object.get("thinking").cloned().unwrap_or_else(|| json!(routing.handoff.thinking)),
        "timeout_sec": arguments_object.get("timeout_sec").cloned().unwrap_or_else(|| json!(routing.handoff.timeout_sec)),
    })) {
        Ok(value) => value,
        Err(err) => return tool_result(json!({"error": err}), true),
    };
    let mut model = overrides.model.clone();
    if model.is_empty() {
        model = routing.handoff.model.clone();
    }
    if model.is_empty() && routing.stages[1].executor == "omp" {
        model = routing.stages[1].model.clone();
    }
    let mut sections = vec![
        "# OMP 任务交接".to_string(),
        "请依据以下交接信息，在当前工作目录接续剩余任务。".to_string(),
        format!("## 任务目标\n\n{}", goal.trim()),
        format!("## 已完成的工作\n\n{}", summary.trim()),
        format!(
            "## 剩余任务\n\n{}",
            remaining
                .iter()
                .filter_map(Value::as_str)
                .map(|task| format!("- {}", task.trim()))
                .collect::<Vec<_>>()
                .join("\n")
        ),
    ];
    if !key_files.is_empty() {
        sections.push(format!(
            "## 关键文件\n\n{}",
            key_files
                .iter()
                .map(|path| format!("- {}", path))
                .collect::<Vec<_>>()
                .join("\n")
        ));
    }
    if !constraints.trim().is_empty() {
        sections.push(format!("## 约束\n\n{}", constraints.trim()));
    }
    let content = format!("{}\n", sections.join("\n\n"));
    if let Err(err) = write_handoff_file(&target, &content, overwrite) {
        return tool_result(json!({"error": err}), true);
    }
    let (binary, _) = resolve_omp(&mut warnings, &routing.omp_custom_path);
    let command = omp_command(
        binary.as_deref().unwrap_or_else(|| Path::new("omp")),
        &workdir,
        &model,
        &overrides.thinking,
        overrides.timeout_sec,
        false,
    );
    let mut payload = json!({
        "executor": "omp",
        "handoff_file": target.to_string_lossy().to_string(),
        "command": command,
        "stdin_file": target.to_string_lossy().to_string(),
        "command_line": handoff_command_line(&command, &target),
        "executed": false,
        "model": if model.is_empty() { None } else { Some(model.clone()) },
    });
    if !warnings.is_empty() {
        payload["diagnostics"] = json!(warnings);
    }
    if !execute_now {
        return tool_result(payload, false);
    }
    let Some(binary) = binary else {
        payload["error"] = json!("OMP binary not found.");
        return tool_result(payload, true);
    };
    let _ = binary;
    let started = Instant::now();
    match run_command(&command, overrides.timeout_sec, content.as_bytes()) {
        Err(err) => {
            payload["error"] = json!(err);
            tool_result(payload, true)
        }
        Ok(result) => {
            let stderr_text = String::from_utf8_lossy(&result.stderr).to_string();
            let stderr_tail: String = stderr_text
                .chars()
                .rev()
                .take(4000)
                .collect::<String>()
                .chars()
                .rev()
                .collect();
            payload["executed"] = json!(true);
            payload["last_message"] = json!(String::from_utf8_lossy(&result.stdout).to_string());
            payload["returncode"] = json!(result.returncode);
            payload["stderr_tail"] = json!(stderr_tail);
            payload["duration_sec"] = json!(started.elapsed().as_secs_f64());
            payload["timed_out"] = json!(result.timed_out);
            if result.timed_out {
                payload["error"] =
                    json!(format!("OMP timed out after {}s.", overrides.timeout_sec));
            } else if result.returncode != Some(0) {
                payload["error"] = json!(format!(
                    "OMP 执行失败（退出码 {}）。",
                    result.returncode.unwrap_or(1)
                ));
            }
            let failed = result.timed_out || result.returncode != Some(0);
            tool_result(payload, failed)
        }
    }
}

fn write_handoff_file(path: &Path, content: &str, overwrite: bool) -> Result<(), String> {
    if content.is_empty() {
        return Err("交接包内容不能为空。".to_string());
    }
    if overwrite {
        return atomic_write(path, content.as_bytes(), ".handoff-");
    }
    let parent = path.parent().unwrap_or_else(|| Path::new("."));
    fs::create_dir_all(parent).map_err(|err| err.to_string())?;
    match OpenOptions::new().write(true).create_new(true).open(path) {
        Ok(mut file) => file.write_all(content.as_bytes()).map_err(|err| err.to_string()),
        Err(err) if err.kind() == io::ErrorKind::AlreadyExists => Err(
            "handoff_file 已存在。要替换此交接包，请显式指定 overwrite=True。".to_string(),
        ),
        Err(err) => Err(err.to_string()),
    }
}

fn handle_payload(message: Value, cli_data_dir: Option<&str>) -> Option<Value> {
    match message {
        Value::Array(items) => {
            if items.is_empty() {
                return Some(rpc_error(-32600, "Invalid Request", Value::Null));
            }
            let responses: Vec<Value> = items
                .into_iter()
                .filter_map(|item| {
                    let response = handle_request(&item, cli_data_dir);
                    if response.is_null() {
                        None
                    } else {
                        Some(response)
                    }
                })
                .collect();
            if responses.is_empty() {
                None
            } else {
                Some(Value::Array(responses))
            }
        }
        other => {
            let response = handle_request(&other, cli_data_dir);
            if response.is_null() {
                None
            } else {
                Some(response)
            }
        }
    }
}

enum FrameRead {
    Message(Vec<u8>, bool),
    Eof,
    Error,
}

fn write_response<W: Write>(
    writer: &mut W,
    response: &Value,
    framed: bool,
) -> Result<(), String> {
    let bytes = serde_json::to_vec(response).unwrap_or_else(|_| b"null".to_vec());
    if framed {
        let header = format!("Content-Length: {}\r\n\r\n", bytes.len());
        writer
            .write_all(header.as_bytes())
            .map_err(|err| err.to_string())?;
        writer.write_all(&bytes).map_err(|err| err.to_string())?;
    } else {
        writer.write_all(&bytes).map_err(|err| err.to_string())?;
        writer.write_all(b"\n").map_err(|err| err.to_string())?;
    }
    writer.flush().map_err(|err| err.to_string())
}

fn read_frame<R: BufRead>(reader: &mut R) -> FrameRead {
    let mut first = Vec::new();
    let read = match reader.read_until(b'\n', &mut first) {
        Ok(0) => return FrameRead::Eof,
        Ok(read) => read,
        Err(_) => return FrameRead::Error,
    };
    if read > MAX_FRAME_LENGTH {
        return FrameRead::Error;
    }
    let first_text = String::from_utf8_lossy(&first);
    let framed = first_text
        .split_once(':')
        .map(|(key, _)| {
            let key = key.trim().to_ascii_lowercase();
            key == "content-length" || key == "content-type"
        })
        .unwrap_or(false);
    if !framed {
        while matches!(first.last(), Some(b'\r' | b'\n')) {
            first.pop();
        }
        if first.iter().all(u8::is_ascii_whitespace) {
            return FrameRead::Message(Vec::new(), false);
        }
        return FrameRead::Message(first, false);
    }
    let mut length: Option<usize> = None;
    let mut line = first_text.to_string();
    loop {
        if line == "\r\n" || line == "\n" {
            break;
        }
        if line.is_empty() {
            return FrameRead::Error;
        }
        if let Some((key, value)) = line.split_once(':') {
            if key.trim().eq_ignore_ascii_case("content-length") && length.is_none() {
                length = value.trim().parse::<usize>().ok();
            }
        }
        let mut next = Vec::new();
        match reader.read_until(b'\n', &mut next) {
            Ok(0) => return FrameRead::Error,
            Ok(size) if size > MAX_FRAME_LENGTH => return FrameRead::Error,
            Ok(_) => {}
            Err(_) => return FrameRead::Error,
        }
        line = String::from_utf8_lossy(&next).to_string();
    }
    let Some(length) = length else {
        return FrameRead::Error;
    };
    if length > MAX_FRAME_LENGTH {
        return FrameRead::Error;
    };
    let mut body = vec![0u8; length];
    if reader.read_exact(&mut body).is_err() {
        return FrameRead::Error;
    }
    FrameRead::Message(body, true)
}

fn serve(cli_data_dir: Option<String>) -> Result<i32, String> {
    let stdin = io::stdin();
    let stdout = io::stdout();
    let mut reader = BufReader::new(stdin.lock());
    let mut writer = stdout.lock();
    loop {
        match read_frame(&mut reader) {
            FrameRead::Eof => break,
            FrameRead::Error => {
                let response = rpc_error(-32700, "Parse error", Value::Null);
                let _ = write_response(&mut writer, &response, true);
                break;
            }
            FrameRead::Message(body, framed) => {
                if body.is_empty() && !framed {
                    continue;
                }
                let response = match serde_json::from_slice::<Value>(&body) {
                    Ok(message) => handle_payload(message, cli_data_dir.as_deref()),
                    Err(_) => Some(rpc_error(-32700, "Parse error", Value::Null)),
                };
                if let Some(response) = response {
                    write_response(&mut writer, &response, framed)?;
                }
            }
        }
    }
    Ok(0)
}

pub fn run_cli(args: &[String]) -> Result<i32, String> {
    let mut data_dir = None;
    let mut index = 0;
    while index < args.len() {
        match args[index].as_str() {
            "--data-dir" => {
                index += 1;
                data_dir = Some(
                    args.get(index)
                        .cloned()
                        .ok_or_else(|| "--data-dir 缺少路径".to_string())?,
                );
            }
            token if token.starts_with("--data-dir=") => {
                data_dir = Some(token["--data-dir=".len()..].to_string());
            }
            other => return Err(format!("未知参数：{}", other)),
        }
        index += 1;
    }
    serve(data_dir)
}
