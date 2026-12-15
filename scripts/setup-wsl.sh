#!/usr/bin/env bash
# Network Incidents Lab - Linux / WSL2 setup, stage 2 of 2.
# On Windows this is the ADVANCED route (Ubuntu + Docker Engine). Most Windows
# users should use Docker Desktop with docker-compose.desktop.yml instead.
#
# Run as your normal user (not root) inside Ubuntu. It uses sudo where needed.
#   bash scripts/setup-wsl.sh [--no-up] [--dest DIR]
#
# What it does (each step is skipped if already done):
#   1. makes sure systemd is on (WSL only; Docker Engine needs it)
#   2. installs Docker Engine via get.docker.com and adds you to the docker group
#   3. makes /run/netns exist now and after every restart (tmpfiles.d)
#   4. copies the repo to ~/netincidentlab (Linux filesystem, not /mnt/c) and git-inits it
#   5. docker compose up -d --build   (skip with --no-up)
#
# Also fine on a plain Ubuntu/Debian VM; the WSL-specific steps are skipped there.
set -euo pipefail

DEST="$HOME/netincidentlab"
UP=1
while [ $# -gt 0 ]; do
  case "$1" in
    --no-up) UP=0 ;;
    --dest)  DEST="$2"; shift ;;
    -h|--help) sed -n '2,15p' "$0"; exit 0 ;;
    *) echo "unknown option: $1" >&2; exit 2 ;;
  esac
  shift
done

say()  { printf '\033[36m==> %s\033[0m\n' "$*"; }
warn() { printf '\033[33m!!  %s\033[0m\n' "$*"; }
die()  { printf '\033[31mXX  %s\033[0m\n' "$*" >&2; exit 1; }

SRC="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
IS_WSL=0
grep -qi microsoft /proc/sys/kernel/osrelease 2>/dev/null && IS_WSL=1

[ "$(id -u)" -ne 0 ] || die "Run this as your normal user, not root. (On WSL: open Ubuntu once from the Start menu and create your user first.)"
command -v apt-get >/dev/null || die "This script supports Ubuntu/Debian only."

say "Checking sudo (you may be asked for your Linux password)"
sudo -v

# --- 1. systemd (WSL) -------------------------------------------------------
if [ "$IS_WSL" = 1 ] && [ "$(ps -p 1 -o comm=)" != "systemd" ]; then
  say "Enabling systemd in /etc/wsl.conf"
  if grep -q '^\[boot\]' /etc/wsl.conf 2>/dev/null; then
    sudo sed -i -e '/^systemd *=/d' -e '/^\[boot\]/a systemd=true' /etc/wsl.conf
  else
    printf '\n[boot]\nsystemd=true\n' | sudo tee -a /etc/wsl.conf >/dev/null
  fi
  warn "WSL must restart for this to take effect. In Windows PowerShell run:"
  warn "    wsl --shutdown"
  warn "then run this script again."
  exit 3
fi

# --- 2. Docker Engine -------------------------------------------------------
if ! command -v docker >/dev/null; then
  if [ "$IS_WSL" = 1 ] && [ -e /mnt/c/Program\ Files/Docker/Docker/Docker\ Desktop.exe ]; then
    warn "Docker Desktop is installed on Windows. Network Incidents Lab needs Docker Engine inside WSL;"
    warn "turn off Docker Desktop's WSL integration for this distro to avoid conflicts."
  fi
  say "Installing Docker Engine (get.docker.com)"
  sudo apt-get update -qq
  sudo apt-get install -y -qq curl ca-certificates git rsync >/dev/null
  curl -fsSL https://get.docker.com | sudo sh
else
  say "Docker already installed: $(docker --version)"
  sudo apt-get install -y -qq git rsync >/dev/null
fi
sudo systemctl enable --now docker >/dev/null 2>&1 || true

ME="$(id -un)"   # $USER isn't always set under `wsl.exe -- bash`
if ! id -nG "$ME" | grep -qw docker; then
  say "Adding $ME to the docker group"
  sudo usermod -aG docker "$ME"
fi

# --- 3. /run/netns ----------------------------------------------------------
# /run is a tmpfs, so a plain mkdir vanishes on restart and the compose bind
# mount would then fail. tmpfiles.d recreates it at every boot.
if [ ! -f /etc/tmpfiles.d/netincidentlab-netns.conf ]; then
  say "Creating /run/netns (persistent via tmpfiles.d)"
  echo 'd /run/netns 0755 root root -' | sudo tee /etc/tmpfiles.d/netincidentlab-netns.conf >/dev/null
fi
sudo mkdir -p /run/netns

# --- 4. Repo on the Linux filesystem ----------------------------------------
if [ "$SRC" = "$DEST" ]; then
  say "Already running from $DEST"
elif [ -d "$DEST" ]; then
  warn "$DEST already exists; leaving it as is (not copying from $SRC)."
else
  say "Copying $SRC -> $DEST"
  # Files this PC keeps out of git (.git/info/exclude) stay out of the copy too.
  excl=(); [ -f "$SRC/.git/info/exclude" ] && excl=(--exclude-from="$SRC/.git/info/exclude")
  rsync -a --exclude '.git/' --exclude '__pycache__/' "${excl[@]}" "$SRC/" "$DEST/"
  # Files edited on Windows may have CRLF endings, which break shell scripts.
  find "$DEST" -type f \( -name '*.sh' -o -name '*.yml' -o -name '*.conf' -o -name daemons -o -path '*/tools/incident' \) \
    -exec sed -i 's/\r$//' {} +
  chmod +x "$DEST/entrypoint.sh" "$DEST/tools/incident" "$DEST/scripts/"*.sh
fi

if [ ! -d "$DEST/.git" ]; then
  say "git init in $DEST"
  git -C "$DEST" init -q
  git -C "$DEST" add -A
  if git -C "$DEST" config user.email >/dev/null; then
    git -C "$DEST" commit -q -m "Network Incidents Lab scaffold + incident engine"
  else
    warn "No git identity set; files are staged but not committed. Set one with:"
    warn "    git config --global user.name 'Your Name'; git config --global user.email you@example.com"
  fi
fi

# --- 5. Start ---------------------------------------------------------------
if [ "$UP" = 1 ]; then
  say "Building and starting Network Incidents Lab (first build takes a few minutes)"
  # New group membership isn't active in this shell yet; sg runs the command
  # with it. Going through a shell also sets PWD, which compose needs.
  sg docker -c "cd '$DEST' && docker compose up -d --build"
  say "Network Incidents Lab is starting. Logs:  cd $DEST && docker compose logs -f netincidentlab"
  say "Open http://localhost:8080 in your Windows browser."
else
  say "Skipped start (--no-up). To start:  cd $DEST && docker compose up -d --build"
fi

if [ "$IS_WSL" = 1 ]; then
  echo
  say "Work in $DEST from now on (not the /mnt/c copy)."
  say "In Windows Explorer it's at: \\\\wsl.localhost\\${WSL_DISTRO_NAME:-Ubuntu}${DEST//\//\\}"
fi
