---
name: feedback-python-signing-backend-coincurve
description: eth_keys без coincurve подписывает на чистом Python (6.5 мс, 13–31 под нагрузкой) — в движках ставить coincurve и проверять бэкенд на старте
metadata:
  type: feedback
---
В движках на web3/eth_account подпись идёт через eth_keys; без пакета `coincurve` бэкенд — `NativeECCBackend` (чистый Python): на le-base 6.3 мс на подпись в покое и 13–31 мс под нагрузкой (GIL) — 2/3 подготовки выстрела. С `coincurve` (libsecp256k1) — 0.77 мс, подписанная tx побайтово та же (RFC 6979).

**Why:** замер 15.10 тенью подготовки transmit на le-base: план 2 мс, подпись — главный шаг; ждали «медленный план», а он ни при чём.
**How to apply:** в любом движке (Ohio v3, le-base, новые) — `coincurve` в requirements, строка старта `ECDSA backend`, тест на бэкенд. Ohio v3 проверен 15.10 — уже CoinCurveECCBackend (0.35 мс); проблема была только у le-base. Связано с [[project-le-base-confirm-pool-deadlock-2026-10-15]].
