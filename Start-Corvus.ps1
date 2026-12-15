# Starts Corvus (Docker Desktop, containers, health check) and opens it in the browser.
# Run hidden: powershell.exe -NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File Start-Corvus.ps1
param(
    [switch]$NoBrowser
)

$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $MyInvocation.MyCommand.Path
. (Join-Path $Root "Corvus-Launcher.Common.ps1")
Initialize-CorvusLauncher -Root $Root -LogName "launcher.log"

$DockerWaitSeconds = 180
$AppWaitSeconds = 120
$Title = "Corvus"
$clock = [Diagnostics.Stopwatch]::StartNew()
$script:Window = $null
$script:StatusText = $null

function New-StatusWindow {
    [xml]$xaml = @'
<Window xmlns="http://schemas.microsoft.com/winfx/2006/xaml/presentation"
        xmlns:x="http://schemas.microsoft.com/winfx/2006/xaml"
        Title="Corvus" Width="420" Height="150" ResizeMode="NoResize" Topmost="True"
        WindowStartupLocation="CenterScreen" Background="#0B0F0C" Foreground="#F4F7F2"
        FontFamily="Segoe UI" ShowInTaskbar="True">
  <Border Margin="14" Padding="18" Background="#151B17" BorderBrush="#28342B" BorderThickness="1" CornerRadius="8">
    <StackPanel VerticalAlignment="Center">
      <TextBlock Text="Starting Corvus..." FontSize="18" FontWeight="SemiBold"/>
      <TextBlock x:Name="StatusText"
                 Margin="0,8,0,12" Foreground="#9CAE9F" TextWrapping="Wrap" Text="Please wait."/>
      <ProgressBar IsIndeterminate="True" Height="6" Foreground="#8BE39B" Background="#263029" BorderThickness="0"/>
    </StackPanel>
  </Border>
</Window>
'@
    $reader = New-Object System.Xml.XmlNodeReader $xaml
    $window = [Windows.Markup.XamlReader]::Load($reader)
    $icon = Join-Path $Root "installer\OSINTWorkbench.ico"
    if (Test-Path -LiteralPath $icon -PathType Leaf) {
        try { $window.Icon = [Windows.Media.Imaging.BitmapFrame]::Create([Uri]$icon) } catch {}
    }
    $script:StatusText = $window.FindName("StatusText")
    return $window
}

# Shows the small window only when the start is not instant (or when forced), so a warm start stays invisible.
function Set-Status([string]$Text, [switch]$Force) {
    Write-CorvusLog $Text
    if (-not $script:Window -and ($Force -or $clock.ElapsedMilliseconds -gt 1500)) {
        try {
            $script:Window = New-StatusWindow
            $script:Window.Show()
        } catch {
            $script:Window = $null
        }
    }
    if ($script:Window) {
        $script:StatusText.Text = $Text
        Update-Window
    }
}

function Update-Window {
    if ($script:Window) {
        try {
            $script:Window.Dispatcher.Invoke([Action]{}, [Windows.Threading.DispatcherPriority]::Background)
        } catch {}
    }
}

function Wait-WithUi([int]$Seconds) {
    $end = [DateTime]::UtcNow.AddSeconds($Seconds)
    while ([DateTime]::UtcNow -lt $end) {
        Update-Window
        Start-Sleep -Milliseconds 250
    }
}

function Stop-WithError([string]$Step, [string]$Detail) {
    Write-CorvusLog "FAILED at step '$Step': $Detail"
    if ($script:Window) { try { $script:Window.Close() } catch {} }
    Show-CorvusDialog ("Corvus could not start.`r`n`r`nStep that failed: $Step`r`n`r`n$Detail`r`n`r`nDetails were written to:`r`n$script:CorvusLogPath") $Title "OK" "Error" | Out-Null
    exit 1
}

function Test-CorvusResponding([string]$Url) {
    try {
        $response = Invoke-WebRequest -Uri $Url -UseBasicParsing -TimeoutSec 3
        return ($response.StatusCode -ge 200 -and $response.StatusCode -lt 500)
    } catch {
        # An HTTP error status still proves the application is answering.
        if ($_.Exception.Response) { return $true }
        return $false
    }
}

try {
    Write-CorvusLog "Corvus launcher started."
    $port = Get-CorvusPort
    $url = "http://127.0.0.1:$port"
    $healthUrl = "$url/healthz"

    # Step 1: Docker engine.
    if (-not (Test-CorvusDockerInstalled)) {
        Stop-WithError "Checking Docker" "Docker Desktop was not found on this computer. Install Docker Desktop, then start Corvus again."
    }
    if (-not (Test-CorvusDockerReady)) {
        Set-Status "Starting Docker Desktop. This can take a minute or two..." -Force
        $desktop = Find-DockerDesktopExecutable
        $running = @(Get-Process -Name "Docker Desktop" -ErrorAction SilentlyContinue).Count -gt 0
        if (-not $running) {
            if (-not $desktop) {
                Stop-WithError "Starting Docker Desktop" "Docker Desktop is installed but its program could not be found. Start Docker Desktop yourself, wait until it says the engine is running, then start Corvus again."
            }
            try {
                Start-Process -FilePath $desktop | Out-Null
            } catch {
                Stop-WithError "Starting Docker Desktop" "Docker Desktop could not be opened: $($_.Exception.Message)"
            }
        }
        $deadline = [DateTime]::UtcNow.AddSeconds($DockerWaitSeconds)
        $ready = $false
        while ([DateTime]::UtcNow -lt $deadline) {
            if (Test-CorvusDockerReady) { $ready = $true; break }
            Wait-WithUi 3
        }
        if (-not $ready) {
            Stop-WithError "Waiting for Docker Desktop" "Docker Desktop did not finish starting within 3 minutes. Open Docker Desktop, wait until it reports that the engine is running, then start Corvus again."
        }
    }

    # Step 2: containers. --no-build never rebuilds; running containers are left alone.
    $enabled = Get-CorvusEnabledServices
    if ($null -eq $enabled -or $enabled.Count -eq 0) {
        Stop-WithError "Reading the Corvus configuration" "Docker Compose could not read the Corvus configuration in $Root."
    }
    $running = Get-CorvusRunningServices
    $missing = @($enabled | Where-Object { $running -notcontains $_ })
    if ($missing.Count -gt 0) { Set-Status "Starting Corvus services..." -Force } else { Set-Status "Checking Corvus services..." }
    $up = Invoke-CorvusDocker @("compose", "up", "-d", "--no-build")
    if ($up.ExitCode -ne 0) {
        Write-CorvusLog "compose up reported a problem; checking which services are running."
    }

    # Step 3: verify every enabled service; retry stragglers once.
    $running = Get-CorvusRunningServices
    $missing = @($enabled | Where-Object { $running -notcontains $_ })
    if ($missing.Count -gt 0) {
        Set-Status "Retrying: $($missing -join ', ')" -Force
        foreach ($service in $missing) {
            Invoke-CorvusDocker @("compose", "up", "-d", "--no-build", $service) | Out-Null
        }
        Wait-WithUi 3
        $running = Get-CorvusRunningServices
        $missing = @($enabled | Where-Object { $running -notcontains $_ })
    }
    if ($missing.Count -eq $enabled.Count) {
        Stop-WithError "Starting the Corvus services" "None of the Corvus services would start. Docker said: $(($up.Output | Select-Object -Last 3) -join ' ')"
    }

    # Step 3b: the app reaches tools by service name (http://maigret:8080). Containers created
    # from another Corvus folder with the same project name, or recreated outside Compose, lose
    # those names and every tool fails with "Name or service not known". Detect and repair.
    $foreignFolders = @(Get-CorvusForeignFolders)
    $unresolved = @(Get-CorvusUnresolvedServices ($running | Where-Object { $_ -ne "app" }))
    if ($foreignFolders.Count -gt 0 -or $unresolved.Count -gt 0) {
        Write-CorvusLog ("Repairing containers. Other folders: {0}. Unreachable by name: {1}" -f ($foreignFolders -join "; "), ($unresolved -join ", "))
        Set-Status "Repairing Corvus services..." -Force
        Invoke-CorvusDocker @("compose", "up", "-d", "--no-build", "--force-recreate", "--remove-orphans") | Out-Null
        Wait-WithUi 5
        $running = Get-CorvusRunningServices
        $missing = @($enabled | Where-Object { $running -notcontains $_ })
        $unresolved = @(Get-CorvusUnresolvedServices ($running | Where-Object { $_ -ne "app" }))
        if ($unresolved.Count -gt 0) {
            Write-CorvusLog "Still unreachable by name after repair: $($unresolved -join ', ')"
            $missing = @($missing + $unresolved | Select-Object -Unique)
        }
        if ($foreignFolders.Count -gt 0) {
            Show-CorvusDialog ("Some Corvus containers had been started from another folder:`r`n`r`n" + ($foreignFolders -join "`r`n") + "`r`n`r`nThey have been replaced with the installed copy. Do not run 'docker compose' in that folder, or the two copies will mix again.") $Title "OK" "Warning" | Out-Null
        }
    }

    # Step 4: wait for the application.
    $answering = Test-CorvusResponding $healthUrl
    if (-not $answering) {
        Set-Status "Waiting for Corvus to respond..." -Force
        $deadline = [DateTime]::UtcNow.AddSeconds($AppWaitSeconds)
        while ([DateTime]::UtcNow -lt $deadline) {
            if (Test-CorvusResponding $healthUrl) { $answering = $true; break }
            Wait-WithUi 2
        }
    }
    if (-not $answering) {
        Stop-WithError "Waiting for Corvus to respond" "Corvus did not answer at $url within 2 minutes. Open Docker Desktop and check that the 'corvus' containers are running."
    }

    # Step 5: open the browser.
    if ($script:Window) { try { $script:Window.Close() } catch {} }
    if (-not $NoBrowser) {
        Start-Process -FilePath (Join-Path $env:WINDIR "explorer.exe") -ArgumentList $url
    }
    Write-CorvusLog "Corvus is ready at $url."

    if ($missing.Count -gt 0) {
        Write-CorvusLog "Services not running: $($missing -join ', ')"
        Show-CorvusDialog ("Corvus is open, but these services did not start:`r`n`r`n" + ($missing -join "`r`n") + "`r`n`r`nSearches that use them will not work. Check Docker Desktop for the reason, or try Corvus again later.") $Title "OK" "Warning" | Out-Null
    }
    exit 0
} catch {
    Stop-WithError "Starting Corvus" $_.Exception.Message
}
