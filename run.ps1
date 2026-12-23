# Tạo venv (lần đầu), cài thư viện và chạy host. Tham số được chuyển tiếp:
#   .\run.ps1 --workspace D:\code\webview
#   .\run.ps1 --host 0.0.0.0 --port 8787
$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot
if (-not (Test-Path ".venv\Scripts\python.exe")) {
    py -3 -m venv .venv
    .venv\Scripts\python.exe -m pip install -q --upgrade pip
    .venv\Scripts\python.exe -m pip install -q -e .
}
.venv\Scripts\python.exe -m codex_host @args
