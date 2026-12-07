param(
  [Parameter(Mandatory=$true)][string]$NssmPath,
  [string]$PythonPath = "$PSScriptRoot\..\.venv\Scripts\python.exe"
)
$ErrorActionPreference = 'Stop'
$Root = (Resolve-Path (Join-Path $PSScriptRoot '..')).Path
$PythonPath = (Resolve-Path $PythonPath).Path
if (-not (Test-Path (Join-Path $Root '.env'))) { throw 'Copy vps/.env.example to the project root .env and set VPS_API_KEY first.' }
& $NssmPath install HamzzyFX-MT5Bridge $PythonPath '-m uvicorn vps.bridge:app --host 0.0.0.0 --port 9000'
& $NssmPath set HamzzyFX-MT5Bridge AppDirectory $Root
& $NssmPath set HamzzyFX-MT5Bridge AppStdout (Join-Path $PSScriptRoot 'bridge.out.log')
& $NssmPath set HamzzyFX-MT5Bridge AppStderr (Join-Path $PSScriptRoot 'bridge.err.log')
& $NssmPath set HamzzyFX-MT5Bridge AppRotateFiles 1
& $NssmPath set HamzzyFX-MT5Bridge AppRotateOnline 1
& $NssmPath set HamzzyFX-MT5Bridge Start SERVICE_AUTO_START
Start-Service HamzzyFX-MT5Bridge
Write-Output 'HamzzyFX MT5 bridge service installed and started.'
