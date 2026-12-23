# Runs one Workday check. Started by the scheduled task; see setup.ps1.
$base = Split-Path (Split-Path $PSScriptRoot)
$log = Join-Path $base 'log.txt'

# The credentials file is encrypted for this Windows user on this PC.
$saved = Import-Clixml (Join-Path $base 'telegram.xml')
$env:TELEGRAM_CHAT_ID = $saved.UserName
$env:TELEGRAM_BOT_TOKEN = $saved.GetNetworkCredential().Password.Trim()

if ((Test-Path $log) -and (Get-Item $log).Length -gt 1MB) {
    Move-Item $log "$log.old" -Force
}

# Through cmd, because Windows PowerShell 5.1 turns redirected stderr into errors.
$python = Join-Path $base 'venv\Scripts\python.exe'
$script = Join-Path $PSScriptRoot 'workday_check.py'
cmd /c "`"`"$python`" `"$script`" >> `"$log`" 2>&1`""
exit $LASTEXITCODE
