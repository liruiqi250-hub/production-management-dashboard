param(
  [ValidateRange(1,65535)][int]$Port = 8769,
  [string]$RestoreFrom,
  [switch]$RegisterOnly,
  [switch]$StageWeb
)
$ErrorActionPreference = 'Stop'
$workspacePath = [IO.Path]::GetFullPath((Split-Path -Parent $PSScriptRoot))
$identity = [Security.Principal.WindowsIdentity]::GetCurrent()
if (-not ([Security.Principal.WindowsPrincipal]::new($identity)).IsInRole([Security.Principal.WindowsBuiltinRole]::Administrator)) {
  throw '安装或还原开机触发器需要以当前业务账号同意 Windows 管理员确认。'
}
$identityName = $identity.Name
$account = $identityName.Split('\')[-1]
$suffix = if ($Port -eq 8769) { '' } else { '-' + $Port }
$workerName = 'Codex-ProductionDashboard-' + $account + $suffix
$webName = 'Codex-ProductionDashboard-Web-' + $account + $suffix
$taskNames = @($webName,$workerName)
$privatePath = Join-Path $workspacePath 'private'
$marker = Join-Path $privatePath "startup_web_${Port}.json"
$backupRoot = Join-Path $privatePath 'startup_backups'
$checkPath = Join-Path $PSScriptRoot 'ensure_dashboard_running.py'
$pythonwPath = Join-Path $workspacePath 'vendor\python\pythonw.exe'
$webArgs = '-X utf8 -B "' + $checkPath + '" --desktop-worker --port ' + $Port
$workerArgs = '-X utf8 -B -m app.desktop_worker'
$scheduler = New-Object -ComObject 'Schedule.Service'
$scheduler.Connect()
$taskFolder = $scheduler.GetFolder('\')

function Get-OwnedTask([string]$Name) {
  $task = Get-ScheduledTask -TaskName $Name -TaskPath '\' -ErrorAction SilentlyContinue
  if (-not $task) { return }
  $argsValue = $task.Actions[0].Arguments
  $legacy = $Name -eq $workerName -and (
    $argsValue -eq ('-X utf8 -B "' + $checkPath + '" --port ' + $Port) -or
    ($argsValue -and $argsValue.Contains((Join-Path $PSScriptRoot 'start_dashboard_V0.2.0.ps1')))
  )
  $match = $task.Actions.Count -eq 1 -and (
    ($task.Actions[0].Execute -eq $pythonwPath -and $task.Actions[0].WorkingDirectory -eq $workspacePath -and
     (($Name -eq $webName -and $argsValue -eq $webArgs) -or ($Name -eq $workerName -and $argsValue -eq $workerArgs))) -or
    ($legacy -and ($task.Actions[0].WorkingDirectory -eq $workspacePath -or -not $task.Actions[0].WorkingDirectory)))
  if (-not $match) { throw "同名任务不属于本工作区，已停止：$Name" }
  return $task
}
function Restore-Startup([string]$Path) {
  $saved = Get-Content -LiteralPath (Join-Path $Path 'manifest.json') -Raw -Encoding UTF8 | ConvertFrom-Json
  if ($saved.workspace -ne $workspacePath -or $saved.port -ne $Port -or $saved.sid -ne $identity.User.Value) {
    throw '备份工作区、端口或账号不匹配。'
  }
  foreach ($name in $taskNames) {
    $present = Get-OwnedTask $name
    $xmlFile = Join-Path $Path ($name + '.xml')
    if (Test-Path -LiteralPath $xmlFile) {
      Register-ScheduledTask -TaskPath '\' -TaskName $name -Xml ([IO.File]::ReadAllText($xmlFile)) -Force | Out-Null
      $taskFolder.GetTask($name).SetSecurityDescriptor([IO.File]::ReadAllText((Join-Path $Path ($name + '.sddl'))),0)
    } elseif ($present) {
      Unregister-ScheduledTask -TaskName $name -TaskPath '\' -Confirm:$false
    }
  }
  if ($saved.marker) {
    Copy-Item -LiteralPath (Join-Path $Path 'marker.json') -Destination $marker -Force
  } elseif (Test-Path -LiteralPath $marker) {
    Remove-Item -LiteralPath $marker
  }
}
if ($RestoreFrom) {
  $restorePath = (Resolve-Path -LiteralPath $RestoreFrom).Path
  if (-not $restorePath.StartsWith(($backupRoot + '\'),[StringComparison]::OrdinalIgnoreCase)) { throw '还原目录不属于本项目启动配置备份。' }
  Restore-Startup $restorePath
  Write-Output ('已还原启动配置：' + $restorePath)
  return
}
foreach ($file in @($checkPath,$pythonwPath,(Join-Path $workspacePath 'app\desktop_worker.py'))) {
  if (-not (Test-Path -LiteralPath $file -PathType Leaf)) { throw ('所需启动文件不存在：' + $file) }
}
$backup = Join-Path $backupRoot ((Get-Date -Format yyyyMMdd-HHmmss-fff) + '-' + [guid]::NewGuid().ToString('N').Substring(0,8))
New-Item -ItemType Directory -Path $backup -Force | Out-Null
$hadMarker = Test-Path -LiteralPath $marker -PathType Leaf
if ($hadMarker) { Copy-Item -LiteralPath $marker -Destination (Join-Path $backup 'marker.json') }
foreach ($name in $taskNames) {
  if (Get-OwnedTask $name) {
    [IO.File]::WriteAllText((Join-Path $backup ($name + '.xml')), (Export-ScheduledTask -TaskName $name -TaskPath '\'), [Text.Encoding]::Unicode)
    [IO.File]::WriteAllText((Join-Path $backup ($name + '.sddl')), $taskFolder.GetTask($name).GetSecurityDescriptor(7))
  }
}
@{workspace=$workspacePath;port=$Port;sid=$identity.User.Value;marker=$hadMarker} | ConvertTo-Json | Set-Content -LiteralPath (Join-Path $backup 'manifest.json') -Encoding UTF8
$login = New-ScheduledTaskTrigger -AtLogOn -User $identityName
$boot = New-ScheduledTaskTrigger -AtStartup
$periodic = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) -RepetitionInterval (New-TimeSpan -Minutes 5)
$settingsArguments = @{StartWhenAvailable=$true;AllowStartIfOnBatteries=$true;DontStopIfGoingOnBatteries=$true;MultipleInstances='IgnoreNew';ExecutionTimeLimit=[TimeSpan]::Zero}
$settings = New-ScheduledTaskSettingsSet @settingsArguments
$workerSettings = New-ScheduledTaskSettingsSet @settingsArguments -Disable:$StageWeb
try {
  $webPrincipal = New-ScheduledTaskPrincipal -UserId $identityName -LogonType S4U -RunLevel Limited
  $webAction = New-ScheduledTaskAction -Execute $pythonwPath -Argument $webArgs -WorkingDirectory $workspacePath
  $workerPrincipal = New-ScheduledTaskPrincipal -UserId $identityName -LogonType Interactive -RunLevel Limited
  $workerAction = New-ScheduledTaskAction -Execute $pythonwPath -Argument $workerArgs -WorkingDirectory $workspacePath
  @{web_task=$webName;worker_task=$workerName} | ConvertTo-Json | Set-Content -LiteralPath $marker -Encoding UTF8
  Register-ScheduledTask -TaskPath '\' -TaskName $webName -Action $webAction -Trigger @($boot,$periodic) -Principal $webPrincipal -Settings $settings -Description '生产网页在开机后运行，每五分钟核对工作区、版本和模式。' -Force | Out-Null
  Register-ScheduledTask -TaskPath '\' -TaskName $workerName -Action $workerAction -Trigger @($login,$periodic) -Principal $workerPrincipal -Settings $workerSettings -Description '用户登录后处理生产看板的桌面操作。' -Force | Out-Null
  # 同一用户手动打开看板时可以请求后台任务启动。
  $registered = $taskFolder.GetTask($webName)
  # 任务计划程序可能把账号显式 ACE 放在继承条目之后。保持系统原顺序，只补充同一账号运行权。
  $access = [Security.AccessControl.RawSecurityDescriptor]::new($registered.GetSecurityDescriptor(7))
  $accountAce = $access.DiscretionaryAcl | Where-Object {
    $_ -is [Security.AccessControl.CommonAce] -and $_.AceQualifier -eq 'AccessAllowed' -and $_.SecurityIdentifier -eq $identity.User
  } | Select-Object -First 1
  if ($accountAce) { $accountAce.AccessMask = $accountAce.AccessMask -bor 0x1200A9 }
  else {
    $ace = [Security.AccessControl.CommonAce]::new('None','AccessAllowed',0x1200A9,$identity.User,$false,$null)
    $access.DiscretionaryAcl.InsertAce(0,$ace)
  }
  $registered.SetSecurityDescriptor($access.GetSddlForm([Security.AccessControl.AccessControlSections]::Access),0)
  if (-not $RegisterOnly) {
    Start-ScheduledTask -TaskPath '\' -TaskName $webName
    if (-not $StageWeb) { Start-ScheduledTask -TaskPath '\' -TaskName $workerName }
  }
} catch {
  Restore-Startup $backup
  throw
}
Write-Output ('开机网页任务：' + $webName)
Write-Output ('登录桌面任务：' + $workerName)
Write-Output ('启动配置原件：' + $backup)
