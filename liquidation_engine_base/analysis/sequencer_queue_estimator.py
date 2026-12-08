"""Stub — sequencer queue estimator (no-op for v3)."""


def record_block(block_num: int, timestamp: float = 0.0) -> None:
    pass


def get_queue_estimate() -> float:
    return 0.0


def get_stats() -> dict:
    return {}
