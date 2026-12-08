"""Артефакт AaveLiquidatorV5 для ядра (S4, 16.10.2026): out_forge → contracts/artifacts/AaveLiquidatorV5.json.

Ядро не зовёт forge в рантайме: берёт создающий код (деплой S5, стенд anvil) и рантайм-код со смещениями immutables
(POOL, MORPHO, BALANCER, owner) — по ним `adapters/aave_v3/liquidator.runtime_code` собирает код развёрнутого
контракта для state override (симуляция выстрела до деплоя) без деплоя. Порядок immutables = порядок объявления
(id узлов AST растут по исходнику); стенд S4 сверяет собранный код с кодом, развёрнутым настоящей tx, побайтово.

    cd contracts && forge build && python3 scripts/export_artifact.py
"""
import hashlib
import json
import pathlib

ROOT = pathlib.Path(__file__).resolve().parent.parent
NAMES = ["POOL", "MORPHO", "BALANCER", "owner"]          # порядок объявления в AaveLiquidatorV5.sol


def main():
    a = json.loads((ROOT / "out_forge/AaveLiquidatorV5.sol/AaveLiquidatorV5.json").read_text())
    refs = a["deployedBytecode"]["immutableReferences"]
    ids = sorted(refs, key=int)
    if len(ids) != len(NAMES):
        raise SystemExit(f"immutables: {len(ids)} ≠ {len(NAMES)} — сверить NAMES с исходником")
    src = (ROOT / "src/AaveLiquidatorV5.sol").read_bytes()
    out = {
        "contract": "AaveLiquidatorV5",
        "source_sha256": hashlib.sha256(src).hexdigest(),
        "compiler": a.get("metadata", {}).get("compiler", {}).get("version", ""),
        "bytecode": a["bytecode"]["object"],
        "deployed": a["deployedBytecode"]["object"],
        "immutables": {n: [r["start"] for r in refs[i]] for n, i in zip(NAMES, ids)},
        "slots": {"operators": 0, "swapTargets": 1},      # forge inspect storageLayout
        "methods": a["methodIdentifiers"],
    }
    p = ROOT / "artifacts/AaveLiquidatorV5.json"
    p.write_text(json.dumps(out, indent=1))
    print(f"{p}: рантайм {len(out['deployed']) // 2 - 1} байт, immutables "
          + ", ".join(f"{k}×{len(v)}" for k, v in out["immutables"].items()))


if __name__ == "__main__":
    main()
