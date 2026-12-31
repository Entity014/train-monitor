param([Parameter(Mandatory)][string]$DashboardIp)  # only this address may reach the agent
$d = "$HOME\train-monitor"
Remove-NetFirewallRule -DisplayName "train-monitor" -ErrorAction SilentlyContinue
New-NetFirewallRule -DisplayName "train-monitor" -Direction Inbound -Protocol TCP -LocalPort 8765 -RemoteAddress $DashboardIp -Action Allow -Profile Any | Out-Null
$py = "$env:LOCALAPPDATA\Programs\Python\Python312\pythonw.exe"
$a = New-ScheduledTaskAction -Execute $py -Argument "agent.py config.json" -WorkingDirectory $d
$t = New-ScheduledTaskTrigger -AtLogOn
$s = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit ([TimeSpan]::Zero) -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1)
Stop-ScheduledTask -TaskName "train-monitor" -ErrorAction SilentlyContinue
Register-ScheduledTask -TaskName "train-monitor" -Action $a -Trigger $t -Settings $s -Force | Out-Null
Start-ScheduledTask -TaskName "train-monitor"
Start-Sleep 3
$task = Get-ScheduledTask train-monitor
"$($task.State) limit=$($task.Settings.ExecutionTimeLimit) batteryStop=$($task.Settings.StopIfGoingOnBatteries)"
