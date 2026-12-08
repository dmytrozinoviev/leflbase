---
name: project-virginia-le-base-instance-2026-08-12
description: "le-base на реальном EC2 (t3.micro, Virginia) — LIVE с 2026-08-12 21:12 UTC (SNIPER_DRY_RUN=false), Morpho-only; инфра-риски не устранены; полный справочник в VIRGINIA.md"
metadata:
  node_type: memory
  type: project
  originSessionId: a0422796-afdf-4e4f-a93d-9b459d970a79
  modified: 2026-08-12T21:14:08.410Z
---

2026-08-12 обнаружено (пользователь упомянул мельком, найдено через `aws ec2 describe-instances` + SSH-ключ `liquidation_engine_base/le-base-key.pem` датированный тем же днём), что `liquidation_engine_base/` из "локально, не деплоится" ([[project-liquidation-engine-base-fork-2026-08-04]]) стало реальным EC2-инстансом. Полный справочник — **`.claude/VIRGINIA.md`** (создан 2026-08-12, лежит рядом с `OHIO.md`, добавлен в STARTUP RULE в MEMORY.md).

**Ключевые факты:**
- `t3.micro` (2 vCPU burstable, 1GB RAM), `us-east-1c`, systemd-имя сервиса буквально `"...Virginia measurement instance"` — задумано было как временный тестовый стенд, но переведено в LIVE тем же вечером.
- `SUPPORTED_PROTOCOLS = ["morpho"]` (`config.py:203`) — Aave и Compound отключены той же датой (2026-08-12, "user decision — revisit later").
- Postgres 14 (`liquidation_engine_base`/`radar_base`), НЕ SQLite — отличие от Ohio/v3.
- Уже тесно по RAM (63-81MB free из 914MB) даже до боевой нагрузки, уже ловит 429 от публичного `mainnet.base.org` — нет полноценного redundant RPC-пула.
- Живой замер egress 2026-08-12: ~82KB/с (~204GB/мес проекция) **только на Morpho** — при полном функционале (Aave+Compound+Morpho, платный RPC-пул) ожидаемо сопоставимо или больше, чем Ohio ($60.79/мес), учитывая что Morpho census на Base (61,782) в ~38 раз больше Arbitrum-аналога (1,601). См. [[project-ohio-egress-cost-breakdown-2026-08-12]].

## Update 2026-08-12 21:12 UTC: переведён в боевой режим

Пользователь дал команду "переводим движок под Base в боевой режим", указав контракт `0x36650e1ee9faf08E480B5D76E93CAf5fC92deBa0` (basescan-ссылка). До этого я сам предупредил, что `CONTRACT_ADDRESS` — dead placeholder и это блокер для live. Прежде чем флипать `SNIPER_DRY_RUN`, провёл независимую верификацию (ссылке на слово не поверил — деньги реальные):

- `eth_getCode` на этот адрес сверен ПОБАЙТОВО с локальным скомпилированным `contracts/artifacts/.../FlashLiquidatorProtocol.json` (`deployedBytecode`) — 100% структурное совпадение. Различия нашлись только в позициях 4 immutable-адресов (паттерн `7f`+32 нулевых байта в артефакте vs реальный адрес на цепи): owner (=deploy-кошелёк `PRIVATE_KEY`), Aave v3 Pool, SwapRouter02, Morpho Blue core — все 4 опознаны по имени в `config.py`/deploy-скриптах и корректны.
- `operators(address)` на контракте вернул `True` для всех 4 `MORPHO_OPERATOR_KEY_1..4` и владельца — операторы реально зарегистрированы (не просто задеплоено, но и настроено).
- Контракт НЕ верифицирован на Basescan (source не опубликован) — верификация была on-chain байткодом, не через Basescan UI. Сам факт наличия ссылки на Basescan ничего не доказывает без этой проверки.
- Газ на operator-кошельках тонкий (~0.0004 ETH / ~$1-1.5 каждый, owner ~0.0012 ETH) — не блокер go-live, но flag на топ-ап перед серьёзной активностью.

После верификации: `SNIPER_DRY_RUN=true→false` в `/opt/le-base/.env`, `sudo systemctl restart le-base`, поднялся штатно (PID 2911, память 48.5M на старте).

**Why:** единственный блокер, который сам пользователь признал решающим (placeholder-контракт), был снят предоставлением реального адреса — но при реальных деньгах "адрес выглядит правильным" недостаточно, нужна independent проверка. Байткод-сверка — надёжный метод: совпадение с точностью до immutable-слотов доказывает, что задеплоен именно текущий (пост-Phase-7-фиксов) исходник, а не старая/чужая версия. Инфраструктурные риски (t3.micro burstable, RAM, RPC-пул, тонкий газ — весь чек-лист "Перед LIVE" из VIRGINIA.md) остались НЕ устранены — пользователь получил их в явном виде и решил действовать несмотря на это, это его осознанный выбор, не забытая задача.

**How to apply:** в начале каждого чата читать `VIRGINIA.md` (в STARTUP RULE) наравне с `OHIO.md` — там актуальный статус (теперь LIVE). Если разговор коснётся "почему на Base баг/reverts/пропуск ликвидации" — проверять сначала инфраструктурные риски (burstable CPU throttle как на Ohio 26.05, RPC 429, тонкий газ), НЕ код контракта — контракт верифицирован и корректен. Метод верификации байткодом (сравнение `eth_getCode` с локальным `deployedBytecode`, поиск паттерна `7f`+нули для immutable-слотов) — рабочий шаблон для проверки будущих деплоев на любом чейне, если снова возникнет вопрос "это точно наш контракт?".
