param(
    [string]$Time = "12:00",
    [string]$TaskName = "UOB-FX-Daily-Tracker",
    [switch]$Unregister
)

$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$PythonExe = (Get-Command python -ErrorAction Stop).Source
$TrackerScript = Join-Path $ScriptDir "uob_fx_tracker.py"

if ($Unregister) {
    Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false -ErrorAction SilentlyContinue
    Write-Host "Removed scheduled task '$TaskName'."
    exit 0
}

$Action = New-ScheduledTaskAction -Execute $PythonExe -Argument "`"$TrackerScript`"" -WorkingDirectory $ScriptDir
$Trigger = New-ScheduledTaskTrigger -Daily -At $Time
$Settings = New-ScheduledTaskSettingsSet `
    -StartWhenAvailable `
    -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries `
    -RestartCount 2 `
    -RestartInterval (New-TimeSpan -Minutes 15)

Register-ScheduledTask `
    -TaskName $TaskName `
    -Action $Action `
    -Trigger $Trigger `
    -Settings $Settings `
    -Description "Daily UOB Singapore foreign exchange rate extraction with failsafes and alerts." `
    -Force | Out-Null

Write-Host "Registered Windows scheduled task '$TaskName' to run daily at $Time."
Write-Host "To test immediately: Start-ScheduledTask -TaskName '$TaskName'"
Write-Host "To remove later:     .\setup_windows_task.ps1 -Unregister"
