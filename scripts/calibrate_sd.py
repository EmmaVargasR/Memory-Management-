"""Independent, randomized direct-I/O SD calibration; preview by default."""
import argparse
import csv
import json
import math
import os
from pathlib import Path
import platform
import random
import signal
import statistics
import subprocess

import run_experiment_batch as core
from run_campaign import DATASET_SHA256, validate

BLOCKS = (4096, 16384, 65536, 262144)


def calibration_plan(accesses=2000, repetitions=5):
    if type(accesses) is not int or accesses < 1 or type(repetitions) is not int or not 1 <= repetitions <= 5:
        raise ValueError("invalid calibration dimensions")
    jobs = [{"run_id": f"cal-sd-b{block}-r{r:02d}", "backend": "sd", "baseline": "none",
             "purpose": "independent_sd_calibration", "pattern": "uniform", "seed": 10000 + r,
             "block_size_bytes": block, "cache_payload_bytes": block,
             "working_set_bytes": 268435456, "accesses": accesses,
             "dataset_file": "build/data/dataset-256m.bin", "zipf_theta": None,
             "repetition": r} for block in BLOCKS for r in range(1, repetitions + 1)]
    random.Random(20261212).shuffle(jobs)
    for order, job in enumerate(jobs, 1):
        job["order"] = order
    return {"schema": "independent-sd-calibration-plan-v1", "jobs": jobs,
            "shuffle_seed": 20261212, "python": platform.python_version(),
            "policy": {"metric": "latency_backend_mean_ns conditioned on misses",
                "fit": "unweighted ordinary least squares across run means: ns = alpha + beta*bytes",
                "cache": "one slot; possible hits are counted and excluded from backend means",
                "seeds": "10001..10005; distinct from main 42..51",
                "window": "finite cold-start uniform random direct-I/O reads",
                "validation_data_used_for_fit": False}}


def fit_model(rows):
    if len(rows) < 2:
        raise ValueError("need independent calibration observations")
    xs = [float(r["block_size_bytes"]) for r in rows]
    ys = [float(r["latency_backend_mean_ns"]) for r in rows]
    if any(not math.isfinite(v) or v <= 0 for v in xs + ys):
        raise ValueError("calibration block sizes and mean latencies must be finite and positive")
    xbar, ybar = statistics.fmean(xs), statistics.fmean(ys)
    denominator = sum((x - xbar) ** 2 for x in xs)
    if denominator == 0:
        raise ValueError("need more than one distinct block size")
    beta = sum((x - xbar) * (y - ybar) for x, y in zip(xs, ys)) / denominator
    alpha = ybar - beta * xbar
    predictions = [alpha + beta * x for x in xs]
    sse = sum((y - predicted) ** 2 for y, predicted in zip(ys, predictions))
    sst = sum((y - ybar) ** 2 for y in ys)
    physical = alpha >= 0 and beta > 0
    return {"schema": "sd-read-model-v1", "equation": "backend_mean_ns = alpha_ns + beta_ns_per_byte * block_bytes",
            "observations": len(rows), "alpha_ns": alpha, "beta_ns_per_byte": beta,
            "effective_bandwidth_bytes_s": 1e9 / beta if beta > 0 else None,
            "nonnegative_fixed_cost_and_positive_slope": physical,
            "r_squared_on_calibration": 1 - sse / sst if sst > 0 else None,
            "calibration_fit_mape_percent_NOT_validation":
                100 * statistics.fmean(abs(y - p) / y for y, p in zip(ys, predictions)),
            "predictions_ns_by_block": {str(block): alpha + beta * block for block in BLOCKS},
            "interpretation": "effective fixed read cost plus transfer; no mechanical seek interpretation",
            "warning": ("Evaluate against held-out campaign; in-sample fit error does not prove MAPE <=15%."
                        if physical else "Raw fit has nonphysical parameters. Data preserved; do not clamp/refit to force success."),
            "weighting": "one equal weight per calibration-run mean; no main-campaign timings used"}


def write_summary(directory, jobs):
    attempts, observed = [], []
    for job in jobs:
        successes = 0
        for path in sorted((directory / "runs" / job["run_id"]).glob("attempt-*/status.json")):
            record = json.loads(path.read_text())
            row = {"run_id": job["run_id"], "block_size_bytes": job["block_size_bytes"],
                   "repetition": job["repetition"], "seed": job["seed"], "accesses": job["accesses"],
                   "status": record["status"], "attempt": path.parent.name,
                   **record.get("metrics", {}), **record.get("resources", {})}
            attempts.append(row)
            if record["status"] == "ok":
                observed.append(row)
                successes += 1
        if successes > 1:
            raise ValueError("duplicate successful calibration attempts")
    fields = sorted({name for row in attempts for name in row}) or ["run_id", "status"]
    temporary = directory / "summary.csv.tmp"
    with temporary.open("w", encoding="utf-8", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=fields, lineterminator="\n")
        writer.writeheader()
        writer.writerows(attempts)
    os.replace(temporary, directory / "summary.csv")
    return observed


def run_calibration(plan, directory, identity, client, *, resume=False, timer="/usr/bin/time",
                    environment_reader=core.read_environment, timeout=300, sync_filesystem=None):
    directory = Path(directory)
    if directory.exists() and not resume:
        raise ValueError("output exists; use --resume only for this same calibration")
    directory.mkdir(parents=True, exist_ok=True)
    jobs = plan["jobs"]
    with core.batch_lock(directory):
        manifest = {"schema": "independent-sd-calibration-v1", "identity": identity, "plan": plan}
        manifest_path = directory / "calibration.json"
        if manifest_path.exists():
            if json.loads(manifest_path.read_text()) != manifest:
                raise ValueError("calibration identity, plan or binary changed")
        elif resume:
            raise ValueError("missing calibration manifest")
        else:
            core.atomic_json(manifest_path, manifest)
        for path in directory.rglob("status.json"):
            if json.loads(path.read_text()).get("status") == "running":
                raise ValueError(f"unclean shutdown: review {path} before resuming")
        session = core.new_attempt(directory / "sessions")
        core.atomic_json(session / "environment.json", environment_reader())
        completed = 0
        for job in jobs:
            previous = core.successful_attempt(directory / "runs" / job["run_id"])
            if previous:
                values = core.key_values((previous[0] / "stdout.txt").read_text())
                validate(values, job)
                core.validate_latency_csv(previous[0] / "latencies.csv", values, job["accesses"])
                if values != previous[1]["metrics"]:
                    raise ValueError("saved calibration metadata differs from raw output")
                completed += 1
                continue
            reference = core.get_reference(directory, client, job, environment_reader, timeout)
            attempt = core.new_attempt(directory / "runs" / job["run_id"])
            prefix = list(timer) if isinstance(timer, (list, tuple)) else [str(timer)]
            command = [*prefix, "-f", core.TIME_FORMAT, "-o", str(attempt / "resources.txt"),
                       *core.client_command(client, job, attempt / "latencies.csv")]
            record = {"status": "running", "command": command, "started_utc": core.now(),
                      "purpose": "independent_sd_calibration", "session": str(session.relative_to(directory))}
            core.atomic_json(attempt / "status.json", record)
            print(f"Calibrando microSD: B={job['block_size_bytes']}, semilla={job['seed']}", flush=True)
            try:
                if sync_filesystem:
                    sync_filesystem()  # before the measured child, not part of its loop
                result = core.monitored_process(command, attempt, environment_reader, timeout)
                record.update(result)
                if result["returncode"] != 0 or result["environment_errors"]:
                    raise ValueError(f"SD calibration failed or invalid environment: {result}; see {attempt}")
                diagnostics = (attempt / "stderr.txt").read_text()
                if "runtime error:" in diagnostics or "AddressSanitizer" in diagnostics:
                    raise ValueError("runtime diagnostics during SD calibration")
                values = core.key_values((attempt / "stdout.txt").read_text())
                validate(values, job, reference)
                core.validate_latency_csv(attempt / "latencies.csv", values, job["accesses"])
                if int(values["misses"]) < 1 or not math.isfinite(float(values["latency_backend_mean_ns"])) or float(values["latency_backend_mean_ns"]) <= 0:
                    raise ValueError("no usable positive backend latency observations")
                resources = core.key_values((attempt / "resources.txt").read_text())
                if resources.get("exit_status") != "0" or int(resources["max_rss_kib"]) <= 0:
                    raise ValueError("invalid GNU time report")
                record.update(status="ok", metrics=values, resources=resources,
                    artifact_sha256={name: core.digest_file(attempt / name) for name in
                        ("stdout.txt", "stderr.txt", "resources.txt", "latencies.csv", "environment.jsonl", "preflight.json")})
                completed += 1
                print(f"OK calibracion: {completed}/{len(jobs)}; respaldo medio {float(values['latency_backend_mean_ns'])/1e6:.3f} ms", flush=True)
            except BaseException as error:
                record.update(status="interrupted" if isinstance(error, KeyboardInterrupt) else "failed", reason=str(error))
                raise
            finally:
                record["finished_utc"] = core.now()
                core.atomic_json(attempt / "status.json", record)
                write_summary(directory, jobs)
        observed = write_summary(directory, jobs)
        if len(observed) != len(jobs):
            raise ValueError("calibration is incomplete")
        model = fit_model(observed)
        core.atomic_json(directory / "model.json", model)
        print(f"Calibracion completa: {completed}/{len(jobs)}. Modelo: {directory / 'model.json'}", flush=True)
        print(model["warning"], flush=True)
        return model


def check_source_campaign(directory, client):
    directory = Path(directory)
    manifest_path = directory / "campaign.json"
    manifest = json.loads(manifest_path.read_text())
    if manifest.get("schema") != "campaign-execution-v1":
        raise ValueError("expected the completed main campaign")
    jobs = manifest["jobs"]
    expected = {r["run_id"] for r in jobs}
    if len(jobs) != 840 or len(expected) != 840:
        raise ValueError("main campaign IDs are invalid")
    with (directory / "summary.csv").open(newline="") as stream:
        successful = [r for r in csv.DictReader(stream) if r["status"] == "ok"]
    ids = [r["run_id"] for r in successful]
    if len(ids) != 840 or len(set(ids)) != 840 or set(ids) != expected:
        raise ValueError("complete the main campaign before independent calibration")
    identity = manifest["identity"]
    if core.digest_file(client) != identity["client_sha256"]:
        raise ValueError("client differs from the completed campaign binary")
    for name, sha in identity["source_sha256"].items():
        if core.digest_file(Path(__file__).with_name(name)) != sha:
            raise ValueError(f"campaign helper changed: {name}")
    return {"manifest_sha256": core.digest_file(manifest_path),
            "summary_sha256": core.digest_file(directory / "summary.csv"),
            "identity": identity, "completed_campaign_jobs": 840}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--execute", action="store_true")
    parser.add_argument("--resume", action="store_true")
    parser.add_argument("--output-dir", type=Path, default=Path("results/calibration-sd-v1"))
    parser.add_argument("--campaign", type=Path, default=Path("results/campaign-256m-radix-v1"))
    args = parser.parse_args()
    previous = {}
    try:
        plan = calibration_plan()
        print("Calibracion independiente: 4 bloques x 5 semillas = 20 corridas; 2000 accesos por corrida.", flush=True)
        print("microSD O_DIRECT; cache de un bloque; semillas 10001..10005; CSV individuales cortos.", flush=True)
        if not args.execute:
            if args.resume:
                raise ValueError("--resume requires --execute")
            print("Solo vista previa. No se iniciaron mediciones.")
            return 0
        if os.name != "posix" or platform.machine().lower() not in ("aarch64", "arm64"):
            raise ValueError("execute this calibration on the Raspberry ARM64")
        client = Path("build/client").resolve(strict=True)
        if not Path("/usr/bin/time").is_file():
            raise ValueError("GNU time missing")
        def stop(signum, frame):
            for number in previous:
                signal.signal(number, signal.SIG_IGN)
            raise KeyboardInterrupt(f"signal {signum}")
        for name in ("SIGINT", "SIGTERM", "SIGHUP"):
            number = getattr(signal, name)
            previous[number] = signal.signal(number, stop)
        with core.batch_lock(args.campaign):
            source = check_source_campaign(args.campaign, client)
            dataset = Path("build/data/dataset-256m.bin")
            if dataset.stat().st_size != 268435456 or core.digest_file(dataset) != DATASET_SHA256:
                raise ValueError("dataset size/content differs from expected data")
            identity = {"client_sha256": core.digest_file(client), "dataset_sha256": DATASET_SHA256,
                        "calibrator_sha256": core.digest_file(__file__), "source_campaign": source}
            run_calibration(plan, args.output_dir, identity, client, resume=args.resume,
                            sync_filesystem=os.sync)
    except KeyboardInterrupt:
        print("Calibracion interrumpida. Evidencia conservada; reanudar con la misma orden y --resume.")
        return 130
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError, TimeoutError) as error:
        print(f"Calibracion detenida: {error}", flush=True)
        return 1
    finally:
        for number, handler in previous.items():
            signal.signal(number, handler)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
