# USLUB: магазин мужской одежды в Telegram (Mini App)

Один сервис: Mini App (`/`), админка (`/admin`), API, вебхук бота и приём платежей Click.

## Установка (Droplet Console, Ubuntu)
    bash <(curl -fsSL https://raw.githubusercontent.com/Muhammad-3067/Uslub/main/install.sh)
Скрипт спросит домен, токен бота (ввод скрыт), ваш Telegram ID и данные Click (можно пропустить).

## После установки
1. BotFather: `/mybots` → бот → Bot Settings → Menu Button (кнопка уже ставится автоматически).
2. Отправьте боту `/id`, впишите ID в `/opt/uslub/.env` (`ADMIN_IDS=`), затем `cd /opt/uslub && docker compose up -d`.
3. `/admin` в боте открывает админку: заказы, статусы, товары, фото.

## Click
В кабинете Click Merchant укажите адреса:
- Prepare: `https://ДОМЕН/api/click/prepare`
- Complete: `https://ДОМЕН/api/click/complete`
Пока `CLICK_SERVICE_ID`, `CLICK_MERCHANT_ID`, `CLICK_SECRET_KEY` пусты, оплата Click скрыта, работает только наличными.

## Обслуживание
- Обновить: `/opt/uslub/update.sh`
- Бэкап базы: ежедневно в 03:30, папка `/opt/uslub/backups` (7 копий)
- Логи: `cd /opt/uslub && docker compose logs --tail 50`
