# build.ps1 — 构建 Rust 内核并安装为 Python 扩展
# 用法： .\rust\build.ps1 [-Python <path-to-python.exe>]

param(
    [string]$Python = $env:PYO3_PYTHON
)

$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot

if (-not $Python) {
    # 尝试常见位置
    $candidates = @(
        "$env:USERPROFILE\.dsh\dsh-runtimes\dsh-primary-runtime\dependencies\python\python.exe",
        (Get-Command python -ErrorAction SilentlyContinue).Source
    ) | Where-Object { $_ -and (Test-Path $_) }
    if ($candidates.Count -eq 0) {
        throw "找不到 Python，请用 -Python 指定路径"
    }
    $Python = $candidates[0]
}

$env:PYO3_PYTHON = $Python
Write-Host "PYO3_PYTHON = $Python"

Push-Location $PSScriptRoot
try {
    cargo build --release
    if ($LASTEXITCODE -ne 0) { throw "cargo build 失败" }
} finally {
    Pop-Location
}

$dll = Join-Path $PSScriptRoot 'target\release\hairline_core.dll'
$pyd = Join-Path $root 'hairline_core.pyd'
Copy-Item $dll $pyd -Force
Write-Host "已安装: $pyd"

& $Python -c "import hairline_core as hc; print('import ok, version', hc.__version__)"
