# Переезд Fitbot на собственный сервер

Инструкция для VPS с Ubuntu 22.04/24.04. Бот работает через **long polling**,
поэтому одновременно на старом и новом сервере его запускать нельзя: два
процесса с одним токеном начнут конфликтовать за GetUpdates.

## Что понадобится

- VPS: 1 vCPU, 1 ГБ RAM, 10 ГБ диска (лучше 2 ГБ RAM).
- Домен, например \`bot.example.com\`, и доступ к его DNS.
- Docker 24+ с плагином compose **или** Python 3.11 для systemd-варианта.
- Старый бот остановлен, свежий бэкап базы скачан.

Проверка Docker на сервере:

\`\`\`bash
docker --version
docker compose version
\`\`\`

## 1. Остановить старый бот и забрать базу

1. В старом боте (или на панели) выполните \`/backup\`.
2. Скачайте свежий \`fitbot-*.db\` из папки \`backups/\` на хостинге.
3. **Остановите/удалите старый контейнер** — иначе получите
   \`Conflict: terminated by other getUpdates request\`.

Проверьте файл локально:

\`\`\`bash
ls -lh fitbot-*.db
\`\`\`

Размер обычно десятки–сотни КБ. Это база пользователей, подписок, веса и
дневника.

## 2. Домен и файрвол

В DNS добавьте A-запись:

\`\`\`
bot.example.com  A  <IP сервера>
\`\`\`

На сервере откройте только SSH, HTTP и HTTPS:

\`\`\`bash
sudo ufw allow OpenSSH
sudo ufw allow 80/tcp
sudo ufw allow 443/tcp
sudo ufw enable
\`\`\`

**Порт 3000 наружу не открывайте.** К нему обращается только Caddy/nginx.

## 3. Код и настройки

### Вариант A: Docker Compose (рекомендуется)

\`\`\`bash
sudo mkdir -p /opt/fitbot
sudo chown "$USER":"$USER" /opt/fitbot
cd /opt/fitbot
git clone https://github.com/moonlight7321/Fitbot.git .
\`\`\`

Если репозиторий закрыт или нет доступа к GitHub — распакуйте резервную
копию \`fitbot-source-*.zip\` или клонируйте из \`fitbot-git-*.bundle\`:

\`\`\`bash
git clone fitbot-git-YYYYMMDD-XXXX.bundle .
\`\`\`

Создайте \`.env\`:

\`\`\`bash
cp .env.example .env
nano .env
chmod 600 .env
\`\`\`

Обязательные значения для сервера — в \`deploy/.env.server.example\`:

\`\`\`env
DOMAIN=bot.example.com
WEBAPP_URL=https://bot.example.com/
WEBAPP_PORT=3000
DB_PATH=/data/fitbot.db
BACKUP_DIR=/data/backups

TELEGRAM_TOKEN=...
OWNER_ID=7884152551
CHANNEL_ID=@SportBodyLogic
POST_TIMES=07:00,19:00
TIMEZONE=Europe/Moscow

DEEPSEEK_API_KEY=...
GIGACHAT_AUTH_KEY=...
\`\`\`

Остальные ключи (GigaChat, цены, купоны, QR) перенесите из старой панели.

Создайте каталог данных и положите туда базу:

\`\`\`bash
mkdir -p data data/backups
cp /path/to/fitbot-YYYYMMDD-HHMMSS.db data/fitbot.db
sudo chown -R 10001:10001 data
\`\`\`

\`10001\` — UID пользователя \`bot\` внутри контейнера. Без смены владельца
бот не сможет писать базу и бэкапы.

Если QR-файл лежит не в репозитории, положите его в корень и укажите в
\`.env\`:

\`\`\`env
PAYMENT_QR_PATH=payment_qr.jpg
\`\`\`

### Вариант B: без Docker (systemd + nginx)

\`\`\`bash
sudo apt update
sudo apt install -y python3.11 python3.11-venv sqlite3 nginx certbot python3-certbot-nginx
sudo useradd --system --home /opt/fitbot --shell /usr/sbin/nologin fitbot
sudo mkdir -p /opt/fitbot
# разложите код в /opt/fitbot
cd /opt/fitbot
sudo -u fitbot python3.11 -m venv .venv
sudo -u fitbot .venv/bin/pip install -r requirements.txt
\`\`\`

В \`.env\` поменяйте пути на абсолютные:

\`\`\`env
DB_PATH=/opt/fitbot/data/fitbot.db
BACKUP_DIR=/opt/fitbot/data/backups
WEBAPP_PORT=3000
WEBAPP_URL=https://bot.example.com/
\`\`\`

\`\`\`bash
sudo mkdir -p /opt/fitbot/data/backups
sudo cp fitbot-YYYYMMDD-HHMMSS.db /opt/fitbot/data/fitbot.db
sudo chown -R fitbot:fitbot /opt/fitbot/data
sudo cp deploy/fitbot.service /etc/systemd/system/fitbot.service
sudo systemctl daemon-reload
sudo systemctl enable --now fitbot
sudo systemctl status fitbot
\`\`\`

Для HTTPS настройте nginx по \`deploy/nginx.conf\` (порт 3000 слушает
\`127.0.0.1\`), затем:

\`\`\`bash
sudo certbot --nginx -d bot.example.com
\`\`\`

### Telegram API на российском VPS

С этого сервера DNS-адрес `api.telegram.org` может не отвечать (таймаут),
хотя другие сайты открываются. В `docker-compose.yml` уже прописан
`extra_hosts` с проверенным IP `149.154.167.220`; он задаётся переменной
`TELEGRAM_IP` в `.env`. Если Bot API перестанет отвечать, проверьте:

```bash
curl -sS --resolve api.telegram.org:443:149.154.167.220 \
  https://api.telegram.org/bot123/getMe
```

Ответ `404` или `401` означает, что Telegram доступен. Если таймаут —
найдите другой рабочий IP Bot API или используйте прокси/зарубежный VPS.

## 4. Запуск через Docker

\`\`\`bash
cd /opt/fitbot
docker compose -f deploy/docker-compose.yml --env-file .env up -d --build
\`\`\`

Caddy сам получит сертификат Let's Encrypt, когда DNS уже указывает на
сервер и открыты 80/443.

Смотреть логи:

\`\`\`bash
docker compose -f deploy/docker-compose.yml logs -f bot
\`\`\`

В логах должно быть:

\`\`\`
Токен принят Telegram: @Sport_FitnessBot
Канал доступен: BODY LOGIC (@SportBodyLogic)
Тем в ротации: 82 (встроенных 82, из интернета 0)
Мини-апп слушает порт 3000
Бот запущен, жду команды
\`\`\`

И отдельно Caddy:

\`\`\`bash
docker compose -f deploy/docker-compose.yml logs -f caddy
\`\`\`

## 5. Проверка после переезда

1. \`curl http://127.0.0.1:3000/api/health\` — должен вернуть JSON с \`"ok": true\`.
2. \`curl https://bot.example.com/api/health\` — тот же ответ через HTTPS.
3. В Telegram откройте бота → «Приложение» — мини-апп должен открыться.
4. Проверьте: профиль, план, дневник, вес, подписку у старого пользователя.
5. Выполните \`/backup\` и убедитесь, что файл появился в \`data/backups/\`.
6. Выполните \`/newtopics\` — должен появиться список новых тем.
7. Дождитесь ближайшего автопоста или запустите \`/post\` вручную.

## 6. Бэкапы и обновления

Бот сам делает дневной бэкап в \`data/backups/\`. Копируйте его вне сервера:

\`\`\`bash
# пример cron на сервере
0 5 * * * /opt/fitbot/deploy/offsite-backup.sh /opt/fitbot/data/backups user@backup-host:/backups/fitbot
\`\`\`

Скрипт использует \`rsync\`, поэтому на сервере нужен \`rsync\`. Если
внешнего сервера нет — хотя бы скачивайте архив на компьютер.

Обновление кода:

\`\`\`bash
cd /opt/fitbot
git pull --ff-only
docker compose -f deploy/docker-compose.yml --env-file .env up -d --build
docker image prune -f
\`\`\`

## 7. Если что-то пошло не так

| Симптом | Причина и что делать |
|---|---|
| \`Conflict: terminated by other getUpdates\` | Запущен второй экземпляр со старым токеном. Остановите старую панель или контейнер. |
| Caddy не получает сертификат | DNS ещё не обновился или закрыты 80/443. Проверьте \`dig bot.example.com\` и \`ufw status\`. |
| Мини-апп пустой / ошибка авторизации | В \`WEBAPP_URL\` неверный домен или нет HTTPS. Должен быть ровно \`https://bot.example.com/\`. |
| Бот не видит базу | Проверьте \`DB_PATH\` и владельца \`data\`: для Docker — UID 10001. |
| Нет картинок | Проверьте \`GIGACHAT_AUTH_KEY\` и лимиты GigaChat. В логах будет причина. |
| Нет новых тем | \`/newtopics\` покажет ошибку источника или DeepSeek. |

Откат: остановите новый контейнер, включите старый бот в панели и верните
DNS на прежний адрес.

## 8. Безопасность

- \`.env\` — только на сервере, права \`600\`, в git не попадает.
- Не публикуйте порт 3000 наружу, не отключайте файрвол.
- Вход по SSH — только ключом, пароль отключите.
- Токен бота и ключи при переезде передавайте через менеджер паролей, а не
  через чат или git.
- Если токен мог утечь — перевыпустите его в BotFather и обновите \`.env\`.
