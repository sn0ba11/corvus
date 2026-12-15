# Stops Corvus (containers are kept, not removed) and quits Docker Desktop if nothing else needs it.
# Run hidden: powershell.exe -NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File Stop-Corvus.ps1
param(
    [switch]$Force
)

$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $MyInvocation.MyCommand.Path
. (Join-Path $Root "Corvus-Launcher.Common.ps1")
Initialize-CorvusLauncher -Root $Root -LogName "launcher.log"
$Title = "Stop Corvus"

function Stop-DockerDesktop {
    # Graceful first: newer Docker Desktop has a CLI stop. Never touch WSL itself.
    $docker = (Get-Command docker -ErrorAction SilentlyContinue | Select-Object -First 1)
    if ($docker) {
        try {
            $process = Start-Process -FilePath $docker.Source -ArgumentList @("desktop", "stop") -WindowStyle Hidden -PassThru
            if ($process.WaitForExit(90000) -and $process.ExitCode -eq 0) {
                Write-CorvusLog "Docker Desktop stopped with 'docker desktop stop'."
                return $true
            }
            Write-CorvusLog "'docker desktop stop' did not succeed; closing the Docker Desktop window instead."
        } catch {
            Write-CorvusLog "'docker desktop stop' is unavailable: $($_.Exception.Message)"
        }
    }
    $processes = @(Get-Process -Name "Docker Desktop" -ErrorAction SilentlyContinue)
    foreach ($process in $processes) { try { $process.CloseMainWindow() | Out-Null } catch {} }
    Start-Sleep -Seconds 5
    foreach ($process in @(Get-Process -Name "Docker Desktop" -ErrorAction SilentlyContinue)) {
        try { Stop-Process -Id $process.Id -Force } catch {}
    }
    Start-Sleep -Seconds 3
    return (@(Get-Process -Name "Docker Desktop" -ErrorAction SilentlyContinue).Count -eq 0)
}

try {
    Write-CorvusLog "Corvus stop requested."
    if (-not $Force) {
        $answer = Show-CorvusDialog ("Stop Corvus and free its memory?`r`n`r`nAny searches that are running will be stopped. Your investigations and settings are kept.`r`n`r`nStart Corvus again from its shortcut when you need it.") $Title "YesNo" "Question"
        if ($answer -ne [System.Windows.MessageBoxResult]::Yes) {
            Write-CorvusLog "Stop cancelled by the user."
            exit 0
        }
    }

    if (-not (Test-CorvusDockerInstalled) -or -not (Test-CorvusDockerReady)) {
        Write-CorvusLog "Docker engine is not running; nothing to stop."
        Show-CorvusDialog "Corvus is not running (Docker is already stopped)." $Title "OK" "Information" | Out-Null
        exit 0
    }

    # 'stop' (not 'down') keeps containers and volumes; restart: unless-stopped will not revive them until Start.
    $stop = Invoke-CorvusDocker @("compose", "stop")
    if ($stop.ExitCode -ne 0) {
        Write-CorvusLog "Stopping the Corvus services failed."
        Show-CorvusDialog ("Corvus could not be stopped.`r`n`r`nStep that failed: stopping the Corvus services`r`n`r`nDocker said: $(($stop.Output | Select-Object -Last 3) -join ' ')`r`n`r`nDetails were written to:`r`n$script:CorvusLogPath") $Title "OK" "Error" | Out-Null
        exit 1
    }

    # Anything left from the Corvus project (for example a service from a disabled profile).
    $leftover = Invoke-CorvusDocker @("ps", "-q", "--filter", "label=com.docker.compose.project=corvus")
    foreach ($id in @($leftover.Output | Where-Object { $_ -match '^[0-9a-f]{12,64}$' })) {
        Invoke-CorvusDocker @("stop", $id) | Out-Null
    }

    $others = Invoke-CorvusDocker @("ps", "-q")
    $otherCount = @($others.Output | Where-Object { $_ -match '^[0-9a-f]{12,64}$' }).Count
    if ($otherCount -gt 0) {
        Write-CorvusLog "$otherCount other container(s) still running; leaving Docker Desktop open."
        Show-CorvusDialog "Corvus has been stopped.`r`n`r`nDocker Desktop was left running because $otherCount other container(s) are still using it." $Title "OK" "Information" | Out-Null
        exit 0
    }

    if (Stop-DockerDesktop) {
        Show-CorvusDialog "Corvus has been stopped and Docker Desktop was closed, so its memory is free again." $Title "OK" "Information" | Out-Null
    } else {
        Show-CorvusDialog "Corvus has been stopped, but Docker Desktop did not close.`r`n`r`nTo free its memory, right-click the Docker icon in the system tray and choose Quit Docker Desktop." $Title "OK" "Warning" | Out-Null
    }
    exit 0
} catch {
    Write-CorvusLog "FAILED: $($_.Exception.Message)"
    Show-CorvusDialog ("Corvus could not be stopped.`r`n`r`n$($_.Exception.Message)`r`n`r`nDetails were written to:`r`n$script:CorvusLogPath") $Title "OK" "Error" | Out-Null
    exit 1
}
