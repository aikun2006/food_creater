# 本地演示模式一键启动（不需要云端账号）
# 用法：powershell -ExecutionPolicy Bypass -File scripts\run-demo.ps1

$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
Set-Location $root

if (-not (Test-Path ".venv\Scripts\python.exe")) {
    Write-Host "[错误] 找不到 .venv。先按 README 第 2 章创建虚拟环境：" -ForegroundColor Red
    Write-Host "  python -m venv .venv" -ForegroundColor Yellow
    Write-Host "  .\.venv\Scripts\python.exe -m pip install -r requirements.txt" -ForegroundColor Yellow
    exit 1
}

if (-not (Test-Path "frontend\dist\index.html")) {
    Write-Host "[1/2] 首次运行，构建前端页面（约 1-3 分钟）……" -ForegroundColor Cyan
    $env:CI = "true"
    pnpm --dir frontend install --frozen-lockfile
    pnpm --dir frontend run build
    if (-not (Test-Path "frontend\dist\index.html")) {
        Write-Host "[错误] 前端构建失败，请把上面的报错发到群里。" -ForegroundColor Red
        exit 1
    }
}

$env:MEAL_PLAN_PROVIDER = "demo"
Write-Host "[2/2] 本地演示模式已就绪：http://127.0.0.1:8765/" -ForegroundColor Green
Write-Host "      （浏览器会自动打开；关闭本窗口即停止服务）" -ForegroundColor Gray

Start-Job { Start-Sleep -Seconds 3; Start-Process "http://127.0.0.1:8765/" } | Out-Null
.\.venv\Scripts\python.exe -m uvicorn app.main:app --host 127.0.0.1 --port 8765
