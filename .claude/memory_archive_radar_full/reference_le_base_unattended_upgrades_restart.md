---
name: reference-le-base-unattended-upgrades-restart
description: le-base 22.10 06:19:30 UTC перезапущен не нами — unattended-upgrades (systemd reexec + needrestart) рестартит le-base.service
metadata:
  node_type: memory
  type: reference
  originSessionId: 56c14acf-5a50-474c-ac64-8fc934278637
  modified: 2026-10-22T16:25:00.435Z
---

22.10.2026 06:19:30 UTC le-base.service перезапустил `apt-daily-upgrade` (unattended-upgrades обновил systemd → reexec → рестарт сервисов). Деплоя не было; в журнале: `Stopping le-base.service` сразу после `Reexecuting requested from client ... (unit apt-daily-upgrade.service)`.
Последствия в тот день: потерь нет (крупное событие было в 08:10), но рестарт во время каскада = прогрев (census, пулы) без выстрелов.
Проверка рестарта: `sudo journalctl --since <t-1m> --until <t+1m> | grep -iE "apt-daily|Reexecut|Stopping le-base"`.
Предложено владельцу (не сделано на 22.10): отключить авто-рестарт для прод-сервисов (needrestart `$nrconf{restart}='l'` или blacklist le-base) / окно обновлений вручную. Ohio и Hetzner (lec-gnosis) проверить на то же.
Связано: [[project-le-base-full-deploy-2026-08-14]].

**01.12.2026 повтор на arb-c-large:** 06:57:36 UTC unattended-upgrades (libexpat1) → needrestart перезапустил arb-engine (≈ 9 с).
Владелец: запретить авторестарт arb-* — `ops/needrestart/arb.conf` (`$nrconf{override_rc}{qr(^arb-)} = 0;`), ставит
`ops/deploy_le_base44.sh`; коммит 81177ebd, **уйдёт со следующей выкладкой** (на сервер вручную не ставили).
