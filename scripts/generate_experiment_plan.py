"""Create a reviewable factorial plan; never launch clients or servers."""
import argparse
import csv
import hashlib
import itertools
import json
import math
from pathlib import Path
import platform
import random

from calibrate_zipf import validate_config

WORKING_SET = 268435456
BLOCKS = (4096, 16384, 65536, 262144)
CACHE_DIVISORS = (8, 4, 2)
PATTERNS = ("sequential", "uniform", "zipf")
BACKENDS = ("sd", "tcp")
REPETITIONS = 10
CSV_FIELDS = ("order", "run_id", "configuration_id", "repetition", "seed",
              "pattern", "backend", "block_size_bytes", "cache_payload_bytes",
              "working_set_bytes", "cache_fraction", "zipf_theta", "accesses",
              "tcp_host", "tcp_port", "dataset_file")


def validate_remote(config):
    if not isinstance(config, dict) or config.get("schema") != "calibracion-remota-v1":
        raise ValueError("unsupported remote calibration schema")
    if config.get("transporte") != "ssh-con-sesion":
        raise ValueError("remote calibration must describe SSH with a session")
    if type(config.get("bloque_calibracion_bytes")) is not int or config["bloque_calibracion_bytes"] != 8:
        raise ValueError("expected minimum-operation calibration with 8-byte blocks")
    if type(config.get("muestras_latencia")) is not int or config["muestras_latencia"] < 1:
        raise ValueError("remote calibration has no latency observations")
    if type(config.get("puerto_local")) is not int or not 1 <= config["puerto_local"] <= 65535:
        raise ValueError("invalid calibration port")
    for key in ("latencia_operacion_minima_media_ns", "latencia_operacion_minima_p95_ns",
                "ancho_banda_recibido_bits_s", "ancho_banda_recibido_bytes_s"):
        value = config.get(key)
        if type(value) not in (int, float) or not math.isfinite(value) or value <= 0:
            raise ValueError(f"invalid remote calibration value: {key}")
    if not math.isclose(config["ancho_banda_recibido_bits_s"] / 8,
                        config["ancho_banda_recibido_bytes_s"], rel_tol=1e-12):
        raise ValueError("remote bandwidth units are inconsistent")
    return config


def build_plan(zipf, remote, shuffle_seed=42):
    validate_config(zipf)
    validate_remote(remote)
    if zipf["working_set_bytes"] != WORKING_SET:
        raise ValueError("this experiment design requires a 256 MiB Zipf calibration")
    if type(shuffle_seed) is not int or not 0 <= shuffle_seed < 1 << 64:
        raise ValueError("shuffle seed must be a decimal uint64")
    configurations = []
    for block, divisor, pattern, backend in itertools.product(BLOCKS, CACHE_DIVISORS, PATTERNS, BACKENDS):
        capacity = WORKING_SET // divisor
        config_id = f"b{block}-c{capacity}-{pattern}-{backend}"
        configurations.append({
            "configuration_id": config_id, "pattern": pattern, "backend": backend,
            "block_size_bytes": block, "cache_payload_bytes": capacity,
            "working_set_bytes": WORKING_SET, "cache_fraction": 1 / divisor,
            "zipf_theta": zipf["theta"] if pattern == "zipf" else None,
            "tcp_host": "127.0.0.1" if backend == "tcp" else None,
            "tcp_port": 18101 + BLOCKS.index(block) if backend == "tcp" else None,
            "dataset_file": "build/data/dataset-256m.bin" if backend == "sd" else None,
            "baseline": "none", "cache_start": "empty", "metrics_enabled": True,
        })
    runs = []
    for config in configurations:
        for repetition in range(1, REPETITIONS + 1):
            runs.append({**config, "run_id": f"{config['configuration_id']}-r{repetition:02d}",
                         "repetition": repetition, "seed": 41 + repetition, "accesses": None})
    random.Random(shuffle_seed).shuffle(runs)
    for order, run in enumerate(runs, start=1):
        run["order"] = order

    return {
        "schema": "experiment-plan-v1", "status": "draft", "execution_enabled": False,
        "configuration_count": len(configurations), "repetitions": REPETITIONS,
        "run_count": len(runs), "working_set_bytes": WORKING_SET, "read_bytes": 8,
        "randomization": {"method": "python-random-shuffle", "seed": shuffle_seed,
                          "python_version": platform.python_version(),
                          "scope": "all_720_runs", "replay_source": "saved_runs_order"},
        "trace_pairing": "same pattern, W, accesses and repetition seed across B, cache and backend",
        "calibrations": {"zipf": zipf, "remote_initial_reference": remote},
        "tcp_services_proposed": [
            {"block_size_bytes": block, "working_set_bytes": WORKING_SET,
             "local_forward_port": 18101 + index, "container_port": 18101 + index}
            for index, block in enumerate(BLOCKS)],
        "tcp_transport_proposed": "SSH session with an idle command; four forwards in one connection",
        "server_ram_payload_bytes_proposed": WORKING_SET * len(BLOCKS),
        "requirements_before_execution": [
            "Define accesses per pattern after time and memory budgeting; keep them fixed across its configurations.",
            "Choose latency sample retention/export policy and verify peak RAM and result storage.",
            "Check dataset size and content hash, binaries, calibration freshness and service configurations.",
            "Set CPU performance and Wi-Fi power save off; monitor temperature/throttling during runs.",
            "Install a runner with failure recording and resume; this module only generates a draft.",
        ],
        "sequential_planning": {"accesses_per_full_pass": WORKING_SET // 8,
                                "bytes_read_at_200000_accesses": 200000 * 8},
        "baseline_b0": {"included_in_720": False, "status": "separate_schedule_pending",
                        "cache_payload_bytes": WORKING_SET, "cache_start": "warm_full"},
        "configurations": configurations, "runs": runs,
    }


def read_source(path):
    path = Path(path)
    raw = path.read_bytes()
    data = json.loads(raw)
    return data, {"path": path.as_posix(), "sha256": hashlib.sha256(raw).hexdigest()}


def write_plan(plan, output_dir):
    """A new directory only. Never overwrite an earlier plan or its CSV."""
    directory = Path(output_dir)
    directory.parent.mkdir(parents=True, exist_ok=True)
    directory.mkdir(exist_ok=False)
    with (directory / "plan.json").open("x", encoding="utf-8", newline="\n") as stream:
        json.dump(plan, stream, indent=2, sort_keys=True, allow_nan=False)
        stream.write("\n")
    with (directory / "corridas.csv").open("x", encoding="utf-8", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=CSV_FIELDS, extrasaction="ignore", lineterminator="\n")
        writer.writeheader()
        writer.writerows(plan["runs"])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--zipf-config", type=Path, default=Path("configs/zipf-256m.json"))
    parser.add_argument("--remote-calibration", type=Path, required=True)
    parser.add_argument("--shuffle-seed", type=int, default=42)
    parser.add_argument("--output-dir", type=Path, required=True, help="new plan directory")
    args = parser.parse_args()
    try:
        zipf, zipf_source = read_source(args.zipf_config)
        remote, remote_source = read_source(args.remote_calibration)
        plan = build_plan(zipf, remote, args.shuffle_seed)
        plan["input_sources"] = {"zipf": zipf_source, "remote": remote_source}
        write_plan(plan, args.output_dir)
    except (OSError, ValueError) as error:
        parser.error(str(error))
    print(f"Plan creado: {args.output_dir / 'plan.json'}")
    print(f"Tabla de corridas: {args.output_dir / 'corridas.csv'}")
    print(f"Configuraciones: {plan['configuration_count']}")
    print(f"Repeticiones por configuracion: {plan['repetitions']}")
    print(f"Corridas principales: {plan['run_count']}")
    print("Estado: borrador; cantidad de accesos pendiente. No se ejecuto ninguna medicion.")


if __name__ == "__main__":
    main()
