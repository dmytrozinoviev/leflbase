---
name: feedback-le-base-rsync-delete-backups-data
description: Деплой le-base: rsync --delete из VIRGINIA.md (до 18.10) сносил серверные backups/ и data/*.json.gz (курсор Moonwell) — exclude backups/, P data/*.json.gz, -c
metadata:
  type: feedback
---

Команда деплоя le-base в `.claude/VIRGINIA.md` до 18.10 (`rsync -av --delete` без защиты) в сухом прогоне показала удаление всех `backups/pre_*` и `data/moonwell_state.json.gz`, `morpho_scoping.json.gz`, `morpho_watch_seed.json.gz` — их нет в репо.

**Why:** серверные бэкапы — единственный откат файлами; `moonwell_state.json.gz` — курсор логов Moonwell (без него тёплый старт с посева).
**How to apply:** полный синк le-base только с `--exclude='backups/' --filter='P data/*.json.gz'` и `-c` (по mtime «едут» сотни неизменённых файлов); всегда сухой прогон и `grep delet` до боевого. Команда в VIRGINIA исправлена (d6cad2a1). Аналог Ohio: [[feedback_rsync_delete_eats_server_backups]].

**27.10:** сухой прогон показал `deleting data/mw_gov_pending.json` (очередь сторожа governance, рантайм, не в репо) — добавлен `--filter='P data/*.json'` в команду VIRGINIA.md. Любой новый рантайм-файл в data/ проверять на сухом прогоне.

**09.11:** плюс `--exclude='data/svr_oracle_feeds.json.gz'` — рантайм фидов OFS; `P` не защищает от ПЕРЕЗАПИСИ локальной копией (`-c`). Все `data/*.json.gz` не исключать — `moonwell_seed_*.json.gz` в репо.

**10.11:** опции rsync, собранные в переменную (`O="--exclude=… …"; rsync $O …`), в zsh НЕ дробятся на слова → все exclude
пропали, сухой прогон показал `deleting backups/…` (не выполнено). Деплой — только полной командой из VIRGINIA § «Деплой», без переменных.