param(
  [switch]$ActivateNative
)

$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
if (Test-Path "$env:USERPROFILE\.cargo\bin") {
  $env:Path = "$env:USERPROFILE\.cargo\bin;" + $env:Path
}

Write-Output "Building sansheng native Rust engine (--release)..."
cargo build --release --manifest-path (Join-Path $root "rust\Cargo.toml")
if ($LASTEXITCODE -ne 0) { throw "cargo build --release failed" }

$binDir = Join-Path $root "bin"
New-Item -ItemType Directory -Force -Path $binDir | Out-Null
$srcExe = Join-Path $root "rust\target\release\sansheng.exe"
$dstExe = Join-Path $binDir "sansheng.exe"
Copy-Item -Path $srcExe -Destination $dstExe -Force
Write-Output ("Installed native binary: " + $dstExe)

if ($ActivateNative) {
  $hooksPath = Join-Path $root "hooks.json"
  @'
{
  "codex-routing-live-sync": {
    "enabled": true,
    "PreInvocation": [
      {
        "type": "command",
        "command": ".\\bin\\sansheng.exe hook",
        "timeout": 5
      }
    ]
  }
}
'@ | Set-Content -Path $hooksPath -Encoding UTF8
  $mcpPath = Join-Path $root "mcp_config.json"
  @'
{
  "mcpServers": {
    "bridge": {
      "command": "${PLUGIN_ROOT}/bin/sansheng.exe",
      "args": [
        "mcp",
        "--data-dir=${PLUGIN_DATA}"
      ]
    },
    "desk": {
      "command": "deskdive",
      "args": [
        "mcp"
      ]
    }
  }
}
'@ | Set-Content -Path $mcpPath -Encoding UTF8
  Write-Output "Updated hooks.json and mcp_config.json to native Rust binary."
}
