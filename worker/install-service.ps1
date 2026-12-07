param(
  [Parameter(Mandatory=$true)][string]$NssmPath,
  [string]$PythonPath = "$PSScriptRoot\..\.venv\Scripts\python.exe"
)
$ErrorActionPreference = 'Stop'
$Root = (Resolve-Path (Join-Path $PSScriptRoot '..')).Path
$PythonPath = (Resolve-Path $PythonPath).Path
$WorkerEnv = Join-Path $PSScriptRoot '.env'
if (-not (Test-Path $WorkerEnv)) { throw 'Copy worker/.env.example to worker/.env and set WORKER_API_URL and WORKER_API_KEY first.' }
& $NssmPath install HamzzyFX-MT5Worker $PythonPath (Join-Path $Root 'worker.py')
& $NssmPath set HamzzyFX-MT5Worker AppDirectory $Root
& $NssmPath set HamzzyFX-MT5Worker AppStdout (Join-Path $PSScriptRoot 'worker.out.log')
& $NssmPath set HamzzyFX-MT5Worker AppStderr (Join-Path $PSScriptRoot 'worker.err.log')
& $NssmPath set HamzzyFX-MT5Worker AppRotateFiles 1
& $NssmPath set HamzzyFX-MT5Worker AppRotateOnline 1
& $NssmPath set HamzzyFX-MT5Worker Start SERVICE_AUTO_START
Start-Service HamzzyFX-MT5Worker
Write-Output 'HAMZZYFX outbound MT5 Worker installed and started.'
