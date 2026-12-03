"""Reconstruct the published Binance Spot L2 book and retain only its signal."""
import concurrent.futures
import datetime
import gzip
import json
import time
import urllib.error
import urllib.request
from collections import defaultdict
from pathlib import Path

import duckdb

ROOT = Path(__file__).parent
OUT = Path("output")
OUT.mkdir(exist_ok=True)
URL = "https://api.cryptohftdata.com/v1/download?file="
NANO = 10**9
SYMBOL = "BNBUSDT"


def process_hour(job):
    hour, targets = job
    date = datetime.datetime.fromtimestamp(hour, datetime.timezone.utc)
    filename = OUT / f"{hour}.parquet"
    path = f"binance_spot/{date:%Y-%m-%d/%H}/{SYMBOL}_orderbook.parquet"
    results = []
    for attempt in range(4):
        try:
            request = urllib.request.Request(URL + path, headers={"User-Agent": "Fusion historical PAPER research"})
            with urllib.request.urlopen(request, timeout=35) as response:
                filename.write_bytes(response.read(60 * 1024 * 1024))
            break
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                return hour, [(epoch, timestamp, None, "hour_file_missing") for timestamp, epoch in targets]
            if attempt == 3:
                return hour, [(epoch, timestamp, None, f"http_{exc.code}") for timestamp, epoch in targets]
            time.sleep(12 if exc.code == 429 else 2 ** attempt)
        except OSError:
            if attempt == 3:
                return hour, [(epoch, timestamp, None, "download_failed") for timestamp, epoch in targets]
            time.sleep(2 ** attempt)

    sides = {"ask": {}, "bid": {}}
    current_key, sequence, observed = None, None, None
    valid = False
    cutoff = sorted(targets)

    def emit(i):
        timestamp, epoch = cutoff[i]
        if not valid or observed is None or timestamp * NANO - observed > 3 * NANO:
            results.append((epoch, timestamp, None, "gap_or_stale"))
            return
        bid_prices = sorted(sides["bid"], reverse=True)[:20]
        ask_prices = sorted(sides["ask"])[:20]
        if len(bid_prices) < 20 or len(ask_prices) < 20 or ask_prices[0] <= bid_prices[0]:
            results.append((epoch, timestamp, None, "invalid_depth"))
            return
        bid = sum(p * sides["bid"][p] for p in bid_prices)
        ask = sum(p * sides["ask"][p] for p in ask_prices)
        results.append((epoch, timestamp, (bid - ask) / (bid + ask), (timestamp * NANO - observed) / 1e6))

    try:
        with duckdb.connect(config={"threads": "1"}) as db:
            symbols = db.execute("SELECT DISTINCT symbol FROM read_parquet(?)", [str(filename)]).fetchall()
            if symbols != [(SYMBOL,)]:
                raise ValueError(f"Unexpected symbols at {hour}: {symbols}")
            rows = db.execute(
                """SELECT event_type,received_time,first_update_id,final_update_id,last_update_id,side,
                CAST(price AS DOUBLE),CAST(quantity AS DOUBLE)
                FROM read_parquet(?,file_row_number=true) WHERE received_time <= ?
                ORDER BY file_row_number""", [str(filename), cutoff[-1][0] * NANO])
            index = 0
            while batch := rows.fetchmany(40000):
                for typ, stamp, first, last, snapshot, side, price, quantity in batch:
                    if observed is not None and stamp < observed:
                        raise ValueError("Non-monotonic receive timestamps")
                    key = (typ, stamp, first, last, snapshot)
                    if key != current_key:
                        while index < len(cutoff) and cutoff[index][0] * NANO < stamp:
                            emit(index)
                            index += 1
                        if typ == "snapshot":
                            sides = {"ask": {}, "bid": {}}
                            sequence = snapshot
                            valid = sequence is not None
                        elif typ == "update" and valid:
                            if first is None or last is None or first > sequence + 1:
                                valid = False
                            elif last > sequence:
                                sequence = last
                            else:
                                current_key = key
                                continue
                        current_key = key
                    if valid:
                        if quantity > 0:
                            sides[side][price] = quantity
                        else:
                            sides[side].pop(price, None)
                    observed = stamp
            while index < len(cutoff):
                emit(index)
                index += 1
    finally:
        filename.unlink(missing_ok=True)
    return hour, results


def main():
    jobs = defaultdict(list)
    for epoch, lock in json.loads((ROOT / "round-clock.json").read_text()):
        stamp = lock - 40
        jobs[stamp // 3600 * 3600].append((stamp, epoch))
    done = []
    with concurrent.futures.ProcessPoolExecutor(max_workers=4) as executor:
        job_list = sorted(jobs.items())
        for start in range(0, len(job_list), 48):
            begin = time.monotonic()
            for _, rows in executor.map(process_hour, job_list[start:start + 48]):
                done.extend(rows)
            print(f"Hours {min(start + 48, len(job_list))}/{len(job_list)}, snapshots {len(done)}, validated {sum(row[2] is not None for row in done)}", flush=True)
            with gzip.open(OUT / "book-imbalance.json.gz", "wt") as file:
                json.dump(sorted(done), file, separators=(",", ":"))
            if start + 48 < len(job_list):
                time.sleep(max(0, 63 - (time.monotonic() - begin)))


if __name__ == "__main__":
    main()
