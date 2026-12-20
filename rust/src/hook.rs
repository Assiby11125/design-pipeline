use regex::Regex;
use serde::Deserialize;
use serde_json::{json, Value};
use sha2::{Digest, Sha256};
use std::fs;
use std::io::{self, Read, Write};
use std::path::{Path, PathBuf};

#[derive(Debug, Deserialize)]
struct Routing {
    stages: Stages,
    handoff: Handoff,
    #[serde(default = "default_tier")]
    implement_model_tier: String,
}

#[derive(Debug, Deserialize)]
struct Stages {
    plan: Stage,
    implement: Stage,
    review: Stage,
}

#[derive(Debug, Deserialize)]
struct Stage {
    executor: String,
    #[serde(default)]
    model: String,
    #[serde(default)]
    reasoning_effort: String,
}

#[derive(Debug, Deserialize)]
struct Handoff {
    enabled: bool,
    threshold_percent: i64,
}

fn default_tier() -> String {
    "auto".to_string()
}

pub fn validate_toml_config(text: &str) -> Result<toml::Value, String> {
    toml::from_str::<toml::Value>(text).map_err(|err| format!("TOML 配置解析失败：{}", err))
}

fn has_placeholder(value: &str) -> bool {
    Regex::new(r"\$\{[^}]*\}")
        .map(|regex| regex.is_match(value))
        .unwrap_or(true)
}

fn resolve_routing_path() -> Option<PathBuf> {
    for key in ["CODEX_DISPATCH_DATA_DIR", "PLUGIN_DATA"] {
        if let Ok(raw) = std::env::var(key) {
            let value = raw.trim();
            if !value.is_empty() && !has_placeholder(value) {
                return Some(expand_home_prefix(value).join("routing.json"));
            }
        }
    }
    for key in ["HOME", "USERPROFILE"] {
        if let Ok(raw) = std::env::var(key) {
            let value = raw.trim();
            if !value.is_empty() && !has_placeholder(value) {
                return Some(
                    PathBuf::from(value)
                        .join(".gemini")
                        .join("antigravity")
                        .join("plugin_data")
                        .join("codex-tri-model-dispatch")
                        .join("routing.json"),
                );
            }
        }
    }
    None
}

fn expand_home_prefix(value: &str) -> PathBuf {
    let rest = if value == "~" {
        Some("")
    } else {
        value
            .strip_prefix("~/")
            .or_else(|| value.strip_prefix("~\\"))
    };
    let Some(rest) = rest else {
        return PathBuf::from(value);
    };
    let home = std::env::var("HOME")
        .ok()
        .filter(|home| !home.trim().is_empty())
        .or_else(|| {
            std::env::var("USERPROFILE")
                .ok()
                .filter(|home| !home.trim().is_empty())
        });
    match home {
        Some(home) => PathBuf::from(home.trim()).join(rest),
        None => PathBuf::from(value),
    }
}

fn safe_session_key(conversation_id: &str) -> String {
    let pattern = Regex::new(r"[^A-Za-z0-9_.-]+").expect("valid regex");
    let replaced = pattern.replace_all(conversation_id.trim(), "_");
    let truncated: String = replaced.chars().take(96).collect();
    if truncated.is_empty() {
        "default".to_string()
    } else {
        truncated
    }
}

fn read_conversation_id(stdin_text: &str) -> String {
    let payload: Value = if stdin_text.trim().is_empty() {
        Value::Object(Default::default())
    } else {
        serde_json::from_str(stdin_text).unwrap_or_else(|_| Value::Object(Default::default()))
    };
    payload
        .get("conversationId")
        .and_then(Value::as_str)
        .filter(|value| !value.is_empty())
        .unwrap_or("default")
        .to_string()
}

fn weak_model_name(model: &str) -> bool {
    let lowered = model.to_lowercase();
    [
        "deepseek", "flash", "mini", "lite", "turbo", "fast", "efficient", "haiku", "small",
        "free",
    ]
    .iter()
    .any(|keyword| lowered.contains(keyword))
}

fn resolve_tier(routing: &Routing) -> String {
    if routing.implement_model_tier == "auto" {
        if routing.stages.implement.executor != "agy"
            && weak_model_name(&routing.stages.implement.model)
        {
            "weak".to_string()
        } else {
            "strong".to_string()
        }
    } else {
        routing.implement_model_tier.clone()
    }
}

fn format_stage(stage: &Stage) -> String {
    if stage.executor == "agy" {
        "agy".to_string()
    } else {
        format!(
            "{}:{}({})",
            stage.executor, stage.model, stage.reasoning_effort
        )
    }
}

fn build_notice(routing: &Routing) -> String {
    let tier = resolve_tier(routing);
    let handoff_flag = if routing.handoff.enabled { "on" } else { "off" };
    let first_line = format!(
        "【三省台实时路由已更新】plan={} | implement={}[tier={}] | review={} | handoff={}(<{}%)",
        format_stage(&routing.stages.plan),
        format_stage(&routing.stages.implement),
        tier,
        format_stage(&routing.stages.review),
        handoff_flag,
        routing.handoff.threshold_percent
    );
    format!(
        "{}\n以此为准（weak档写详尽任务书）。",
        first_line
    )
}

fn make_result(notice: &str) -> String {
    json!({
        "injectSteps": [{
            "systemMessage": {
                "systemMessage": notice
            }
        }]
    })
    .to_string()
}

fn write_hash(path: &Path, digest: &str) {
    if let Some(parent) = path.parent() {
        let _ = fs::create_dir_all(parent);
    }
    let _ = fs::write(path, digest);
}

fn read_hash(path: &Path) -> String {
    fs::read_to_string(path)
        .map(|value| value.trim().to_string())
        .unwrap_or_default()
}

fn execute_with_routing_path(routing_path: &Path, stdin_text: &str) -> String {
    if !routing_path.is_file() {
        return "{}\n".to_string();
    }
    let raw_bytes = match fs::read(routing_path) {
        Ok(bytes) => bytes,
        Err(_) => return "{}\n".to_string(),
    };
    let digest = format!("{:x}", Sha256::digest(&raw_bytes));
    let conversation_id = read_conversation_id(stdin_text);
    let routing_dir = routing_path.parent().unwrap_or_else(|| Path::new("."));
    let state_file = routing_dir
        .join(".hook_state")
        .join(format!("{}.hash", safe_session_key(&conversation_id)));
    if read_hash(&state_file) == digest {
        return "{}\n".to_string();
    }
    let routing: Routing = match serde_json::from_slice(&raw_bytes) {
        Ok(routing) => routing,
        Err(_) => return "{}\n".to_string(),
    };
    write_hash(&state_file, &digest);
    let notice = build_notice(&routing);
    format!("{}\n", make_result(&notice))
}

pub fn run_cli() -> Result<i32, String> {
    let mut stdin_text = String::new();
    let _ = io::stdin().read_to_string(&mut stdin_text);
    let output = match resolve_routing_path() {
        Some(path) => execute_with_routing_path(&path, &stdin_text),
        None => "{}\n".to_string(),
    };
    let _ = io::stdout().write_all(output.as_bytes());
    let _ = io::stdout().flush();
    Ok(0)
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
        let dir = std::env::temp_dir().join(format!("sansheng-hook-{}-{}", name, unique));
        fs::create_dir_all(&dir).expect("create temp dir");
        dir
    }

    fn sample_routing(model: &str, executor: &str) -> String {
        json!({
            "version": 1,
            "stages": {
                "plan": {"executor": "agy", "model": "ag/gpt-6.2-sol", "reasoning_effort": "high", "timeout_sec": 600, "enable_web_search": false},
                "implement": {"executor": executor, "model": model, "reasoning_effort": "high", "timeout_sec": 900, "enable_web_search": false},
                "review": {"executor": "codex", "model": "ag/gpt-6.2-astra", "reasoning_effort": "xhigh", "timeout_sec": 600, "enable_web_search": false}
            },
            "handoff": {"enabled": true, "threshold_percent": 3},
            "implement_model_tier": "auto"
        })
        .to_string()
    }

    #[test]
    fn unchanged_routing_outputs_empty_object() {
        let dir = temp_dir("unchanged");
        let path = dir.join("routing.json");
        fs::write(&path, sample_routing("ag/gpt-6.2-sol", "codex")).expect("write routing");
        let first = execute_with_routing_path(&path, "{\"conversationId\":\"conv 1\"}");
        assert!(first.contains("injectSteps"));
        let second = execute_with_routing_path(&path, "{\"conversationId\":\"conv 1\"}");
        assert_eq!(second, "{}\n");
        let _ = fs::remove_dir_all(dir);
    }

    #[test]
    fn changed_routing_outputs_compact_notice_and_detects_weak_model() {
        let dir = temp_dir("weak");
        let path = dir.join("routing.json");
        fs::write(&path, sample_routing("ag/deepseek-v4.1-flash", "codex")).expect("write routing");
        let output = execute_with_routing_path(&path, "{\"conversationId\":\"conv/weak\"}");
        let parsed: Value = serde_json::from_str(output.trim()).expect("valid json");
        let notice = parsed["injectSteps"][0]["systemMessage"]["systemMessage"]
            .as_str()
            .expect("notice string");
        assert_eq!(
            notice,
            "【三省台实时路由已更新】plan=agy | implement=codex:ag/deepseek-v4.1-flash(high)[tier=weak] | review=codex:ag/gpt-6.2-astra(xhigh) | handoff=on(<3%)\n以此为准（weak档写详尽任务书）。"
        );
        assert!(output.len() < 400);
        let _ = fs::remove_dir_all(dir);
    }

    #[test]
    fn toml_helper_validates_configuration() {
        let value = validate_toml_config("model = \"gpt\"\n").expect("valid toml");
        assert_eq!(value["model"].as_str(), Some("gpt"));
        assert!(validate_toml_config("model = [").is_err());
    }
}
