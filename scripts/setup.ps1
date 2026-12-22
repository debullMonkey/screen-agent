# screen-agent 설치·설정 (Windows PowerShell 5.1)
# 실행: powershell -NoProfile -ExecutionPolicy Bypass -File .\scripts\setup.ps1
$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
Set-Location $root

if (-not (Test-Path ".venv\Scripts\python.exe")) {
    Write-Host "가상환경 만드는 중 (.venv)..."
    # Python 3.11 이상이면 된다. py 런처가 있으면 고른 버전을, 없으면 PATH의 python을 쓴다.
    $check = "import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)"
    $launcher = if (Get-Command py -ErrorAction SilentlyContinue) { "py" } else { "python" }
    & $launcher -c $check
    if ($LASTEXITCODE -ne 0) { throw "Python 3.11 이상이 필요합니다." }
    & $launcher -m venv .venv
    if ($LASTEXITCODE -ne 0) { throw "가상환경 만들기 실패" }
}
$py = (Resolve-Path ".venv\Scripts\python.exe").Path

Write-Host "의존성 설치 중..."
& $py -m pip install --disable-pip-version-check -q -r requirements.txt
if (-not $?) { throw "pip install 실패" }
Write-Host "Playwright Chromium 설치 중..."
& $py -m playwright install chromium
if (-not $?) { throw "playwright install 실패" }

# Claude Code가 이 폴더에서 화면 MCP 서버를 자동 실행하도록 .mcp.json을 절대 경로로 만든다(git에는 올리지 않는다).
# (Claude Code가 읽는 JSON이므로 BOM 없는 UTF-8로 쓴다)
$config = [ordered]@{
    mcpServers = [ordered]@{
        screen = [ordered]@{
            type    = "stdio"
            command = $py
            args    = @("-m", "agent.mcp_server")
            env     = [ordered]@{ PYTHONPATH = $root; PYTHONIOENCODING = "utf-8"; SCREEN_AGENT_ELICIT = "1" }
        }
    }
}
$json = $config | ConvertTo-Json -Depth 6
[IO.File]::WriteAllText((Join-Path $root ".mcp.json"), $json, (New-Object Text.UTF8Encoding($false)))

Write-Host ""
Write-Host "완료. 다음 단계:"
Write-Host "  1) 오프라인 점검:  .\.venv\Scripts\python.exe -m pytest"
Write-Host "  2) 이 폴더에서 claude 실행 -> /mcp 에서 'screen' 서버 승인 -> '요금제 페이지에서 Pro 가격 알려줘' 처럼 요청"
Write-Host "  3) 실제 측정:      .\.venv\Scripts\python.exe -m evals.run_all --backend claude-code --repeat 3"
