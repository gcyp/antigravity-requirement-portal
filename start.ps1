param(
    [int]$Port = 8765
)

$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $Root

$VenvPython = Join-Path $Root ".venv\Scripts\python.exe"
if (-not (Test-Path $VenvPython)) {
    Write-Host "[Init] 正在创建 Python 虚拟环境并安装依赖..." -ForegroundColor Cyan
    python -m venv (Join-Path $Root ".venv")
    & $VenvPython -m pip install -r (Join-Path $Root "requirements.txt")
}

$env:PORTAL_PORT = "$Port"

Write-Host ""
Write-Host "==========================================================" -ForegroundColor Cyan
Write-Host "  Antigravity 需求协作与审核平台 (antigravity-requirement-portal)" -ForegroundColor Cyan
Write-Host "==========================================================" -ForegroundColor Cyan

if ($env:ANTIGRAVITY_LS_ADDRESS -and $env:ANTIGRAVITY_CSRF_TOKEN) {
    Write-Host "[OK] 已继承当前 Antigravity 桌面端连接凭证 ($($env:ANTIGRAVITY_LS_ADDRESS))" -ForegroundColor Green
} else {
    Write-Host "[提示] 当前终端未检测到 ANTIGRAVITY_LS_ADDRESS 环境变量。" -ForegroundColor Yellow
    Write-Host "       将使用 data/config.json 中保存的上次凭证；如需派发到当前桌面端，建议在 Antigravity 内启动本脚本。" -ForegroundColor Yellow
}

$ips = Get-NetIPAddress -AddressFamily IPv4 -ErrorAction SilentlyContinue |
    Where-Object { $_.IPAddress -notmatch '^(127\.|169\.254\.)' -and $_.InterfaceAlias -notmatch 'Loopback|VMware|vEthernet' } |
    Select-Object -ExpandProperty IPAddress

Write-Host ""
Write-Host "本机访问:" -ForegroundColor White
Write-Host "  用户需求页: http://127.0.0.1:$Port/" -ForegroundColor Green
Write-Host "  管理员后台: http://127.0.0.1:$Port/admin  (首次默认密码: admin123)" -ForegroundColor Green

if ($ips) {
    Write-Host ""
    Write-Host "内网用户访问地址:" -ForegroundColor White
    foreach ($ip in $ips) {
        Write-Host "  http://${ip}:${Port}/" -ForegroundColor Cyan
    }
}
Write-Host "==========================================================" -ForegroundColor Cyan
Write-Host ""

& $VenvPython -m uvicorn backend.main:app --host 0.0.0.0 --port $Port
