# Install Network Incidents Lab

Real routers, real packets, in your browser. Free, and it runs on your own computer.

You need **Docker** (free) and about **4 GB of free memory**. Network Incidents Lab runs real network devices inside Docker, then shows them to you in your browser.

## Windows 10 / 11

**1. Install WSL** (once). Right-click **Start** → **Terminal (Admin)**, click **Yes**, and run:

```powershell
wsl --install --no-distribution
```

Then **restart Windows**.

**2. Install Docker Desktop** from [docker.com](https://www.docker.com/products/docker-desktop/). Keep the default options. You don't need an account.

**3. Install Network Incidents Lab.** Open **Terminal** (or PowerShell) and paste:

```powershell
irm https://raw.githubusercontent.com/NetworkIncidents/netincidentLAB/main/scripts/install.ps1 | iex
```

It starts Docker Desktop if it isn't running, downloads Network Incidents Lab, and opens it in your browser at **http://localhost:8080**.

## Mac (Apple silicon or Intel)

**1. Install Docker Desktop** from [docker.com](https://www.docker.com/products/docker-desktop/) (or [OrbStack](https://orbstack.dev)).

**2. Install Network Incidents Lab.** Open **Terminal** and paste:

```bash
curl -fsSL https://raw.githubusercontent.com/NetworkIncidents/netincidentLAB/main/scripts/install.sh | sh
```

## Linux

Docker Engine, then the same command as the Mac:

```bash
curl -fsSL https://get.docker.com | sudo sh
curl -fsSL https://raw.githubusercontent.com/NetworkIncidents/netincidentLAB/main/scripts/install.sh | sh
```

## Your first lab

1. Pick **OSPF Triangle** from the list at the top and click **Deploy**. The first time takes a minute or two while it downloads the routers.
2. When the devices turn green, click **h1** to open its console and type `ping 10.3.3.10`.
3. Click **● Capture** and watch the packets travel across the diagram. Click one to see what's inside it.
4. Ready for a challenge? Under **Incidents**, click **Start**: something breaks, and you get a support ticket to fix.

## Update, stop, remove

- **Update:** run the same install command again. Your labs are kept. When a newer version is out, the app shows it next to its name.
- **Stop:** quit Docker Desktop. Network Incidents Lab starts again with it.
- **Remove:** run the install command with `NETINCIDENTLAB_UNINSTALL` set:
  - Windows: `$env:NETINCIDENTLAB_UNINSTALL = "1"`, then the install command
  - Mac/Linux: `curl -fsSL <install URL> | NETINCIDENTLAB_UNINSTALL=1 sh`

## If something goes wrong

The installer checks your computer first, then lists what to fix and in which order. To only run those checks and change nothing, set `NETINCIDENTLAB_CHECK` to `1` before the install command. The common ones:

| You see | Do this |
|---|---|
| "WSL isn't installed" or "Docker Desktop isn't installed" | Do steps 1 and 2 above, in that order (WSL first). |
| "Virtualisation is off", or "Windows hypervisor is not running" in Docker Desktop | Turn on virtualisation (Intel VT-x, AMD-V or SVM) in your PC's BIOS/UEFI: [Microsoft's guide](https://support.microsoft.com/windows/enable-virtualization-on-windows-c5578302-6e43-4b4b-a449-8ced115f58e1). On a virtual machine, turn on nested virtualisation in its settings. |
| "Can't reach ghcr.io" (or quay.io) | The app and the labs are downloaded from there. Check you're online. A work or school network may block it: try another one. |
| "Port 8080 is already in use" | Something else uses that port. Pick another: `$env:NETINCIDENTLAB_PORT = "8081"` (Windows) or `NETINCIDENTLAB_PORT=8081` (Mac/Linux), then run the install again and open http://localhost:8081. |
| The page doesn't open, or says "The app isn't answering" | Check Docker Desktop is running, then go to http://localhost:8080. |
| A lab doesn't start | The page says what went wrong and what to do. Still stuck? Click **Copy details** and paste it in [an issue](https://github.com/NetworkIncidents/netincidentLAB/issues). |
| "That may not be enough" memory | Destroy the labs you aren't using, close other programs, or give Docker more memory (Docker Desktop: Settings → Resources). |

## Is it safe?

Network Incidents Lab only listens on **your own computer** (localhost), so nobody else on your network can open it. The lab devices run with limited permissions and no access to your home network. Network Incidents Lab itself needs full control of Docker to build the labs, which is why it stays private to your computer.

Once a day, the app asks GitHub for the newest version number, so it can tell you about updates. Nothing about you or your labs is sent. To turn that off, set `NETINCIDENTLAB_NO_UPDATE_CHECK` to `1` before the install command.

---

Free and open source, made by [Network Incidents](https://networkincidents.ca). Something not working? [Open an issue](https://github.com/NetworkIncidents/netincidentLAB/issues).
