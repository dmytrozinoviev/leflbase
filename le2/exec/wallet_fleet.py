"""Флот EOA: одна цель — одна tx — один EOA (урок 9: в v1 ложный страж головы цепочки nonce держал весь хвост).

Кошелёк в аренде у одной стоящей tx, пока её судьба не решена по цепи (vt_lane освобождает). Роль кошелька
(например s1, s2, probe) задаётся в [fleet.wallets]; стратегия берёт кошелёк только своей роли.
Ручные переводы с ключей флота запрещены (урок 12: ручной перевод съел nonce стоящей tx) — пополнение и вывод
делаются с отдельных ключей, движок ресинкует счётчик сам.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, field

from chain.rpc import Pool
from chain.signer import Signer
from exec.nonce import NonceBook


@dataclass
class Wallet:
    name: str
    role: str
    signer: Signer
    nonce: NonceBook
    balance: int = -1                    # wei; −1 — ещё не читали
    leased_by: str = ""                  # ключ плана стоящей tx
    paused: bool = False                 # снят с работы (ручное решение / подозрение на чужой nonce)
    meta: dict = field(default_factory=dict)

    @property
    def address(self) -> str:
        return self.signer.address


class WalletFleet:
    def __init__(self, keys: dict[str, str], roles: dict[str, str], chain_id: int):
        self.wallets: dict[str, Wallet] = {}
        for name, role in roles.items():
            if name not in keys:
                continue                      # кошелёк описан, ключа на этой машине нет — не наш
            s = Signer(keys[name], chain_id)
            self.wallets[name] = Wallet(name, role, s, NonceBook(s.address))
        self._lock = asyncio.Lock()

    def __len__(self) -> int:
        return len(self.wallets)

    def by_role(self, role: str) -> list[Wallet]:
        return [w for w in self.wallets.values() if w.role == role]

    async def lease(self, role: str, key: str, min_balance: int = 0) -> Wallet | None:
        """Свободный кошелёк роли с балансом ≥ min_balance: при min_balance > 0 — наименьший подходящий (17.12: крупные
        полосы остаются крупным целям раунда), иначе — с наибольшим балансом; None — подходящих нет."""
        async with self._lock:
            free = [w for w in self.by_role(role)
                    if not w.leased_by and not w.paused and w.nonce.chain >= 0 and w.balance >= min_balance]
            if not free:
                return None
            w = min(free, key=lambda x: x.balance) if min_balance > 0 else max(free, key=lambda x: x.balance)
            w.leased_by = key
            return w

    async def release(self, w: Wallet) -> None:
        async with self._lock:
            w.leased_by = ""

    async def refresh(self, pool: Pool) -> dict[str, str]:
        """Балансы и счётчики nonce всех кошельков. Сбой — прежние значения остаются (не обнуляем)."""
        errs: dict[str, str] = {}

        async def one(w: Wallet) -> None:
            b, n = await asyncio.gather(pool.balance(w.address), w.nonce.sync(pool))
            if b.ok:
                w.balance = b.value
            else:
                errs[w.name] = b.error[:80]
            if n is None:
                errs[w.name] = "nonce"

        await asyncio.gather(*(one(w) for w in self.wallets.values()))
        return errs

    def summary(self) -> list[dict]:
        return [{"name": w.name, "role": w.role, "addr": w.address, "eth": round(w.balance / 1e18, 5),
                 "nonce": w.nonce.chain, "leased": w.leased_by, "paused": w.paused} for w in self.wallets.values()]
