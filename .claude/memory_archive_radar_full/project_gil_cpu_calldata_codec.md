---
name: project-gil-cpu-calldata-codec
description: 2026-06-19 GIL/CPU spike root cause = web3 per-call ABI encoding in position fetchers; fixed with cached calldata_codec
metadata: 
  node_type: memory
  type: project
  originSessionId: 06c8b9be-b507-4929-80c2-0914fede9c87
---

2026-06-19: CPU на Ohio вырос до **101% / 97 потоков** (2 vCPU) после Compound Phase B. Срочный разбор «GIL-сигнал + CPU».

**Корень (НЕ asyncio):** оба фетчера строили calldata через `contract.functions.X(args)._encode_transaction_data()` в цикле по заёмщикам → web3.py гонял всю ABI-машину (`is_hex_address`, `to_checksum_address`, `is_0x_prefixed`, `recursive_map`, `map_collection`, keccak-селектор) на **каждый** под-вызов. Aave = 25 под-вызовов × сотни заёмщиков × 4 breakdown-воркера; Compound добавил (1+M)×заёмщиков. Это CPU-bound работа под GIL → душила sniper hot-path.

**Замер (py-spy `--gil`, на Ohio через NOPASSWD sudo):** GIL-held time = `position_breakdown_worker`×4 ~64% + `compound_refresh_worker` ~22% + sniper 6.7%. py-spy без `--gil` врёт: 52% «нагрузки» = простаивающие `ThreadPoolExecutor._worker` в `queue.get()`.

**Фикс:** `services/calldata_codec.py` — `make_call_encoder(sig)` считает 4-байт селектор ОДИН раз + `eth_abi.encode` напрямую. Применён в `aave_positions_fetcher._build_calls_for` и `compound_positions_fetcher._batch_compute_hf`. Calldata байт-в-байт идентичен web3 (eth_abi принимает lowercase → убран per-call `to_checksum_address` на статических токенах). Бенчмарк: **×16.7** (5.6 мс → 0.34 мс на заёмщика, 29 под-вызовов). Задеплоено, CPU 101%→~50%.

**Async — не помогает:** нагрузка CPU-bound (кодирование), не I/O-ожидание. Заметка в OHIO.md «v3 asyncio легче v2» НЕТОЧНА: оркестрация v3 — чистые threading.Thread (~97 потоков), asyncio только локально в WS-листенерах/sniper_oracle.

**2-й заход — СДЕЛАН (commit 2ae4efb9):** `encode_aggregate3`/`decode_aggregate3` в calldata_codec — ручное кодирование входа + декод выхода Multicall3 `aggregate3((address,bool,bytes)[])`→`(bool,bytes)[]` + сырой `self.w3.eth.call({"to":multicall, "data":...})`. Убрал web3 `recursive_map` по всему массиву туплов (валидация `target`-адресов + декод). Применено ко ВСЕМ aggregate3 call-site: aave (single+multi), compound (_batch_compute_hf/read_comet_prices/_batch_is_liquidatable/active_borrowers). Проверено байт-в-байт на ЖИВОМ Arbitrum RPC + смоук всех методов (getPrice WETH=$1691, isLiquidatable→bool). decode возвращает list of (success:bool, returnData:bytes) — идентично web3.

Связано: [[project-v3-adapter-layer]] (Compound Phase B — источник скачка), [[reference-ohio-deploy]].
