---
name: project-le-base-full-deploy-2026-08-14
description: "le-base Virginia full code+contract deploy 2026-08-14 18:34 UTC — closes the local↔server gap, server stayed live (DRY_RUN=false) by explicit user choice"
metadata: 
  node_type: memory
  type: project
  originSessionId: eb75825b-80be-4030-852a-92ebdd5ceef2
  modified: 2026-08-14T18:37:15.684Z
---

2026-08-14 18:34 UTC: full deploy of `liquidation_engine_base/` to Virginia (`/opt/le-base/`). Closed the gap described in [[project-le-base-review-fixplan-2026-08-14]] — server now runs the code with all B1–B4/C1–C2/D1–D4 fixes, and `MORPHO_CONTRACT_ADDRESS` updated to v4 `0x204Ff7DB8E9A2d6ca93288a29321A1d3c798A1aE` (see [[project-le-base-aerodrome-v4-contract-2026-08-14]]). Full state → `VIRGINIA.md`.

**Why:** user asked to deploy explicitly ("прод сильно отстал от локальной версии"), superseding the 2026-08-12 "don't touch the server" decision recorded in `VIRGINIA.md`.

**Key decision:** before deploying, asked the user whether to leave the server on `SNIPER_DRY_RUN=true` (safe, unverified-in-prod combo of new code+new contract) or `false` (live). User chose **live** explicitly — this was a deliberate real-money risk acceptance, not a default.

**Mechanics that matter for next time:**
- `.env` is excluded from the rsync deploy command in `VIRGINIA.md` — code sync does NOT change `MORPHO_CONTRACT_ADDRESS` or `SNIPER_DRY_RUN` on the server. Those must be edited by hand on the server after rsync if they changed locally.
- requirements.txt and db/schema.sql hadn't changed since the initial fork (`fe42e182`) — no pip install / migration needed this time. Check both before assuming a plain rsync+restart is sufficient on future deploys.
- Applied `Environment=PYTHONUNBUFFERED=1` to `/etc/systemd/system/le-base.service` during this deploy (was recommended-but-not-done in `VIRGINIA.md` since 2026-08-12) — journald timestamps are now per-line accurate, not batched every ~60s.

**Post-deploy verification used:** `NRestarts=0`, grep journal for traceback/exception/critical (none), confirm `[ADAPTERS] registered 'morpho' → contract 0x204Ff7DB…` and 4 operator wallets loaded, `MORPHO_REFRESH` loop running clean (`liquidatable=0 errors=0`), census actively rebuilding. 429s from `mainnet.base.org` at bootstrap are the pre-existing known RPC-redundancy risk, unrelated to this deploy — auto-failover to publicnode confirmed working.

**Still open (unchanged by this deploy):** t3.micro burstable instance, RAM tight, RPC redundancy pool not built out, operator wallet gas thin (~$1-1.5 each) — see risk list in `VIRGINIA.md`.
