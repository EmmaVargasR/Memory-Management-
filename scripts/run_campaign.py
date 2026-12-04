"""Execute the fixed campaign in serial, resumable lots; preview by default."""
import argparse
from copy import deepcopy
import csv
import json
import math
import os
from pathlib import Path
import platform
import re
import signal
import subprocess
import time

import run_experiment_batch as core
from finalize_experiment_plan import build_schedule
from generate_experiment_plan import build_plan

DATASET_SHA256 = "e74b733aab68cac88359c276fa9b22abd29f1cbe86597829185009b8035c1635"


def load_schedule(path):
    raw = Path(path).read_bytes()
    plan = json.loads(raw)
    if plan.get("schema") != "experiment-schedule-v2" or plan.get("execution_enabled") is not False:
        raise ValueError("expected the frozen, initially disabled schedule-v2")
    source = plan["source_draft_snapshot"]
    fresh = build_plan(source["calibrations"]["zipf"], source["calibrations"]["remote_initial_reference"],
                       source["randomization"]["seed"])
    if source.get("schema") != "experiment-plan-v1" or source.get("status") != "draft" or source.get("execution_enabled") is not False:
        raise ValueError("invalid source draft")
    expected = {r["run_id"]: {k: v for k, v in r.items() if k != "order"} for r in fresh["runs"]}
    observed = source["runs"]
    if (source.get("configurations") != fresh["configurations"] or len(observed) != 720 or
            len({r["run_id"] for r in observed}) != 720):
        raise ValueError("source factorial is missing or duplicated")
    for index, row in enumerate(observed, 1):
        if row.get("order") != index or {k: v for k, v in row.items() if k != "order"} != expected.get(row["run_id"]):
            raise ValueError("source run has been altered")
    digest = plan["source_draft_sha256"]
    if not re.fullmatch("[0-9a-f]{64}", digest):
        raise ValueError("invalid draft hash")
    if plan != build_schedule(source, digest):
        raise ValueError("schedule differs from its frozen access-count policy")
    return plan, core.digest_file(path)


def ordered_jobs(plan):
    def key(job):
        return job["block_size_bytes"], job["pattern"], job["repetition"]
    b0 = {key(job): job for job in plan["baseline_b0"]["runs"]}
    emitted, jobs = set(), []
    for job in plan["runs"]:
        identity = key(job)
        if identity not in emitted:
            jobs.append(deepcopy(b0[identity]))
            emitted.add(identity)
        jobs.append(deepcopy(job))
    if len(jobs) != 840 or len({j["run_id"] for j in jobs}) != 840:
        raise ValueError("expected 720 main runs and 120 unique B0 references")
    return jobs


def command_for(client, job):
    command = core.client_command(client, job)
    command[command.index("--baseline") + 1] = job["baseline"]
    if "--latency-csv" in command:
        raise ValueError("full latency CSV is forbidden for campaign jobs")
    return command


def validate(values, job, reference=None):
    if job["baseline"] == "none":
        core.validate_metrics(values, job, reference)
    else:
        checks = {"backend": "synthetic", "baseline": "b0", "b0_verified": "1",
            "cache_start": "warm_full", "pattern": job["pattern"], "seed": job["seed"],
            "block_size_bytes": job["block_size_bytes"], "cache_payload_bytes": job["working_set_bytes"],
            "working_set_bytes": job["working_set_bytes"], "metrics_enabled": 1,
            "requests": job["accesses"], "hits": job["accesses"], "misses": 0,
            "evictions": 0, "load_errors": 0, "tcp_requests": 0, "tcp_payload_bytes": 0,
            "sd_requests": 0, "sd_read_calls": 0, "sd_read_bytes": 0}
        for name, expected in checks.items():
            if values.get(name) != str(expected):
                raise ValueError(f"invalid B0 field: {name}")
        if reference:
            for name in ("checksum", "trace_hash"):
                if values.get(name) != reference[name]:
                    raise ValueError(f"B0 {name} differs from correctness reference")
    n, hits, misses = int(values["requests"]), int(values["hits"]), int(values["misses"])
    for group, count in (("all", n), ("hit", hits), ("miss", misses), ("backend", misses)):
        prefix = f"latency_{group}_"
        if values.get(prefix + "count") != str(count):
            raise ValueError("invalid latency population")
        if count == 0:
            if any(values.get(prefix + name) != "na" for name in ("sum_ns", "mean_ns", "min_ns", "p50_ns", "p95_ns", "p99_ns", "max_ns")):
                raise ValueError("empty latency groups must be na")
            continue
        total = int(values[prefix + "sum_ns"])
        mean = float(values[prefix + "mean_ns"])
        if total < 0 or not math.isfinite(mean) or abs(mean - total / count) > .001:
            raise ValueError("latency mean disagrees with sum/count")
        quantiles = [int(values[prefix + name]) for name in ("min_ns", "p50_ns", "p95_ns", "p99_ns", "max_ns")]
        if quantiles[0] < 0 or quantiles != sorted(quantiles):
            raise ValueError("invalid percentile ordering")
    if int(values["latency_all_sum_ns"]) != sum(int(values[f"latency_{g}_sum_ns"]) if c else 0
                                               for g, c in (("hit", hits), ("miss", misses))):
        raise ValueError("hit/miss latency sums do not partition all accesses")
    if misses and int(values["latency_backend_sum_ns"]) > int(values["latency_miss_sum_ns"]):
        raise ValueError("backend latency exceeds miss latency")
    if int(values["metrics_sample_bytes"]) != 24 * n:
        raise ValueError("unexpected sample layout: expected the profiled ARM64 ABI")
    if not re.fullmatch("[0-9a-f]{16}", values.get("trace_hash", "")):
        raise ValueError("invalid trace hash")
    if int(values["checksum"]) < 0:
        raise ValueError("invalid checksum")


def summary(directory, jobs):
    rows = []
    for job in jobs:
        for path in sorted((directory / "runs" / job["run_id"]).glob("attempt-*/status.json")):
            status = json.loads(path.read_text())
            base = {k: job[k] for k in ("run_id", "purpose", "backend", "baseline", "pattern", "seed",
                                       "block_size_bytes", "cache_payload_bytes", "working_set_bytes", "accesses")}
            rows.append({**base, **status.get("metrics", {}), **status.get("resources", {}),
                         "attempt": path.parent.name, "status": status["status"],
                         "session": status.get("session", ""), "reason": status.get("reason", ""),
                         "wall_seconds": status.get("wall_seconds", "")})
    leading = ["run_id", "attempt", "status", "purpose", "backend", "baseline", "pattern", "seed"]
    fields = leading + sorted({key for row in rows for key in row} - set(leading))
    temporary = directory / "summary.csv.tmp"
    with temporary.open("w", encoding="utf-8", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=fields, lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)
    os.replace(temporary, directory / "summary.csv")


def check_profiles(root):
    root = Path(root)
    required = [("perfil-b0-completo-pq8n44d2", "b0", 67108864, 0),
                ("perfil-secuencial-cache-m2juzi6y", "none", 66977792, 131072)]
    hashes = {}
    for name, baseline, hits, misses in required:
        folder = root / name
        status = json.loads((folder / "status.json").read_text())
        values = core.key_values((folder / "stdout.txt").read_text())
        resources = core.key_values((folder / "resources.txt").read_text())
        process = status["process"]
        if status.get("status") != "ok" or process["environment_errors"] or process["returncode"] != 0:
            raise ValueError("memory profiles must be successful and environment-valid")
        for key, expected in (("baseline", baseline), ("requests", 67108864), ("hits", hits),
                              ("misses", misses), ("load_errors", 0)):
            if values.get(key) != str(expected):
                raise ValueError(f"memory profile mismatch: {name}/{key}")
        if resources.get("exit_status") != "0" or not 0 < int(resources["max_rss_kib"]) < 3 * 1048576:
            raise ValueError("unexpected profile RSS")
        for file in folder.iterdir():
            if file.is_file():
                hashes[f"{name}/{file.name}"] = core.digest_file(file)
    return hashes


def network_check(session, environment_reader, host, iperf_port):
    results = {}
    for name, command in (("ping", ["ping", "-n", "-c", "10", "-W", "2", host]),
                          ("iperf", ["iperf3", "-c", "127.0.0.1", "-p", str(iperf_port),
                                      "-R", "-P", "1", "-t", "10", "-O", "2", "-J"])):
        folder = session / name
        folder.mkdir()
        result = core.monitored_process(command, folder, environment_reader, 60)
        if result["returncode"] != 0 or result["environment_errors"]:
            raise ValueError(f"pre-lot {name} failed; see {folder}")
        raw = (folder / "stdout.txt").read_text()
        if name == "ping":
            match = re.search(r"(?:rtt|round-trip).*?=\s*([\d.]+)/([\d.]+)/([\d.]+)/([\d.]+)\s*ms", raw)
            if not match:
                raise ValueError("unrecognized ping statistics")
            results["ping_rtt_mean_ns"] = float(match.group(2)) * 1e6
            loss = re.search(r"([\d.]+)% packet loss", raw)
            if not loss or float(loss.group(1)) != 0:
                raise ValueError("packet loss during pre-lot calibration")
        else:
            report = json.loads(raw)
            if report.get("error"):
                raise ValueError(report["error"])
            bps = report["end"]["sum_received"]["bits_per_second"]
            if type(bps) not in (int, float) or not math.isfinite(bps) or bps <= 0:
                raise ValueError("invalid received bandwidth")
            results["received_bits_s"] = bps
            results["received_bytes_s"] = bps / 8
    results.update(timestamp_utc=core.now(), transport="ssh-with-session-declared",
                   ping_host=host, iperf_local_port=iperf_port,
                   warning="ping is ICMP to the published host; bandwidth includes SSH. Not pure application RTT.")
    core.atomic_json(session / "network.json", results)
    return results


def available_kib():
    fields = dict(line.split(":", 1) for line in Path("/proc/meminfo").read_text().splitlines())
    return int(fields["MemAvailable"].split()[0])


def run_lot(plan, directory, identity, client, *, resume=False, max_runs=2, max_minutes=30,
            timeout=1800, timer="/usr/bin/time", environment_reader=core.read_environment,
            calibrator=network_check, memory_reader=available_kib, ping_host="172.20.9.55", iperf_port=18094):
    if type(max_runs) is not int or not 1 <= max_runs <= 840 or not 1 <= max_minutes <= 1440:
        raise ValueError("invalid lot size/time")
    jobs, directory = ordered_jobs(plan), Path(directory)
    if directory.exists() and not resume:
        raise ValueError("directory exists; use --resume for the same campaign")
    directory.mkdir(parents=True, exist_ok=True)
    with core.batch_lock(directory):
        manifest = {"schema": "campaign-execution-v1", "identity": identity, "plan_snapshot": plan,
                    "jobs": jobs, "monitor_interval_seconds": 1,
                    "authorization": "explicit --execute, profiled memory, per-lot runtime checks"}
        saved = directory / "campaign.json"
        if saved.exists():
            if json.loads(saved.read_text()) != manifest:
                raise ValueError("campaign inputs/code/data differ from saved manifest")
        elif resume:
            raise ValueError("campaign manifest missing")
        else:
            core.atomic_json(saved, manifest)
        for path in directory.glob("*/**/status.json"):
            if json.loads(path.read_text()).get("status") == "running":
                raise ValueError(f"unclean shutdown recorded at {path}; verify old processes before recovery")
        for path in (directory / "sessions").glob("attempt-*/status.json"):
            record = json.loads(path.read_text())
            for name, expected in record.get("artifact_sha256", {}).items():
                if core.digest_file(path.parent / name) != expected:
                    raise ValueError("saved session/calibration evidence was modified")
        done = set()
        for job in jobs:
            previous = core.successful_attempt(directory / "runs" / job["run_id"])
            if previous:
                values = core.key_values((previous[0] / "stdout.txt").read_text())
                validate(values, job)
                if values != previous[1]["metrics"]:
                    raise ValueError("saved metrics differ from their raw output")
                done.add(job["run_id"])
        summary(directory, jobs)
        remaining = [job for job in jobs if job["run_id"] not in done]
        if not remaining:
            print("Campana completa: 840/840, incluidas 120 referencias B0.", flush=True)
            return len(done)
        environment = environment_reader()
        if core.environment_errors(environment):
            raise ValueError("preflight: " + "; ".join(core.environment_errors(environment)))
        session = core.new_attempt(directory / "sessions")
        session_state = {"status": "running", "started_utc": core.now(), "max_runs": max_runs,
                         "max_minutes_soft_start_limit": max_minutes, "timeout_per_process": timeout}
        core.atomic_json(session / "status.json", session_state)
        try:
            core.atomic_json(session / "environment.json", environment)
            calibrator(session, environment_reader, ping_host, iperf_port)
            session_start, new_count = time.monotonic(), 0
            for job in remaining:
                if new_count >= max_runs or time.monotonic() - session_start >= max_minutes * 60:
                    break
                # The explicit estimate is not a bound. Retain an extra 128 MiB
                # beyond it, and actively reject any swap activity during work.
                needed = job["resource_estimate"]["modeled_peak_bytes"] // 1024 + 131072
                if memory_reader() < needed:
                    raise ValueError(f"insufficient MemAvailable before {job['run_id']}")
                reference = core.get_reference(directory, client, job, environment_reader, timeout)
                if time.monotonic() - session_start >= max_minutes * 60:
                    break
                if memory_reader() < needed:
                    raise ValueError(f"MemAvailable dropped after reference for {job['run_id']}")
                attempt = core.new_attempt(directory / "runs" / job["run_id"])
                command = command_for(client, job)
                prefix = list(timer) if isinstance(timer, (tuple, list)) else [str(timer)]
                command = [*prefix, "-f", core.TIME_FORMAT, "-o", str(attempt / "resources.txt"), *command]
                status = {"status": "running", "command": command, "started_utc": core.now(),
                          "session": str(session.relative_to(directory))}
                core.atomic_json(attempt / "status.json", status)
                print(f"Midiendo {job['run_id']}: {job['accesses']} accesos", flush=True)
                try:
                    outcome = core.monitored_process(command, attempt, environment_reader, timeout)
                    status.update(outcome)
                    if outcome["returncode"] != 0 or outcome["environment_errors"]:
                        raise ValueError(f"run failed or invalid environment: {outcome}; see {attempt}")
                    diagnostics = (attempt / "stderr.txt").read_text()
                    if "runtime error:" in diagnostics or "AddressSanitizer" in diagnostics:
                        raise ValueError("runtime diagnostics detected")
                    values = core.key_values((attempt / "stdout.txt").read_text())
                    validate(values, job, reference)
                    resources = core.key_values((attempt / "resources.txt").read_text())
                    if resources.get("exit_status") != "0" or int(resources["max_rss_kib"]) <= 0:
                        raise ValueError("invalid GNU time report")
                    status.update(status="ok", metrics=values, resources=resources,
                                  artifact_sha256={name: core.digest_file(attempt / name) for name in
                                      ("stdout.txt", "stderr.txt", "resources.txt", "environment.jsonl", "preflight.json")})
                    done.add(job["run_id"])
                    new_count += 1
                    print(f"OK: {len(done)}/840; nuevas en este lote: {new_count}", flush=True)
                except BaseException as error:
                    status.update(status="interrupted" if isinstance(error, KeyboardInterrupt) else "failed", reason=str(error))
                    raise
                finally:
                    status["finished_utc"] = core.now()
                    core.atomic_json(attempt / "status.json", status)
                    summary(directory, jobs)
            session_state.update(status="ok", new_runs=new_count, total_complete=len(done))
        except BaseException as error:
            session_state.update(status="interrupted" if isinstance(error, KeyboardInterrupt) else "failed", reason=str(error))
            raise
        finally:
            session_state["finished_utc"] = core.now()
            session_state["artifact_sha256"] = {
                str(path.relative_to(session)): core.digest_file(path)
                for path in session.rglob("*") if path.is_file() and path.name != "status.json"}
            core.atomic_json(session / "status.json", session_state)
        print(f"Lote terminado. Conservadas {len(done)}/840. Resumen: {directory / 'summary.csv'}", flush=True)
        return len(done)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--plan", type=Path, default=Path("configs/campana-256m-v1/plan.json"))
    parser.add_argument("--output-dir", type=Path, default=Path("results/campaign-256m-v1"))
    parser.add_argument("--client", type=Path, default=Path("build/client"))
    parser.add_argument("--execute", action="store_true")
    parser.add_argument("--resume", action="store_true")
    parser.add_argument("--max-runs", type=int, default=2)
    parser.add_argument("--max-minutes", type=int, default=30, help="soft limit for starting another run")
    parser.add_argument("--timeout", type=int, default=1800, help="per-process hard timeout")
    parser.add_argument("--iperf-port", type=int, default=18094)
    parser.add_argument("--ping-host", default="172.20.9.55")
    args = parser.parse_args()
    try:
        plan, digest = load_schedule(args.plan)
        if not 1 <= args.max_runs <= 840 or not 1 <= args.max_minutes <= 1440 or not 1 <= args.timeout <= 7200 or not 1 <= args.iperf_port <= 65535:
            raise ValueError("invalid lot limits or port")
        print("Plan: 720 corridas principales + 120 B0. Sin CSV individuales; percentiles exactos.")
        print(f"Limite de este lote: {args.max_runs} corridas nuevas; {args.max_minutes} min para iniciar otra.")
        if not args.execute:
            if args.resume:
                raise ValueError("--resume requires --execute")
            for job in ordered_jobs(plan)[:args.max_runs]:
                print(f"  {job['run_id']} / {job['backend']} / {job['accesses']} accesos")
            print("Solo vista previa. No se ejecuto nada. Faltan controles runtime y calibracion por lote.")
            return 0
        if os.name != "posix" or platform.machine().lower() not in ("aarch64", "arm64"):
            raise ValueError("execute this on the Raspberry ARM64")
        client = args.client.resolve(strict=True)
        if not client.is_file() or not Path("/usr/bin/time").is_file():
            raise ValueError("client or GNU time missing")
        dataset = Path("build/data/dataset-256m.bin")
        if dataset.stat().st_size != 268435456 or core.digest_file(dataset) != DATASET_SHA256:
            raise ValueError("dataset size/content differs from the expected deterministic data")
        sources = ("run_campaign.py", "finalize_experiment_plan.py", "run_experiment_batch.py",
                   "generate_experiment_plan.py", "calibrate_zipf.py")
        identity = {"plan_sha256": digest, "client_sha256": core.digest_file(client),
                    "dataset_sha256": DATASET_SHA256,
                    "source_sha256": {name: core.digest_file(Path(__file__).with_name(name)) for name in sources},
                    "profile_sha256": check_profiles("results/raw/perfiles-memoria"),
                    "python": platform.python_version()}
        previous = {}
        def stop(signum, frame):
            for number in previous:
                signal.signal(number, signal.SIG_IGN)
            raise KeyboardInterrupt(f"signal {signum}")
        for name in ("SIGINT", "SIGTERM", "SIGHUP"):
            number = getattr(signal, name)
            previous[number] = signal.signal(number, stop)
        try:
            run_lot(plan, args.output_dir, identity, client, resume=args.resume,
                    max_runs=args.max_runs, max_minutes=args.max_minutes, timeout=args.timeout,
                    ping_host=args.ping_host, iperf_port=args.iperf_port)
        finally:
            for number, handler in previous.items():
                signal.signal(number, handler)
    except KeyboardInterrupt:
        print("Lote interrumpido; evidencias conservadas. Reanuda con la misma orden y --resume.")
        return 130
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError, TimeoutError) as error:
        print(f"Campana detenida: {error}")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
