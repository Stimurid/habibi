# Регистрирует задачу AIYE-Ecosystem-Map (при входе, скрыто) и запускает её. Откат: Unregister-ScheduledTask AIYE-Ecosystem-Map -Confirm:$false
$py  = 'C:\Users\<user>\AppData\Local\Programs\Python\Python314\pythonw.exe'
$exe = 'C:\Users\<user>\AppData\Local\Programs\Python\Python314\python.exe'
$hid = 'C:\projects\aorus-ecosystem-live\scripts\run-hidden.pyw'
$srv = Join-Path $PSScriptRoot 'server.py'
$act = New-ScheduledTaskAction -Execute $py -Argument ('"' + $hid + '" "' + $exe + '" "' + $srv + '"')
$trg = New-ScheduledTaskTrigger -AtLogOn -User '<user>'
$set = New-ScheduledTaskSettingsSet -MultipleInstances IgnoreNew -ExecutionTimeLimit ([TimeSpan]::Zero) -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
Register-ScheduledTask -TaskName 'AIYE-Ecosystem-Map' -Action $act -Trigger $trg -Settings $set -Force | Out-Null
Start-ScheduledTask -TaskName 'AIYE-Ecosystem-Map'
'AIYE-Ecosystem-Map registered and started (127.0.0.1:8773)'

