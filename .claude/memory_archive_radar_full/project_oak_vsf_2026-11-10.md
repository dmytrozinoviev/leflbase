---
name: project-oak-vsf-2026-11-10
description: 10.11 LIVE OAK (якорь HF Morpho по oracle.price() того же скана, 82f682eb 14:47) + VSF (хедж отправки validity tx в запасные узлы, cf472747 15:00); пролив 13:30 — вне Atlas $3.6k, из них cbETH $3.1k (путь 2 выкл. по капиталу)
metadata:
  type: project
---
**OAK** (`MORPHO_ANCHOR_ORACLE`=1): cbBTC 15024 книга 0x749b 1.0000 при 1.0010 на цепи → пустая пачка V6 $18.56. Якорь цены брался из кэша/applied отдельно от чтения hf_anchor. Теперь HF = hf_anchor × (p_coll/p_loan) / oracle.price() скана (рынки с известными фидами). Проверено: базис оракул=фид 11/11 точно; skew≥5bps у ~50% расчётов после рестарта — ошибка старого якоря. legacy (фиды не распознаны, ~30k расчётов/мин) — без OAK.
**OAK2/OAK3** (15:11 `0cb4f5a9`, 15:19 `deb48c34`): якорь по ответу КАЖДОГО фида оракула из того же aggregate3 скана (`anchor_feed_px`, `MORPHO_ANCHOR_FEEDS`=1); USDC/USD — стейбл, ZEC/HYPE — псевдонимы агрегатора, курсы LST/LRT/LBTC/EUR — константы. Покрытие: oak3≈240k/мин, legacy≈70, unknown≈900 (3 не-V2 оракула); не покрыты XRP/USD 0xf35059fb и безымянные адаптеры (0xd39e19e0 и др.). Рестарт 15:19: scoping 123/141 (медленный RPC), перепись дорегистрировала — после рестарта проверять watchlist ≈10k.
**VSF** (`VT_SEND_HEDGE_MS`=300): секвенсер в пролив молчал 3 с → VTS2 cbXRP 2449 / SOL 2176 не ушли. Запасные mainnet-preconf / mainnet.base.org / publicnode передают base_sendRawTransactionValidity секвенсеру дословно (проба 10.11). Приёмка — строка `[VT] send hedged` в следующий пролив.
**Пролив 10.11 13:30:** Atlas ≈$57k; вне Atlas ≈$3.6k: cbETH/USDC ≈$3.1k (берут в блоке transmit, ставки 5–30 gwei; путь 2 выкл. — [[project-disabled-until-capital-2026-11-09]]), остатки cbXRP ≈$500 (VSF). Владелец: «хочу брать все», но пополнять пока не будем (10.11).
**Открыто:** Moonwell — HF через начисление процентов (книга по stored balances, 0x0764 $177 / 0xac3f $205); TG `_why` не видит MVT; MVT KEY_2 0.0106 ETH проигрывает ставку (cbXRP $322: 1.9 vs 19.4 gwei).
