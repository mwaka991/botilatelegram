# Production deployment: Ubuntu/Debian VPS

This runbook deploys the Telegram polling bot, authenticated administration
dashboard, and persistent broadcast worker on one VPS. Nginx publishes the
dashboard on your domain with HTTPS; port 8000 remains private on localhost.

The current 28 destination IDs are included in `deploy/initial_channels.json`.
The importer is additive: it inserts missing IDs and never removes or overwrites
existing channel records. New channels can later be added from the dashboard.

## 1. Prepare the VPS and domain

Use Ubuntu 22.04/24.04 or Debian 12, Python 3.12, a sudo-capable account, and a
domain name such as `dashboard.example.com`.

1. Create DNS `A` (and, if used, `AAAA`) records pointing the dashboard hostname
   to this VPS. Do not publish port 8000.
2. Allow SSH and web traffic on ports 22, 80, and 443 in the cloud firewall.
3. Ensure the Telegram bot can be made an administrator of each destination
   channel/group and has permission to post.
4. Do not run a second copy of this bot token elsewhere. Telegram polling must
   have a single active bot process.

## 2. Install the application

```bash
sudo apt update
sudo apt install -y git python3.12 python3.12-venv python3-pip nginx certbot python3-certbot-nginx sqlite3
sudo adduser --system --group --home /opt/telegram-channel-bot \
  --no-create-home --shell /usr/sbin/nologin telegrambot
sudo git clone --branch production-readiness \
  https://github.com/mwakahuu/botilatelegram.git /opt/telegram-channel-bot
sudo chown -R telegrambot:telegrambot /opt/telegram-channel-bot

sudo -u telegrambot python3.12 -m venv /opt/telegram-channel-bot/.venv
sudo -u telegrambot /opt/telegram-channel-bot/.venv/bin/pip install --upgrade pip
sudo -u telegrambot /opt/telegram-channel-bot/.venv/bin/pip install \
  -r /opt/telegram-channel-bot/requirements.txt
sudo install -d -o telegrambot -g telegrambot -m 750 \
  /opt/telegram-channel-bot/data \
  /opt/telegram-channel-bot/data/media \
  /opt/telegram-channel-bot/logs
```

If you are deploying a later merged release, replace `production-readiness`
with the approved branch or tag.

## 3. Configure secrets and persistent storage

Create a root-owned environment file; never copy `.env` or `.env.local` into
GitHub or the VPS checkout.

```bash
sudo install -o root -g telegrambot -m 640 /dev/null \
  /etc/telegram-channel-bot.env
sudoedit /etc/telegram-channel-bot.env
```

Set these values, replacing the examples. Keep the generated session secret
stable across restarts and backups.

```dotenv
BOT_TOKEN=<token-from-BotFather>
OWNER_USER_ID=<your-Telegram-user-id>
SHARE_LINK=https://t.me/your_public_channel
SESSION_SECRET=<random-value-at-least-32-characters>
ADMIN_USERNAME=<initial-admin-name>
ADMIN_PASSWORD=<strong-unique-initial-password>
DATA_DIR=/opt/telegram-channel-bot/data
MEDIA_DIR=/opt/telegram-channel-bot/data/media
DATABASE_URL=
COOKIE_SECURE=true
ENVIRONMENT=production
LOG_LEVEL=INFO
MAX_MESSAGES_PER_MINUTE=5
REMOVE_CAPTIONS=false
REMOVE_LINKS=true
SENDING_INTERVAL_SECONDS=1
WORKER_POLL_SECONDS=2
DEFAULT_FORMATTING=HTML
```

Generate a session secret with:

```bash
python3 -c 'import secrets; print(secrets.token_urlsafe(48))'
```

Then verify file ownership and mode:

```bash
sudo chown root:telegrambot /etc/telegram-channel-bot.env
sudo chmod 640 /etc/telegram-channel-bot.env
```

The initial administrator is created only when the database has no matching
user. Changing `ADMIN_PASSWORD` later does not reset an existing account.
Change administrator passwords through a controlled account-management
procedure; do not put real credentials in the repository.

## 4. Import the current destination IDs

Run the importer before starting the services. It adds missing IDs as active,
unverified channel entries. It does not delete destinations or alter existing
records, so rerunning it is safe.

```bash
sudo -u telegrambot env DATA_DIR=/opt/telegram-channel-bot/data \
  /opt/telegram-channel-bot/.venv/bin/python \
  /opt/telegram-channel-bot/deploy/import_channels.py
```

Expect 28 imported destinations on a new database, or fewer if some already
exist. The stored type defaults to `channel` until the bot can query Telegram;
supergroups are identified when their chat details are refreshed.

Before enabling distribution, add the bot as an administrator with posting
rights in every destination. After deployment, sign in and use **Test** on
each channel to refresh its Telegram details. An unverified entry is retained
if Telegram cannot be reached; it is not silently discarded.

## 5. Install and start the three systemd services

```bash
sudo cp /opt/telegram-channel-bot/deploy/telegram-channel-bot.service \
  /etc/systemd/system/
sudo cp /opt/telegram-channel-bot/deploy/telegram-channel-web.service \
  /etc/systemd/system/
sudo cp /opt/telegram-channel-bot/deploy/telegram-channel-worker.service \
  /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now telegram-channel-bot telegram-channel-web telegram-channel-worker
```

Verify all services:

```bash
sudo systemctl --no-pager --full status \
  telegram-channel-bot telegram-channel-web telegram-channel-worker
sudo journalctl -u telegram-channel-bot -n 100 --no-pager
sudo journalctl -u telegram-channel-web -n 100 --no-pager
sudo journalctl -u telegram-channel-worker -n 100 --no-pager
curl -fsS http://127.0.0.1:8000/health
```

The local health endpoint should return `{"status":"ok","database":"ok"}`.
Only one worker instance can hold the data-directory lock. The dashboard
Overview reports bot polling heartbeat, Telegram API connectivity, and worker
heartbeat. A missing/stale bot heartbeat means polling is not running.

The Overview **Bot control** switch is backed by the shared database. OFF
persists across restarts, stops polling, prevents workers from claiming jobs,
and blocks each Telegram send at dispatch. Turning it ON resumes eligible work.
Missed one-time broadcasts default to `missed` for review rather than sending
in a burst; this policy can be changed in Settings. Recurring jobs skip missed
occurrences and continue at their next scheduled time.

## 6. Put the dashboard on your domain with HTTPS

Create `/etc/nginx/sites-available/telegram-channel-dashboard` and replace
`dashboard.example.com` with your hostname:

```nginx
server {
    listen 80;
    listen [::]:80;
    server_name dashboard.example.com;

    client_max_body_size 50m;

    location / {
        proxy_pass http://127.0.0.1:8000;
        proxy_http_version 1.1;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
    }
}
```

Enable the site, check Nginx, then obtain a TLS certificate:

```bash
sudo ln -s /etc/nginx/sites-available/telegram-channel-dashboard \
  /etc/nginx/sites-enabled/telegram-channel-dashboard
sudo nginx -t
sudo systemctl reload nginx
sudo certbot --nginx -d dashboard.example.com
sudo certbot renew --dry-run
```

Enable the host firewall only after confirming SSH access:

```bash
sudo ufw allow OpenSSH
sudo ufw allow 'Nginx Full'
sudo ufw enable
```

Open `https://dashboard.example.com`, sign in with the initial admin
credentials, and confirm the Overview health indicators. Keep port 8000 closed
to the public internet.

## 7. Production acceptance checklist

- [ ] DNS resolves to the VPS and HTTPS certificate is valid.
- [ ] All three systemd services are enabled and active.
- [ ] Dashboard login works; cookies are secure behind HTTPS.
- [ ] Overview reports the bot and worker as running and Telegram API connected.
- [ ] All 28 seeded destinations appear; no destination was deleted.
- [ ] Bot has posting rights in every destination; test each channel.
- [ ] Send one deliberately approved test broadcast to a selected test channel.
- [ ] Confirm delivery history and error reporting before using “all active”.
- [ ] Confirm no other host is polling with the same bot token.

## Backups

Back up the SQLite database and media together. For a consistent backup, stop
the three application services, archive the data directory, then start them
again:

```bash
sudo systemctl stop telegram-channel-bot telegram-channel-web telegram-channel-worker
sudo tar -czf "/var/backups/telegram-channel-bot-$(date +%F-%H%M).tar.gz" \
  -C /opt/telegram-channel-bot data
sudo systemctl start telegram-channel-bot telegram-channel-web telegram-channel-worker
```

Keep encrypted copies off the VPS. The environment file is separate and must
also be backed up securely; it contains the bot token and session secret.

## Updating and rollback

Before an update, back up `data/` and record the deployed commit:

```bash
cd /opt/telegram-channel-bot
git rev-parse HEAD | sudo tee /var/backups/telegram-channel-bot-previous-commit
sudo systemctl stop telegram-channel-bot telegram-channel-web telegram-channel-worker
sudo -u telegrambot git fetch origin
sudo -u telegrambot git checkout production-readiness
sudo -u telegrambot git pull --ff-only origin production-readiness
sudo -u telegrambot /opt/telegram-channel-bot/.venv/bin/pip install \
  -r /opt/telegram-channel-bot/requirements.txt
sudo systemctl start telegram-channel-bot telegram-channel-web telegram-channel-worker
```

For rollback, stop the services, check out the saved commit, restore the matching
database/media backup if a schema change was made, reinstall requirements, and
start the services. Never delete the persistent `data/` directory during an
application rollback.

## Adding destinations later

Use **Channels & Groups → Add channel or group** in the dashboard. Only the
Telegram chat ID is required. New entries are stored in the production
database; no source edit, GitHub update, or service restart is needed.
