---
name: feedback-wait-loop-pgrep-self-match
description: "pgrep/pkill -f видят сами себя (цикл ожидания, ssh-команда); ожидание через `until ! pgrep -f \"<скрипт>\"` зависает навсегда — pgrep находит командную строку самого цикла; ждать по файлу-маркеру/строке лога"
metadata:
  node_type: memory
  type: feedback
  originSessionId: a9b157e9-a2a0-4220-a233-42686fde6bb6
  modified: 2026-11-23T09:14:40.320Z
---

`until ! pgrep -f "frontier.py fetch"; do sleep; done` никогда не выходит: команда цикла сама содержит строку
«frontier.py fetch», и `pgrep -f` находит её. 23.11 так зависли три ожидания (≈10 мин впустую, владелец не понимал, сколько ждать).

**Why:** цикл ожидания — тоже процесс с этим текстом в argv.

**How to apply:** ждать по результату — `until grep -q "^name" run.log || grep -q Traceback run.log` или по файлу-маркеру
(`...; echo DONE > x.done`), либо `wait $PID`. Срок ожидания писать владельцу сразу — [[feedback-announce-wait-time]].

**25.11 то же с `pkill -f` по ssh:** `ssh host 'pkill -f "run_probe.sh s19_tri"; …'` убил собственную ssh-сессию (её argv
содержит строку) → exit 255, остаток команды не выполнился. Убивать по PID (`ps -eo pid,args | grep … | grep -v grep` → `kill PID`).
