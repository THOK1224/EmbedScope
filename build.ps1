# 构建 Windows 目录包。目标目录必须为空，避免覆盖已有交付。
param([string]$OutputDir = "dist")
$ErrorActionPreference = "Stop"
Set-Location -LiteralPath $PSScriptRoot
$python = ".\.venv\Scripts\python.exe"
if (Test-Path -LiteralPath "$OutputDir\EmbedScope") { throw "目录已存在，请用 -OutputDir 指定新位置" }
$resources = @(
    "runtime/bin:runtime/bin",
    "runtime/attach.cfg:runtime",
    "runtime/demo.svd:runtime",
    "runtime/share/openocd/scripts/interface/stlink.cfg:runtime/share/openocd/scripts/interface",
    "runtime/share/openocd/scripts/interface/jlink.cfg:runtime/share/openocd/scripts/interface",
    "runtime/share/openocd/scripts/interface/cmsis-dap.cfg:runtime/share/openocd/scripts/interface",
    "runtime/share/openocd/scripts/target/swj-dp.tcl:runtime/share/openocd/scripts/target"
)
$extra = foreach ($resource in $resources) { "--add-data"; "$PSScriptRoot/$resource" }
& $python -m PyInstaller --windowed --onedir --name EmbedScope --specpath local --workpath local/build --distpath $OutputDir --log-level WARN @extra app/window.py
if ($LASTEXITCODE) { throw "桌面端打包失败" }
$dest = Join-Path $OutputDir "EmbedScope"
& $python -m PyInstaller --onefile --name embedscope_mcp --specpath local --workpath local/build --distpath "$dest/mcp" --log-level WARN mcp/embedscope_mcp.py
if ($LASTEXITCODE) { throw "MCP 打包失败" }
Copy-Item -LiteralPath mcp/embedscope_mcp.py -Destination "$dest/mcp"
foreach ($doc in "docs/README.md","docs/verification.md","mcp/README.md") {
    if (Test-Path -LiteralPath $doc) {
        New-Item -ItemType Directory -Force -Path (Split-Path "$dest/$doc") | Out-Null
        Copy-Item -LiteralPath $doc -Destination "$dest/$doc"
    }
}
Get-Item "$dest/EmbedScope.exe","$dest/mcp/embedscope_mcp.exe" | Select-Object FullName,Length
