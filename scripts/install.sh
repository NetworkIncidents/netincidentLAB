#!/bin/sh
# Network Incidents Lab installer for macOS (Docker Desktop / OrbStack) and Linux (Docker Engine).
#
#   curl -fsSL https://raw.githubusercontent.com/NetworkIncidents/netincidentLAB/main/scripts/install.sh | sh
#
# Run it again any time to update: your labs are kept.
# Options, as environment variables:   NETINCIDENTLAB_PORT=8081 sh install.sh
#   NETINCIDENTLAB_PORT=8081      use another port
#   NETINCIDENTLAB_UNINSTALL=1    remove Network Incidents Lab (your labs folder is kept)
# For testing: NETINCIDENTLAB_IMAGE, NETINCIDENTLAB_NAME, NETINCIDENTLAB_NO_PULL=1, NETINCIDENTLAB_NO_BROWSER=1

main() {
  set -u
  image=${NETINCIDENTLAB_IMAGE:-ghcr.io/networkincidents/netincidentlab:latest}
  name=${NETINCIDENTLAB_NAME:-netincidentlab}
  port=${NETINCIDENTLAB_PORT:-8080}
  data=/var/lib/$name   # on Linux: this machine; on a Mac: inside Docker's own VM
  url=http://localhost:$port
  os=$(uname -s)

  if [ -t 1 ]; then G='\033[32m' Y='\033[33m' R='\033[31m' C='\033[36m' D='\033[2m' N='\033[0m'; else G= Y= R= C= D= N=; fi
  say()  { printf '  %s\n' "$*"; }
  ok()   { printf "  ${G}[ok]${N} %s\n" "$*"; }
  warn() { printf "  ${Y}[!]${N}  %s\n" "$*"; }
  stop() {
    printf "  ${R}[x]${N}  %s\n" "$1"; shift
    for l in "$@"; do printf '       %s\n' "$l"; done
    printf "\n  ${C}Fix that, then run the same install command again.${N}\n"
    exit 1
  }

  printf "\n  ${C}Network Incidents Lab installer${N}\n  ${D}real network labs in your browser${N}\n\n"

  # --- 1. Docker installed? ------------------------------------------------
  if ! command -v docker >/dev/null 2>&1; then
    if [ "$os" = Darwin ]; then
      stop "Docker isn't installed. Network Incidents Lab runs its routers in it." \
        "Install Docker Desktop (https://www.docker.com/products/docker-desktop/)" \
        "or OrbStack (https://orbstack.dev), start it, then run this again."
    fi
    stop "Docker isn't installed. Network Incidents Lab runs its routers in it." \
      "Install Docker Engine:  curl -fsSL https://get.docker.com | sudo sh" \
      "then let your user use it:  sudo usermod -aG docker \$USER   (log out and back in)"
  fi
  ok "Docker is installed"

  # --- 2. Docker running (and can we use it)? -------------------------------
  DOCKER=docker
  if ! docker info >/dev/null 2>&1; then
    if [ "$os" = Linux ] && docker info 2>&1 | grep -qi 'permission denied'; then
      warn "Your user can't use Docker directly, so this uses sudo (it may ask for your password)."
      say  "To skip that next time:  sudo usermod -aG docker \$USER   then log out and back in."
      DOCKER="sudo docker"
    elif [ "$os" = Darwin ]; then
      say "Starting Docker (this can take a minute)..."
      open -a Docker 2>/dev/null || open -a OrbStack 2>/dev/null || true
      i=0
      until docker info >/dev/null 2>&1; do
        i=$((i + 1)); [ $i -gt 60 ] && stop "Docker didn't finish starting within 3 minutes." "Open Docker Desktop and look for an error."
        sleep 3; printf '.'
      done
      printf '\n'
    else
      stop "Docker is installed but not running." "Start it:  sudo systemctl enable --now docker"
    fi
  fi
  $DOCKER info >/dev/null 2>&1 || stop "Docker isn't answering." "Check:  $DOCKER info"
  ok "Docker is running"

  # --- 3. Memory -----------------------------------------------------------
  mem=$($DOCKER info --format '{{.MemTotal}}' 2>/dev/null || echo 0)
  memgb=$(awk "BEGIN { printf \"%.1f\", $mem / 1073741824 }")
  if awk "BEGIN { exit !($mem < 3221225472) }"; then
    warn "Docker has only $memgb GB of memory. Small labs work; bigger ones may struggle."
  else
    ok "Docker has $memgb GB of memory"
  fi

  existing=$($DOCKER ps -aq --filter "name=^/$name\$")
  if [ "${NETINCIDENTLAB_UNINSTALL:-0}" = 1 ]; then
    if [ -n "$existing" ]; then $DOCKER rm -f "$name" >/dev/null; ok "Network Incidents Lab removed"; else say "Network Incidents Lab wasn't installed."; fi
    say "Labs that are still running keep running. Remove them with:"
    say "  $DOCKER ps -aq --filter label=containerlab | xargs -r $DOCKER rm -f"
    say "Your labs folder ($data) is kept for next time."
    exit 0
  fi

  # --- 4. Port free? -------------------------------------------------------
  if [ -n "$existing" ]; then
    ok "Network Incidents Lab is already installed: updating it"
  elif curl -s -m 2 -o /dev/null "http://127.0.0.1:$port/" 2>/dev/null || { command -v nc >/dev/null 2>&1 && nc -z 127.0.0.1 "$port" 2>/dev/null; }; then
    stop "Port $port is already in use." "Use another port, e.g.:" \
      "  curl -fsSL <install URL> | NETINCIDENTLAB_PORT=8081 sh"
  else
    ok "Port $port is free"
  fi

  # --- 5. Download ---------------------------------------------------------
  if [ "${NETINCIDENTLAB_NO_PULL:-0}" != 1 ]; then
    say "Downloading Network Incidents Lab (the first time is a few hundred MB)..."
    $DOCKER pull "$image" || stop "Couldn't download $image." "Check your internet connection."
  fi
  ok "Network Incidents Lab image ready"

  # --- 6. (Re)start --------------------------------------------------------
  if [ -n "$existing" ]; then
    say "Replacing the old Network Incidents Lab (your labs are kept)..."
    $DOCKER rm -f "$name" >/dev/null
  fi
  # Network Incidents Lab drives Docker to build the labs, so it needs these. The port is
  # published on this machine only (127.0.0.1): see the README, "Security".
  $DOCKER run -d --name "$name" --restart unless-stopped \
    --privileged --pid host \
    -p "127.0.0.1:$port:8080" \
    -e "LABS_DIR=$data/labs" \
    -v /var/run/docker.sock:/var/run/docker.sock \
    -v /var/run/netns:/var/run/netns \
    -v /var/lib/docker/containers:/var/lib/docker/containers \
    -v "$data:$data" \
    "$image" >/dev/null || stop "Docker couldn't start Network Incidents Lab (see the message above)."

  # --- 7. Wait until it answers ---------------------------------------------
  i=0
  until curl -fsS -m 3 "$url/api/health" >/dev/null 2>&1; do
    i=$((i + 1)); [ $i -gt 45 ] && stop "Network Incidents Lab started but isn't answering on $url." "Its log:  $DOCKER logs $name"
    sleep 2
  done
  ok "Network Incidents Lab is running"

  printf "\n  Open ${C}%s${N} in your browser.\n" "$url"
  say "Pick a lab, click Deploy, then click a device to open its console."
  say "It starts with Docker from now on. Run this command again to update."
  printf '\n'
  if [ "${NETINCIDENTLAB_NO_BROWSER:-0}" != 1 ]; then
    if [ "$os" = Darwin ]; then open "$url"; elif command -v xdg-open >/dev/null 2>&1; then xdg-open "$url" >/dev/null 2>&1 || true; fi
  fi
}

main "$@"
