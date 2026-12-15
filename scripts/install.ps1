# Network Incidents Lab installer for Windows (Docker Desktop).
#
#   irm https://raw.githubusercontent.com/NetworkIncidents/netincidentLAB/main/scripts/install.ps1 | iex
#
# Run it again any time to update: your labs are kept.
# What it does: checks Docker Desktop is installed and running (starts it if
# not), downloads the Network Incidents Lab image, (re)starts the Network Incidents Lab container on
# http://localhost:8080 (this PC only), waits until it answers, opens it.
#
# Options, as environment variables before the command (PowerShell):
#   $env:NETINCIDENTLAB_PORT = "8081"     use another port
#   $env:NETINCIDENTLAB_UNINSTALL = "1"   remove Network Incidents Lab (your labs folder is kept)
# For testing: NETINCIDENTLAB_IMAGE, NETINCIDENTLAB_NAME, NETINCIDENTLAB_NO_PULL=1, NETINCIDENTLAB_NO_BROWSER=1

function Install-NetIncidentLab {
    # Not "Stop": Windows PowerShell 5.1 turns a native command's stderr into an
    # error when redirected, and docker writes to stderr when it isn't running.
    $ErrorActionPreference = "Continue"
    $image = if ($env:NETINCIDENTLAB_IMAGE) { $env:NETINCIDENTLAB_IMAGE } else { "ghcr.io/networkincidents/netincidentlab:latest" }
    $name  = if ($env:NETINCIDENTLAB_NAME)  { $env:NETINCIDENTLAB_NAME }  else { "netincidentlab" }
    $port  = if ($env:NETINCIDENTLAB_PORT)  { $env:NETINCIDENTLAB_PORT }  else { "8080" }
    $data  = "/var/lib/$name"   # inside Docker Desktop's own Linux VM, not a Windows folder
    $url   = "http://localhost:$port"

    function Say($m)  { Write-Host "  $m" }
    function Ok($m)   { Write-Host "  [ok] " -ForegroundColor Green -NoNewline; Write-Host $m }
    function Warn($m) { Write-Host "  [!]  " -ForegroundColor Yellow -NoNewline; Write-Host $m }
    function Stop-With($m, [string[]]$fix) {
        Write-Host "  [x]  " -ForegroundColor Red -NoNewline; Write-Host $m
        foreach ($l in $fix) { Write-Host "       $l" }
        Write-Host ""
        Write-Host "  Fix that, then run the same install command again." -ForegroundColor Cyan
        throw "install stopped"
    }
    function Test-Docker { & docker info --format "{{.OSType}}" 2>$null | Out-Null; return $LASTEXITCODE -eq 0 }

    Write-Host ""
    Write-Host "  Network Incidents Lab installer" -ForegroundColor Cyan
    Write-Host "  real network labs in your browser" -ForegroundColor DarkGray
    Write-Host ""

    # --- 1. Docker Desktop installed? ---------------------------------------
    if (-not (Get-Command docker -ErrorAction SilentlyContinue)) {
        Stop-With "Docker Desktop isn't installed. Network Incidents Lab runs its routers in it." @(
            "1. Right-click Start > Terminal (Admin), run:  wsl --install --no-distribution",
            "   then restart Windows.",
            "2. Install Docker Desktop (keep the default options):",
            "   https://www.docker.com/products/docker-desktop/",
            "3. Start Docker Desktop and wait for 'Engine running' (no sign-in needed).")
    }
    Ok "Docker Desktop is installed"

    # --- 2. Docker running? Start it if not ---------------------------------
    if (-not (Test-Docker)) {
        $exe = Join-Path $env:ProgramFiles "Docker\Docker\Docker Desktop.exe"
        if (-not (Test-Path $exe)) {
            Stop-With "Docker isn't running, and Docker Desktop wasn't found to start it." @(
                "Start Docker Desktop from the Start menu and wait for 'Engine running'.")
        }
        Say "Starting Docker Desktop (this can take a minute)..."
        Start-Process $exe
        $deadline = (Get-Date).AddMinutes(3)
        while (-not (Test-Docker)) {
            if ((Get-Date) -gt $deadline) {
                Stop-With "Docker Desktop didn't finish starting within 3 minutes." @(
                    "Open Docker Desktop and look for an error message.",
                    "'Windows hypervisor is not running' (on a PC that is itself a virtual machine):",
                    "turn on nested virtualisation in the VM's settings.")
            }
            Start-Sleep -Seconds 3
            Write-Host "." -NoNewline
        }
        Write-Host ""
    }
    $os = (& docker info --format "{{.OSType}}" 2>$null)
    if ($os -ne "linux") {
        Stop-With "Docker is set to Windows containers; Network Incidents Lab needs Linux containers." @(
            "Right-click the Docker icon by the clock > 'Switch to Linux containers...'")
    }
    Ok "Docker is running"

    # --- 3. Enough memory? ---------------------------------------------------
    $memGB = [math]::Round([double](& docker info --format "{{.MemTotal}}" 2>$null) / 1GB, 1)
    if ($memGB -lt 3) {
        Warn "Docker has only $memGB GB of memory. Small labs work; bigger ones may struggle."
    } else {
        Ok "Docker has $memGB GB of memory"
    }

    # --- Uninstall? -----------------------------------------------------------
    $existing = (& docker ps -a --filter "name=^/$name$" --format "{{.ID}}" 2>$null)
    if ($env:NETINCIDENTLAB_UNINSTALL -eq "1") {
        if ($existing) { & docker rm -f $name | Out-Null; Ok "Network Incidents Lab removed" } else { Say "Network Incidents Lab wasn't installed." }
        Say "Labs that are still running keep running: click Destroy in Network Incidents Lab first next time,"
        Say "or remove them with:  docker ps -aq --filter label=containerlab | % { docker rm -f `$_ }"
        Say "Your labs folder ($data inside Docker Desktop) is kept for next time."
        return
    }

    # --- 4. Port free? ---------------------------------------------------------
    if (-not $existing) {
        $busy = Get-NetTCPConnection -LocalPort $port -State Listen -ErrorAction SilentlyContinue
        if ($busy) {
            $who = (Get-Process -Id ($busy | Select-Object -First 1).OwningProcess -ErrorAction SilentlyContinue).ProcessName
            # Docker Desktop's own port forwarders: the port belongs to another container
            if ($who -match '^(wslrelay|com\.docker\.backend|vpnkit)') { $who = "another Docker container" }
            Stop-With "Port $port is already in use$(if ($who) { " (by $who)" })." @(
                "Use another port:  `$env:NETINCIDENTLAB_PORT = `"8081`"   then run the install command again.")
        }
        Ok "Port $port is free"
    } else {
        Ok "Network Incidents Lab is already installed: updating it"
    }

    # --- 5. Download --------------------------------------------------------
    if ($env:NETINCIDENTLAB_NO_PULL -ne "1") {
        Say "Downloading Network Incidents Lab (the first time is a few hundred MB)..."
        & docker pull $image
        if ($LASTEXITCODE -ne 0) {
            Stop-With "Couldn't download $image." @("Check your internet connection.")
        }
    }
    Ok "Network Incidents Lab image ready"

    # --- 6. (Re)start the container -------------------------------------------
    if ($existing) {
        Say "Replacing the old Network Incidents Lab (your labs are kept)..."
        & docker rm -f $name | Out-Null
    }
    $run = @(
        "run", "-d", "--name", $name, "--restart", "unless-stopped",
        # Network Incidents Lab drives Docker to build the labs, so it needs these. The port
        # is published on this PC only (127.0.0.1): see the README, "Security".
        "--privileged", "--pid", "host",
        "-p", "127.0.0.1:${port}:8080",
        "-e", "LABS_DIR=$data/labs",
        "-v", "/var/run/docker.sock:/var/run/docker.sock",
        "-v", "/var/run/netns:/var/run/netns",
        "-v", "/var/lib/docker/containers:/var/lib/docker/containers",
        "-v", "${data}:${data}",
        $image)
    & docker @run | Out-Null
    if ($LASTEXITCODE -ne 0) { Stop-With "Docker couldn't start Network Incidents Lab (see the message above)." @() }

    # --- 7. Wait until it answers -----------------------------------------------
    $deadline = (Get-Date).AddSeconds(90)
    $up = $false
    while ((Get-Date) -lt $deadline) {
        try { Invoke-RestMethod "$url/api/health" -TimeoutSec 3 | Out-Null; $up = $true; break } catch { Start-Sleep -Seconds 2 }
    }
    if (-not $up) {
        Stop-With "Network Incidents Lab started but isn't answering on $url." @(
            "Its log:  docker logs $name")
    }
    Ok "Network Incidents Lab is running"

    Write-Host ""
    Write-Host "  Open " -NoNewline; Write-Host $url -ForegroundColor Cyan -NoNewline; Write-Host " in your browser."
    Say "Pick a lab, click Deploy, then click a device to open its console."
    Say "It starts with Docker Desktop from now on. Run this command again to update."
    Write-Host ""
    if ($env:NETINCIDENTLAB_NO_BROWSER -ne "1") { Start-Process $url }
}

try { Install-NetIncidentLab } catch { if ("$_" -ne "install stopped") { Write-Host "  [x]  $_" -ForegroundColor Red } }
