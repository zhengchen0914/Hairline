# build-gui.ps1 — 构建 C 阶段纯 Rust 界面（单文件、静态 CRT、无 Python 运行时）
# 用法：pwsh -File build-gui.ps1
$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $MyInvocation.MyCommand.Path
$rust = Join-Path $root 'rust'
$env:Path = "$env:USERPROFILE\.cargo\bin;$env:Path"
# 静态链接 CRT：去掉 VCRUNTIME140.dll 依赖，真正单文件
$env:RUSTFLAGS = '-C target-feature=+crt-static'
Push-Location $rust
try {
    cargo build --release -p hairline-gui
    if ($LASTEXITCODE -ne 0) { throw "cargo build 失败" }
} finally {
    Pop-Location
    Remove-Item Env:RUSTFLAGS -ErrorAction SilentlyContinue
}
$exe = Join-Path $rust 'target\release\hairline-gui.exe'
$dist = Join-Path $root 'dist'
New-Item -ItemType Directory -Force -Path $dist | Out-Null
Copy-Item $exe (Join-Path $dist 'Hairline-Rust.exe') -Force
$mb = [math]::Round((Get-Item $exe).Length / 1MB, 2)
Write-Host "built: $exe ($mb MB) -> dist\Hairline-Rust.exe"
