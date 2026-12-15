<#
Network Incidents Lab - ADVANCED Windows setup (Ubuntu + Docker Engine), stage 1 of 2.

Most people should use Docker Desktop instead: see README "Windows setup
(Docker Desktop, recommended)". This script is for people comfortable with
Linux, or who can't use Docker Desktop.

Installs WSL2 with Ubuntu 24.04. This changes Windows features, so run it
from an *Administrator* PowerShell:

    powershell -ExecutionPolicy Bypass -File .\scripts\install-windows.ps1

After the reboot, Ubuntu opens and asks you to create a Linux username and
password. Then run this script again (admin not needed the second time).
It detects that WSL is ready and runs stage 2 (scripts/setup-wsl.sh) inside
Ubuntu, which installs Docker Engine and starts Network Incidents Lab.

Options:
    -Distro <name>   WSL distro to use (default Ubuntu-24.04)
    -NoUp            stage 2: install everything but don't start Network Incidents Lab
#>
[CmdletBinding()]
param(
    [string]$Distro = "Ubuntu-24.04",
    [switch]$NoUp
)

$ErrorActionPreference = "Stop"

function Say($msg)  { Write-Host "==> $msg" -ForegroundColor Cyan }
function Warn($msg) { Write-Host "!!  $msg" -ForegroundColor Yellow }
function Fail($msg) { Write-Host "XX  $msg" -ForegroundColor Red; exit 1 }

function Test-Admin {
    $id = [Security.Principal.WindowsIdentity]::GetCurrent()
    (New-Object Security.Principal.WindowsPrincipal $id).IsInRole(
        [Security.Principal.WindowsBuiltInRole]::Administrator)
}

# wsl.exe prints UTF-16; strip the NULs so the text can be matched.
function Invoke-Wsl {
    $out = & wsl.exe @args 2>&1 | Out-String
    [pscustomobject]@{ Code = $LASTEXITCODE; Text = ($out -replace "`0", "") }
}

function Get-WslDistros {
    $r = Invoke-Wsl -l -q
    if ($r.Code -ne 0) { return @() }
    $r.Text -split "`r?`n" | ForEach-Object { $_.Trim() } | Where-Object { $_ }
}

# --- 0. Windows version -----------------------------------------------------
$build = [int](Get-CimInstance Win32_OperatingSystem).BuildNumber
if ($build -lt 19041) {
    Fail "Windows build $build is too old for WSL2 (need 19041+ / Windows 10 2004 or Windows 11)."
}

# --- 1. Already done? Then go straight to stage 2 ---------------------------
$wslReady = $false
if (Get-Command wsl.exe -ErrorAction SilentlyContinue) {
    $wslReady = (Invoke-Wsl --status).Code -eq 0
}
$distros = if ($wslReady) { Get-WslDistros } else { @() }

if ($wslReady -and ($distros -contains $Distro)) {
    Say "WSL2 and $Distro are installed. Running stage 2 inside $Distro."

    $here = Split-Path -Parent $PSScriptRoot           # the repo folder
    $drive = $here.Substring(0, 1).ToLower()
    $wslPath = "/mnt/$drive" + ($here.Substring(2) -replace '\\', '/')
    $stage2 = "$wslPath/scripts/setup-wsl.sh"
    $stageArgs = @()
    if ($NoUp) { $stageArgs += "--no-up" }

    # Runs as your normal Linux user; it asks for your Linux sudo password.
    & wsl.exe -d $Distro -- bash $stage2 @stageArgs
    if ($LASTEXITCODE -ne 0) { Fail "Stage 2 failed (exit $LASTEXITCODE). See the output above." }
    exit 0
}

# --- 2. Install WSL2 + distro (needs admin) ---------------------------------
if (-not (Test-Admin)) {
    Fail "WSL2 / $Distro is not installed yet. Re-run this script from an Administrator PowerShell."
}

# Virtualisation: once Hyper-V/WSL is running, firmware reports False but
# HypervisorPresent is True, so accept either.
$cpu = Get-CimInstance Win32_Processor | Select-Object -First 1
$cs  = Get-CimInstance Win32_ComputerSystem
if (-not ($cpu.VirtualizationFirmwareEnabled -or $cs.HypervisorPresent)) {
    Fail ("Hardware virtualisation is off. Enable Intel VT-x / AMD-V (SVM) in your " +
          "BIOS/UEFI settings, then run this script again.")
}

$ramGB = [math]::Round($cs.TotalPhysicalMemory / 1GB)
if ($ramGB -lt 8) { Warn "Only $ramGB GB RAM. The OSPF lab works, but 8 GB+ is recommended." }

Say "Installing WSL2 and $Distro (this downloads a few hundred MB)..."
& wsl.exe --install -d $Distro
if ($LASTEXITCODE -ne 0) { Fail "wsl --install failed (exit $LASTEXITCODE)." }

Write-Host ""
Say "Done with stage 1. Next:"
Write-Host "    1. Reboot Windows."
Write-Host "    2. $Distro opens by itself; create your Linux username and password."
Write-Host "       (If it doesn't open, start '$Distro' from the Start menu.)"
Write-Host "    3. Run this script again from any PowerShell (admin not needed):"
Write-Host "         powershell -ExecutionPolicy Bypass -File `"$PSCommandPath`""
Write-Host ""
$answer = Read-Host "Reboot now? [y/N]"
if ($answer -match '^[Yy]') { Restart-Computer }
