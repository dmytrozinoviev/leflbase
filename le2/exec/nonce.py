"""Nonce EOA — одна реализация на движок (в v1 — 37 функций в 14 файлах; уроки 9–13).

Источник правды — счётчик nonce цепи (`eth_getTransactionCount`). Пула нет (мемпула на Base нет, условные tx не
видны), поэтому `pending` не используем вовсе.
  • Счётчик монотонен: ответ ниже уже виденного = отставшая реплика (NM 10.11: publicnode ответил 243, потом 242, и v1
    откатил легший nonce → 10 раундов «nonce too low»). Берём максимум.
  • Судьба условной tx — по счётчику НА БЛОКЕ ub (`eth_getTransactionCount(addr, ub)`): узел, ещё не видевший ub,
    отвечает ошибкой (FAIL → ждём), а не старым числом. «Легла» ⇔ счётчик(ub) > nonce.
  • Сбой RPC — не вердикт: None, ничего не решаем (урок 16).
"""
from __future__ import annotations

from chain.rpc import Pool


class NonceBook:
    def __init__(self, address: str):
        self.address = address
        self.chain = -1                  # максимум счётчика, виденный с цепи (latest или на блоке)
        self.stale = 0                   # сколько раз узел ответил ниже виденного

    def note(self, n: int) -> int:
        """Учесть ответ цепи; вернуть max (монотонный счётчик)."""
        if n > self.chain:
            self.chain = n
        elif n < self.chain:
            self.stale += 1
        return self.chain

    async def sync(self, pool: Pool) -> int | None:
        """Счётчик latest (максимум с виденным). None — ни один узел не ответил."""
        r = await pool.nonce(self.address, "latest")
        return self.note(r.value) if r.ok else None

    async def at_block(self, pool: Pool, block: int) -> int | None:
        """Счётчик после блока `block`. None — узел ещё не видел блок или сбой (не вердикт)."""
        r = await pool.nonce(self.address, block)
        if not r.ok:
            return None
        self.note(r.value)
        return r.value

    def next(self) -> int:
        """Nonce для новой tx: одна стоящая tx на EOA → это всегда текущий счётчик цепи."""
        if self.chain < 0:
            raise RuntimeError(f"nonce {self.address}: не синхронизирован")
        return self.chain

    @staticmethod
    def landed(count_after: int, nonce: int) -> bool:
        return count_after > nonce
