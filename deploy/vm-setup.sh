#!/usr/bin/env bash
# Installs or updates the app on a fresh Debian or Ubuntu server. Safe to run again: it keeps your answers and queue.
set -euo pipefail
REPO="${REPO:-https://github.com/TemuulenDagvadorj/cloud-to-youtube}"
DIR="${DIR:-$HOME/cloud-to-youtube}"

command -v git >/dev/null || { sudo apt-get update -qq; sudo apt-get install -y -qq git; }
command -v docker >/dev/null || curl -fsSL https://get.docker.com | sudo sh

if [ -d "$DIR/.git" ]; then git -C "$DIR" pull --ff-only; else git clone --depth 1 "$REPO" "$DIR"; fi
cd "$DIR"

# ask VARIABLE "question" "pattern the answer must match" "what to say if it doesn't" [hidden]
ask() {
  local answer
  while true; do
    if [ "${5:-}" = hidden ]; then read -rsp "$2: " answer; echo; else read -rp "$2: " answer; fi
    answer="$(printf %s "$answer" | sed 's/^[[:space:]]*//; s/[[:space:]]*$//')"
    [[ "$answer" =~ $3 ]] && [[ "$answer" != *\'* ]] && break
    echo "  $4"
  done
  printf -v "$1" %s "$answer"
}

if [ ! -f .env ]; then
  ask DOMAIN "Your address, like myname.duckdns.org" '^[a-z0-9-]+(\.[a-z0-9-]+)+$' "Just the name in lowercase, without https:// or slashes."
  ask CLIENT_ID "Google client ID" '^[^[:space:]]+\.apps\.googleusercontent\.com$' "It ends in .apps.googleusercontent.com"
  ask CLIENT_SECRET "Google client secret (hidden as you paste)" '^[^[:space:]]{10,}$' "That looks too short. Copy it again." hidden
  while true; do
    ask PASSWORD "Choose a password for the control panel (hidden)" '^.{12,}$' "Use at least 12 characters, with no ' character." hidden
    ask AGAIN "Type it again" '' "" hidden
    [ "$PASSWORD" = "$AGAIN" ] && break
    echo "  Those didn't match."
  done
  # Single quotes stop Docker Compose from treating $ in a password as a variable.
  (umask 077; cat > .env.new <<ENV
BASE_URL='https://$DOMAIN'
DOMAIN='$DOMAIN'
GOOGLE_CLIENT_ID='$CLIENT_ID'
GOOGLE_CLIENT_SECRET='$CLIENT_SECRET'
ADMIN_PASSWORD='$PASSWORD'
SECRET_KEY='$(openssl rand -hex 32)'
ENV
  )
  mv .env.new .env
fi

mkdir -p data && sudo chown 1000:1000 data
sudo docker compose up -d --build

ADDRESS=$(sed -n "s/^BASE_URL='\{0,1\}\([^']*\)'\{0,1\}$/\1/p" .env)
echo "Waiting for $ADDRESS (the first certificate can take a minute)"
for _ in $(seq 36); do
  if curl -fsS --max-time 5 "$ADDRESS/health" >/dev/null 2>&1; then
    echo "Ready. Open $ADDRESS"; exit 0
  fi
  sleep 5
done
echo "It isn't answering yet. Check that the address points to this server and ports 80 and 443 are open."
echo "To see why: cd $DIR && sudo docker compose logs --tail 40"
exit 1
