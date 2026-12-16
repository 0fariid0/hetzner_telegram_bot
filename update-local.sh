#!/usr/bin/env bash
set -Eeuo pipefail
umask 077
cd -- "$(dirname -- "${BASH_SOURCE[0]}")"
app=/opt/hetzner-telegram-bot
service=hetznerbot
[[ $EUID -eq 0 ]] || { echo "Run with sudo bash update-local.sh"; exit 1; }
[[ "$PWD" != "$app" && -f "$app/.env" && -f "$app/bot.py" && -x "$app/.venv/bin/python" ]] || {
    echo "Extract to a separate directory. Existing standard installation required."; exit 1;
}
[[ $(cat VERSION) == 16.3 ]] && grep -qx 'BOT_VERSION = "16.3"' bot.py &&
    grep -qx 'INSTALLER_VERSION="16.3"' setup.sh || exit 1
bash -n setup.sh
"$app/.venv/bin/python" -m py_compile bot.py
"$app/.venv/bin/python" -m unittest -q test_reports
systemctl is-active --quiet "$service" || { echo "Existing service must be active for automatic rollback."; exit 1; }
backup=$(mktemp -d /var/backups/hetznerbot.XXXXXXXX)
echo "Backup: $backup"
files=(bot.py setup.sh VERSION)
for file in "${files[@]}" .env; do cp -a -- "$app/$file" "$backup/"; done
rollback() {
    trap - ERR INT TERM
    echo "Update failed. Restoring previous files."
    for file in "${files[@]}"; do cp -a -- "$backup/$file" "$app/$file"; done
    systemctl restart "$service"
    exit 1
}
trap rollback ERR INT TERM
for file in "${files[@]}"; do
    mode=0644
    if [[ "$file" == setup.sh ]]; then mode=0755; fi
    install -o hetznerbot -g hetznerbot -m "$mode" "$file" "$app/$file"
done
systemctl restart "$service"
sleep 5
systemctl is-active --quiet "$service"
trap - ERR INT TERM
echo "16.3 installed. Verify /reports in Telegram."
