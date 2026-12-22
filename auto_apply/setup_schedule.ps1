$ErrorActionPreference = "Stop"

$TaskName = "Mann_AutoApply_Daily"
$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$PythonExe = Join-Path $ScriptDir ".venv\Scripts\python.exe"
$RunScript = Join-Path $ScriptDir "run_daily.py"

if (-not (Test-Path $PythonExe)) {
    Write-Error "Virtual environment python not found at $PythonExe. Create .venv first."
}

$Action = New-ScheduledTaskAction -Execute $PythonExe -Argument "`"$RunScript`"" -WorkingDirectory $ScriptDir
$TriggerMorning = New-ScheduledTaskTrigger -Daily -At 10:00AM
$TriggerAfternoon = New-ScheduledTaskTrigger -Daily -At 4:00PM
$Settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable

Register-ScheduledTask -TaskName $TaskName -Action $Action -Trigger @($TriggerMorning, $TriggerAfternoon) -Settings $Settings -Force | Out-Null
Write-Host "Registered Windows Scheduled Task '$TaskName' to run daily at 10:00 AM and 4:00 PM."
