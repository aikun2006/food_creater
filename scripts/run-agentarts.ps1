# 云端 AgentArts 模式一键启动（试运行真实工作流）
# 前提：已把 agentarts.env.example.ps1 复制为 agentarts.env.ps1 并填写真实值
# 用法：powershell -ExecutionPolicy Bypass -File scripts\run-agentarts.ps1

$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
Set-Location $root

$envFile = Join-Path $root "agentarts.env.ps1"
if (-not (Test-Path $envFile)) {
    Write-Host "[错误] 缺少 agentarts.env.ps1。" -ForegroundColor Red
    Write-Host "  先复制模板并填写：" -ForegroundColor Yellow
    Write-Host "  Copy-Item agentarts.env.example.ps1 agentarts.env.ps1" -ForegroundColor Yellow
    exit 1
}

. $envFile

# ---- 配置校验（只校验格式，不回显密钥）----
$url = "$env:AGENTARTS_WORKFLOW_URL"
$key = "$env:AGENTARTS_API_KEY"

if ($url -notmatch '^https://.+/runtimes/.+/invocations$') {
    Write-Host "[错误] AGENTARTS_WORKFLOW_URL 格式不对。" -ForegroundColor Red
    Write-Host "  应为 https://.../runtimes/{运行时名}/invocations" -ForegroundColor Yellow
    exit 1
}
if ([string]::IsNullOrWhiteSpace($key) -or $key -like "请替换*") {
    Write-Host "[错误] AGENTARTS_API_KEY 还没填。" -ForegroundColor Red
    exit 1
}
if (-not (Test-Path ".venv\Scripts\python.exe")) {
    Write-Host "[错误] 找不到 .venv，先按 README 第 2 章创建虚拟环境。" -ForegroundColor Red
    exit 1
}
if (-not (Test-Path "frontend\dist\index.html")) {
    Write-Host "[1/2] 首次运行，构建前端页面（约 1-3 分钟）……" -ForegroundColor Cyan
    $env:CI = "true"
    pnpm --dir frontend install --frozen-lockfile
    pnpm --dir frontend run build
}

$env:MEAL_PLAN_PROVIDER = "agentarts"
Write-Host "[2/2] 云端会诊模式已就绪：http://127.0.0.1:8765/" -ForegroundColor Green
Write-Host "      建议先跑一次直连自检：.\.venv\Scripts\python.exe scripts\smoke_test.py" -ForegroundColor Gray

Start-Job { Start-Sleep -Seconds 3; Start-Process "http://127.0.0.1:8765/" } | Out-Null
.\.venv\Scripts\python.exe -m uvicorn app.main:app --host 127.0.0.1 --port 8765
