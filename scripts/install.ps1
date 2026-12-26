# Network Incidents Lab installer for Windows (Docker Desktop).
#
#   irm https://raw.githubusercontent.com/NetworkIncidents/netincidentLAB/main/scripts/install.ps1 | iex
#
# Run it again any time to update: your labs are kept.
# What it does: checks this PC (Windows, virtualisation, WSL, Docker Desktop, memory,
# internet) and says what's missing, starts Docker Desktop if it isn't running, downloads the Network Incidents Lab image, (re)starts the Network Incidents Lab container on
# http://localhost:8080 (this PC only), waits until it answers, opens it.
#
# Options, as environment variables before the command (PowerShell):
#   $env:NETINCIDENTLAB_PORT = "8081"     use another port (an update keeps the port it had)
#   $env:NETINCIDENTLAB_CHECK = "1"       only check this PC, change nothing
#   $env:NETINCIDENTLAB_UNINSTALL = "1"   remove Network Incidents Lab (your labs folder is kept)
#   $env:NETINCIDENTLAB_NO_UPDATE_CHECK = "1"   the app never asks GitHub if there's a newer version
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
    function Bad($m)  { Write-Host "  [x]  " -ForegroundColor Red -NoNewline; Write-Host $m }
    function Unsure($m) { Write-Host "  [?]  " -ForegroundColor Yellow -NoNewline; Write-Host $m }
    function Wait-For($m) { Write-Host "  [..] $m" -ForegroundColor DarkGray }
    function Stop-With($m, [string[]]$fix) {
        Bad $m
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

    # How to fix what's missing. The long version is docs/install.md on GitHub.
    $help = "https://github.com/NetworkIncidents/netincidentLAB/blob/main/docs/install.md"

    # Run something with a time limit and no window. Returns its exit code, or $null if it hung.
    # (wsl.exe on a PC without WSL opens a window and waits for a key.)
    function Get-ExitCode($exe, $arg, $seconds) {
        try {
            $p = Start-Process $exe -ArgumentList $arg -WindowStyle Hidden -PassThru -ErrorAction Stop
            $null = $p.Handle   # without this, ExitCode stays empty
            if (-not $p.WaitForExit($seconds * 1000)) { $p.Kill(); return $null }
            return $p.ExitCode
        } catch { return $null }
    }
    function Test-Feature($n) {
        $f = Get-CimInstance Win32_OptionalFeature -Filter "Name='$n'" -ErrorAction SilentlyContinue
        return [bool]($f -and $f.InstallState -eq 1)
    }
    # Docker Desktop's folder: installed for everyone, or just for this user
    function Find-DockerDesktop {
        foreach ($d in @("$env:ProgramFiles\Docker\Docker", "$env:LOCALAPPDATA\Programs\DockerDesktop")) {
            if (Test-Path (Join-Path $d "Docker Desktop.exe")) { return $d }
        }
    }
    function Test-Site($h) {
        try { Invoke-WebRequest "https://$h/" -Method Head -UseBasicParsing -TimeoutSec 10 | Out-Null; return $true }
        catch { return [bool]$_.Exception.Response }   # any answer at all, even "not allowed", means we can reach it
    }

    # --- 1. This PC -----------------------------------------------------------
    # Look at everything first, so the whole list shows at once and in the order to fix it.
    Write-Host "  Checking this PC" -ForegroundColor Cyan
    $todo = @()   # each: a problem's fix, as lines
    $desktop = Find-DockerDesktop
    if (-not (Get-Command docker -ErrorAction SilentlyContinue) -and $desktop) {
        $env:Path += ";$desktop\resources\bin"   # this window was open before Docker Desktop was installed
    }
    $haveDocker = [bool](Get-Command docker -ErrorAction SilentlyContinue)
    $running = $haveDocker -and (Test-Docker)

    $win = Get-CimInstance Win32_OperatingSystem -ErrorAction SilentlyContinue
    $build = [int]$win.BuildNumber
    $winName = "$($win.Caption)" -replace "^Microsoft ", ""
    if ($build -and $build -lt 19041) {
        Bad "$winName is too old: Docker Desktop needs Windows 11, or Windows 10 version 22H2"
        $todo += ,@("Update Windows: Start > Settings > Windows Update.")
    } elseif ($build -and $build -lt 19045) {
        Warn "$winName needs its updates: Docker Desktop wants Windows 10 version 22H2 or newer"
    } elseif ($build) { Ok $winName }

    $ram = [math]::Round($win.TotalVisibleMemorySize / 1MB)
    if ($ram -and $ram -lt 8) { Warn "This PC has $ram GB of memory. Small labs work; close other programs first." }
    elseif ($ram) { Ok "$ram GB of memory" }
    $disk = Get-CimInstance Win32_LogicalDisk -Filter "DeviceID='$env:SystemDrive'" -ErrorAction SilentlyContinue
    if ($disk) {
        $gb = [math]::Floor($disk.FreeSpace / 1GB)
        if ($gb -lt 10) { Warn "Only $gb GB free on $env:SystemDrive. Docker and the labs need about 10 GB." }
        else { Ok "$gb GB free on $env:SystemDrive" }
    }

    if (-not $running) {   # when Docker runs, these have proved themselves
        $pc = Get-CimInstance Win32_ComputerSystem -ErrorAction SilentlyContinue
        $cpu = Get-CimInstance Win32_Processor -ErrorAction SilentlyContinue | Select-Object -First 1
        $isVm = "$($pc.Manufacturer) $($pc.Model)" -match "VMware|VirtualBox|innotek|QEMU|KVM|Xen|Parallels|Virtual Machine"
        if ($isVm) {
            Unsure "This PC is itself a virtual machine: Docker only works if nested virtualisation is on in its settings"
        } elseif ($pc -and $cpu -and -not $pc.HypervisorPresent -and -not $cpu.VirtualizationFirmwareEnabled) {
            Bad "Virtualisation is off. Docker can't run without it."
            $todo += ,@("Turn on virtualisation in this PC's startup settings (BIOS/UEFI). It's a common switch,",
                "called Intel VT-x, Virtualization Technology, AMD-V or SVM. How to get there:",
                "https://support.microsoft.com/windows/enable-virtualization-on-windows-c5578302-6e43-4b4b-a449-8ced115f58e1")
        } elseif ($pc) { Ok "Virtualisation is on" }

        $wsl = (Test-Path "$env:ProgramFiles\WSL\wsl.exe") -or ((Get-ExitCode "wsl.exe" "--status" 10) -eq 0)
        $wslReady = $wsl -and (Test-Feature "VirtualMachinePlatform")
        if ($wslReady) { Ok "WSL is installed" }
        elseif ($desktop -and (Test-Feature "Microsoft-Hyper-V")) { $wslReady = $true; Ok "Hyper-V is on" }
        else {
            if ($wsl) { Bad "WSL is installed, but the Windows feature it needs (Virtual Machine Platform) is off" }
            else { Bad "WSL isn't installed. Real routers run Linux; WSL is Microsoft's free way to run it on Windows." }
            $todo += ,@("Install WSL: right-click Start > Terminal (Admin), click Yes, and run:",
                "    wsl --install --no-distribution", "Then restart Windows.")
        }

        if ($desktop) { Ok "Docker Desktop is installed" }
        elseif ($haveDocker) {
            Bad "Docker isn't running"
            $todo += ,@("Start Docker, then wait until it says it's running.")
        } else {
            if ($wslReady) { Bad "Docker Desktop isn't installed. Network Incidents Lab runs its routers in it." }
            else { Wait-For "Docker Desktop: install it after WSL" }
            $todo += ,@("Install Docker Desktop (free, keep the default options, no account needed):",
                "    https://www.docker.com/products/docker-desktop/",
                "Start it and wait for 'Engine running'.")
        }
    }

    if ($todo.Count) {
        Write-Host ""
        Write-Host "  What to do$(if ($todo.Count -gt 1) { ', in this order' })" -ForegroundColor Cyan
        $n = 0
        foreach ($t in $todo) {
            $n++
            Write-Host "    $n. $($t[0])"
            foreach ($l in ($t | Select-Object -Skip 1)) { Write-Host "       $l" }
        }
        Write-Host ""
        Write-Host "  Then run the same install command again. Step by step, with help: " -NoNewline
        Write-Host $help -ForegroundColor Cyan
        throw "install stopped"
    }

    # --- 2. Docker running? Start it if not -------------------------------------
    if (-not $running -and $env:NETINCIDENTLAB_CHECK -eq "1") {
        Say "Docker Desktop isn't running: the installer starts it."
        Say "Nothing was changed. This PC looks ready."
        return
    }
    if (-not $running) {
        Say "Starting Docker Desktop (this can take a minute)..."
        Start-Process (Join-Path $desktop "Docker Desktop.exe")
        $deadline = (Get-Date).AddMinutes(3)
        while (-not (Test-Docker)) {
            if ((Get-Date) -gt $deadline) {
                Stop-With "Docker Desktop didn't finish starting within 3 minutes." @(
                    "Open Docker Desktop and look for a message.",
                    "'Windows hypervisor is not running': virtualisation is off. On a normal PC, turn it on in",
                    "the BIOS/UEFI; on a virtual machine, turn on nested virtualisation in its settings.",
                    "Help: $help#if-something-goes-wrong")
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
    if ($existing -and -not $env:NETINCIDENTLAB_PORT) {   # an update keeps the port it was installed on
        $bound = (& docker port $name 8080/tcp 2>$null | Select-Object -First 1)
        if ($bound -match ':(\d+)$') { $port = $Matches[1]; $url = "http://localhost:$port" }
    }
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
        Ok "Network Incidents Lab is already installed$(if ($env:NETINCIDENTLAB_CHECK -ne "1") { ": updating it" })"
    }

    # --- 5. Can we reach what the labs download? -----------------------------
    if ($env:NETINCIDENTLAB_NO_PULL -ne "1") {
        $blocked = @("ghcr.io", "quay.io", "dl-cdn.alpinelinux.org" | Where-Object { -not (Test-Site $_) })
        if ($blocked -contains "ghcr.io") {
            Stop-With "Can't reach $($blocked -join ', '), where the app is downloaded from." @(
                "Check that this PC is online.",
                "A work or school network may block it: try another network, or ask them to allow it.")
        } elseif ($blocked) {
            Warn "Can't reach $($blocked -join ' and '). The app installs, but your first lab may not download."
        } else { Ok "The download servers answer" }
    }
    if ($env:NETINCIDENTLAB_CHECK -eq "1") { Say "Nothing was changed. This PC is ready."; return }

    # --- 6. Download --------------------------------------------------------
    if ($env:NETINCIDENTLAB_NO_PULL -ne "1") {
        Say "Downloading Network Incidents Lab (the first time is a few hundred MB)..."
        & docker pull $image
        if ($LASTEXITCODE -ne 0) {
            Stop-With "Couldn't download $image (Docker's own message is above)." @(
                "Check your internet connection, and that this PC has a few GB of free disk space.")
        }
    }
    Ok "Network Incidents Lab image ready"

    # --- 7. (Re)start the container -------------------------------------------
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
        "-e", "NETINCIDENTLAB_NO_UPDATE_CHECK=$env:NETINCIDENTLAB_NO_UPDATE_CHECK",
        "-v", "/var/run/docker.sock:/var/run/docker.sock",
        "-v", "/var/run/netns:/var/run/netns",
        "-v", "/var/lib/docker/containers:/var/lib/docker/containers",
        "-v", "${data}:${data}",
        $image)
    & docker @run | Out-Null
    if ($LASTEXITCODE -ne 0) { Stop-With "Docker couldn't start Network Incidents Lab (its message is above)." @(
        "'port is already allocated': use another port:  `$env:NETINCIDENTLAB_PORT = `"8081`"",
        "Anything else: restart Docker Desktop, then try again. Still stuck? $help#if-something-goes-wrong") }

    # --- 8. Wait until it answers -----------------------------------------------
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
