"""Run a small PILOT batch from the draft plan, with audit trails and resume."""
import argparse
import contextlib
import csv
from datetime import datetime, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import platform
import re
import signal
import socket
import subprocess
import time

from generate_experiment_plan import build_plan

TIME_FORMAT = "wall_seconds=%e\nmax_rss_kib=%M\nuser_seconds=%U\nsystem_seconds=%S\nexit_status=%x"
SUMMARY_FIELDS = ("run_id", "attempt", "status", "purpose", "backend", "pattern", "seed",
                  "block_size_bytes", "cache_payload_bytes", "working_set_bytes", "accesses",
                  "requests", "hits", "misses", "evictions", "load_errors", "hit_rate", "miss_rate",
                  "elapsed_seconds", "wall_seconds", "max_rss_kib", "latency_all_mean_ns",
                  "latency_all_p50_ns", "latency_all_p95_ns", "latency_all_p99_ns",
                  "latency_hit_mean_ns", "latency_miss_mean_ns", "latency_backend_mean_ns",
                  "block_utilization_evicted", "block_utilization_resident", "checksum", "trace_hash")


def now():
    return datetime.now(timezone.utc).isoformat()


def digest_file(path):
    digest = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for chunk in iter(lambda: stream.read(1048576), b""):
            digest.update(chunk)
    return digest.hexdigest()


def canonical_digest(data):
    return hashlib.sha256(json.dumps(data, sort_keys=True, allow_nan=False).encode()).hexdigest()


def atomic_json(path, data):
    temporary = path.with_name(path.name + ".tmp")
    with temporary.open("w", encoding="utf-8", newline="\n") as stream:
        json.dump(data, stream, indent=2, sort_keys=True, allow_nan=False)
        stream.write("\n")
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temporary, path)


def key_values(text):
    result = {}
    for line in text.splitlines():
        if "=" not in line:
            raise ValueError(f"unexpected output line: {line[:100]}")
        key, value = line.split("=", 1)
        if key in result:
            raise ValueError(f"duplicate output field: {key}")
        result[key] = value
    return result


def load_plan(path):
    raw = Path(path).read_bytes()
    plan = json.loads(raw)
    if plan.get("schema") != "experiment-plan-v1" or plan.get("status") != "draft" or plan.get("execution_enabled") is not False:
        raise ValueError("this tool accepts the draft plan only and runs pilots, not the final campaign")
    reference = build_plan(plan["calibrations"]["zipf"], plan["calibrations"]["remote_initial_reference"],
                           plan["randomization"]["seed"])
    if plan.get("configurations") != reference["configurations"] or plan.get("run_count") != 720:
        raise ValueError("draft configuration matrix differs from the validated 72-configuration design")
    expected = {r["run_id"]: {k: v for k, v in r.items() if k != "order"} for r in reference["runs"]}
    seen = set()
    for order, run in enumerate(plan["runs"], 1):
        run_id = run.get("run_id")
        if run_id in seen or run.get("order") != order or {k: v for k, v in run.items() if k != "order"} != expected.get(run_id):
            raise ValueError("draft run list is incomplete, duplicated or altered")
        seen.add(run_id)
    if len(seen) != 720 or set(seen) != set(expected):
        raise ValueError("draft must contain all 720 unique runs")
    return plan, hashlib.sha256(raw).hexdigest()


def select_pilots(plan, block, capacity, repetition, patterns, backends, accesses, tcp_port):
    if type(accesses) is not int or not 1 <= accesses <= 10000:
        raise ValueError("pilot accesses must be 1..10000")
    if tcp_port is not None and not 1 <= tcp_port <= 65535:
        raise ValueError("invalid TCP port")
    selected = []
    for original in plan["runs"]:
        if (original["block_size_bytes"] == block and original["cache_payload_bytes"] == capacity and
                original["repetition"] == repetition and original["pattern"] in patterns and original["backend"] in backends):
            job = {**original, "accesses": accesses, "source_run_id": original["run_id"],
                   "run_id": f"pilot-{original['run_id']}-n{accesses}", "purpose": "pilot_only"}
            if job["backend"] == "tcp" and tcp_port is not None:
                job["tcp_port"] = tcp_port
            selected.append(job)
    if not selected or len(selected) != len(set(patterns)) * len(set(backends)):
        raise ValueError("pilot selection does not cover exactly the requested pattern/backend combinations")
    return selected


def read_environment():
    policies = sorted(Path("/sys/devices/system/cpu/cpufreq").glob("policy*/scaling_governor"))
    if not policies:
        raise ValueError("CPU governor controls unavailable; run this on the Raspberry, not the container")
    def command(*args):
        result = subprocess.run(args, capture_output=True, text=True, timeout=5,
                                env={**os.environ, "LC_ALL": "C"}, check=True)
        return result.stdout.strip()
    power = command("iw", "dev", "wlan0", "get", "power_save")
    temperature = command("vcgencmd", "measure_temp")
    throttled = command("vcgencmd", "get_throttled")
    match = re.fullmatch(r"temp=([0-9.]+)'C", temperature)
    if not match or not re.fullmatch(r"throttled=0x[0-9a-fA-F]+", throttled):
        raise ValueError("unrecognized temperature/throttling output")
    vmstat = dict(line.split() for line in Path("/proc/vmstat").read_text().splitlines())
    return {"timestamp_utc": now(), "hostname": socket.gethostname(), "kernel": platform.release(),
            "governors": {p.parent.name: p.read_text().strip() for p in policies},
            "wifi_power_save": power, "temperature_c": float(match.group(1)),
            "throttled_mask": int(throttled.split("=", 1)[1], 16),
            "pswpin": int(vmstat["pswpin"]), "pswpout": int(vmstat["pswpout"]),
            "boot_id": Path("/proc/sys/kernel/random/boot_id").read_text().strip()}


def environment_errors(snapshot, initial=None):
    errors = []
    if not snapshot["governors"] or any(v != "performance" for v in snapshot["governors"].values()):
        errors.append("CPU governor is not performance")
    if snapshot["wifi_power_save"] != "Power save: off":
        errors.append("Wi-Fi power saving is not off")
    if not math.isfinite(snapshot["temperature_c"]) or snapshot["temperature_c"] >= 80:
        errors.append("temperature reached or exceeded 80 C")
    if snapshot["throttled_mask"] != 0:
        errors.append("throttling/power flag is present (current or historical)")
    if initial is not None:
        if snapshot["boot_id"] != initial["boot_id"]:
            errors.append("system boot changed during a run")
        if snapshot["pswpin"] != initial["pswpin"] or snapshot["pswpout"] != initial["pswpout"]:
            errors.append("system swap activity observed during the run")
    return errors


def client_command(client, job, csv_path=None, reference=False):
    backend = "synthetic" if reference else job["backend"]
    block = 4096 if reference else job["block_size_bytes"]
    capacity = 32768 if reference else job["cache_payload_bytes"]
    prefix = list(client) if isinstance(client, (list, tuple)) else [str(client)]
    command = [*prefix, "--backend", backend, "--baseline", "none", "--pattern", job["pattern"],
               "--seed", str(job["seed"]), "--block-size", str(block), "--cache-size", str(capacity),
               "--working-set", str(job["working_set_bytes"]), "--accesses", str(job["accesses"]),
               "--metrics", "off" if reference else "on"]
    if job["pattern"] == "zipf":
        command += ["--zipf-theta", repr(job["zipf_theta"])]
    if backend == "tcp":
        command += ["--host", job["tcp_host"], "--port", str(job["tcp_port"])]
    elif backend == "sd":
        command += ["--file", job["dataset_file"]]
    if csv_path is not None:
        command += ["--latency-csv", str(csv_path)]
    return command


def validate_metrics(values, job, reference=None):
    for key, expected in (("backend", job["backend"]), ("pattern", job["pattern"]),
                          ("seed", job["seed"]), ("block_size_bytes", job["block_size_bytes"]),
                          ("cache_payload_bytes", job["cache_payload_bytes"]),
                          ("working_set_bytes", job["working_set_bytes"]), ("requests", job["accesses"]),
                          ("load_errors", 0), ("baseline", "none"), ("cache_start", "empty"),
                          ("metrics_enabled", 1)):
        if values.get(key) != str(expected):
            raise ValueError(f"client field mismatch: {key}")
    hits, misses = int(values["hits"]), int(values["misses"])
    if min(hits, misses) < 0 or hits + misses != job["accesses"]:
        raise ValueError("hit/miss counts are inconsistent")
    if int(values["evictions"]) != max(0, misses - job["cache_payload_bytes"] // job["block_size_bytes"]):
        raise ValueError("cold-cache eviction count is inconsistent")
    for group, count in (("all", job["accesses"]), ("hit", hits), ("miss", misses), ("backend", misses)):
        if int(values[f"latency_{group}_count"]) != count:
            raise ValueError(f"latency sample count mismatch: {group}")
        for metric in ("mean", "p50", "p95", "p99"):
            value = values[f"latency_{group}_{metric}_ns"]
            if count == 0:
                if value != "na":
                    raise ValueError("empty latency group must be na")
            elif not math.isfinite(float(value)) or float(value) < 0:
                raise ValueError("invalid latency value")
    prefix, bytes_field = ("tcp", "tcp_payload_bytes") if job["backend"] == "tcp" else ("sd", "sd_read_bytes")
    if int(values[f"{prefix}_requests"]) != misses or int(values[bytes_field]) != misses * job["block_size_bytes"]:
        raise ValueError("backend transfers disagree with misses")
    if job["backend"] == "sd" and values.get("sd_open_direct") != "1":
        raise ValueError("SD direct I/O is not enabled")
    if job["backend"] == "tcp" and values.get("tcp_connections") != "1":
        raise ValueError("expected one persistent TCP connection")
    if not re.fullmatch(r"[0-9a-f]{16}", values.get("trace_hash", "")):
        raise ValueError("invalid trace hash")
    int(values["checksum"])
    if reference is not None:
        for key in ("trace_hash", "checksum"):
            if values[key] != reference[key]:
                raise ValueError(f"{key} differs from the independent synthetic-backend run")


def validate_latency_csv(path, values, accesses):
    with Path(path).open(newline="") as stream:
        reader = csv.DictReader(stream)
        if reader.fieldnames != ["access_index", "was_hit", "access_ns", "backend_ns"]:
            raise ValueError("unexpected latency CSV schema")
        rows = [{key: int(value) for key, value in row.items()} for row in reader]
    if len(rows) != accesses:
        raise ValueError("latency CSV count disagrees with requests")
    for index, row in enumerate(rows):
        if (row["access_index"] != index or row["was_hit"] not in (0, 1) or
                not 0 <= row["backend_ns"] <= row["access_ns"] or
                (row["was_hit"] and row["backend_ns"] != 0)):
            raise ValueError("invalid individual latency record")
    if sum(row["was_hit"] for row in rows) != int(values["hits"]):
        raise ValueError("CSV hits disagree with summary")
    for group in ("all", "hit", "miss", "backend"):
        selected = [row for row in rows if group == "all" or
                    bool(row["was_hit"]) == (group == "hit")]
        ns = sorted(row["backend_ns" if group == "backend" else "access_ns"] for row in selected)
        if not ns:
            continue
        if int(values[f"latency_{group}_sum_ns"]) != sum(ns):
            raise ValueError("CSV latency sum differs from summary")
        if abs(float(values[f"latency_{group}_mean_ns"]) - sum(ns) / len(ns)) > 0.001:
            raise ValueError("CSV latency mean differs from summary")
        for percent in (50, 95, 99):
            expected = ns[(len(ns) * percent + 99) // 100 - 1]
            if int(values[f"latency_{group}_p{percent}_ns"]) != expected:
                raise ValueError("CSV percentile differs from summary")


@contextlib.contextmanager
def batch_lock(directory):
    with (directory / ".batch.lock").open("a+b") as stream:
        if os.name == "nt":
            import msvcrt
            stream.seek(0, 2)
            if stream.tell() == 0:
                stream.write(b"0")
                stream.flush()
            stream.seek(0)
            msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            yield
        finally:
            if os.name == "nt":
                stream.seek(0)
                msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)


def new_attempt(parent):
    parent.mkdir(parents=True, exist_ok=True)
    numbers = [int(p.name.split("-")[-1]) for p in parent.glob("attempt-*") if p.is_dir()]
    path = parent / f"attempt-{max(numbers, default=0) + 1:03d}"
    path.mkdir()
    return path


def stop_child(process):
    try:
        if os.name == "posix":
            os.killpg(process.pid, signal.SIGTERM)
        elif process.poll() is None:
            process.terminate()
    except ProcessLookupError:
        pass
    try:
        process.wait(timeout=5)
    except subprocess.TimeoutExpired:
        if os.name == "posix":
            os.killpg(process.pid, signal.SIGKILL)
        else:
            process.kill()
        process.wait()


def monitored_process(command, folder, environment_reader, timeout, interval=1.0):
    before = environment_reader()
    atomic_json(folder / "preflight.json", before)
    reasons = environment_errors(before)
    if reasons:
        raise ValueError("preflight: " + "; ".join(reasons))
    process = None
    start = time.monotonic()
    try:
        with (folder / "stdout.txt").open("x", encoding="utf-8") as output, \
             (folder / "stderr.txt").open("x", encoding="utf-8") as errors, \
             (folder / "environment.jsonl").open("x", encoding="utf-8") as telemetry:
            telemetry.write(json.dumps(before) + "\n")
            telemetry.flush()
            # Defer cancellation only until Popen is registered. Do not block
            # signals: a blocked mask would otherwise be inherited by exec.
            pending, saved_handlers = [], {}
            if os.name == "posix":
                for name in ("SIGINT", "SIGTERM", "SIGHUP"):
                    number = getattr(signal, name)
                    saved_handlers[number] = signal.signal(number, lambda signum, frame: pending.append(signum))
            try:
                process = subprocess.Popen(command, stdout=output, stderr=errors, stdin=subprocess.DEVNULL,
                                           env={**os.environ, "LC_ALL": "C"}, start_new_session=True)
            finally:
                for number, handler in saved_handlers.items():
                    signal.signal(number, handler)
            if pending:
                handler = saved_handlers[pending[0]]
                if callable(handler):
                    handler(pending[0], None)
                raise KeyboardInterrupt(f"signal {pending[0]} during process creation")
            while process.poll() is None:
                if time.monotonic() - start >= timeout:
                    raise TimeoutError(f"run exceeded {timeout} seconds")
                try:
                    process.wait(timeout=min(interval, max(0.01, timeout - (time.monotonic() - start))))
                except subprocess.TimeoutExpired:
                    snapshot = environment_reader()
                    telemetry.write(json.dumps(snapshot) + "\n")
                    telemetry.flush()
                    reasons += environment_errors(snapshot, before)
                    if reasons:
                        break
            wall = time.monotonic() - start
            if reasons:
                stop_child(process)
            after = environment_reader()
            telemetry.write(json.dumps(after) + "\n")
            telemetry.flush()
            reasons += environment_errors(after, before)
            return {"returncode": process.returncode, "wall_seconds": wall,
                    "environment_before": before, "environment_after": after,
                    "environment_errors": sorted(set(reasons))}
    except BaseException:
        if process is not None:
            stop_child(process)
        raise


def successful_attempt(parent):
    for path in sorted(parent.glob("attempt-*/status.json")):
        data = json.loads(path.read_text(encoding="utf-8"))
        if data.get("status") == "ok":
            # Successful records contain hashes; detect subsequent file loss/editing.
            for name, expected in data["artifact_sha256"].items():
                if digest_file(path.parent / name) != expected:
                    raise ValueError(f"saved result was changed: {path.parent / name}")
            return path.parent, data
    return None


def rewrite_summary(directory, jobs):
    temporary = directory / "summary.csv.tmp"
    with temporary.open("w", encoding="utf-8", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=SUMMARY_FIELDS, extrasaction="ignore", lineterminator="\n")
        writer.writeheader()
        for job in jobs:
            for path in sorted((directory / "runs" / job["run_id"]).glob("attempt-*/status.json")):
                data = json.loads(path.read_text())
                writer.writerow({**job, **data.get("metrics", {}), **data.get("resources", {}),
                                 "wall_seconds": data.get("wall_seconds", ""),
                                 "attempt": path.parent.name, "status": data["status"]})
    os.replace(temporary, directory / "summary.csv")


def get_reference(directory, client, job, environment_reader, timeout):
    key = canonical_digest({k: job.get(k) for k in ("pattern", "seed", "accesses", "working_set_bytes", "zipf_theta")})[:20]
    parent = directory / "references" / key
    saved = successful_attempt(parent)
    if saved:
        raw = key_values((saved[0] / "stdout.txt").read_text())
        if any(raw.get(key) != saved[1]["metrics"].get(key) for key in ("checksum", "trace_hash")):
            raise ValueError("saved reference metadata differs from its original output")
        return saved[1]["metrics"]
    attempt = new_attempt(parent)
    command = client_command(client, job, reference=True)
    status = {"status": "running", "purpose": "synthetic_correctness_reference", "command": command, "started_utc": now()}
    atomic_json(attempt / "status.json", status)
    try:
        result = monitored_process(command, attempt, environment_reader, timeout)
        if result["returncode"] != 0 or result["environment_errors"]:
            raise ValueError(f"synthetic reference failed: {result}")
        values = key_values((attempt / "stdout.txt").read_text())
        if values.get("requests") != str(job["accesses"]) or values.get("load_errors") != "0":
            raise ValueError("invalid synthetic reference counts")
        if not re.fullmatch(r"[0-9a-f]{16}", values.get("trace_hash", "")):
            raise ValueError("invalid synthetic trace hash")
        int(values["checksum"])
        status.update(status="ok", metrics={k: values[k] for k in ("trace_hash", "checksum")},
                      artifact_sha256={name: digest_file(attempt / name) for name in
                                       ("stdout.txt", "stderr.txt", "environment.jsonl", "preflight.json")})
        return status["metrics"]
    except BaseException as error:
        status.update(status="interrupted" if isinstance(error, KeyboardInterrupt) else "failed", reason=str(error))
        raise
    finally:
        status["finished_utc"] = now()
        atomic_json(attempt / "status.json", status)


def run_batch(jobs, output_dir, identity, client, timer="/usr/bin/time", resume=False,
              timeout=600, environment_reader=read_environment, plan_snapshot=None):
    directory = Path(output_dir)
    if directory.exists() and not resume:
        raise ValueError("output directory exists; use --resume for that same batch")
    directory.mkdir(parents=True, exist_ok=True)
    with batch_lock(directory):
        manifest_path = directory / "batch.json"
        manifest = {"schema": "pilot-batch-v1", "purpose": "pilot_only_not_final_campaign",
                    "identity": identity, "jobs": jobs, "monitor_interval_seconds": 1.0,
                    "plan_snapshot": plan_snapshot}
        if manifest_path.exists():
            if json.loads(manifest_path.read_text()) != manifest:
                raise ValueError("resume inputs, jobs, binary or runner differ from the saved batch")
        elif resume:
            raise ValueError("no saved batch manifest to resume")
        else:
            atomic_json(manifest_path, manifest)
        # A graceful interruption writes 'interrupted' after reaping children.
        # A SIGKILL/power loss cannot run cleanup: refuse automatic overlap.
        for pending in directory.glob("*/**/status.json"):
            if json.loads(pending.read_text()).get("status") == "running":
                raise ValueError(f"attempt has no recorded shutdown: {pending}; verify old processes before recovery")
        current = environment_reader()
        issues = environment_errors(current)
        if issues:
            raise ValueError("preflight: " + "; ".join(issues))
        session = new_attempt(directory / "sessions")
        atomic_json(session / "environment.json", current)
        try:
            git = subprocess.run(["git", "rev-parse", "HEAD"], capture_output=True, text=True, timeout=5)
            git_head = git.stdout.strip() if git.returncode == 0 else None
        except (OSError, subprocess.SubprocessError):
            git_head = None
        atomic_json(session / "code-state.json", {"git_head": git_head,
                    "python": platform.python_version(), "identity": identity})
        rewrite_summary(directory, jobs)
        completed = 0
        for job in jobs:
            parent = directory / "runs" / job["run_id"]
            saved = successful_attempt(parent)
            if saved:
                values = key_values((saved[0] / "stdout.txt").read_text())
                validate_metrics(values, job)
                if values != saved[1]["metrics"]:
                    raise ValueError("saved metrics differ from their original output")
                completed += 1
                print(f"Conservada: {job['run_id']}", flush=True)
                continue
            reference = get_reference(directory, client, job, environment_reader, timeout)
            attempt = new_attempt(parent)
            command = client_command(client, job, attempt / "latencies.csv")
            timer_prefix = list(timer) if isinstance(timer, (list, tuple)) else [str(timer)]
            measured_command = [*timer_prefix, "-f", TIME_FORMAT, "-o", str(attempt / "resources.txt"), *command]
            status = {"status": "running", "command": measured_command, "started_utc": now()}
            atomic_json(attempt / "status.json", status)
            print(f"Midiendo: {job['backend']} / {job['pattern']} / {job['accesses']} accesos", flush=True)
            try:
                outcome = monitored_process(measured_command, attempt, environment_reader, timeout)
                status.update(outcome)
                if outcome["returncode"] != 0:
                    raise ValueError(f"client/time failed with exit {outcome['returncode']}; see stderr.txt")
                if outcome["environment_errors"]:
                    raise ValueError("invalid environment: " + "; ".join(outcome["environment_errors"]))
                stderr = (attempt / "stderr.txt").read_text()
                if "runtime error:" in stderr or "AddressSanitizer" in stderr:
                    raise ValueError("runtime diagnostics detected")
                values = key_values((attempt / "stdout.txt").read_text())
                validate_metrics(values, job, reference)
                validate_latency_csv(attempt / "latencies.csv", values, job["accesses"])
                resources = key_values((attempt / "resources.txt").read_text())
                if resources.get("exit_status") != "0" or int(resources["max_rss_kib"]) <= 0:
                    raise ValueError("invalid GNU time resource report")
                status.update(status="ok", metrics=values, resources=resources,
                              artifact_sha256={name: digest_file(attempt / name) for name in
                                ("stdout.txt", "stderr.txt", "latencies.csv", "resources.txt", "environment.jsonl", "preflight.json")})
                completed += 1
                print(f"OK: {completed}/{len(jobs)}", flush=True)
            except BaseException as error:
                status.update(status="interrupted" if isinstance(error, KeyboardInterrupt) else "failed", reason=str(error))
                raise
            finally:
                status["finished_utc"] = now()
                atomic_json(attempt / "status.json", status)
                rewrite_summary(directory, jobs)
        rewrite_summary(directory, jobs)
        print(f"Lote piloto completo: {completed}/{len(jobs)}. Resumen: {directory / 'summary.csv'}", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--plan", type=Path, required=True)
    parser.add_argument("--block-size", type=int, choices=(4096, 16384, 65536, 262144), default=262144)
    parser.add_argument("--cache-size", type=int, choices=(33554432, 67108864, 134217728), default=33554432)
    parser.add_argument("--repetition", type=int, choices=range(1, 11), default=1)
    parser.add_argument("--patterns", nargs="+", choices=("sequential", "uniform", "zipf"), default=["uniform"])
    parser.add_argument("--backends", nargs="+", choices=("sd", "tcp"), default=["sd", "tcp"])
    parser.add_argument("--accesses", type=int, default=1000)
    parser.add_argument("--tcp-port", type=int, help="single-block pilot tunnel override, e.g. 18092")
    parser.add_argument("--client", type=Path, default=Path("./build/client"))
    parser.add_argument("--output-dir", type=Path)
    parser.add_argument("--execute", action="store_true", help="run the small pilot selection; otherwise preview only")
    parser.add_argument("--resume", action="store_true")
    parser.add_argument("--timeout", type=int, default=600, help="maximum seconds per reference/run")
    args = parser.parse_args()
    try:
        plan, plan_hash = load_plan(args.plan)
        jobs = select_pilots(plan, args.block_size, args.cache_size, args.repetition,
                             args.patterns, args.backends, args.accesses, args.tcp_port)
        print(f"Seleccion piloto: {len(jobs)} corridas; {args.accesses} accesos por corrida.", flush=True)
        for job in jobs:
            print(f"  {job['backend']} / {job['pattern']} / semilla {job['seed']} / B={job['block_size_bytes']}", flush=True)
        if not args.execute:
            if args.resume:
                raise ValueError("--resume requires --execute")
            print("Solo vista previa. No se ejecutaron mediciones.")
            return 0
        if not args.output_dir or not 1 <= args.timeout <= 3600:
            raise ValueError("execution needs --output-dir and timeout 1..3600")
        if os.name != "posix" or platform.machine().lower() not in ("aarch64", "arm64"):
            raise ValueError("ejecuta el lote en la Raspberry ARM64, no en el contenedor; la vista previa y tests son portables")
        client = args.client.resolve(strict=True)
        if not client.is_file() or not Path("/usr/bin/time").is_file():
            raise ValueError("client binary or /usr/bin/time is missing")
        datasets = {}
        for job in jobs:
            if job["backend"] == "sd":
                path = Path(job["dataset_file"])
                if not path.is_file() or path.stat().st_size != job["working_set_bytes"]:
                    raise ValueError("SD dataset missing or its size does not match W")
                datasets[path.as_posix()] = digest_file(path)
        identity = {"plan_sha256": plan_hash, "plan_canonical_sha256": canonical_digest(plan),
                    "client_sha256": digest_file(client),
                    "runner_sha256": digest_file(__file__), "dataset_sha256": datasets,
                    "dependency_sha256": {name: digest_file(Path(__file__).with_name(name)) for name in
                                          ("generate_experiment_plan.py", "calibrate_zipf.py")},
                    "purpose": "pilot", "transport": "declared_ssh_with_session"}
        previous = {}
        def interrupted(signum, frame):
            for item in previous:
                signal.signal(item, signal.SIG_IGN)
            raise KeyboardInterrupt(f"signal {signum}")
        for name in ("SIGINT", "SIGTERM", "SIGHUP"):
            value = getattr(signal, name, None)
            if value is not None:
                previous[value] = signal.signal(value, interrupted)
        try:
            run_batch(jobs, args.output_dir, identity, client, resume=args.resume,
                      timeout=args.timeout, plan_snapshot=plan)
        finally:
            for number, handler in previous.items():
                signal.signal(number, handler)
    except KeyboardInterrupt:
        print("Lote interrumpido. Evidencias conservadas; usa la misma orden con --resume.", flush=True)
        return 130
    except (ValueError, OSError, KeyError, subprocess.SubprocessError, TimeoutError) as error:
        print(f"Lote detenido: {error}", flush=True)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
