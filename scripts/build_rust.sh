#!/usr/bin/env sh
set -eu
ROOT="$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)"
cargo build --release --manifest-path "$ROOT/rust/Cargo.toml"
mkdir -p "$ROOT/bin"
cp "$ROOT/rust/target/release/sansheng" "$ROOT/bin/sansheng"
chmod +x "$ROOT/bin/sansheng"
echo "Installed native binary: $ROOT/bin/sansheng"
