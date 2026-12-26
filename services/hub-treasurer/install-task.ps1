<#
Registers the Windows Scheduled Task that runs Harpagon's tick on an interval.
NOT run as part of HUB-TREASURER-001 phase 0/1 - the owner decides when to turn this on.
Safe to re-run: Register-ScheduledTask -Force replaces an existing task of the same name.

Usage (owner, manually):
  powershell -File install-task.ps1
  powershell -File install-task.ps1 -IntervalMinutes 10 -TaskName 'AIYE Hub Treasurer (Harpagon)'
#>
param(
  [string]$TaskName = 'AIYE Hub Treasurer (Harpagon)',
  [int]$IntervalMinutes = 5,
  [string]$Python = 'C:\Users\<user>\AppData\Local\Programs\Python\Python314\python.exe',
  [string]$TreasurerPy = $(Join-Path $PSScriptRoot 'treasurer.py'),
  [string]$HubRoot = 'C:\AI\llm\aiye-executor'
)

$action = New-ScheduledTaskAction -Execute $Python -Argument "`"$TreasurerPy`" tick --root `"$HubRoot`"" -WorkingDirectory $PSScriptRoot
$trigger = New-ScheduledTaskTrigger -Once -At (Get-Date) -RepetitionInterval (New-TimeSpan -Minutes $IntervalMinutes) -RepetitionDuration ([TimeSpan]::MaxValue)
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable -MultipleInstances IgnoreNew -ExecutionTimeLimit (New-TimeSpan -Minutes 2)
$principal = New-ScheduledTaskPrincipal -UserId $env:USERNAME -LogonType Interactive -RunLevel Limited

Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger -Settings $settings -Principal $principal -Force |
  Select-Object TaskName, State

Write-Host "Registered '$TaskName': ticks every $IntervalMinutes min, max 2 min per run, never overlaps itself (IgnoreNew)."
Write-Host "Verify with:  Get-ScheduledTask -TaskName '$TaskName' | Get-ScheduledTaskInfo"
Write-Host "Remove with:  Unregister-ScheduledTask -TaskName '$TaskName' -Confirm:`$false"
