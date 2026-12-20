mod hook;
mod mcp;
mod radar;
mod toolkit;

const _: fn(&str) -> Result<toml::Value, String> = hook::validate_toml_config;

fn main() {
    let args: Vec<String> = std::env::args().collect();
    let code = match run(&args) {
        Ok(code) => code,
        Err(message) => {
            eprintln!("错误：{}", message);
            1
        }
    };
    std::process::exit(code);
}

fn run(args: &[String]) -> Result<i32, String> {
    let Some(command) = args.get(1).map(String::as_str) else {
        return Err("缺少子命令（可用：hook、radar、map、condense-log、snapshot、rollback、gate、mcp）".to_string());
    };
    match command {
        "hook" => hook::run_cli(),
        "radar" => radar::run_cli(&args[2..]),
        "mcp" => mcp::run_cli(&args[2..]),
        "map" | "condense-log" | "snapshot" | "rollback" | "gate" => {
            toolkit::run_cli(&args[1..])
        }
        "--version" | "-V" => {
            println!("sansheng 4.0.0");
            Ok(0)
        }
        other => Err(format!("未知子命令：{}", other)),
    }
}
