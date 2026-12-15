# Shared helpers for Start-Corvus.ps1 and Stop-Corvus.ps1. Dot-source only.
Add-Type -AssemblyName PresentationFramework
Add-Type -AssemblyName PresentationCore
Add-Type -AssemblyName WindowsBase

$script:CorvusRoot = $null
$script:CorvusLogPath = $null

function Initialize-CorvusLauncher([string]$Root, [string]$LogName) {
    $script:CorvusRoot = $Root
    # The installer lays out <install root>\app (this folder) next to <install root>\installer.
    $parent = Split-Path -Parent $Root
    $logRoot = if ($parent -and (Test-Path -LiteralPath (Join-Path $parent "installer") -PathType Container)) {
        Join-Path $parent "logs"
    } else {
        Join-Path $Root "logs"
    }
    try {
        New-Item -ItemType Directory -Path $logRoot -Force | Out-Null
        $script:CorvusLogPath = Join-Path $logRoot $LogName
        if ((Test-Path -LiteralPath $script:CorvusLogPath) -and ((Get-Item -LiteralPath $script:CorvusLogPath).Length -gt 524288)) {
            Move-Item -LiteralPath $script:CorvusLogPath -Destination ($script:CorvusLogPath + ".old") -Force
        }
    } catch {
        $script:CorvusLogPath = $null
    }
}

function Write-CorvusLog([string]$Message) {
    if (-not $script:CorvusLogPath) { return }
    try {
        $line = "[{0}] {1}" -f ([DateTime]::UtcNow.ToString("o")), $Message
        Add-Content -LiteralPath $script:CorvusLogPath -Value $line -Encoding UTF8
    } catch {}
}

function Show-CorvusDialog([string]$Text, [string]$Title, [string]$Buttons = "OK", [string]$Image = "Information") {
    return [System.Windows.MessageBox]::Show(
        $Text, $Title,
        [System.Windows.MessageBoxButton]::$Buttons,
        [System.Windows.MessageBoxImage]::$Image
    )
}

function Get-CorvusPort {
    $port = "8000"
    $envPath = Join-Path $script:CorvusRoot ".env"
    if (Test-Path -LiteralPath $envPath -PathType Leaf) {
        foreach ($line in Get-Content -LiteralPath $envPath) {
            if ($line -match '^\s*OSINT_PORT\s*=\s*(\d{1,5})\s*$') {
                $candidate = [int]$Matches[1]
                if ($candidate -ge 1 -and $candidate -le 65535) { $port = [string]$candidate }
            }
        }
    }
    return $port
}

# Runs a native command in the install root and never throws. Returns ExitCode and Output (string array).
function Invoke-CorvusNative([string]$FilePath, [string[]]$Arguments) {
    Push-Location $script:CorvusRoot
    $previousPreference = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    try {
        $output = & $FilePath @Arguments 2>&1
        $exitCode = $LASTEXITCODE
    } catch {
        $output = @($_.Exception.Message)
        $exitCode = 1
    } finally {
        $ErrorActionPreference = $previousPreference
        Pop-Location
    }
    $lines = @($output | ForEach-Object { ([string]$_).TrimEnd() } | Where-Object { $_ })
    return [pscustomobject]@{ ExitCode = $exitCode; Output = $lines }
}

function Invoke-CorvusDocker([string[]]$Arguments) {
    Write-CorvusLog ("docker " + ($Arguments -join " "))
    $result = Invoke-CorvusNative "docker" $Arguments
    if ($result.ExitCode -ne 0) {
        Write-CorvusLog ("exit code {0}: {1}" -f $result.ExitCode, (($result.Output | Select-Object -Last 8) -join " | "))
    }
    return $result
}

function Test-CorvusDockerInstalled {
    return [bool](Get-Command docker -ErrorAction SilentlyContinue)
}

function Test-CorvusDockerReady {
    $result = Invoke-CorvusNative "docker" @("info", "--format", "{{.ServerVersion}}")
    return ($result.ExitCode -eq 0 -and -not [string]::IsNullOrWhiteSpace(($result.Output -join "")))
}

function Find-DockerDesktopExecutable {
    $candidates = New-Object Collections.Generic.List[string]
    foreach ($registryPath in @(
        "HKLM:\SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\Docker Desktop.exe",
        "HKCU:\SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\Docker Desktop.exe"
    )) {
        try {
            $registered = (Get-Item -LiteralPath $registryPath -ErrorAction Stop).GetValue("")
            if ($registered) { $candidates.Add([string]$registered) }
        } catch {}
    }
    foreach ($candidate in @(
        $(if ($env:ProgramW6432) { Join-Path $env:ProgramW6432 "Docker\Docker\Docker Desktop.exe" }),
        $(if ($env:ProgramFiles) { Join-Path $env:ProgramFiles "Docker\Docker\Docker Desktop.exe" }),
        $(if (${env:ProgramFiles(x86)}) { Join-Path ${env:ProgramFiles(x86)} "Docker\Docker\Docker Desktop.exe" }),
        $(if ($env:LOCALAPPDATA) { Join-Path $env:LOCALAPPDATA "Docker\Docker Desktop.exe" })
    )) {
        if ($candidate) { $candidates.Add([string]$candidate) }
    }
    foreach ($candidate in $candidates) {
        if (Test-Path -LiteralPath $candidate -PathType Leaf) { return [IO.Path]::GetFullPath($candidate) }
    }
    return $null
}

function Get-CorvusEnabledServices {
    $result = Invoke-CorvusDocker @("compose", "config", "--services")
    if ($result.ExitCode -ne 0) { return $null }
    return @($result.Output | ForEach-Object { $_.Trim() } | Where-Object { $_ -match '^[A-Za-z0-9][A-Za-z0-9_.-]*$' })
}

function Get-CorvusRunningServices {
    $result = Invoke-CorvusDocker @("compose", "ps", "--status", "running", "--services")
    if ($result.ExitCode -ne 0) { return @() }
    return @($result.Output | ForEach-Object { $_.Trim() } | Where-Object { $_ -match '^[A-Za-z0-9][A-Za-z0-9_.-]*$' })
}

function Get-CorvusForeignFolders {
    # Folders other than this install that created containers in the 'corvus' Compose project.
    $ids = Invoke-CorvusDocker @("ps", "-a", "-q", "--filter", "label=com.docker.compose.project=corvus")
    if ($ids.ExitCode -ne 0 -or -not $ids.Output) { return @() }
    $result = Invoke-CorvusDocker (@("inspect", "--format", "{{json .Config.Labels}}") + @($ids.Output))
    if ($result.ExitCode -ne 0) { return @() }
    $here = [IO.Path]::GetFullPath($script:CorvusRoot).TrimEnd("\", "/")
    $folders = New-Object Collections.Generic.HashSet[string]([StringComparer]::OrdinalIgnoreCase)
    foreach ($line in $result.Output) {
        try { $labels = $line | ConvertFrom-Json } catch { continue }
        $dir = [string]$labels.'com.docker.compose.project.working_dir'
        if (-not $dir) { continue }
        try { $full = [IO.Path]::GetFullPath($dir).TrimEnd("\", "/") } catch { $full = $dir }
        if (-not [string]::Equals($full, $here, [StringComparison]::OrdinalIgnoreCase)) { $null = $folders.Add($full) }
    }
    return @($folders)
}

function Get-CorvusUnresolvedServices([string[]]$Services) {
    # Service names the app container cannot resolve on its own networks.
    $names = @($Services | Where-Object { $_ -match '^[A-Za-z0-9][A-Za-z0-9_.-]*$' })
    if ($names.Count -eq 0) { return @() }
    $code = "import socket,sys`nbad=[]`nfor h in sys.argv[1:]:`n    try: socket.getaddrinfo(h, None)`n    except OSError: bad.append(h)`nprint(' '.join(bad))"
    $result = Invoke-CorvusDocker (@("compose", "exec", "-T", "app", "python", "-c", $code) + $names)
    if ($result.ExitCode -ne 0) { return @() }
    $line = ($result.Output | Select-Object -Last 1)
    if (-not $line) { return @() }
    return @(([string]$line).Split(" ", [StringSplitOptions]::RemoveEmptyEntries))
}

