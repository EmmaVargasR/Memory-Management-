"""Chain calibrated campaign lots, stopping on error or a soft session budget."""
import argparse
import csv
import json
import math
import os
from pathlib import Path
import platform
import signal
import subprocess
import sys
import time

from run_experiment_batch import atomic_json, batch_lock, digest_file, new_attempt, now


def campaign_ids(directory):
    data = json.loads((Path(directory) / "campaign.json").read_text())
    if data.get("schema") != "campaign-execution-v1":
        raise ValueError("expected an existing campaign, not a pilot")
    jobs = data["jobs"]
    ids = {row["run_id"] for row in jobs}
    if len(jobs) != 840 or len(ids) != 840:
        raise ValueError("expected 840 distinct main/B0 jobs")
    return ids


def completed_count(directory, expected):
    path = Path(directory) / "summary.csv"
    with path.open(newline="") as stream:
        reader = csv.DictReader(stream)
        if not {"run_id", "status"}.issubset(reader.fieldnames or []):
            raise ValueError("invalid campaign summary")
        done = set()
        for row in reader:
            if row["run_id"] not in expected:
                raise ValueError("summary contains an unknown job ID")
            if row["status"] == "ok":
                done.add(row["run_id"])
    return len(done)


def lot_command(directory, minutes):
    return [sys.executable, "scripts/run_campaign.py", "--execute", "--resume",
            "--output-dir", str(directory), "--max-runs", "840", "--max-minutes", str(minutes)]


def supervise(run_one, count_done, *, hours=6, lot_minutes=30, clock=time.monotonic,
              stopping=lambda: False, persist=lambda record: None, emit=print):
    if not math.isfinite(hours) or not 0 < hours <= 12 or type(lot_minutes) is not int or not 1 <= lot_minutes <= 60:
        raise ValueError("hours must be finite in (0,12], lot_minutes in 1..60")
    end = clock() + hours * 3600
    count = count_done()
    if not 0 <= count <= 840:
        raise ValueError("invalid completed count")
    record = {"started_utc": now(), "status": "running", "initial_complete": count,
              "complete": count, "hours_soft_budget": hours, "lot_minutes": lot_minutes, "lots": []}
    persist(record)
    try:
        while count < 840:
            if stopping():
                record.update(status="interrupted", exit_code=130)
                break
            remaining = end - clock()
            if remaining < 60:
                record.update(status="budget_finished", exit_code=0)
                break
            minutes = min(lot_minutes, int(remaining // 60))
            emit(f"Supervisor: {count}/840 validos. Iniciando lote de hasta {minutes} min.", flush=True)
            previous = count
            code = run_one(minutes)
            count = count_done()
            if count < previous or count > 840:
                raise ValueError("completed count decreased or exceeds the campaign")
            record["complete"] = count
            record["lots"].append({"finished_utc": now(), "exit_code": code,
                                    "complete": count, "new_complete": count - previous})
            persist(record)
            if stopping() or code == 130:
                record.update(status="interrupted", exit_code=130)
                break
            if code != 0:
                record.update(status="worker_failed", exit_code=code)
                break
            if count == previous:
                record.update(status="no_progress", exit_code=1)
                break
        else:
            record.update(status="complete", exit_code=0)
    except BaseException as error:
        record.update(status="supervisor_failed", exit_code=1, reason=str(error))
        raise
    finally:
        record["finished_utc"] = now()
        persist(record)
    emit(f"Supervisor detenido: {record['status']}; validos {count}/840.", flush=True)
    return record["exit_code"]


class Worker:
    def __init__(self, directory):
        self.directory = directory
        self.process = None
        self.stopping = False

    def stop(self, signum, frame):
        self.stopping = True
        if self.process is not None and self.process.poll() is None:
            try:
                self.process.send_signal(signum)
            except ProcessLookupError:
                pass

    def run(self, minutes):
        if self.stopping:
            return 130
        # Inherit terminal output and process group: Ctrl+C reaches the worker,
        # whose existing handler reaps its own detached client/time group.
        self.process = subprocess.Popen(lot_command(self.directory, minutes))
        if self.stopping:
            self.process.send_signal(signal.SIGINT)
        return self.process.wait()

    def close(self):
        if self.process is not None and self.process.poll() is None:
            self.process.terminate()
            self.process.wait()  # allow worker cleanup; never SIGKILL its supervisor


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", type=Path, default=Path("results/campaign-256m-radix-v1"))
    parser.add_argument("--hours", type=float, default=6)
    parser.add_argument("--lot-minutes", type=int, default=30)
    parser.add_argument("--execute", action="store_true")
    args = parser.parse_args()
    worker = None
    handlers = {}
    try:
        if not math.isfinite(args.hours) or not 0 < args.hours <= 12 or not 1 <= args.lot_minutes <= 60:
            raise ValueError("invalid session budget or lot size")
        expected = campaign_ids(args.output_dir)
        count = completed_count(args.output_dir, expected)
        print(f"Campana existente: {count}/840 validos.", flush=True)
        print(f"Sesion: {args.hours:g} h para iniciar lotes; hasta {args.lot_minutes} min por lote.")
        print("El ultimo trabajo puede superar el limite; el timeout del trabajador es 30 min por proceso.")
        if not args.execute:
            print("Solo vista previa. No se ejecutaron lotes.")
            return 0
        if os.name != "posix" or platform.machine().lower() not in ("aarch64", "arm64"):
            raise ValueError("execute the supervisor on the Raspberry ARM64")
        lock = Path("build/manual/campaign-supervisor-lock")
        lock.mkdir(parents=True, exist_ok=True)
        with batch_lock(lock):
            folder = new_attempt(args.output_dir / "supervision")
            report = folder / "report.json"  # do not masquerade as worker status.json
            worker = Worker(args.output_dir)
            for name in ("SIGINT", "SIGTERM", "SIGHUP"):
                number = getattr(signal, name)
                handlers[number] = signal.signal(number, worker.stop)
            metadata = {"supervisor_sha256": digest_file(__file__), "campaign_dir": str(args.output_dir)}
            def persist(record):
                atomic_json(report, {**record, **metadata})
            print(f"Registro del supervisor: {report}", flush=True)
            return supervise(worker.run, lambda: completed_count(args.output_dir, expected),
                             hours=args.hours, lot_minutes=args.lot_minutes,
                             stopping=lambda: worker.stopping, persist=persist)
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as error:
        print(f"Supervisor detenido: {error}", flush=True)
        return 1
    finally:
        if worker is not None:
            worker.close()
        for number, handler in handlers.items():
            signal.signal(number, handler)


if __name__ == "__main__":
    raise SystemExit(main())
