from collections import Counter
from copy import deepcopy
import csv
import hashlib
import itertools
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import calibrate_zipf
import generate_experiment_plan as planner


def remote_fixture():
    # Synthetic fixture values, not a claim about live measurements.
    return {"schema": "calibracion-remota-v1", "transporte": "ssh-con-sesion",
            "puerto_local": 18092, "bloque_calibracion_bytes": 8, "muestras_latencia": 300,
            "latencia_operacion_minima_media_ns": 2880773.823,
            "latencia_operacion_minima_p95_ns": 6094166,
            "ancho_banda_recibido_bits_s": 52062000,
            "ancho_banda_recibido_bytes_s": 52062000 / 8,
            "evidencias": "results/raw/example"}


class PlanTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.zipf = calibrate_zipf.calibrate(268435456)
        cls.remote = remote_fixture()

    def plan(self, seed=42):
        return planner.build_plan(deepcopy(self.zipf), deepcopy(self.remote), seed)

    def test_complete_factorial_has_72_unique_configurations(self):
        plan = self.plan()
        expected = set(itertools.product((4096, 16384, 65536, 262144),
                       (33554432, 67108864, 134217728),
                       ("sequential", "uniform", "zipf"), ("sd", "tcp")))
        observed = {(c["block_size_bytes"], c["cache_payload_bytes"], c["pattern"], c["backend"])
                    for c in plan["configurations"]}
        self.assertEqual(observed, expected)
        self.assertEqual(len(plan["configurations"]), 72)
        self.assertEqual(len({c["configuration_id"] for c in plan["configurations"]}), 72)

    def test_720_runs_have_exactly_ten_repetitions_each(self):
        plan = self.plan()
        runs = plan["runs"]
        self.assertEqual(len(runs), 720)
        self.assertEqual(len({r["run_id"] for r in runs}), 720)
        self.assertEqual(set(Counter(r["configuration_id"] for r in runs).values()), {10})
        for config in plan["configurations"]:
            repetitions = {r["repetition"] for r in runs
                           if r["configuration_id"] == config["configuration_id"]}
            self.assertEqual(repetitions, set(range(1, 11)))

    def test_repetition_seeds_are_paired_across_all_configurations(self):
        runs = self.plan()["runs"]
        for repetition in range(1, 11):
            selected = [r for r in runs if r["repetition"] == repetition]
            self.assertEqual(len(selected), 72)
            self.assertEqual({r["seed"] for r in selected}, {41 + repetition})

    def test_shuffled_order_is_repeatable_and_has_no_missing_jobs(self):
        first, repeat, other = self.plan(), self.plan(), self.plan(43)
        self.assertEqual(first, repeat)
        self.assertNotEqual(first["runs"], other["runs"])
        self.assertEqual({r["run_id"] for r in first["runs"]}, {r["run_id"] for r in other["runs"]})
        self.assertEqual([r["order"] for r in first["runs"]], list(range(1, 721)))

    def test_units_zipf_parameter_and_backend_fields(self):
        for config in self.plan()["configurations"]:
            block, capacity = config["block_size_bytes"], config["cache_payload_bytes"]
            self.assertEqual(capacity % block, 0)
            self.assertEqual(config["working_set_bytes"] % block, 0)
            self.assertEqual(config["cache_fraction"], capacity / 268435456)
            self.assertEqual(config["baseline"], "none")
            self.assertEqual(config["cache_start"], "empty")
            self.assertTrue(config["metrics_enabled"])
            if config["pattern"] == "zipf":
                self.assertEqual(config["zipf_theta"], self.zipf["theta"])
            else:
                self.assertIsNone(config["zipf_theta"])
            if config["backend"] == "tcp":
                self.assertEqual(config["tcp_host"], "127.0.0.1")
                self.assertIsNone(config["dataset_file"])
            else:
                self.assertEqual(config["dataset_file"], "build/data/dataset-256m.bin")
                self.assertIsNone(config["tcp_host"])
                self.assertIsNone(config["tcp_port"])

    def test_proposed_servers_have_distinct_ports_and_match_jobs(self):
        plan = self.plan()
        services = plan["tcp_services_proposed"]
        self.assertEqual(len(services), 4)
        self.assertEqual(len({s["local_forward_port"] for s in services}), 4)
        self.assertEqual(plan["server_ram_payload_bytes_proposed"], 1073741824)
        ports = {s["block_size_bytes"]: s["local_forward_port"] for s in services}
        for run in plan["runs"]:
            if run["backend"] == "tcp":
                self.assertEqual(run["tcp_port"], ports[run["block_size_bytes"]])

    def test_draft_does_not_invent_access_counts_or_include_b0_in_720(self):
        plan = self.plan()
        self.assertEqual(plan["status"], "draft")
        self.assertFalse(plan["execution_enabled"])
        self.assertTrue(all(r["accesses"] is None for r in plan["runs"]))
        self.assertFalse(plan["baseline_b0"]["included_in_720"])
        self.assertEqual(plan["sequential_planning"]["accesses_per_full_pass"], 33554432)
        self.assertEqual(plan["sequential_planning"]["bytes_read_at_200000_accesses"], 1600000)

    def test_wrong_zipf_population_or_invalid_calibration_is_rejected(self):
        with self.assertRaises(ValueError):
            planner.build_plan(calibrate_zipf.calibrate(16384), self.remote)
        changed = deepcopy(self.zipf)
        changed["theta"] = 1.1
        with self.assertRaises(ValueError):
            planner.build_plan(changed, self.remote)

    def test_remote_schema_values_and_bandwidth_units_are_validated(self):
        for key, value in (("schema", "other"), ("transporte", "direct"),
                           ("bloque_calibracion_bytes", 4096), ("muestras_latencia", 0),
                           ("puerto_local", 70000), ("latencia_operacion_minima_media_ns", float("nan")),
                           ("ancho_banda_recibido_bits_s", -1),
                           ("ancho_banda_recibido_bytes_s", 1)):
            changed = remote_fixture()
            changed[key] = value
            with self.subTest(key=key), self.assertRaises(ValueError):
                planner.build_plan(self.zipf, changed)

    def test_invalid_shuffle_seeds_are_rejected(self):
        for seed in (-1, True, 1 << 64):
            with self.subTest(seed=seed), self.assertRaises(ValueError):
                self.plan(seed)

    def test_json_csv_are_consistent_and_existing_output_is_preserved(self):
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary) / "new-plan"
            plan = self.plan()
            planner.write_plan(plan, output)
            files = {p.name: p.read_bytes() for p in output.iterdir()}
            self.assertEqual(set(files), {"plan.json", "corridas.csv"})
            self.assertEqual(json.loads(files["plan.json"]), plan)
            with (output / "corridas.csv").open(newline="", encoding="utf-8") as stream:
                rows = list(csv.DictReader(stream))
            self.assertEqual(len(rows), 720)
            self.assertEqual([r["run_id"] for r in rows], [r["run_id"] for r in plan["runs"]])
            self.assertTrue(all(r["accesses"] == "" for r in rows))
            with self.assertRaises(FileExistsError):
                planner.write_plan(plan, output)
            self.assertEqual({p.name: p.read_bytes() for p in output.iterdir()}, files)

    def test_cli_uses_real_input_files_and_records_their_hashes(self):
        with tempfile.TemporaryDirectory() as temporary:
            project = Path(temporary)
            scripts = project / "scripts"
            scripts.mkdir()
            shutil.copy2(ROOT / "scripts/generate_experiment_plan.py", scripts)
            shutil.copy2(Path(calibrate_zipf.__file__), scripts / "calibrate_zipf.py")
            zipf_path, remote_path = project / "zipf.json", project / "remote.json"
            zipf_path.write_text(json.dumps(self.zipf), encoding="utf-8")
            remote_path.write_text(json.dumps(self.remote), encoding="utf-8")
            output = project / "plan"
            command = [sys.executable, str(scripts / "generate_experiment_plan.py"),
                       "--zipf-config", str(zipf_path), "--remote-calibration", str(remote_path),
                       "--output-dir", str(output)]
            result = subprocess.run(command, capture_output=True, text=True, timeout=30)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("720", result.stdout)
            plan = json.loads((output / "plan.json").read_text())
            self.assertEqual(plan["input_sources"]["zipf"]["sha256"], hashlib.sha256(zipf_path.read_bytes()).hexdigest())
            self.assertEqual(plan["input_sources"]["remote"]["sha256"], hashlib.sha256(remote_path.read_bytes()).hexdigest())
            self.assertEqual(plan["calibrations"]["remote_initial_reference"], self.remote)
            self.assertFalse((project / "build/client").exists())
            original = (output / "plan.json").read_bytes()
            result = subprocess.run(command, capture_output=True, text=True, timeout=30)
            self.assertNotEqual(result.returncode, 0)
            self.assertEqual((output / "plan.json").read_bytes(), original)
            remote_path.write_text('{"schema":"invalid"}', encoding="utf-8")
            command[-1] = str(project / "must-not-exist")
            result = subprocess.run(command, capture_output=True, text=True, timeout=30)
            self.assertNotEqual(result.returncode, 0)
            self.assertFalse((project / "must-not-exist").exists())


if __name__ == "__main__":
    unittest.main(verbosity=2)
