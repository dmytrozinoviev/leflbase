---
name: project-le-base-proliv-2026-08-28-cbada
description: "Пролив 28.08 на le-base — упущены $2362 на cbADA/USDC; причина не в гейтах, а в отсутствии Chainlink ADA/USD в CHAINLINK_FEEDS + мёртвый RPC_WARM + газ на операторах"
metadata: 
  node_type: memory
  type: project
  originSessionId: fbfd3f52-2367-488e-a502-425efde80a63
  modified: 2026-08-28T18:48:06.679Z
---

2026-08-28, свеча 16:00 UTC. На Base Morpho прошло 8 ликвидаций за день (12:00–18:20 UTC),
4 из них в проливе — все в рынке **cbADA/USDC**. Наш `missed_liquidations` совпал с независимым
ончейн-сканом 1:1 → телеметрия P1-1 честная, слепых зон в детекте нет.

Упущен один реальный шанс: `0xDF9aF3Cd…`, repaid $18 630, **премия $2 361.57**, забрал `0x39B1bC83`
в блоке 50572467. Полный разбор (по блокам, с адресами и планом фиксов) —
`liquidation_engine_base/docs/fixes/2026-08-28_PROLIV_CBADA_MISS_AND_RPC_DEGRADATION.md`,
скрипты форензики — `liquidation_engine_base/scripts/forensics_2026-08-28/`.

**Ключевой вывод: гейты ни при чём, ослаблять нечего.** Ончейн-HF позиции был 1.0044 ≥10 минут
подряд (не ликвидируемо), и стал <1 РОВНО в блоке ликвидации, когда обновился Chainlink **ADA/USD**
(`0x34cD971a…`, aggregator `0x540e67A1…`): 0.202398 → 0.201025. Конкурент зашёл в том же блоке.

Три независимые причины промаха, каждая достаточна:
1. **ADA/USD нет в `config.CHAINLINK_FEEDS`** → ни `oracle_tx_worker`, ни preconf-вотч
   (`resolve_aggregators` читает тот же словарь) его не видят; цена cbADA у нас только DEX-spot 30 с.
   Preconf-форы ~2 с (как у WETH/cbBTC/AAVE) по всему периметру P2 (cbADA/cbDOGE/cbXRP/SOL/KTA) НЕТ.
   Известные фиды: ADA/USD `0x34cD971a092d5411bD69C10a5F0A7EEF72C69041`,
   DOGE/USD `0x8422f3d3CAFf15Ca682939310d6A5e619AE08e57`.
2. **Газ (P0-3 от 21.08, открыт)**: операторы по 0.0004 ETH → потолок подписуемой прибыли **$6**.
   $2 362 не подписывается по построению → см. [[feedback-remind-enable-morpho-rbf]].
3. **`RPC_WARM=base.lava.build` отдаёт 410 Gone** → см. [[feedback-le-base-rpc-warm-lava-dead]].

Ложный след, уже проверенный и опровергнутый (не искать заново): `hf_last=1.1092` в логе промаха —
это ПОСТликвидационное состояние cbADA-позиции (сверено с остатком долга/коллатераля), а не
«вели не тот рынок у мультирыночного заёмщика».

Побочные дефекты (детали в доке): preconf переигрывает старые логи и нет guard'а монотонности round
(класс [[feedback-price-cache-round-id-guard]]); `MORPHO_CENSUS` 28.08 засеял скоупинг-карту 0 при
54k накануне; `_filter_and_upsert` использует `active_borrowers()` без `_ex` (fail-open при
непрочитанных парах — то, что для эвикшена чинили в P0-1); `_unmap_borrower` сносит заёмщика из всех
рынков при закрытии долга в одном; `morpho_record_cache` ключуется только по адресу.

Сервис при этом НЕ падал: uptime 5 суток, NRestarts=0, ни трейсбеков, ни kill-switch.
Фиксы отложены на следующую сессию — порядок P0…P4 в конце дока.
