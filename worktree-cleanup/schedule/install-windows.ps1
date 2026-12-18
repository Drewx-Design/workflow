[CmdletBinding(SupportsShouldProcess = $true)]
param(
    [string]$ConfigPath = (Join-Path $env:USERPROFILE '.claude\worktree-sweep\config.json')
)

$ErrorActionPreference = 'Stop'
$nodePath = (Get-Command node -CommandType Application).Source
$sweepPath = [System.IO.Path]::GetFullPath((Join-Path $PSScriptRoot '..\sweep.mjs'))
$configFullPath = [System.IO.Path]::GetFullPath($ConfigPath)
$arguments = '"{0}" --apply --config "{1}"' -f $sweepPath, $configFullPath

$action = New-ScheduledTaskAction -Execute $nodePath -Argument $arguments
$trigger = New-ScheduledTaskTrigger -Daily -At '03:30'
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -MultipleInstances IgnoreNew
$principal = New-ScheduledTaskPrincipal -UserId $env:USERNAME -LogonType Interactive

if ($PSCmdlet.ShouldProcess('Worktree sweep', 'Register scheduled task')) {
    $task = Register-ScheduledTask -TaskName 'Worktree sweep' -Action $action -Trigger $trigger -Settings $settings -Principal $principal -Force
    $action = $task.Actions
    $trigger = $task.Triggers
    $settings = $task.Settings
}

$action | Format-List Execute, Arguments
$trigger | Format-List StartBoundary, DaysInterval, Enabled
$settings | Format-List StartWhenAvailable, MultipleInstances
