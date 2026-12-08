---
name: project-vt2g-live-2026-11-16
description: 16.11 12:04 VT2G LIVE — гонка transmit cbETH/AERO стоящей validity tx на одну цель со стражами (проигрыш $0) на новой полосе KEY_5 0x16a8bF8c (0.05 ETH с KEY_2), пополнение ступенью SWEEP
metadata:
  type: project
---

**Что:** путь 2 (transmit OCR2 cbETH/AERO, без SVR) снова LIVE как VT2G, код `106128a6` (`workers/vt2_transmit.py`). Одна цель на стоящую validity tx; условия AND: answer(R+1) за порогом HF=1 (+20 bps), страж position (borrowShares ≥, collateral ≤), цены пулов маршрута (SS, газ по этой ставке в пороге); ставка 60% модельного профита, окно 30 блоков без замен. Пустая посадка/ревёрт → стоп-файл `/opt/le-base/data/vt2g_stop.json` + TG.

**Полоса KEY_5** `0x16a8bF8cE317974ab660082E82283319321b91B2` — кошелёк владельца (ключ в `.env` прода `MORPHO_OPERATOR_KEY_5`; локальный `Radar/tmp.txt` с ключом — попросил владельца удалить), `setOperator` на V7 0xB94a2a58 (tx 0x82a940c1). 0.05 ETH переложено с KEY_2 (MVT использует ~0.01–0.02; цель KEY_2 в SWEEP 0.08 → 0.03). `SWEEP_TARGETS` ступенями: KEY_3:0.5 → KEY_5:0.4 → KEY_3:1.0 → KEY_2:0.03 → KEY_1:0.05 → KEY_4:0.5.

**Why:** разбор 16.11 — вне Atlas крупные деньги только в гонке transmit cbETH ($74k бонуса топ-40 за обвальную неделю), победители — стоящие validity tx в том же флешблоке, проигрыш у них бесплатный; проба VTG-P подтвердила страж ($0). Новых денег нет (владелец, 16.11) — делить KEY_3 с LEFT отвергнуто (LEFT ≈$460/нед, разлок через 1–4 с после раунда, nonce не отдать мгновенно).

**How to apply:** при 0.05 ETH ставка ≤ ~70 gwei против 500+ у победителей — побед почти не ждать; растёт из профита. Приёмка — по событию `[VT2] landed … src=vt2g`. Не включать замену/продление с ×1.2 (ставка вышла бы за долю профита). Связано: [[project-missed-week-coverage-2026-11-16]], [[reference-base-validity-transactions]], [[feedback-guards-everywhere-no-paid-misses]].
