---
name: reference-dashboard-web
description: Дашборд опубликован в вебе на https://lefl.duckdns.org (nginx+certbot+Basic Auth) на Ohio
metadata: 
  node_type: memory
  type: reference
  originSessionId: 598240a1-f181-4048-a13a-9f424d71f655
---

Radar Dashboard доступен публично по **https://lefl.duckdns.org** (с 2026-06-13) —
SSH-туннель больше не обязателен. Деплои сразу видны по этой ссылке.

- **DNS:** DuckDNS `lefl.duckdns.org` → A `3.21.95.71` (Ohio).
- **nginx vhost:** `/etc/nginx/sites-available/lefl` (symlink в `sites-enabled/`) —
  reverse-proxy на `127.0.0.1:8080` (сервис `radar-dashboard`), TLS, Basic Auth,
  проксирование WebSocket `location /ws` (покрывает `/ws/live`).
- **TLS:** Let's Encrypt `/etc/letsencrypt/live/lefl.duckdns.org/`, авто-renew (certbot timer). Истекает 2026-09-11, продлевается сам.
- **Basic Auth:** файл `/etc/nginx/.htpasswd-lefl` (APR1). Логин `radar`, пароль `MDIjMYK1Q2Z44p`.
  (В `HOW_TO_OPEN.md` пароль отредактирован — НЕ коммитим секрет в git, реальный хранится только здесь, локально.)
- **AWS SG:** порты 80 и 443 открыты (уже были — на Ohio есть другие nginx-сайты).
- Деплой дашборда не трогает nginx — `deploy.sh` + `systemctl restart radar-dashboard`, nginx проксирует тот же порт. См. [[reference-ohio-deploy]] (деплой дашборда отдельно от движка).
