# Network Incidents Lab

**Fix broken networks in your browser.** Real routers, switches and firewalls run on your own computer. You watch every packet travel between them, and you practice troubleshooting with **incidents**: a support ticket, a broken network, a timer, and a check that tells you when it's really fixed.

Free and open source, made by [Network Incidents](https://networkincidents.ca).

![Network Incidents Lab: three routers and two hosts on the canvas, packets in flight from h1 to h2, h1's ping in the console below, and the lab's steps and incidents on the right](docs/screenshot.png)

## Install

You need **Docker** (free: Docker Desktop on Windows and Mac) and about **4 GB of free memory**. Then paste one line.

**Windows** (PowerShell):

```powershell
irm https://raw.githubusercontent.com/NetworkIncidents/netincidentLAB/main/scripts/install.ps1 | iex
```

**Mac or Linux** (Terminal):

```bash
curl -fsSL https://raw.githubusercontent.com/NetworkIncidents/netincidentLAB/main/scripts/install.sh | sh
```

It opens **http://localhost:8080**. Run the same line again to update. Step by step, and how to remove it: [docs/install.md](docs/install.md).

## What you can do

- **Solve incidents.** Start one, and the lab breaks quietly. Read the ticket, investigate with the consoles and the packet view, fix it, then click **Check my fix**. Hints unlock one at a time; giving up shows what was wrong.
- **Use real devices.** Routers run FRR, the same routing software used in real networks. Consoles open in the browser, and they accept the commands people learn for exams: dotted masks, `router ospf 1`, `show ip interface brief`. Routers can also use the **Classic CLI** (`enable`, `GigabitEthernet0/0`), and hosts a **PC console** (`ipconfig /all`, `ping`, `tracert`, `nslookup`).
- **Watch the packets.** Every packet is animated along the cables, colour-coded by protocol. Pause and step through them one at a time, or click one to see its headers layer by layer, with a note on what each field is for.
- **Build your own lab.** Draw routers, switches, firewalls, hosts and an Internet connection, then cable them up. Addresses, VLANs, OSPF, DHCP, NAT and VPNs are filled in for you.

![Packet details: an OSPF hello from r1, opened layer by layer, with a short note on what each field is for](docs/screenshot-packet.png)

**Labs included:** OSPF Triangle (routing), Small office (firewall, NAT, DNS) and Two offices (site-to-site VPN), with 11 incidents between them. **More labs:** every [Network Incidents](https://networkincidents.ca) video comes with its lab at [github.com/NetworkIncidents/labs](https://github.com/NetworkIncidents/labs). Copy a lab's link there, click **⬆ Import** and paste it.

Under the hood it's [containerlab](https://containerlab.dev), which runs real network operating systems in containers. Network Incidents Lab adds the browser canvas, the consoles, the packet animation and the incidents.

## Incidents: break it, then fix it

An **incident** is a broken-on-purpose version of a lab with a support ticket attached. Pick one in the sidebar (or use the CLI) and Network Incidents Lab:

1. redeploys a clean lab,
2. waits until the network is healthy (the lab's `ready:` checks), so it really is "working, then broke",
3. silently injects the fault,
4. shows you the ticket and starts the clock.

Troubleshoot with consoles, capture and step mode, then hit **Check my fix**. Checks test the *outcome*, so any valid fix passes, but a sloppy fix (like un-passiving every interface) can still fail. Hints unlock one at a time, and **Give up** shows the explanation. Solves are logged to `labs/.progress.jsonl` with time, hints and attempts.

Starter incidents (OSPF Triangle):

| | incident | lesson |
|---|---|---|
| ● | The server is down (it isn't) | return-path / server gateway problems look like "the network" |
| ●● | The overnight cleanup | `ip ospf passive` on the wrong interfaces kills adjacencies |
| ●●● | Everything works, monitoring is screaming | timer mismatch: packets flowing ≠ protocol working |

### Writing an incident

`labs/<lab>/incidents/<id>.yml`:

```yaml
title: "Short, catchy title"
difficulty: 2            # 1–5
summary: One line for the incident list.
ticket: >
  INC-1234 · Priority 2

  What the user/monitoring reports. Symptoms only — never the cause.
inject:                  # hidden; runs inside nodes after the lab is healthy
  - node: r1
    cmd: vtysh -c "conf t" -c "interface eth1" -c "shutdown"
check:                   # all must pass; exit 0 + optional regexes on output
  - name: h1 can reach the server
    node: h1
    cmd: ping -c 2 -W 1 10.3.3.10
  - name: r1 is fully adjacent on eth1
    node: r1
    cmd: vtysh -c "show ip ospf neighbor"
    expect: 'Full[^\n]*eth1:'          # regex that must match
    # expect_not: 'Init'               # regex that must NOT match
hints: [ "gentle", "warmer", "basically the answer" ]
explain: >
  What was broken, why it caused these symptoms, and the fix.
```

The learner never sees `inject` or `check` commands through the UI or API, though the YAML files are readable on disk, so don't peek. Faults are just shell commands run in the node, so anything works: config changes, `ip link set … down`, `tc qdisc … netem loss 30%`, iptables rules, wrong routes, broken DNS.

### CLI

The same engine, driven from a terminal. Handy for recording videos.

```bash
docker exec -it netincidentlab incident list   ospf-triangle
docker exec -it netincidentlab incident start  ospf-triangle hello-mismatch
docker exec -it netincidentlab incident check  ospf-triangle
docker exec -it netincidentlab incident hint   ospf-triangle
docker exec -it netincidentlab incident giveup ospf-triangle
```

## Run from source

Learners: use the installer above. It downloads the ready-made image (`ghcr.io/networkincidents/netincidentlab`, built by `.github/workflows/netincidentlab-image.yml`).

**From source** (development). Requirements: Docker. On Linux, use Docker Engine. On Windows, use Docker Desktop (see below). On macOS, use Docker Desktop or OrbStack.

**Linux:**
```bash
git clone https://github.com/NetworkIncidents/netincidentLAB.git netincidentlab && cd netincidentlab
docker compose up -d --build
# open http://localhost:8080
```

**Windows / Docker Desktop:**
```bash
docker compose -f docker-compose.desktop.yml up -d --build
# open http://localhost:8080
```

Pick **OSPF Triangle**, click **Deploy** (the first run pulls the images), wait for the nodes to go green, then click **● Capture**. You'll see the OSPF hellos straight away. Open `h1` and run `ping 10.3.3.10`.

**UI work without containerlab:** uncomment `OPT_DEMO: "1"` in `docker-compose.yml`, or run `OPT_DEMO=1 python -m app` locally. You get synthetic packets, and the consoles open a local shell. In demo mode an incident counts as "fixed" once you run `touch /tmp/opt-demo-fixed-<lab>` in any console.

**Tests:** GitHub runs all of them before each build. To run them yourself, start the app on a machine with no labs running, then `docker exec netincidentlab python3 tests/run_all.py` (add `quick` for the ones that need no lab).

### Windows setup (Docker Desktop, recommended)
Do these **in this order**. Installing Docker Desktop before WSL fails on a fresh PC.

1. **Install WSL.** Right-click Start → **Terminal (Admin)**, click Yes, then run `wsl --install --no-distribution` and restart Windows. You don't need Ubuntu for this route.
2. **Install Docker Desktop** from docker.com and keep the default options. Restart if it asks.
3. **Start Docker Desktop** and wait until the bottom-left says **Engine running**. You don't need to sign in.
4. **Start Network Incidents Lab** from the repo folder: `docker compose -f docker-compose.desktop.yml up -d --build`, then open http://localhost:8080.

If Docker Desktop says **"Windows hypervisor is not running"** and your PC is itself a virtual machine, turn on nested virtualisation in the VM's settings. In VMware: VM Settings → Processors → *Virtualize Intel VT-x/EPT or AMD-V/RVI*.

**Using it from another machine:** by default the UI only answers on this PC. On a trusted network you can start it with `NETINCIDENTLAB_BIND=0.0.0.0` (in PowerShell: `$env:NETINCIDENTLAB_BIND="0.0.0.0"` first), then browse to `http://<this-pc-ip>:8080`. Anyone who can reach that port can control Docker on this PC, so don't do this on a shared or public network. Run `docker compose … up -d` again without it to go back to localhost-only.

`docker-compose.desktop.yml` differs from the Linux file in two ways. It publishes the UI on `127.0.0.1:8080` instead of using host networking, and it keeps labs inside Docker Desktop's VM (`/var/lib/netincidentlab/labs`) instead of a Windows folder.

### Windows setup, advanced (Ubuntu + Docker Engine)
For people comfortable with Linux, or who can't use Docker Desktop (larger companies need a paid Docker licence). Two stages, both driven by one script:

1. In an **Administrator** PowerShell, from the repo folder:
   ```powershell
   powershell -ExecutionPolicy Bypass -File .\scripts\install-windows.ps1
   ```
   This installs WSL2 and Ubuntu 24.04. Reboot, then create your Linux username when Ubuntu opens.
2. Run the same command again (admin not needed). It runs `scripts/setup-wsl.sh` inside Ubuntu, which:
   - installs Docker Engine (not Docker Desktop)
   - makes `/run/netns` persistent
   - copies the repo to `~/netincidentlab` and runs `git init`
   - runs `docker compose up -d --build`

   If it says systemd had to be enabled, run `wsl --shutdown` and repeat step 2.

On an Ubuntu/Debian VM, `bash scripts/setup-wsl.sh` does stage 2 on its own.

### Platform notes
- **Linux:** native, and the best experience.
- **Windows:** Docker Desktop with `docker-compose.desktop.yml` (tested on Windows 11). On the advanced route, run `docker compose up` from inside your WSL2 distro (`~/netincidentlab`), not from a Windows path. Don't run Docker Engine in a distro that also has Docker Desktop's WSL integration turned on.
- **macOS:** Docker runs in a VM. `network_mode: host` needs Docker Desktop's *host networking* setting turned on (Settings → Resources → Network) for `localhost:8080` to reach the UI. Some vendor images are x86-only on Apple Silicon. FRR and multitool are multi-arch.

## How it works

```
 browser ── HTTP/WS ──▶ Network Incidents Lab container (FastAPI)
                          ├─ containerlab deploy/destroy  ─┐
                          ├─ docker exec -it  (consoles)   ├─▶ host Docker daemon (socket)
                          └─ nsenter + tcpdump (capture)  ─┘      └─ lab containers + veth links
```

- `app/labs.py` finds labs and parses the topology into nodes and links.
- `app/clab.py` runs `containerlab deploy|destroy` as background jobs and gets node state from `docker ps` labels.
- `app/console.py` bridges a PTY running `docker exec -it` to xterm.js over a WebSocket.
- `app/capture.py` enters each link's network namespace and runs **our own** tcpdump binary, so node images don't need tcpdump. It works out packet direction from the source MAC, classifies the protocol and streams JSON events.
- `web/` is plain HTML/JS with no build step. xterm.js is vendored in `web/vendor` (MIT).

**Why LABS_DIR must use the same path inside and out:** containerlab passes bind paths (like `configs/r1.conf`) to the *host's* Docker daemon, so the path has to mean the same thing on both sides.

## Lab format

```
labs/<lab-id>/
  topology.clab.yml   # standard containerlab topology
  lab.yml             # title, description, objectives (shown in the sidebar)
  configs/…           # anything the topology binds in
```

Optional node labels the UI reads:

| label | meaning |
|---|---|
| `opt.x`, `opt.y` | position on the 900×560 canvas (otherwise auto circle layout) |
| `opt.role` | `router` / `switch` / `host` (otherwise guessed from the image) |
| `opt.console` | command to run on click, e.g. `vtysh`, `bash`, `sr_cli` |

Any normal containerlab topology works. The labels only make it look nicer.

## Security

There are two kinds of container here, and only one of them is privileged:

- **Lab devices (routers, switches, hosts) are unprivileged.** They run with `privileged: false`, only the capabilities they need (`NET_ADMIN`, plus `SYS_ADMIN` for FRR), and `network-mode: none`, so a lab can't touch this PC or reach your network. Only an Internet device, if a lab has one, gets out, and it blocks private addresses. Imported labs get no more than that: a lab asking for privileged mode, extra capabilities, devices, published ports, Docker's network or this PC's files is refused, not just warned about.
- **The Network Incidents Lab container itself is privileged and holds the Docker socket.** It has to: it runs containerlab, opens consoles with `docker exec`, and runs tcpdump inside each cable's network namespace. So anyone who can reach Network Incidents Lab's web page effectively has root on this PC.

That's why Network Incidents Lab listens on **127.0.0.1** (this PC only) by default. To open it to other machines, set `NETINCIDENTLAB_BIND=0.0.0.0` (Docker Desktop) or `HOST: 0.0.0.0` (Linux compose), but only on a network you trust, or with authentication in front of it. Consoles can only exec into nodes defined in the lab's topology.

## What it does so far
- Incidents: fault injection, outcome checks, hints, progress log
- Click a packet to see its headers, layer by layer
- Lab builder: draw routers, switches, hosts, firewalls and the Internet; addresses and configs filled in
- Firewall with zones, NAT, port forwards and site-to-site VPN, plus a web panel
- Cable actions from the canvas: unplug, slow down or make lossy
- Classic CLI routers: the command style most networking courses teach, over the same FRR router
- DHCP on routers: pools, excluded addresses and relay (`ip helper-address`); builder hosts can get their address by DHCP
- PC console for hosts: the commands of a desktop command prompt, on the same Linux host
- Cables come back on their own after Docker or the PC restarts, and any device can be turned off and on

## Licence
Network Incidents Lab is MIT licensed (see [LICENSE](LICENSE)). It builds on other open-source projects under their own licences: containerlab (BSD-3-Clause), FRR in the router image (GPL-2.0-or-later), strongSwan (GPL-2.0-or-later) and xterm.js (MIT, `web/vendor/LICENSE.xterm`). Lab host images such as `ghcr.io/hellt/network-multitool` are pulled from their publishers when a lab is deployed.
