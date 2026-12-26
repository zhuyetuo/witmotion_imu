param(
    [string]$TaskName = "WitMotionRecord",
    [string]$WorkDir = "D:\witmotion_imu",
    [string]$BashCmd = "",
    [string]$LogName = "remote_record.log"
)
$ErrorActionPreference = "Stop"
$bash = @(
    "C:\Program Files\Git\bin\bash.exe",
    "C:\Program Files\Git\usr\bin\bash.exe",
    "C:\msys64\usr\bin\bash.exe",
    "$env:LOCALAPPDATA\Programs\Git\bin\bash.exe"
) | Where-Object { Test-Path $_ } | Select-Object -First 1
if (-not $bash) {
    $git = (Get-Command git.exe -ErrorAction SilentlyContinue).Source
    if ($git) {
        $cand = Join-Path (Split-Path (Split-Path $git)) "bin\bash.exe"
        if (Test-Path $cand) { $bash = $cand }
    }
}
if (-not $bash) { throw "bash.exe not found" }

# Convert Windows WorkDir (e.g. C:\Users\user\Downloads\witmotion_imu) to POSIX (/c/Users/...)
$posixDir = "/" + $WorkDir.Substring(0, 1).ToLower() + ($WorkDir.Substring(2) -replace '\\', '/')

$logDir = Join-Path $WorkDir "logs"
if (-not (Test-Path $logDir)) { New-Item -ItemType Directory -Path $logDir | Out-Null }
$logFile = Join-Path $logDir $LogName
$runSh = Join-Path $logDir "$TaskName.sh"
$runBat = Join-Path $logDir "$TaskName.bat"

$shContent = "#!/bin/bash`nexport PYTHONIOENCODING=utf-8`nexport PYTHONUTF8=1`ncd `"$posixDir`"`nexec env $BashCmd >> `"logs/$LogName`" 2>&1`n"
[System.IO.File]::WriteAllText($runSh, $shContent, [System.Text.UTF8Encoding]::new($false))
$batContent = "@echo off`r`ncd /d `"$WorkDir`"`r`n`"$bash`" -l `"$posixDir/logs/$TaskName.sh`"`r`n"
[System.IO.File]::WriteAllText($runBat, $batContent, [System.Text.Encoding]::ASCII)
"" | Set-Content -Path $logFile -Encoding UTF8

cmd /c "schtasks /Delete /TN $TaskName /F >nul 2>&1"
cmd /c "schtasks /Create /TN $TaskName /SC ONCE /ST 23:59 /IT /RL HIGHEST /F /TR $runBat"
if ($LASTEXITCODE -ne 0) { throw "schtasks Create failed: $LASTEXITCODE" }
$st = New-ScheduledTaskSettingsSet -ExecutionTimeLimit ([TimeSpan]::Zero) -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
Set-ScheduledTask -TaskName $TaskName -Settings $st | Out-Null
cmd /c "schtasks /Run /TN $TaskName"
Write-Host "STARTED $TaskName (bash=$bash dir=$WorkDir)"
Start-Sleep -Seconds 10
if (Test-Path $logFile) {
    Get-Content $logFile -Tail 30
}
