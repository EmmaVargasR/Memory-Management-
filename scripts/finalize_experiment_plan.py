"""Freeze access counts and resource assumptions; never execute measurements."""
import argparse
from collections import defaultdict
from copy import deepcopy
import csv
import hashlib
import json
from pathlib import Path

from generate_experiment_plan import CSV_FIELDS, WORKING_SET
from run_experiment_batch import load_plan

SEQUENTIAL_PASSES = 2
RANDOM_REQUESTS_PER_BLOCK = 4
MIB = 1048576


def access_count(pattern, block):
    if block not in (4096, 16384, 65536, 262144):
        raise ValueError("unsupported block size")
    if pattern == "sequential":
        return SEQUENTIAL_PASSES * (WORKING_SET // 8)
    if pattern in ("uniform", "zipf"):
        return RANDOM_REQUESTS_PER_BLOCK * (WORKING_SET // block)
    raise ValueError("unsupported pattern")


def resource_estimate(job):
    """Planning model, NOT a proven memory upper bound or observed RSS."""
    count, capacity = job["accesses"], job["cache_payload_bytes"]
    return {"latency_sample_bytes_assuming_24_byte_struct": 24 * count,
            "largest_explicit_sort_array_bytes": 8 * count,
            "assumed_qsort_temporary_bytes": 8 * count,
            "payload_and_coverage_bytes": capacity + capacity // 8,
            "metadata_and_process_allowance_bytes": 64 * MIB,
            "modeled_peak_bytes": 40 * count + capacity + capacity // 8 + 64 * MIB,
            "per_access_csv_export": False}


def build_schedule(draft, source_sha):
    # The CLI obtains a validated draft from load_plan; this function does not
    # generate a fresh shuffle. Its saved order and seeds remain authoritative.
    plan = deepcopy(draft)
    plan.update(schema="experiment-schedule-v2", status="access_counts_fixed_execution_pending",
                execution_enabled=False, source_draft_sha256=source_sha,
                source_draft_snapshot=deepcopy(draft))
    for collection in (plan["configurations"], plan["runs"]):
        for job in collection:
            job["accesses"] = access_count(job["pattern"], job["block_size_bytes"])
            job["purpose"] = "main_experiment"
            job["latency_export"] = "summary_only_exact_in_memory"
    plan["trace_pairing"] = (
        "Same pattern, W, theta, B, N and repetition seed across cache capacities and backends. "
        "Across B, random patterns share the seeded generator prefix but have different N; "
        "compare per-access metrics, not raw total times or full-trace hashes.")
    plan["access_policy"] = {
        "version": "two-sequential-passes-four-random-requests-per-block-v1",
        "sequential_passes": SEQUENTIAL_PASSES,
        "random_requests_per_working_set_block": RANDOM_REQUESTS_PER_BLOCK,
        "window": "finite_cold_start; no claim of steady state",
        "zipf_caveat": "Four requests/block is an exposure budget, not proof of capacity saturation under Zipf.",
        "uniform_caveat": "Uniform covers about 98% of blocks in expectation at four requests/block, not a coverage guarantee.",
        "analysis": "Report cold misses and full measurement window; separate optional phase analyses explicitly."}
    plan["latency_retention"] = {
        "method": "current_C_exact_in_memory_samples_and_nearest_rank_percentiles",
        "full_per_access_csv": False,
        "preserve": ["stdout_summary", "stderr", "GNU_time", "telemetry", "manifest", "attempt_status"],
        "audit": "Keep short instrumented CSV pilots separately. Full-run percentiles rely on tested C aggregation."}
    baselines = []
    # One RAM-only B0 for every B/pattern/repetition; not duplicated by backend
    # or cache pressure. It is an additional reference, outside the 720 runs.
    for original in plan["runs"]:
        if original["backend"] != "sd" or original["cache_payload_bytes"] != WORKING_SET // 8:
            continue
        job = deepcopy(original)
        ident = f"b0-b{job['block_size_bytes']}-{job['pattern']}-r{job['repetition']:02d}"
        job.update(run_id=ident, configuration_id=f"b0-b{job['block_size_bytes']}-{job['pattern']}",
                   purpose="baseline_b0", backend="synthetic", baseline="b0", cache_start="warm_full",
                   cache_payload_bytes=WORKING_SET, cache_fraction=1.0,
                   dataset_file=None, tcp_host=None, tcp_port=None, order=len(baselines) + 1)
        baselines.append(job)
    plan["baseline_b0"] = {"included_in_720": False, "status": "schedule_defined_execution_pending",
        "count": len(baselines), "backend": "synthetic", "runs": baselines,
        "order": "filtered saved main order; final runner must record when these references are executed",
        "acceptance": "warmup excluded; measured misses, evictions, load errors and backing I/O must be zero"}
    all_jobs = plan["runs"] + baselines
    for job in all_jobs:
        job["resource_estimate"] = resource_estimate(job)
    plan["resource_policy"] = {
        "estimated_peak_main_bytes": max(j["resource_estimate"]["modeled_peak_bytes"] for j in plan["runs"]),
        "estimated_peak_b0_bytes": max(j["resource_estimate"]["modeled_peak_bytes"] for j in baselines),
        "assumptions": "ARM64 24-byte samples; 8*N explicit sort plus assumed 8*N libc temporary; 64 MiB allowance.",
        "warning": "Planning estimate, not a bound. Profile full sequential main and B0 on Pi before enabling either.",
        "execution": "one child at a time; no swapping accepted; monitor system pswpin/pswpout and RSS",
        "csv": "No full per-access CSV for final runs; no disabling metrics or subsampling latencies."}
    plan["requirements_before_execution"] = [
        "Implement a runner for schedule-v2, exact-summary-only output, B0 and large N; pilot runner is incompatible.",
        "Profile full sequential and B0 memory/time and confirm no swap before enabling the campaign.",
        "Prepare four matching TCP services/forwards and validate data and all binary hashes.",
        "Record fresh ping and iperf3 before each lot; measure matching minimum-operation latency.",
        "Calibrate the SD miss model independently; do not fit it to held-out validation runs.",
        "Record CPU governor, Wi-Fi power setting, thermal flags and swap counters during every run.",
        "Budget total available connection time; remote model scenarios are not a completion-time promise."]
    plan["budget"] = budget_report(plan)
    return plan


def budget_report(plan):
    remote = plan["calibrations"]["remote_initial_reference"]
    latency = remote["latencia_operacion_minima_media_ns"] / 1e9
    bandwidth = remote["ancho_banda_recibido_bytes_s"]
    rows = defaultdict(lambda: {"runs": 0, "accesses": 0, "modeled_backend_seconds": 0.0})
    for job in plan["runs"]:
        if job["backend"] != "tcp":
            continue
        row = rows[job["pattern"]]
        row["runs"] += 1
        row["accesses"] += job["accesses"]
        loads = (SEQUENTIAL_PASSES * WORKING_SET // job["block_size_bytes"]
                 if job["pattern"] == "sequential" else job["accesses"])
        row["modeled_backend_seconds"] += loads * (latency + job["block_size_bytes"] / bandwidth)
    return {"kind": "remote_service_scenario_only_not_total_campaign_time",
            "random_assumption": "all random requests miss; actual miss counts may be smaller",
            "sequential_assumption": "every block visit misses for two full passes with C<W",
            "per_miss_model": "initial effective minimum-operation mean + B/initial received bandwidth",
            "excludes": ["SD runs", "B0", "generator and hit processing", "sorting and setup",
                         "network drift", "monitoring", "retries", "calibration time"],
            "time_upper_bound": False, "deadline_guarantee": False,
            "by_pattern": dict(rows),
            "modeled_remote_backend_hours": sum(r["modeled_backend_seconds"] for r in rows.values()) / 3600,
            "sd_duration": "not estimated: one 4-KiB pilot cannot characterize all blocks/patterns"}


def write_schedule(plan, output):
    output = Path(output)
    output.parent.mkdir(parents=True, exist_ok=True)
    output.mkdir(exist_ok=False)
    with (output / "plan.json").open("x", encoding="utf-8", newline="\n") as stream:
        json.dump(plan, stream, indent=2, sort_keys=True, allow_nan=False)
        stream.write("\n")
    for name, jobs in (("corridas.csv", plan["runs"]), ("baselines-b0.csv", plan["baseline_b0"]["runs"])):
        with (output / name).open("x", encoding="utf-8", newline="") as stream:
            writer = csv.DictWriter(stream, fieldnames=CSV_FIELDS + ("purpose", "baseline", "latency_export"),
                                    extrasaction="ignore", lineterminator="\n")
            writer.writeheader()
            writer.writerows(jobs)
    with (output / "presupuesto.json").open("x", encoding="utf-8", newline="\n") as stream:
        json.dump({"resources": plan["resource_policy"], "time": plan["budget"]}, stream, indent=2, allow_nan=False)
        stream.write("\n")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--draft", type=Path, required=True)
    parser.add_argument("--output-dir", type=Path, required=True)
    args = parser.parse_args()
    try:
        draft, source_sha = load_plan(args.draft)
        plan = build_schedule(draft, source_sha)
        write_schedule(plan, args.output_dir)
    except (OSError, ValueError, KeyError, TypeError) as error:
        parser.error(str(error))
    print(f"Plan con accesos definidos: {args.output_dir / 'plan.json'}")
    print("Corridas principales: 720; referencias B0 adicionales: 120")
    print("Secuencial: 67108864 accesos (dos vueltas completas).")
    print("Uniforme/Zipf: 262144, 65536, 16384, 4096 accesos segun B.")
    print(f"RAM estimada, NO limite garantizado: principal {plan['resource_policy']['estimated_peak_main_bytes']/MIB:.0f} MiB; B0 {plan['resource_policy']['estimated_peak_b0_bytes']/MIB:.0f} MiB.")
    print(f"Escenario remoto inicial, SOLO servicio TCP: {plan['budget']['modeled_remote_backend_hours']:.2f} h; NO es tiempo total ni garantia.")
    print("Ejecucion deshabilitada. Faltan validacion de memoria, servicios y controlador final.")


if __name__ == "__main__":
    main()
