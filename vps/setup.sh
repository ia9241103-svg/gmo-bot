#!/bin/bash
# GMO FX Bot を Ubuntu の VPS に常駐させるセットアップ
# 使い方: このフォルダ一式をVPSに置いて  sudo bash vps/setup.sh
set -e
BOT_DIR="$(cd "$(dirname "$0")/.." && pwd)"
RUN_USER="${SUDO_USER:-$USER}"

if ! command -v python3 >/dev/null; then apt-get update && apt-get install -y python3; fi

ENV_FILE=/etc/gmo-fx-bot.env
if [ ! -f "$ENV_FILE" ]; then
  read -rp "GMO_API_KEY: " K
  read -rsp "GMO_API_SECRET: " S; echo
  read -rp "NTFY_TOPIC（通知用の名前、不要なら空Enter）: " T
  printf 'GMO_API_KEY=%s\nGMO_API_SECRET=%s\nNTFY_TOPIC=%s\n' "$K" "$S" "$T" > "$ENV_FILE"
  chmod 600 "$ENV_FILE"
fi

cat > /etc/systemd/system/gmo-fx-bot.service <<UNIT
[Unit]
Description=GMO FX Bot
After=network-online.target
Wants=network-online.target

[Service]
User=$RUN_USER
WorkingDirectory=$BOT_DIR
EnvironmentFile=$ENV_FILE
ExecStart=/usr/bin/python3 -u $BOT_DIR/gmo_fx_bot.py run
Restart=always
RestartSec=10

[Install]
WantedBy=multi-user.target
UNIT

systemctl daemon-reload
systemctl enable --now gmo-fx-bot
echo "起動しました。ログ: journalctl -u gmo-fx-bot -f"
