"""Stub — SVR auction monitor (no-op; svr_oracle_worker removed in v3)."""


def is_high_svr_activity(asset: str) -> bool:
    return False


def record_boost_triggered(asset: str, multiplier: float) -> None:
    pass


def get_stats() -> dict:
    return {}
