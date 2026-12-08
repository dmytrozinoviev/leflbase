---
name: feedback-breakdown-silent-skip-fix
description: "Critical bug — breakdown worker had dead-code failure tracking; all cold pool fetch failures silently skipped via continue inside except block, never updating _touch_position → 78% stale watchlist"
metadata: 
  node_type: memory
  type: feedback
  originSessionId: 15e499b0-dd22-4701-ba38-fa4363f3a3ac
---

# BUG-STALE (2026-05-24): position_breakdown_worker silent skip bug

The `_fetch_failures` tracking block (lines 680-704) in `position_breakdown_worker.py` was DEAD CODE.

**Root cause**: Inside `except Exception as e:` block (line 649), there was `if not _fetch_ok: continue` (lines 678-679). This `continue` fired BEFORE the code could fall through to the failure-tracking block at lines 680-704 (which is OUTSIDE the except block at a different indentation level).

**Effect**: ALL cold-pool fetch failures → silent `continue` → `_touch_position` never called → `_refresh_times` never updated → WATCHDOG saw 78% stale positions, 25 CRITICAL HOT positions.

**Fix** (2026-05-24, pid 1232675): Deleted lines 678-679 (`if not _fetch_ok: continue`). Now the except block exits naturally and flows to lines 680-704 where failure tracking, `_try_direct_hf_update`, logging, and `_touch_position` run correctly.

**Verification**: stale dropped from 78% (917 stale) to 0% immediately after restart. HOT stale dropped from 25 to 1-2.

**Why:** Line 678's `continue` was inside the `except` block (20-space indent), while the failure tracking code was at 12-space indent (outside try/except). They looked like sequential code but were at different block levels.

**How to apply:** When writing try/except inside a for loop, be careful about `continue` inside the except block — it may inadvertently skip code that appears after the try/except at the same indentation as the for loop body.
