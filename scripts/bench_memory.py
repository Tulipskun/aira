"""How long one memory recall takes, by how much the room remembers.

    PYTHONPATH=. .venv/bin/python scripts/bench_memory.py [rows ...]

The first recall of a session loads its vectors; every later one is served from memory.
"""
import asyncio
import random
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from aira import memory                       # noqa: E402
from aira.store import Store                  # noqa: E402

SESSION = "group:1:character:isla"


def fill(store: Store, rows: int, dimensions: int) -> None:
    generator = random.Random(7)
    with store.transaction(immediate=True):
        for number in range(rows):
            vector = [generator.uniform(-1, 1) for _ in range(dimensions)]
            memory.save_memory_vector(f"memory number {number}", vector, "u1",
                                      "2026-12-02T00:00:00Z", SESSION)


async def measure(rows: int, dimensions: int = 768, repeats: int = 20) -> None:
    with tempfile.TemporaryDirectory() as folder:
        store = Store(Path(folder) / "bench.db")
        memory.store = store
        memory._semantic_indexes.clear()
        memory._semantic_order.clear()
        fill(store, rows, dimensions)
        query = [random.uniform(-1, 1) for _ in range(dimensions)]
        started = time.monotonic()
        memory.search_memories_by_vector(query, SESSION, 8, 0.6, user_id="u1")
        first = time.monotonic() - started
        started = time.monotonic()
        for _ in range(repeats):
            memory.search_memories_by_vector(query, SESSION, 8, 0.6, user_id="u1")
        warm = (time.monotonic() - started) / repeats
        print(f"rows={rows:>6} dim={dimensions} first={first * 1000:7.1f} ms  warm={warm * 1000:6.2f} ms")
        store.close()


if __name__ == "__main__":
    counts = [int(value) for value in sys.argv[1:]] or [1000, 5000, 20000, 50000]
    for count in counts:
        asyncio.run(measure(count))
