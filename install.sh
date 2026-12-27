#!/bin/bash
# USLUB: one-shot install for a fresh Ubuntu droplet.
# Run:  bash <(curl -fsSL https://raw.githubusercontent.com/Muhammad-3067/Uslub/main/install.sh)
set -e
REPO="https://github.com/Muhammad-3067/Uslub.git"
DIR=/opt/uslub
[ "$(id -u)" = 0 ] || { echo "Запустите от root"; exit 1; }

echo "== 1/6 Обновление системы и Docker"
export DEBIAN_FRONTEND=noninteractive
apt-get update -y
apt-get install -y ca-certificates curl git ufw sqlite3
command -v docker >/dev/null || curl -fsSL https://get.docker.com | sh

echo "== 2/6 Swap 2 ГБ (для сервера с 1 ГБ памяти)"
if ! swapon --show | grep -q /swapfile; then
  fallocate -l 2G /swapfile && chmod 600 /swapfile && mkswap /swapfile && swapon /swapfile
  grep -q /swapfile /etc/fstab || echo '/swapfile none swap sw 0 0' >> /etc/fstab
fi

echo "== 3/6 Файрвол (22, 80, 443)"
ufw allow 22/tcp >/dev/null; ufw allow 80/tcp >/dev/null; ufw allow 443/tcp >/dev/null
ufw --force enable >/dev/null

echo "== 4/6 Загрузка кода"
if [ -d "$DIR/.git" ]; then git -C "$DIR" pull --ff-only; else git clone "$REPO" "$DIR"; fi
cd "$DIR"

echo "== 5/6 Настройки"
if [ ! -f .env ]; then
  read -r -p "Домен (например uslub.duckdns.org): " DOMAIN </dev/tty
  read -r -s -p "Токен бота от BotFather (ввод скрыт): " BOT_TOKEN </dev/tty; echo
  read -r -p "Ваш Telegram ID для админки (можно позже, Enter чтобы пропустить): " ADMIN </dev/tty
  read -r -p "Click service_id (Enter чтобы пропустить): " CS </dev/tty
  CM=""; CK=""
  if [ -n "$CS" ]; then
    read -r -p "Click merchant_id: " CM </dev/tty
    read -r -s -p "Click secret key (скрыт): " CK </dev/tty; echo
  fi
  umask 077
  cat > .env <<EOF
DOMAIN=$DOMAIN
BASE_URL=https://$DOMAIN
BOT_TOKEN=$BOT_TOKEN
ADMIN_IDS=$ADMIN
CLICK_SERVICE_ID=$CS
CLICK_MERCHANT_ID=$CM
CLICK_SECRET_KEY=$CK
SHOP_NAME=GoldStar
PROMO_CODE=FIRST10
PROMO_PERCENT=10
COURIER_FEE=10000
FREE_SHIPPING_FROM=100000
EOF
else
  echo ".env уже есть, оставляю как есть"
fi

echo "== 6/6 Запуск"
mkdir -p sites
[ -e sites/_empty.caddy ] || echo '# placeholder' > sites/_empty.caddy
docker compose up -d --build
(crontab -l 2>/dev/null | grep -v uslub/backup.sh; echo "30 3 * * * /opt/uslub/backup.sh") | crontab -
echo
echo "Готово. Откройте https://$(grep ^DOMAIN= .env | cut -d= -f2) в браузере."
echo "Проверка: docker compose -f $DIR/docker-compose.yml logs --tail 30"
