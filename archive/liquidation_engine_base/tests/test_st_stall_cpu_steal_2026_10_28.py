"""ST (28.10): строка LOOP_STALL несёт CPU процесса/steal за провал и занятые потоки даже при «занятом» loop."""

import asyncio
import re
import threading
import time

from workers import sniper_broadcast as sb


def test_cpu_marks_and_note():
    m0 = sb._cpu_marks()
    end = time.process_time() + 0.05
    while time.process_time() < end:
        pass
    note = sb._cpu_note(m0, sb._cpu_marks(), 0.05)
    m = re.match(r"cpu=(\d+)ms/50ms steal=(\d+%|\?)", note)
    assert m, note
    assert int(m.group(1)) >= 30


def test_idle_pool_worker_is_idle():
    from concurrent.futures import ThreadPoolExecutor
    import sys
    with ThreadPoolExecutor(1, thread_name_prefix="idle_pool") as ex:
        ex.submit(lambda: None).result()
        time.sleep(0.02)
        t = next(t for t in threading.enumerate() if t.name.startswith("idle_pool"))
        assert sb._is_idle_any(sys._current_frames()[t.ident])


def test_stall_line_names_gil_hog(monkeypatch, capsys):
    """Loop «занят» (стоит на вызове в ожидании GIL), GIL держит чужой поток — его имя в other, cpu≈провал."""
    monkeypatch.setattr(sb, "_STALL_SAMPLE_S", 0.05)
    sb.KILL_EVENT.clear()
    stop = threading.Event()

    def hog():
        end = time.monotonic() + 0.4
        x = 0
        while time.monotonic() < end:
            x += 1

    async def main():
        loop_thread = threading.get_ident()
        sb._loop_thread_id[0] = loop_thread
        sb._loop_beat[0] = time.monotonic()
        threading.Thread(target=sb._stall_sampler_thread, daemon=True, name="stall_sampler_t").start()
        await asyncio.sleep(0.03)
        sb._loop_beat[0] = time.monotonic()
        h = threading.Thread(target=hog, name="gil_hog")
        h.start()
        h.join()                         # loop стоит, отметок нет
        for _ in range(10):
            sb._loop_beat[0] = time.monotonic()
            await asyncio.sleep(0.03)
    try:
        asyncio.run(main())
    finally:
        sb.KILL_EVENT.set()
        time.sleep(0.05)
        sb.KILL_EVENT.clear()
    out = capsys.readouterr().out
    line = next(l for l in out.splitlines() if "[LOOP_STALL]" in l)
    assert "gil_hog" in line, line
    m = re.search(r"cpu=(\d+)ms/(\d+)ms", line)
    assert m and int(m.group(1)) >= 0.5 * int(m.group(2)), line
