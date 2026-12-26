#!/bin/sh
# Network Incidents Lab installer for macOS (Docker Desktop / OrbStack) and Linux (Docker Engine).
#
#   curl -fsSL https://raw.githubusercontent.com/NetworkIncidents/netincidentLAB/main/scripts/install.sh | sh
#
# Run it again any time to update: your labs are kept.
# Options, as environment variables:   NETINCIDENTLAB_PORT=8081 sh install.sh
#   NETINCIDENTLAB_PORT=8081      use another port (an update keeps the port it had)
#   NETINCIDENTLAB_CHECK=1        only check this computer, change nothing
#   NETINCIDENTLAB_UNINSTALL=1    remove Network Incidents Lab (your labs folder is kept)
#   NETINCIDENTLAB_NO_UPDATE_CHECK=1   the app never asks GitHub if there's a newer version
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
  bad()  { printf "  ${R}[x]${N}  %s\n" "$*"; }
  stop() {
    bad "$1"; shift
    for l in "$@"; do printf '       %s\n' "$l"; done
    printf "\n  ${C}Fix that, then run the same install command again.${N}\n"
    exit 1
  }

  printf "\n  ${C}Network Incidents Lab installer${N}\n  ${D}real network labs in your browser${N}\n\n"

  help=https://github.com/NetworkIncidents/netincidentLAB/blob/main/docs/install.md
  # Can we reach a site? Any answer at all counts, even "not allowed".
  reach() { curl -s -o /dev/null -m 10 "https://$1/" 2>/dev/null; }

  # --- 1. This computer ------------------------------------------------------
  printf "  ${C}Checking this computer${N}\n"
  case "$(uname -m)" in
    x86_64|amd64|arm64|aarch64) ;;
    *) stop "This computer's processor ($(uname -m)) isn't supported." "The labs need a 64-bit Intel, AMD or ARM processor." ;;
  esac
  if [ "$os" = Darwin ]; then
    ok "macOS $(sw_vers -productVersion 2>/dev/null)"
    ram=$(( $(sysctl -n hw.memsize 2>/dev/null || echo 0) / 1073741824 )); where=$HOME
  else
    ok "$( (. /etc/os-release 2>/dev/null && printf '%s' "$PRETTY_NAME") || echo Linux )"
    ram=$(awk '/^MemTotal/ { printf "%.0f", $2 / 1048576 }' /proc/meminfo 2>/dev/null); where=/var
  fi
  ram=${ram:-0}
  if [ "$ram" -gt 0 ] && [ "$ram" -lt 4 ]; then
    warn "This computer has $ram GB of memory. Small labs work; close other programs first."
  elif [ "$ram" -gt 0 ]; then ok "$ram GB of memory"; fi
  disk=$(df -Pk "$where" 2>/dev/null | awk 'NR == 2 { printf "%d", $4 / 1048576 }')
  if [ -n "$disk" ]; then
    if [ "$disk" -lt 10 ]; then warn "Only $disk GB of disk space free. Docker and the labs need about 10 GB."
    else ok "$disk GB of disk space free"; fi
  fi
  if ! command -v docker >/dev/null 2>&1; then
    if [ "$os" = Darwin ]; then
      stop "Docker isn't installed. Network Incidents Lab runs its routers in it." \
        "Install Docker Desktop (https://www.docker.com/products/docker-desktop/)" \
        "or OrbStack (https://orbstack.dev), and start it." "Step by step: $help"
    fi
    stop "Docker isn't installed. Network Incidents Lab runs its routers in it." \
      "Install Docker Engine:  curl -fsSL https://get.docker.com | sudo sh" \
      "then let your user use it:  sudo usermod -aG docker \$USER   (log out and back in)" "Step by step: $help"
  fi
  if docker --version 2>/dev/null | grep -qi podman; then
    stop "This computer's docker command is really Podman, which the labs don't work with." \
      "Install Docker Engine: https://docs.docker.com/engine/install/"
  fi
  ok "Docker is installed"

  # --- 2. Docker running (and can we use it)? -------------------------------
  DOCKER=docker
  if ! docker info >/dev/null 2>&1; then
    if [ "$os" = Linux ] && docker info 2>&1 | grep -qi 'permission denied'; then
      warn "Your user can't use Docker directly, so this uses sudo (it may ask for your password)."
      say  "To skip that next time:  sudo usermod -aG docker \$USER   then log out and back in."
      DOCKER="sudo docker"
    elif [ "$os" = Darwin ] && [ "${NETINCIDENTLAB_CHECK:-0}" = 1 ]; then
      say "Docker isn't running: the installer starts it."
      say "Nothing was changed. This computer looks ready."
      exit 0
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
  if $DOCKER info --format '{{.SecurityOptions}}' 2>/dev/null | grep -q rootless; then
    stop "Docker runs in rootless mode, which can't build networks between the lab's devices." \
      "Switch to the normal mode: https://docs.docker.com/engine/install/" "then: docker context use default"
  fi
  case "$($DOCKER info --format '{{.DockerRootDir}}' 2>/dev/null)" in
    */snap/*) warn "This is the snap version of Docker, and labs may not start with it. If so, use Docker's own: https://docs.docker.com/engine/install/" ;;
  esac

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
    if [ -z "${NETINCIDENTLAB_PORT:-}" ]; then   # an update keeps the port it was installed on
      bound=$($DOCKER port "$name" 8080/tcp 2>/dev/null | head -n 1 | sed 's/.*://')
      if [ -n "$bound" ]; then port=$bound; url=http://localhost:$port; fi
    fi
    if [ "${NETINCIDENTLAB_CHECK:-0}" = 1 ]; then ok "Network Incidents Lab is already installed"
    else ok "Network Incidents Lab is already installed: updating it"; fi
  elif curl -s -m 2 -o /dev/null "http://127.0.0.1:$port/" 2>/dev/null || { command -v nc >/dev/null 2>&1 && nc -z 127.0.0.1 "$port" 2>/dev/null; }; then
    stop "Port $port is already in use." "Use another port, e.g.:" \
      "  curl -fsSL <install URL> | NETINCIDENTLAB_PORT=8081 sh"
  else
    ok "Port $port is free"
  fi

  # --- 5. Can we reach what the labs download? -----------------------------
  if [ "${NETINCIDENTLAB_NO_PULL:-0}" != 1 ]; then
    blocked=
    for h in ghcr.io quay.io dl-cdn.alpinelinux.org; do reach "$h" || blocked="${blocked:+$blocked, }$h"; done
    case "$blocked" in
      "") ok "The download servers answer" ;;
      ghcr.io*) stop "Can't reach $blocked, where the app is downloaded from." "Check that this computer is online." \
        "A work or school network may block it: try another network, or ask them to allow it." ;;
      *) warn "Can't reach $blocked. The app installs, but your first lab may not download." ;;
    esac
  fi
  if [ "${NETINCIDENTLAB_CHECK:-0}" = 1 ]; then say "Nothing was changed. This computer is ready."; exit 0; fi

  # --- 6. Download ---------------------------------------------------------
  if [ "${NETINCIDENTLAB_NO_PULL:-0}" != 1 ]; then
    say "Downloading Network Incidents Lab (the first time is a few hundred MB)..."
    $DOCKER pull "$image" || stop "Couldn't download $image (Docker's own message is above)." \
      "Check your internet connection, and that there's a few GB of free disk space."
  fi
  ok "Network Incidents Lab image ready"

  # --- 7. (Re)start --------------------------------------------------------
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
    -e "NETINCIDENTLAB_NO_UPDATE_CHECK=${NETINCIDENTLAB_NO_UPDATE_CHECK:-}" \
    -v /var/run/docker.sock:/var/run/docker.sock \
    -v /var/run/netns:/var/run/netns \
    -v /var/lib/docker/containers:/var/lib/docker/containers \
    -v "$data:$data" \
    "$image" >/dev/null || stop "Docker couldn't start Network Incidents Lab (its message is above)." \
      "'port is already allocated': use another port, with NETINCIDENTLAB_PORT=8081" \
      "Anything else: restart Docker, then try again. Still stuck? $help#if-something-goes-wrong"

  # --- 8. Wait until it answers ---------------------------------------------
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
