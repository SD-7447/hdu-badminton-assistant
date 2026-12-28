"""Paired offline benchmarks of two source trees, using real polling threads and disk journals."""
import argparse
from collections import Counter
from datetime import datetime
import hashlib
import json
import math
from pathlib import Path
import statistics
import subprocess
import sys
import tempfile
import time


def worker(tree, scenario, count):
    sys.path.insert(0, str(Path(tree).resolve()))
    from test_venue_api import FakeApi, grid, session, config
    from venue_api import CHINA
    from venue_engine import BookingEngine, Journal
    from venue_supervisor import TimerResolution

    epoch = datetime(2026, 12, 9, 20, tzinfo=CHINA).timestamp()
    cfg = config(target_date="2026-12-11", release_override="2026-12-09 20:00:00")
    class Clock:
        rtt_ms = 1
        def calibrate(self, api):
            pass
        def now(self):
            return epoch + time.perf_counter() - self.release
        def deadline(self, target):
            return self.release + (target - epoch)

    class Service(FakeApi):
        def situation(self, cfg):
            time.sleep(.001)
            return super().situation(cfg)

        def prepare(self, payload):
            self.dispatch.append(time.perf_counter())
            time.sleep(.002)
            result = super().prepare(payload)
            if result["conflict_times"]:
                self.conflict = time.perf_counter()
            return result

        def commit(self, payload):
            time.sleep(.002)
            return super().commit(payload)

    records = []
    clock = Clock()
    with TimerResolution(), tempfile.TemporaryDirectory() as folder:
        for i in range(count):
            api = Service(*grid(sites=tuple(range(1, 13)), closed=(2, 5, 8, 11),
                                times=[f"{h:02}:00" for h in range(10, 23)]))
            api.dispatch = []
            if scenario == "conflict":
                api.prepare_actions = [{"conflict_times": [0,1], "available_times": []}]
            journal = Journal(Path(folder) / f"{i}.json")
            api.journal = journal
            def observe(event):
                if event.get("phase") == "ready":
                    # Identical runway once both implementations have completed preflight.
                    clock.release = time.perf_counter() + .030
                if event.get("state") == "SUCCESS":
                    api.confirmed = time.perf_counter()
            clock.release = time.perf_counter() + .250
            engine = BookingEngine(cfg, session(), api, journal, observe, clock=clock)
            assert engine.run() == "SUCCESS"
            order = journal.data["order"]
            assert int(order["end_time"][:2]) - int(order["start_time"][:2]) == 2
            assert order["site_id"] in cfg.court_priority and order["start_time"] >= cfg.earliest_start
            counts = Counter(call[0] if isinstance(call, tuple) else call for call in api.calls)
            assert counts["commit"] == 1 and counts["prepare"] == 1 + (scenario == "conflict")
            record = {"first_ms": (api.dispatch[0]-clock.release)*1000,
                      "confirmed_ms": (api.confirmed-clock.release)*1000, "requests": dict(counts)}
            if scenario == "conflict":
                record["handoff_ms"] = (api.dispatch[1]-api.conflict)*1000
            records.append(record)
    return records


def compare(baseline, current, output):
    raw = {s: {v: [] for v in ("baseline","current")} for s in ("normal","conflict")}
    for block in range(5):
        versions = [("baseline", baseline), ("current", current)]
        for scenario in raw:
            for label, path in (reversed(versions) if block % 2 else versions):
                cmd = [sys.executable, "-X", "utf8", __file__, "--worker", str(path), scenario, "20"]
                run = subprocess.run(cmd, check=True, capture_output=True, encoding="utf8")
                raw[scenario][label].extend(json.loads(run.stdout))
    summary = {}
    for scenario, results in raw.items():
        summary[scenario] = {}
        for label, rows in results.items():
            stats = {"orders": len(rows), "requests": dict(sum((Counter(r["requests"]) for r in rows), Counter()))}
            for key in rows[0].keys() - {"requests"}:
                values = sorted(r[key] for r in rows)
                stats[key] = {"median": round(statistics.median(values),3),
                              "p95": round(values[math.ceil(.95*len(values))-1],3)}
            summary[scenario][label] = stats
    hashes = {v: {name: hashlib.sha256((Path(path)/name).read_bytes()).hexdigest()
                  for name in ("venue_engine.py","venue_api.py")} for v,path in versions}
    Path(output).write_text(json.dumps({"source_sha256": hashes, "summary": summary, "samples": raw},
                                       indent=2, ensure_ascii=False), encoding="utf8")
    print(json.dumps(summary, ensure_ascii=False))

if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "--worker":
        print(json.dumps(worker(sys.argv[2], sys.argv[3], int(sys.argv[4]))))
    else:
        parser = argparse.ArgumentParser()
        parser.add_argument("baseline")
        parser.add_argument("current")
        parser.add_argument("output")
        args = parser.parse_args()
        compare(args.baseline, args.current, args.output)
