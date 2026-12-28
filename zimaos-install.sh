#!/usr/bin/env bash
# Installs or updates JFLanCont on ZimaOS or CasaOS.
# Running it again updates the app and keeps your settings and data.
set -euo pipefail

APP=jflancont
NAME=JFLanCont
IMAGE=ghcr.io/farmergamer34yt/jflancont:latest
SCHEME=http
DATA=/DATA/AppData/jflancont/data

say()  { printf '\n==> %s\n' "$*"; }
stop() { printf '\nStopped: %s\n' "$*" >&2; exit 1; }

write_compose() {
  cat <<'COMPOSE'
name: jflancont
services:
  jflancont:
    image: ghcr.io/farmergamer34yt/jflancont:latest
    container_name: jflancont
    network_mode: host
    restart: unless-stopped
    environment:
      PORT: "47291"
      HA_URL: ""
      HA_TOKEN: ""
    volumes:
      - type: bind
        source: /DATA/AppData/jflancont/data
        target: /data

x-casaos:
  id: com.farmergamer34yt.jflancont
  main: jflancont
  architectures:
    - amd64
    - arm64
  title:
    en_us: JFLanCont
  tagline:
    en_us: Wake, watch and control your PCs
  description:
    en_us: A fast dashboard for Windows and Linux PCs on your network. Wake them, open a live terminal, move files and run commands over SSH.
  category: Utilities
  author: Farmergamer34yt
  developer: Farmergamer34yt
  icon: https://raw.githubusercontent.com/Farmergamer34yt/JFLanCont/main/icon.png
  scheme: http
  port_map: "47291"
  index: /
  tips:
    before_install:
      en_us: |
        Open the app straight after installing and set a password. HA_URL and HA_TOKEN are only needed for Home Assistant smart plugs.
COMPOSE
}

wait_ready() {
  local i=0
  until curl -ksSf --max-time 3 "$1/api/health" >/dev/null 2>&1; do
    i=$((i + 1)); [ "$i" -lt 60 ] || return 1
    sleep 2
  done
}

container_port() {
  local p; p=$(docker port "$APP" 2>/dev/null | sed -n 's/.*://p' | head -1)
  [ -n "$p" ] || p=$(docker inspect -f '{{range .Config.Env}}{{println .}}{{end}}' "$APP" | sed -n 's/^PORT=//p' | head -1)
  printf '%s' "${p:-$1}"
}

update() {
  local file project
  project=$(docker inspect -f '{{index .Config.Labels "com.docker.compose.project"}}' "$APP")
  file=$(docker inspect -f '{{index .Config.Labels "com.docker.compose.project.config_files"}}' "$APP")
  file=${file%%,*}
  if [ -n "$project" ] && [ -f "$file" ]; then
    say "Updating $NAME and keeping your settings"
    docker compose -p "$project" -f "$file" up -d
    return 0
  fi
  return 1
}

install_app() {
  local port="$1" ip="$2" file="/DATA/AppData/$APP/docker-compose.yml" i=0
  mkdir -p "$DATA" "${file%/*}"
  write_compose > "$file"

  sed -i "s/47291/$port/g" "$file"
  docker compose -f "$file" config -q || stop "The app definition did not pass Docker's check."

  if command -v casaos-cli >/dev/null 2>&1; then
    say "Adding $NAME to the dashboard"
    if casaos-cli app-management install -f "$file"; then
      until docker container inspect "$APP" >/dev/null 2>&1 || [ "$i" -ge 45 ]; do i=$((i + 1)); sleep 2; done
    fi
  fi
  if ! docker container inspect "$APP" >/dev/null 2>&1; then
    say "Starting $NAME with Docker directly"
    docker compose -f "$file" up -d
  fi
}

main() {
  [ "$(id -u)" = 0 ] || stop "Run this with sudo."
  command -v docker >/dev/null 2>&1 || stop "Docker was not found. This script is for ZimaOS and CasaOS."
  docker info >/dev/null 2>&1 || stop "Docker is not running."
  export DOCKER_CONFIG="${DOCKER_CONFIG:-$([ -f /DATA/.docker/config.json ] && echo /DATA/.docker || echo "${HOME:-/root}/.docker")}"
  local port="${PORT:-47291}" ip old="" base
  unset PORT
  ip=$(ip route get 1.1.1.1 2>/dev/null | sed -n 's/.* src \([0-9.]*\).*/\1/p' | head -1) || true
  [ -n "$ip" ] || ip=$(hostname -I 2>/dev/null | awk '{print $1}') || true

  say "Downloading $NAME"
  docker pull "$IMAGE" || {
    stop "The image could not be downloaded. Check this server's internet connection."
  }

  if docker container inspect "$APP" >/dev/null 2>&1; then
    port=$(container_port "$port")
    if ! update; then
      say "Replacing the old container. Your data in $DATA stays where it is"
      old="$APP-old-$(date +%Y%m%d%H%M%S)"
      docker rename "$APP" "$old"
      docker stop "$old" >/dev/null
      if ! (install_app "$port" "$ip") || ! wait_ready "$SCHEME://localhost:$port"; then
        docker rm -f "$APP" >/dev/null 2>&1 || true
        docker rename "$old" "$APP"
        docker start "$APP" >/dev/null
        stop "The new version did not start, so the old one was put back."
      fi
    fi
  else
    if (exec 3<>"/dev/tcp/127.0.0.1/$port") 2>/dev/null; then
      stop "Port $port is already in use. Choose another by adding PORT=12345 after sudo."
    fi
    install_app "$port" "$ip"
  fi

  base="$SCHEME://localhost:$port"
  wait_ready "$base" || stop "$NAME did not answer. Look at the log with: sudo docker logs $APP"
  say "$NAME is running at $SCHEME://${ip:-localhost}:$port"
  echo "    Set a password on the first visit. Do it now, because the first person to open it chooses it."
  if [ -n "$old" ]; then echo "    The old container is stopped. Once you are happy, remove it with: sudo docker rm $old"; fi
}

main
exit 0
