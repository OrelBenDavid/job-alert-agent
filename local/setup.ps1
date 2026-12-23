# Sets up the Workday check on this PC. Safe to run again, e.g. to change the
# Telegram token. To remove it: Unregister-ScheduledTask 'Job alert - Workday'
# and delete the folder below.
param(
    [string]$Base = (Join-Path $HOME 'job-alert-workday'),
    [string]$Remote = 'https://github.com/OrelBenDavid/job-alert-agent.git'
)
$ErrorActionPreference = 'Stop'
$taskName = 'Job alert - Workday'
$repo = Join-Path $Base 'repo'
$python = Join-Path $Base 'venv\Scripts\python.exe'

function Assert-Ok($what) { if ($LASTEXITCODE) { throw "$what failed" } }

New-Item -ItemType Directory -Force $Base | Out-Null

if (-not (Test-Path (Join-Path $repo '.git'))) {
    Write-Host 'Downloading the bot...'
    git clone --quiet -c core.autocrlf=true $Remote $repo
    Assert-Ok 'git clone'
}
$check = Join-Path $repo 'local\workday_check.ps1'
if (-not (Test-Path $check)) {
    throw 'The copy of the bot has no Workday check. Merge its pull request, delete the repo folder and run this again.'
}

if (-not (Test-Path $python)) {
    Write-Host 'Preparing Python...'
    py -3 -m venv (Join-Path $Base 'venv')
    Assert-Ok 'creating the Python environment'
}
& $python -m pip install --quiet --disable-pip-version-check -r (Join-Path $repo 'local\requirements.txt')
Assert-Ok 'installing Python packages'

$token = Read-Host 'Telegram bot token (hidden while you type)' -AsSecureString
$chat = (Read-Host 'Telegram chat ID').Trim()
$saved = New-Object System.Management.Automation.PSCredential($chat, $token)

# Checks both values without sending a message. The error is replaced because
# the original would print the URL, which contains the token.
try {
    $api = 'https://api.telegram.org/bot' + $saved.GetNetworkCredential().Password.Trim()
    Invoke-RestMethod "$api/getChat?chat_id=$chat" | Out-Null
} catch {
    throw 'Telegram did not accept that token and chat ID. Nothing was saved.'
}
$saved | Export-Clixml (Join-Path $Base 'telegram.xml')

$action = New-ScheduledTaskAction -Execute 'powershell.exe' -Argument (
    "-NoProfile -NonInteractive -WindowStyle Hidden -ExecutionPolicy Bypass -File `"$check`"")
$trigger = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) `
    -RepetitionInterval (New-TimeSpan -Hours 3)
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -RunOnlyIfNetworkAvailable `
    -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
    -ExecutionTimeLimit (New-TimeSpan -Minutes 20) -MultipleInstances IgnoreNew
Register-ScheduledTask -TaskName $taskName -Action $action -Trigger $trigger `
    -Settings $settings -Force | Out-Null

Write-Host "Done. The first check starts in a minute, then every 3 hours while you are signed in."
Write-Host "Log: $(Join-Path $Base 'log.txt')"
