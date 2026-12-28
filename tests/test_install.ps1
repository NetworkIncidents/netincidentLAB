# Tests for scripts/install.ps1: what a learner sees on PCs with something missing.
# Nothing is installed or changed: Windows, WSL and Docker are pretended.
#
#   powershell -ExecutionPolicy Bypass -File tests\test_install.ps1
#
# Runs in Windows PowerShell 5.1 (what learners have) and in PowerShell 7.
$ErrorActionPreference = "Continue"
$script = [IO.File]::ReadAllText((Join-Path $PSScriptRoot "..\scripts\install.ps1"))
$failures = 0

# A folder that looks like Program Files, with or without WSL and Docker Desktop in it
function New-Pc([switch]$Wsl, [switch]$Desktop) {
    $d = Join-Path ([IO.Path]::GetTempPath()) ("nil-" + [guid]::NewGuid().ToString("N"))
    New-Item -ItemType Directory -Force "$d\WSL", "$d\Docker\Docker\resources\bin" | Out-Null
    if ($Wsl) { Set-Content "$d\WSL\wsl.exe" "" }
    if ($Desktop) { Set-Content "$d\Docker\Docker\Docker Desktop.exe" "" }
    return $d
}

# Run the installer on a pretended PC and return what it prints.
function Invoke-Installer([hashtable]$pc) {
    $d = @{ build = 26100; ram = 16; free = 100; hypervisor = $true; firmware = $true; model = "Laptop"; wsl = $true
            desktop = $true; docker = "running"; features = @("VirtualMachinePlatform"); down = @(); mem = 8; existing = ""
            port = ""; busy = $false; env = @{}; pull = 0; run = 0 }
    foreach ($k in $pc.Keys) { $d[$k] = $pc[$k] }
    $global:Fake = $d
    $global:Calls = New-Object System.Collections.ArrayList
    $save = @{ ProgramFiles = $env:ProgramFiles; LOCALAPPDATA = $env:LOCALAPPDATA; Path = $env:Path }
    $env:ProgramFiles = New-Pc -Wsl:$d.wsl -Desktop:$d.desktop
    $env:LOCALAPPDATA = $env:ProgramFiles
    $env:Path = "$env:ProgramFiles\nothing"   # not System32: GitHub's Windows machines have a real docker.exe there
    $env:NETINCIDENTLAB_NO_BROWSER = "1"
    foreach ($k in $d.env.Keys) { Set-Item "env:$k" $d.env[$k] }

    function Get-CimInstance($Class, $Filter) {
        switch ($Class) {
            "Win32_OperatingSystem" { [pscustomobject]@{ BuildNumber = "$($Fake.build)"; Caption = "Microsoft Windows 11 Pro"; TotalVisibleMemorySize = $Fake.ram * 1MB } }
            "Win32_LogicalDisk" { [pscustomobject]@{ FreeSpace = $Fake.free * 1GB } }
            "Win32_ComputerSystem" { [pscustomobject]@{ HypervisorPresent = $Fake.hypervisor; Manufacturer = "Contoso"; Model = $Fake.model } }
            "Win32_Processor" { [pscustomobject]@{ VirtualizationFirmwareEnabled = $Fake.firmware } }
            "Win32_OptionalFeature" { [pscustomobject]@{ InstallState = $(if ($Fake.features | Where-Object { $Filter -match "'$_'" }) { 1 } else { 2 }) } }
        }
    }
    function Start-Process($FilePath) {
        [void]$Calls.Add("start $FilePath")
        if ($FilePath -like "*Docker Desktop.exe") { $Fake.docker = "running"; return }
        $p = [pscustomobject]@{ Handle = 1; ExitCode = $(if ($Fake.wsl) { 0 } else { 1 }) }
        $p | Add-Member ScriptMethod WaitForExit { $true } -PassThru | Add-Member ScriptMethod Kill { } -PassThru
    }
    function Invoke-WebRequest($Uri) { if ($Fake.down | Where-Object { $Uri -match $_ }) { throw "no such host" } }
    function Invoke-RestMethod { @{ version = "1" } }
    function Start-Sleep { }
    function Get-NetTCPConnection { if ($Fake.busy) { [pscustomobject]@{ OwningProcess = $PID } } }
    if ($d.docker) {
        function docker {
            [void]$Calls.Add("docker $args")
            $global:LASTEXITCODE = 0
            if ($Fake.docker -ne "running") { $global:LASTEXITCODE = 1; return }
            switch ($args[0]) {
                "info" { if ("$args" -match "MemTotal") { [string][long]($Fake.mem * 1GB) } else { "linux" } }
                "ps" { $Fake.existing }
                "port" { $Fake.port }
                "pull" { $global:LASTEXITCODE = $Fake.pull }
                "run" { $global:LASTEXITCODE = $Fake.run }
            }
        }
    }
    try { $out = (Invoke-Expression $script 6>&1 2>&1 | Out-String -Width 4096) }
    finally {
        Remove-Item -Recurse -Force $env:ProgramFiles
        foreach ($k in $save.Keys) { Set-Item "env:$k" $save[$k] }
        foreach ($k in $d.env.Keys) { Remove-Item "env:$k" -ErrorAction SilentlyContinue }
    }
    return $out
}

# On GitHub, also list a failure on the run's page, where it can be read without signing in
function Show-OnGitHub($text) { if ($env:GITHUB_ACTIONS) { Write-Host "::error::install.ps1, PowerShell $($PSVersionTable.PSVersion): $text" } }

function Check($name, [hashtable]$pc, [string[]]$want, [string[]]$not = @(), [string]$called = "") {
    $out = Invoke-Installer $pc
    $flat = $out -replace "\s+", " "
    $bad = @($want | Where-Object { -not $flat.Contains($_) } | ForEach-Object { "missing: $_" })
    $bad += @($not | Where-Object { $flat.Contains($_) } | ForEach-Object { "shouldn't say: $_" })
    if ($called -and -not ($Calls | Where-Object { $_ -like "*$called*" })) { $bad += "never ran: $called" }
    if ($bad) {
        $script:failures++
        Write-Host "  FAIL $name"; $bad | ForEach-Object { Write-Host "         $_" }; Write-Host $out
        Show-OnGitHub "$name ($($bad -join '; '))"
    } else { Write-Host "  ok   $name" }
}
# order: the first text must come before the second
function CheckOrder($name, [hashtable]$pc, $first, $second) {
    $out = (Invoke-Installer $pc) -replace "\s+", " "
    $a = $out.IndexOf($first); $b = $out.IndexOf($second)
    if ($a -lt 0 -or $b -lt $a) { $script:failures++; Write-Host "  FAIL $name"; Write-Host $out; Show-OnGitHub "$name (wrong order)" } else { Write-Host "  ok   $name" }
}

$fresh = @{ wsl = $false; desktop = $false; docker = ""; features = @(); hypervisor = $false }
Check "everything ready: installs" @{} @("Docker is running", "Network Incidents Lab is running") @("[x]", "What to do") "docker run -d --name netincidentlab"
Check "a fresh PC: WSL and Docker Desktop, both listed" $fresh @("[x] WSL isn't installed", "[..] Docker Desktop: install it after WSL",
    "in this order", "wsl --install --no-distribution", "docker.com/products/docker-desktop") @("Network Incidents Lab is running")
CheckOrder "a fresh PC: WSL comes first" $fresh "1. Install WSL" "2. Install Docker Desktop"
Check "WSL there, no Docker Desktop" @{ desktop = $false; docker = "" } @("WSL is installed", "[x] Docker Desktop isn't installed") @("in this order", "2.")
Check "virtualisation off" @{ docker = "stopped"; hypervisor = $false; firmware = $false } @("[x] Virtualisation is off", "BIOS/UEFI") @("Starting Docker")
Check "a virtual machine: can't tell, says so" @{ desktop = $false; docker = ""; model = "VMware Virtual Platform" } @("[?] This PC is itself a virtual machine", "nested")
Check "Windows feature off" @{ docker = "stopped"; features = @() } @("Virtual Machine Platform) is off", "wsl --install")
Check "Hyper-V instead of WSL is fine" @{ wsl = $false; docker = "stopped"; features = @("Microsoft-Hyper-V") } @("Hyper-V is on", "Network Incidents Lab is running")
Check "Windows too old" @{ build = 18363; docker = "" } @("too old", "Windows Update")
Check "small PC: warns, still installs" @{ ram = 6; free = 5; mem = 2 } @("[!] This PC has 6 GB", "[!] Only 5 GB free", "[!] Docker has only 2 GB", "Network Incidents Lab is running")
Check "Docker Desktop stopped: starts it" @{ docker = "stopped" } @("Starting Docker Desktop", "Docker is running", "Network Incidents Lab is running") @() "start *Docker Desktop.exe"
Check "offline" @{ down = @("ghcr", "quay", "alpine") } @("[x] Can't reach ghcr.io", "online") @("Downloading")
Check "only the labs' server blocked: warns" @{ down = @("quay") } @("[!] Can't reach quay.io", "Network Incidents Lab is running")
Check "download fails" @{ pull = 1 } @("[x] Couldn't download", "run the same install command again") @("Replacing")
Check "docker run fails" @{ run = 1 } @("[x] Docker couldn't start", "port is already allocated", "install.md#if-something-goes-wrong")
Check "port taken" @{ busy = $true } @("Port 8080 is already in use", "NETINCIDENTLAB_PORT")
Check "update keeps the port it had" @{ existing = "abc"; port = "127.0.0.1:8081" } @("updating it", "http://localhost:8081") @() "-p 127.0.0.1:8081:8080"
Check "check only: changes nothing" @{ env = @{ NETINCIDENTLAB_CHECK = "1" } } @("Nothing was changed. This PC is ready.") @("Downloading", "Replacing")
if ($Calls | Where-Object { $_ -match "docker (run|rm|pull)" }) { $failures++; Write-Host "  FAIL check only ran: $Calls"; Show-OnGitHub "check only ran: $Calls" }

if ($failures) { Write-Host "`n$failures FAILED"; exit 1 }
Write-Host "`nall ok"
