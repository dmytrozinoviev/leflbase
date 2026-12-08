"""OLR (13.11, полное ревью): blastapi отдаёт getLogs только на ≤10 блоков (11 → 400, проба с прода). При блоке
0.2 с любая пауза поллера оракулов давала окно > 10 → 400 → ротация по кругу (421 круг за 45 мин). Окно режется
под узел, отставание догоняется кусками."""
import config
from workers import sniper_oracle as so

BLAST = "https://base-mainnet.public.blastapi.io"
TEND = "https://base.gateway.tenderly.co"


def test_blastapi_window_capped_inclusive(monkeypatch):
    monkeypatch.setattr(config, "ORACLE_LOGS_RANGE_CAPS", {"blastapi.io": 10}, raising=False)
    assert so.logs_range_to(BLAST, 100, 130) == 109          # 100..109 = 10 блоков
    assert so.logs_range_to(BLAST, 100, 105) == 105          # обычный тик — без изменений


def test_other_hosts_and_empty_caps_untouched(monkeypatch):
    monkeypatch.setattr(config, "ORACLE_LOGS_RANGE_CAPS", {"blastapi.io": 10}, raising=False)
    assert so.logs_range_to(TEND, 100, 600) == 600
    monkeypatch.setattr(config, "ORACLE_LOGS_RANGE_CAPS", {}, raising=False)
    assert so.logs_range_to(BLAST, 100, 600) == 600          # откат: пусто — как было


def test_catch_up_in_chunks_reaches_head(monkeypatch):
    """Отставание 60 блоков, голова растёт на 1–2 блока за опрос (0.25 с при блоке 0.2 с): догоняем, ни один блок
    не пропущен (перекрытие 2 блока как в лупе)."""
    monkeypatch.setattr(config, "ORACLE_LOGS_RANGE_CAPS", {"blastapi.io": 10}, raising=False)
    head, last, covered = 1060, 1000, set(range(990, 1001))
    for i in range(40):
        head += 1 + (i % 2)
        frm = max(1, last + 1 - 2)
        to = so.logs_range_to(BLAST, frm, head)
        assert to - frm + 1 <= 10
        covered |= set(range(frm, to + 1))
        last = to
        if last == head:
            break
    assert last == head
    assert set(range(1000, head + 1)) <= covered


def test_env_parse_default():
    assert config.ORACLE_LOGS_RANGE_CAPS.get("blastapi.io") == 10
