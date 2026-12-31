"""Run with python -B -m tests.planner.measure_web_resources on Linux."""

import asyncio
from contextlib import contextmanager
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, Thread
from time import perf_counter, process_time

import httpx

from planner.db import open_database
from planner.web import create_app
from tests.planner.test_web import TODAY, seed_large_database
HOST = "127.0.0.1:8896"
ORIGIN = f"http://{HOST}"


PAGE_BYTES = os.sysconf("SC_PAGE_SIZE")


def rss_mib():
    resident_pages = int(Path("/proc/self/statm").read_text(encoding="ascii").split()[1])
    return resident_pages * PAGE_BYTES / (1024 * 1024)


@contextmanager
def measure(label):
    stop = Event()
    start_rss = rss_mib()
    peak_rss = start_rss

    def sample():
        nonlocal peak_rss
        while not stop.wait(0.005):
            peak_rss = max(peak_rss, rss_mib())

    sampler = Thread(target=sample)
    sampler.start()
    start_cpu = process_time()
    try:
        yield
    finally:
        cpu_seconds = process_time() - start_cpu
        end_rss = rss_mib()
        stop.set()
        sampler.join()
        print(f"{label}: RSS start={start_rss:.2f} end={end_rss:.2f} "
              f"sample_max={max(peak_rss, end_rss):.2f} MiB, CPU={cpu_seconds:.4f} s")


async def main():
    with TemporaryDirectory() as directory:
        db = Path(directory) / "fictional.sqlite"
        seed_large_database(db)
        with open_database(db, today=TODAY) as connection:
            connection.executemany(
                """INSERT INTO subscriptions
                   (name, purpose, amount_yen, renewal_anchor, cadence, usage_frequency, card_item_id, active_from)
                   VALUES (?, '架空', 100, '2026-01-31', ?, '毎日', 4, '2026-01-01')""",
                [(f"架空の契約 {index}", "yearly" if index % 2 else "monthly") for index in range(97)],
            )
            # Include settled rows and different forecast and actual months.
            connection.execute(
                """UPDATE flows SET actual_state = 'confirmed', actual_yen = forecast_yen,
                    actual_on = CASE WHEN id % 10 = 0 THEN date(forecast_on, '-31 days') ELSE forecast_on END
                    WHERE forecast_on BETWEEN '2026-02-01' AND ?""",
                (TODAY.isoformat(),),
            )
            connection.executemany(
                """INSERT INTO subscription_billing (subscription_id, renewal_on, flow_id, amount_yen)
                   SELECT ?, '2026-10-31', id, 100 FROM flows WHERE item_id = 4 LIMIT 1""",
                [(index,) for index in range(4, 101, 2)],
            )
            assert connection.execute("SELECT count(*) FROM flows").fetchone() == (10_000,)
            assert connection.execute("SELECT count(*) FROM subscriptions").fetchone() == (100,)
        app = create_app(db, today=TODAY)
        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                         base_url=f"http://{HOST}") as client:
                with measure("idle (1 s)"):
                    await asyncio.sleep(1)
                for path in ("/subscriptions", "/overview?span=all", "/settings"):
                    elapsed = []
                    size = 0
                    for _ in range(3):
                        start = perf_counter()
                        response = await client.get(path)
                        response.raise_for_status()
                        elapsed.append(perf_counter() - start)
                        size = len(response.content)
                    print(f"{path} (10,000 flows / 100 subscriptions): "
                          f"wall={', '.join(f'{seconds:.3f}' for seconds in elapsed)} s, {size:,} bytes")
                with measure("six tabs and three fragments"):
                    for path in ("/", "/daily", "/overview", "/recurrences", "/subscriptions", "/settings",
                                 "/parts/chart", "/parts/daily", "/parts/month"):
                        query = "?month=2026-11&days=all" if path != "/" else "?span=all"
                        if path in {"/overview", "/parts/chart"}:
                            query += "&span=all"
                        headers = {"HX-Request": "true"} if path.startswith("/parts/") else {}
                        (await client.get(path + query, headers=headers)).raise_for_status()
                with measure("manual backup via ASGI"):
                    (await client.post("/edit/backup", headers={"Origin": ORIGIN})).raise_for_status()


if __name__ == "__main__":
    asyncio.run(main())
