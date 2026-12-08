def prune_candidates(candidates, max_candidates=200):

    """
    Limit number of candidates sent to profit simulation.

    Raised from 10 → 200: the previous cap of 10 silently discarded the most
    profitable positions.  hf_worker now sorts candidates by closeness to the
    liquidation threshold (freshest first), so the first 200 are the highest-
    priority candidates.  simulate_profit is pure Python math (<1ms per call),
    so 200 candidates add ~2ms to decision_worker — well within the budget.
    """

    if len(candidates) <= max_candidates:
        return candidates

    return candidates[:max_candidates]