#!/data/data/com.termux/files/usr/bin/bash
export PREFIX=/data/data/com.termux/files/usr
export PATH=$PREFIX/bin:$PATH
export HOME=/data/data/com.termux/files/home
export LD_LIBRARY_PATH=$HOME/whisper.cpp/build/bin:$HOME/llama.cpp/build/bin:$PREFIX/lib
export GIT_SSH_COMMAND="ssh -o StrictHostKeyChecking=no"

termux-wake-lock 2>/dev/null || true

echo "$(date): [STARTUP] Nuclear AI Supervisor starting..." >> $HOME/nuclear_supervisor.log

dumpsys battery reset 2>/dev/null || true

# Auto-detect repository root directory (supports cool-bohr and phone-whisper-server)
REPO=""
for DIR in "$PWD" "$HOME/cool-bohr" "$HOME/phone-whisper-server" "$HOME" "/sdcard/cool-bohr" "/sdcard/Download/cool-bohr"; do
  if [ -d "$DIR/.git" ]; then
    REPO="$DIR"
    break
  fi
done
if [ -z "$REPO" ]; then
  REPO="$HOME/cool-bohr"
fi
SYNCED_URL=""
LAST_PROBE_TIME=$(date +%s)
LAST_LOG_TRIM=$(date +%s)
LAST_PAGES_HEARTBEAT=0
LAST_GIT_PULL=$(date +%s)
FAIL_COUNT=0
GW_FAIL_COUNT=0

pull_latest_code() {
  if [ -d "$REPO/.git" ]; then
    cd "$REPO"
    git fetch origin main 2>/dev/null || true
    LOCAL=$(git rev-parse HEAD 2>/dev/null)
    REMOTE=$(git rev-parse origin/main 2>/dev/null)
    if [ "$LOCAL" != "$REMOTE" ]; then
      git reset --hard origin/main 2>/dev/null && \
        echo "$(date): [GIT-PULL] Updated to latest code: $REMOTE" >> $HOME/nuclear_supervisor.log
    fi
    cp -f "$REPO/mobile/gateway.py" "$HOME/gateway.py" 2>/dev/null || true
    cp -f "$REPO/mobile/gridlock.py" "$HOME/gridlock.py" 2>/dev/null || true
    cp -f "$REPO/mobile/start_ai.sh" "$HOME/start_ai.sh" 2>/dev/null || true
    cp -f "$REPO/mobile/slm_self_heal.py" "$HOME/slm_self_heal.py" 2>/dev/null || true
    cp -f "$REPO/monopoly.html" "$HOME/monopoly.html" 2>/dev/null || true
    cp -f "$REPO/notebook.html" "$HOME/notebook.html" 2>/dev/null || true
    cp -f "$REPO/stats.html" "$HOME/stats.html" 2>/dev/null || true
    cp -f "$REPO/noir_og.jpg" "$HOME/noir_og.jpg" 2>/dev/null || true
    cp -f "$REPO/colab_og_cover.jpg" "$HOME/colab_og_cover.jpg" 2>/dev/null || true
    cp -f "$REPO/favicon.ico" "$HOME/favicon.ico" 2>/dev/null || true
    cp -f "$REPO/favicon.png" "$HOME/favicon.png" 2>/dev/null || true
    cp -f "$REPO/favicon.svg" "$HOME/favicon.svg" 2>/dev/null || true
    cp -f "$REPO/maker.md" "$HOME/maker.md" 2>/dev/null || true
    cp -f "$REPO/docs.html" "$HOME/docs.html" 2>/dev/null || true
    cp -f "$REPO/swades.py" "$HOME/swades.py" 2>/dev/null || true
    cp -f "$REPO/swades.js" "$HOME/swades.js" 2>/dev/null || true
    cp -f "$REPO/mobile/currents_news_bot.py" "$HOME/currents_news_bot.py" 2>/dev/null || true
    mkdir -p "$HOME/services" 2>/dev/null || true
    cp -rf "$REPO/services/"* "$HOME/services/" 2>/dev/null || true
  fi
}

[ -f "$HOME/.swades.env" ] && set -a && . "$HOME/.swades.env" && set +a
SWADES_DIR="${SWADES_DIR:-$HOME/Swades}"
[ -d "$SWADES_DIR" ] || SWADES_DIR="/home/soham/Swades"

start_swades_daemon() {
  [ -f "$SWADES_DIR/swades_daemon.py" ] || return 0
  SWADES_BIND_HOST=127.0.0.1 \
  SWADES_PORT="${SWADES_PORT:-6081}" \
  SWADES_CLOUD_MODE="${SWADES_CLOUD_MODE:-1}" \
  SWADES_ENGINE_HOME="${SWADES_ENGINE_HOME:-$HOME/.swades_engine}" \
  SWADES_WORKSPACES_DIR="${SWADES_WORKSPACES_DIR:-$HOME/.swades_engine/workspaces}" \
  SWADES_STATE_DIR="${SWADES_STATE_DIR:-$HOME/.swades_engine/state}" \
  python3 -u "$SWADES_DIR/swades_daemon.py" >> "$HOME/swades_daemon.log" 2>&1 &
  echo "$(date): [SWADES] Launched swades_daemon.py (PID $!)" >> $HOME/nuclear_supervisor.log
}

start_swades_notifier() {
  [ -d "$HOME/services/swades_notifier" ] || return 0
  cd "$HOME"
  SWADES_DAEMON_URL="http://127.0.0.1:${SWADES_PORT:-6081}" \
  SWADES_NOTIFIER_DB="${SWADES_NOTIFIER_DB:-$HOME/.swades_engine/notifier_outbox.db}" \
  python3 -u -m services.swades_notifier.worker >> "$HOME/swades_notifier.log" 2>&1 &
  echo "$(date): [SWADES-NOTIFIER] Launched notifier sidecar (PID $!)" >> $HOME/nuclear_supervisor.log
}

start_gateway() {
  pull_latest_code
  cd "$HOME"
  python3 $HOME/gateway.py >> $HOME/gateway.log 2>&1 &
  echo "$(date): [START] Launched gateway.py (PID $!)" >> $HOME/nuclear_supervisor.log
}

start_redis() {
  if [ -x "$PREFIX/bin/redis-server" ]; then
    $PREFIX/bin/redis-server --port 6379 --daemonize yes --maxmemory 128mb --maxmemory-policy allkeys-lru --save "" --appendonly no 2>/dev/null || true
    echo "$(date): [REDIS] Launched native in-memory redis-server" >> $HOME/nuclear_supervisor.log
  fi
}

start_tunnel() {
  cloudflared tunnel --url http://127.0.0.1:8080 --protocol http2 --edge-ip-version 4 --no-autoupdate > $HOME/cf_tunnel.log 2>&1 &
  echo $! > $HOME/cloudflared.pid
  echo "$(date): [TUNNEL] Launched cloudflared (PID $!)" >> $HOME/nuclear_supervisor.log
}

if ! pgrep -f "battery_daemon.sh" > /dev/null && ! pgrep -f "update_hardware.sh" > /dev/null; then
  /system/bin/sh /data/local/tmp/battery_daemon.sh >/dev/null 2>&1 &
fi

if ! pgrep -f "redis-server" > /dev/null; then
  start_redis
fi

if ! pgrep -f "gateway.py" > /dev/null; then
  start_gateway
fi

if ! pgrep -f "swades_daemon.py" > /dev/null; then
  start_swades_daemon
fi

if ! pgrep -f "services.swades_notifier.worker" > /dev/null; then
  start_swades_notifier
fi

if ! pgrep -f "video_explainer_service.py" > /dev/null; then
  if [ -f "$HOME/services/video_explainer_service.py" ]; then
    nohup python3 -u "$HOME/services/video_explainer_service.py" >> "$HOME/video_explainer.log" 2>&1 &
    echo "$(date): [VIDEO] Launched video_explainer_service.py (PID $!)" >> $HOME/nuclear_supervisor.log
  fi
fi

TUNNEL_START_TIME=$(date +%s)
if ! pgrep -f "cloudflared tunnel" > /dev/null; then
  start_tunnel
fi

if [ ! -f "$HOME/.disable_currents" ] && ! pgrep -f "currents_news_bot.py" > /dev/null; then
  python3 $HOME/currents_news_bot.py 7200 >> $HOME/currents_news_bot.log 2>&1 &
fi

while true; do
  NOW=$(date +%s)

  if ! pgrep -f "redis-server" > /dev/null; then
    start_redis
  fi

  if [ ! -f "$HOME/.disable_currents" ] && ! pgrep -f "currents_news_bot.py" > /dev/null; then
    python3 $HOME/currents_news_bot.py 7200 >> $HOME/currents_news_bot.log 2>&1 &
  fi

  if ! pgrep -f "battery_daemon.sh" > /dev/null && ! pgrep -f "update_hardware.sh" > /dev/null; then
    /system/bin/sh /data/local/tmp/battery_daemon.sh >/dev/null 2>&1 &
  fi

  if [ $((NOW - LAST_GIT_PULL)) -ge 20 ]; then
    LAST_GIT_PULL=$NOW
    if [ -d "$REPO/.git" ]; then
      cd "$REPO"
      git fetch origin main 2>/dev/null || true
      LOCAL=$(git rev-parse HEAD 2>/dev/null)
      REMOTE=$(git rev-parse origin/main 2>/dev/null)
      if [ "$LOCAL" != "$REMOTE" ]; then
        echo "$(date): [GIT-UPDATE] New code detected, hot-reloading gateway..." >> $HOME/nuclear_supervisor.log
        git reset --hard origin/main 2>/dev/null
        cp -f "$REPO/mobile/gateway.py" "$HOME/gateway.py" 2>/dev/null || true
        cp -f "$REPO/mobile/gridlock.py" "$HOME/gridlock.py" 2>/dev/null || true
        cp -f "$REPO/monopoly.html" "$HOME/monopoly.html" 2>/dev/null || true
        cp -f "$REPO/notebook.html" "$HOME/notebook.html" 2>/dev/null || true
        cp -f "$REPO/docs.html" "$HOME/docs.html" 2>/dev/null || true
        cp -f "$REPO/swades.py" "$HOME/swades.py" 2>/dev/null || true
        cp -f "$REPO/swades.js" "$HOME/swades.js" 2>/dev/null || true
        cp -f "$REPO/mobile/currents_news_bot.py" "$HOME/currents_news_bot.py" 2>/dev/null || true
        cp -f "$REPO/mobile/start_ai.sh" "$HOME/start_ai.sh" 2>/dev/null || true
        pkill -9 -f "gateway.py" 2>/dev/null || true
        pkill -9 -f "currents_news_bot.py" 2>/dev/null || true
        echo "$(date): [GIT-RELOAD] Reloading start_ai supervisor..." >> $HOME/nuclear_supervisor.log
        exec /data/data/com.termux/files/usr/bin/bash "$HOME/start_ai.sh"
      fi
    fi
  fi

  GW_ALIVE=1
  if ! pgrep -f "gateway.py" > /dev/null; then
    GW_ALIVE=0
  else
    GW_STATUS=$(python3 -c 'import urllib.request; sys_exit = lambda c: exit(0 if c == 200 else 1); print(urllib.request.urlopen("http://127.0.0.1:8080/v1/health", timeout=3).getcode())' 2>/dev/null || echo "000")
    if [ "$GW_STATUS" != "200" ]; then
      GW_FAIL_COUNT=$((GW_FAIL_COUNT + 1))
      if [ "$GW_FAIL_COUNT" -ge 12 ]; then
        GW_ALIVE=0
        GW_FAIL_COUNT=0
      fi
    else
      GW_FAIL_COUNT=0
    fi
  fi

  if [ "$GW_ALIVE" -eq 0 ]; then
    echo "$(date): [CRITICAL] gateway.py dead/unresponsive! Re-spawning with latest code..." >> $HOME/nuclear_supervisor.log
    pkill -9 -f "gateway.py" 2>/dev/null || true
    sleep 1
    start_gateway
    sleep 3
  fi

  if [ -f "$SWADES_DIR/swades_daemon.py" ] && ! pgrep -f "swades_daemon.py" > /dev/null; then
    echo "$(date): [RECOVERY] Re-spawning swades_daemon.py..." >> $HOME/nuclear_supervisor.log
    start_swades_daemon
  fi

  if [ -d "$HOME/services/swades_notifier" ] && ! pgrep -f "services.swades_notifier.worker" > /dev/null; then
    echo "$(date): [RECOVERY] Re-spawning swades_notifier..." >> $HOME/nuclear_supervisor.log
    start_swades_notifier
  fi

  IS_TUNNEL_DEAD=0
  if ! pgrep -f "cloudflared" > /dev/null; then
    IS_TUNNEL_DEAD=1
  fi

  CURRENT_ACTIVE_URL=$(grep -oE "https://[a-zA-Z0-9-]+\.trycloudflare\.com" $HOME/cf_tunnel.log 2>/dev/null | grep -v "api.trycloudflare.com" | tail -n 1)
  if [ -n "$CURRENT_ACTIVE_URL" ] && [ $((NOW - TUNNEL_START_TIME)) -ge 45 ] && [ $((NOW - LAST_PROBE_TIME)) -ge 30 ]; then
    LAST_PROBE_TIME=$NOW
    PROBE_STATUS=$(python3 -c 'import urllib.request, sys; sys.exit(0 if urllib.request.urlopen("'"$CURRENT_ACTIVE_URL"'/telemetry", timeout=8).getcode() == 200 else 1)' 2>/dev/null && echo "200" || echo "000")
    if [ "$PROBE_STATUS" = "200" ]; then
      FAIL_COUNT=0
    else
      FAIL_COUNT=$((FAIL_COUNT + 1))
      echo "$(date): [PROBE WARN] Status $PROBE_STATUS on $CURRENT_ACTIVE_URL (fail $FAIL_COUNT/5)" >> $HOME/nuclear_supervisor.log
      if [ "$FAIL_COUNT" -ge 5 ]; then
        IS_TUNNEL_DEAD=1
        FAIL_COUNT=0
      fi
    fi
  fi

  if [ "$IS_TUNNEL_DEAD" -eq 1 ]; then
    echo "$(date): [RECOVERY] Re-spawning cloudflared tunnel..." >> $HOME/nuclear_supervisor.log
    if [ -f "$HOME/slm_self_heal.py" ]; then
      python3 $HOME/slm_self_heal.py >> $HOME/slm_self_heal.log 2>&1 || true
    fi
    pkill -9 -x "cloudflared" 2>/dev/null || true
    sleep 1
    start_tunnel
    TUNNEL_START_TIME=$(date +%s)
    LAST_PROBE_TIME=$(date +%s)
    FAIL_COUNT=0
    sleep 5
  fi

  # 1-second dynamic tunnel check: extract active trycloudflare URL
  URL=$(grep -oE "https://[a-zA-Z0-9-]+\.trycloudflare\.com" $HOME/cf_tunnel.log 2>/dev/null | grep -v "api.trycloudflare.com" | tail -n 1)

  # Instant change detection: if tunnel changed, register and push immediately
  if [ -n "$URL" ] && [ "$URL" != "$SYNCED_URL" ]; then
    echo "$URL" > $HOME/current_url.txt
    echo "$(date): [TUNNEL-DETECT] Cloudflare Tunnel changed to $URL. Syncing..." >> $HOME/nuclear_supervisor.log

    for RETRY in 1 2 3; do
      REG_RESP=$(python3 -c 'import urllib.request, json; data = json.dumps({"endpoint": "'"$URL"'", "secret": "mobile_ai_nuclear_key"}).encode(); req = urllib.request.Request("https://phone-whisper-server.pages.dev/register_tunnel", data=data, headers={"Content-Type": "application/json", "User-Agent": "Mozilla/5.0"}); print(urllib.request.urlopen(req, timeout=4).read().decode())' 2>/dev/null || echo "")
      if echo "$REG_RESP" | grep -q "registered"; then
        echo "$(date): [EDGE-SYNC] Registered new tunnel with Cloudflare Edge" >> $HOME/nuclear_supervisor.log
        break
      fi
      sleep 0.5
    done

    GIT_OK=0
    if [ -d "$REPO/.git" ]; then
      cd "$REPO"
      git fetch origin main 2>/dev/null || true
      git reset --hard origin/main 2>/dev/null || true
      cat << JSON_EOF > endpoint.json
{
  "endpoint": "$URL",
  "inference": "$URL/inference",
  "telemetry": "$URL/telemetry",
  "phone_lan_ip": "http://192.168.29.2:8080",
  "mode": "dual_worldwide_and_local",
  "port": 8080,
  "updated_at": "$(date -u +%Y-%m-%dT%H:%M:%SZ)"
}
JSON_EOF
      sed -i "s|const DEFAULT_FALLBACK_ORIGIN = \".*\";|const DEFAULT_FALLBACK_ORIGIN = \"$URL\";|" functions/_proxy.js 2>/dev/null || true
      git add endpoint.json functions/_proxy.js 2>/dev/null || true
      git commit -m "chore(tunnel): Auto-sync live endpoint [$URL]" 2>/dev/null || true
      if git push origin main 2>/dev/null; then
        echo "$(date): [SUCCESS] Synced URL to GitHub: $URL" >> $HOME/nuclear_supervisor.log
        GIT_OK=1
      else
        echo "$(date): [GIT-WARN] git push failed from phone, will retry" >> $HOME/nuclear_supervisor.log
      fi
    fi

    if [ "$GIT_OK" -eq 1 ]; then
      SYNCED_URL="$URL"
    fi
  elif [ -n "$URL" ] && [ $((NOW - LAST_PAGES_HEARTBEAT)) -ge 10 ]; then
    LAST_PAGES_HEARTBEAT=$NOW
    python3 -c 'import urllib.request, json; data = json.dumps({"endpoint": "'"$URL"'", "secret": "mobile_ai_nuclear_key"}).encode(); req = urllib.request.Request("https://phone-whisper-server.pages.dev/register_tunnel", data=data, headers={"Content-Type": "application/json", "User-Agent": "Mozilla/5.0"}); urllib.request.urlopen(req, timeout=3)' >/dev/null 2>&1 &
  fi

  if [ $((NOW - LAST_LOG_TRIM)) -ge 1800 ]; then
    LAST_LOG_TRIM=$NOW
    for LOG_FILE in "$HOME/nuclear_supervisor.log" "$HOME/gateway.log" "$HOME/cf_tunnel.log"; do
      if [ -f "$LOG_FILE" ]; then
        tail -n 1000 "$LOG_FILE" > "$LOG_FILE.tmp" && mv "$LOG_FILE.tmp" "$LOG_FILE"
      fi
    done
  fi

  sleep 1
done
