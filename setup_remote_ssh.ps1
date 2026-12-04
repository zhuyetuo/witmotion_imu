param(
    [int]$Port = 0,
    [string]$HubHost = "192.168.2.140",
    [string]$HubUser = "toky"
)

$ErrorActionPreference = "Stop"

# Auto-detect port by known hostname if not specified
$knownPorts = @{
    "DESKTOP-LK7824S" = 2201  # 狗场电脑1-右
    "DESKTOP-AGOCJ5N" = 2202  # 狗场电脑2-左
    "DESKTOP-04F5UKK" = 2203  # 狗场电脑3-户外
    "DESKTOP-82JAHLP" = 2204  # 影棚电脑
}

if ($Port -eq 0) {
    $hn = $env:COMPUTERNAME.ToUpper()
    if ($knownPorts.ContainsKey($hn)) {
        $Port = $knownPorts[$hn]
        Write-Host "[OK] 自动识别主机名 $hn -> 隧道端口 $Port" -ForegroundColor Green
    } else {
        Write-Host "[ERR] 未识别的主机名 $hn，请手动指定端口，例如: .\setup_remote_ssh.ps1 -Port 2201" -ForegroundColor Red
        exit 1
    }
}

# Require Administrator for OpenSSH Server & Scheduled Task
$isAdmin = ([Security.Principal.WindowsPrincipal] [Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
if (-not $isAdmin) {
    Write-Host "[!] 需要管理员权限以启用 OpenSSH 服务，正在请求提权..." -ForegroundColor Yellow
    $argList = "-NoProfile -ExecutionPolicy Bypass -File `"$PSCommandPath`" -Port $Port -HubHost $HubHost -HubUser $HubUser"
    Start-Process powershell.exe -Verb RunAs -ArgumentList $argList -Wait
    exit $LASTEXITCODE
}

$HubPubKey = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIDt7M0kN6nKxTa9TcxC8duPBR/cg8vAvbCex1jduYl4n github"

Write-Host "`n=== 1/5 启用 Windows OpenSSH Server ===" -ForegroundColor Cyan
$cap = Get-WindowsCapability -Online | Where-Object Name -like 'OpenSSH.Server*'
if ($cap.State -ne 'Installed') {
    Write-Host "正在安装 OpenSSH.Server（可能需要 10~30 秒）..."
    Add-WindowsCapability -Online -Name $cap.Name | Out-Null
}
Start-Service sshd
Set-Service -Name sshd -StartupType Automatic
if (-not (Get-NetFirewallRule -Name "OpenSSH-Server-In-TCP" -ErrorAction SilentlyContinue)) {
    New-NetFirewallRule -Name "OpenSSH-Server-In-TCP" -DisplayName "OpenSSH Server (sshd)" -Enabled True -Direction Inbound -Protocol TCP -Action Allow -LocalPort 22 | Out-Null
}
Write-Host "[OK] sshd 服务已运行并设为开机自启" -ForegroundColor Green

Write-Host "`n=== 2/5 配置服务器 ($HubHost) 免密登录本机 ===" -ForegroundColor Cyan
# A) User authorized_keys
$userSsh = Join-Path $env:USERPROFILE ".ssh"
if (-not (Test-Path $userSsh)) { New-Item -ItemType Directory -Path $userSsh | Out-Null }
$userAuth = Join-Path $userSsh "authorized_keys"
if (-not (Test-Path $userAuth) -or -not ((Get-Content $userAuth -Raw) -like "*$HubPubKey*")) {
    Add-Content -Path $userAuth -Value $HubPubKey -Encoding Ascii
}

# B) Administrators authorized_keys (Windows OpenSSH requires this for admin accounts!)
$adminAuth = "C:\ProgramData\ssh\administrators_authorized_keys"
if (-not (Test-Path "C:\ProgramData\ssh")) { New-Item -ItemType Directory -Path "C:\ProgramData\ssh" | Out-Null }
if (-not (Test-Path $adminAuth) -or -not ((Get-Content $adminAuth -Raw) -like "*$HubPubKey*")) {
    Add-Content -Path $adminAuth -Value $HubPubKey -Encoding Ascii
}
icacls.exe $adminAuth /inheritance:r /grant "Administrators:F" /grant "SYSTEM:F" | Out-Null
Write-Host "[OK] 已写入公钥到 administrators_authorized_keys 和用户 .ssh/authorized_keys" -ForegroundColor Green

Write-Host "`n=== 3/5 生成本机隧道密钥并注册到 $HubUser@$HubHost ===" -ForegroundColor Cyan
$tunnelKey = Join-Path $userSsh "id_ed25519_hub"
if (-not (Test-Path $tunnelKey)) {
    cmd /c "ssh-keygen -t ed25519 -N `"`" -f `"$tunnelKey`" -C `"$($env:COMPUTERNAME)-tunnel-$Port`""
}
$pubLine = (Get-Content "$tunnelKey.pub" -Raw).Trim()
$restricted = "no-pty,no-agent-forwarding,no-X11-forwarding $pubLine"

$regFlag = "$tunnelKey.registered.$Port"
if (-not (Test-Path $regFlag)) {
    Write-Host "首次注册需要输入一次 $HubUser@$HubHost 的密码（之后永久免密）：" -ForegroundColor Yellow
    $remoteCmd = "mkdir -p ~/.ssh && chmod 700 ~/.ssh && grep -qxF '$restricted' ~/.ssh/authorized_keys 2>/dev/null || echo '$restricted' >> ~/.ssh/authorized_keys && chmod 600 ~/.ssh/authorized_keys"
    & ssh -o StrictHostKeyChecking=accept-new "$HubUser@$HubHost" $remoteCmd
    if ($LASTEXITCODE -ne 0) {
        Write-Host "[ERR] 注册公钥失败，请确认 VPN 已连接且密码正确" -ForegroundColor Red
        Read-Host "按回车键退出"
        exit 1
    }
    Set-Content -Path $regFlag -Value "ok" -Encoding Ascii
}
Write-Host "[OK] 隧道密钥已就绪" -ForegroundColor Green

Write-Host "`n=== 4/5 写入自动重连隧道脚本 ===" -ForegroundColor Cyan
$runnerDir = "C:\ProgramData\witmotion_ssh_tunnel"
if (-not (Test-Path $runnerDir)) { New-Item -ItemType Directory -Path $runnerDir | Out-Null }
$sysKey = Join-Path $runnerDir "id_ed25519_hub"
Copy-Item -Path $tunnelKey -Destination $sysKey -Force
icacls.exe $sysKey /inheritance:r /grant "SYSTEM:F" /grant "Administrators:F" | Out-Null

$sshExe = "C:\Windows\System32\OpenSSH\ssh.exe"
if (-not (Test-Path $sshExe)) { $sshExe = (Get-Command ssh.exe).Source }

$knownHosts = Join-Path $runnerDir "known_hosts"
$logFile = Join-Path $runnerDir "tunnel.log"
$runnerScript = Join-Path $runnerDir "run_tunnel.ps1"
$runnerContent = @"
`$ssh = "$sshExe"
`$key = "$sysKey"
`$kh  = "$knownHosts"
`$log = "$logFile"
`$port = $Port
`$hub = "$HubUser@$HubHost"
while (`$true) {
    "[`$(Get-Date -Format 'HH:mm:ss')] connecting `$hub -> 127.0.0.1:`$port ..." | Out-File -FilePath `$log -Append -Encoding UTF8
    try {
        & `$ssh -N -o BatchMode=yes -o ExitOnForwardFailure=yes -o ServerAliveInterval=15 -o ServerAliveCountMax=3 -o ConnectTimeout=10 -o StrictHostKeyChecking=accept-new -o UserKnownHostsFile=`$kh -i `$key -R "127.0.0.1:`${port}:127.0.0.1:22" `$hub 2>&1 | Out-File -FilePath `$log -Append -Encoding UTF8
    } catch {
        "`$_" | Out-File -FilePath `$log -Append -Encoding UTF8
    }
    Start-Sleep -Seconds 5
}
"@
Set-Content -Path $runnerScript -Value $runnerContent -Encoding UTF8

Write-Host "`n=== 5/5 注册开机自启计划任务并立即启动 ===" -ForegroundColor Cyan
$taskName = "WitMotionReverseSSH"
try { Stop-ScheduledTask -TaskName $taskName -ErrorAction SilentlyContinue } catch {}
try { Unregister-ScheduledTask -TaskName $taskName -Confirm:$false -ErrorAction SilentlyContinue } catch {}

$action = New-ScheduledTaskAction -Execute "powershell.exe" -Argument "-NoProfile -WindowStyle Hidden -ExecutionPolicy Bypass -File `"$runnerScript`""
$trigger = New-ScheduledTaskTrigger -AtStartup
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable -ExecutionTimeLimit (New-TimeSpan -Days 0) -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 1)
$principal = New-ScheduledTaskPrincipal -UserId "SYSTEM" -LogonType ServiceAccount -RunLevel Highest
Register-ScheduledTask -TaskName $taskName -Action $action -Trigger $trigger -Settings $settings -Principal $principal | Out-Null
Start-ScheduledTask -TaskName $taskName
Start-Sleep -Seconds 2

Write-Host "`n============================================" -ForegroundColor Green
Write-Host "  配置完成！本机 ($env:COMPUTERNAME) 已映射到 $HubHost : $Port" -ForegroundColor Green
Write-Host "  服务器登录命令: ssh -p $Port $env:USERNAME@127.0.0.1" -ForegroundColor Green
Write-Host "============================================`n" -ForegroundColor Green
