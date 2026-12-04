from copy import deepcopy
import csv
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import calibrate_zipf
import generate_experiment_plan as planner
import run_experiment_batch as runner


def environment():
    return {"timestamp_utc": "test", "hostname": "test-fixture", "governors": {"policy0": "performance"},
            "wifi_power_save": "Power save: off", "temperature_c": 40.0, "throttled_mask": 0,
            "pswpin": 0, "pswpout": 0, "boot_id": "fixture-boot"}


def remote():
    return {"schema": "calibracion-remota-v1", "transporte": "ssh-con-sesion", "puerto_local": 18092,
            "bloque_calibracion_bytes": 8, "muestras_latencia": 300,
            "latencia_operacion_minima_media_ns": 2880773.823, "latencia_operacion_minima_p95_ns": 6094166,
            "ancho_banda_recibido_bits_s": 52062000, "ancho_banda_recibido_bytes_s": 6507750}


# Fake processes exercise orchestration only. They are never experiment data.
FAKE_CLIENT = r'''
import csv, hashlib, json, math
from pathlib import Path
import sys
flags = dict(zip(sys.argv[1::2], sys.argv[2::2]))
folder = Path(__file__).parent
backend = flags['--backend']
with (folder / 'calls.txt').open('a') as stream: stream.write(backend+'\n')
if backend == 'tcp' and (folder / 'fail-tcp').exists():
    print('injected TCP failure', file=sys.stderr)
    raise SystemExit(7)
n = int(flags['--accesses']); block = int(flags['--block-size']); capacity = int(flags['--cache-size'])
times = [1000 + i * 10 for i in range(n)]
reference = ':'.join(flags.get(key, '') for key in ('--pattern','--seed','--accesses','--working-set','--zipf-theta'))
values = dict(backend=backend, pattern=flags['--pattern'], seed=flags['--seed'], block_size_bytes=block,
    cache_payload_bytes=capacity, working_set_bytes=flags['--working-set'], requests=n, hits=0, misses=n,
    evictions=max(0,n-capacity//block), load_errors=0, baseline='none', cache_start='empty',
    metrics_enabled=1 if flags['--metrics']=='on' else 0, hit_rate=0, miss_rate=1,
    elapsed_seconds=sum(times)/1e9, checksum=n*7, trace_hash=hashlib.sha256(reference.encode()).hexdigest()[:16],
    tcp_requests=n if backend=='tcp' else 0, tcp_payload_bytes=n*block if backend=='tcp' else 0,
    tcp_connections=1 if backend=='tcp' else 0, sd_requests=n if backend=='sd' else 0,
    sd_read_bytes=n*block if backend=='sd' else 0, sd_open_direct=1 if backend=='sd' else 0,
    block_utilization_evicted='na', block_utilization_resident=0.001)
for group in ('all','hit','miss','backend'):
    ns = [] if group=='hit' else [t-50 if group=='backend' else t for t in times]
    values[f'latency_{group}_count'] = len(ns)
    values[f'latency_{group}_sum_ns'] = sum(ns) if ns else 'na'
    values[f'latency_{group}_mean_ns'] = sum(ns)/len(ns) if ns else 'na'
    for percentile in (50,95,99):
        values[f'latency_{group}_p{percentile}_ns'] = ns[(len(ns)*percentile+99)//100-1] if ns else 'na'
if '--latency-csv' in flags:
    with open(flags['--latency-csv'],'x',newline='') as stream:
        writer=csv.writer(stream); writer.writerow(['access_index','was_hit','access_ns','backend_ns'])
        writer.writerows((i,0,t,t-50) for i,t in enumerate(times))
if backend=='tcp' and (folder/'wrong-data').exists(): values['checksum']=0
print('\n'.join(f'{key}={value}' for key,value in values.items()))
'''

FAKE_TIME = r'''
import subprocess, sys
format_text=sys.argv[2]; output=sys.argv[4]; command=sys.argv[5:]
code=subprocess.call(command)
with open(output,'w') as stream:
    stream.write(f'wall_seconds=0.01\nmax_rss_kib=1024\nuser_seconds=0.01\nsystem_seconds=0\nexit_status={code}\n')
raise SystemExit(code)
'''


class BatchTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.plan = planner.build_plan(calibrate_zipf.calibrate(268435456), remote())

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.folder = Path(temporary.name)
        self.client = self.folder / "fake_client.py"
        self.timer = self.folder / "fake_time.py"
        self.client.write_text(FAKE_CLIENT, encoding="utf-8")
        self.timer.write_text(FAKE_TIME, encoding="utf-8")
        self.jobs = runner.select_pilots(self.plan, 262144, 33554432, 1, ["uniform"], ["sd", "tcp"], 8, 18092)
        self.jobs.sort(key=lambda job: job["backend"])
        self.output = self.folder / "batch"

    def run_batch(self, resume=False, identity=None):
        runner.run_batch(self.jobs, self.output, identity or {"fixture": "v1"},
                         [sys.executable, str(self.client)], [sys.executable, str(self.timer)],
                         resume=resume, timeout=10, environment_reader=environment)

    def test_preview_selection_is_two_pilots_not_720(self):
        self.assertEqual(len(self.jobs), 2)
        self.assertEqual({j["backend"] for j in self.jobs}, {"sd", "tcp"})
        self.assertTrue(all(j["purpose"] == "pilot_only" and j["accesses"] == 8 for j in self.jobs))
        self.assertEqual(next(j for j in self.jobs if j["backend"] == "tcp")["tcp_port"], 18092)

    def test_invalid_selection_is_rejected(self):
        for count in (0, 10001):
            with self.assertRaises(ValueError):
                runner.select_pilots(self.plan, 262144, 33554432, 1, ["uniform"], ["tcp"], count, 18092)
        with self.assertRaises(ValueError):
            runner.select_pilots(self.plan, 8, 33554432, 1, ["uniform"], ["tcp"], 1000, 18092)

    def test_saved_order_validation_accepts_reordering_but_not_missing_or_duplicate_jobs(self):
        path = self.folder / "plan.json"
        plan = deepcopy(self.plan)
        plan["runs"].reverse()
        for index, job in enumerate(plan["runs"], 1): job["order"] = index
        path.write_text(json.dumps(plan))
        self.assertEqual(runner.load_plan(path)[0], plan)
        plan["runs"][0] = plan["runs"][1]
        path.write_text(json.dumps(plan))
        with self.assertRaises(ValueError): runner.load_plan(path)

    def test_environment_rejects_frequency_power_temperature_throttling_and_swap_changes(self):
        self.assertEqual(runner.environment_errors(environment()), [])
        for key, value in (("governors", {"policy0": "ondemand"}), ("wifi_power_save", "Power save: on"),
                           ("temperature_c", 80.0), ("temperature_c", float("nan")),
                           ("throttled_mask", 1), ("throttled_mask", 0x40000),
                           ("pswpin", 1), ("pswpout", 1), ("boot_id", "another-boot")):
            changed = environment(); changed[key] = value
            with self.subTest(key=key): self.assertTrue(runner.environment_errors(changed, environment()))

    def test_two_real_fake_processes_write_auditable_results(self):
        self.run_batch()
        with (self.output / "summary.csv").open(newline="") as stream: rows = list(csv.DictReader(stream))
        self.assertEqual(len(rows), 2)
        self.assertEqual({r["status"] for r in rows}, {"ok"})
        self.assertEqual({r["backend"] for r in rows}, {"sd", "tcp"})
        for job in self.jobs:
            attempt, status = runner.successful_attempt(self.output / "runs" / job["run_id"])
            self.assertEqual(status["metrics"]["requests"], "8")
            self.assertTrue((attempt / "latencies.csv").is_file())
            telemetry = [json.loads(line) for line in (attempt / "environment.jsonl").read_text().splitlines()]
            self.assertGreaterEqual(len(telemetry), 2)
        self.assertEqual((self.folder / "calls.txt").read_text().splitlines(), ["synthetic", "sd", "tcp"])

    def test_resume_never_reruns_successful_jobs_or_overwrites_them(self):
        self.run_batch()
        before = (self.folder / "calls.txt").read_text()
        original = {str(p): p.read_bytes() for p in (self.output / "runs").rglob("*") if p.is_file()}
        self.run_batch(resume=True)
        self.assertEqual((self.folder / "calls.txt").read_text(), before)
        self.assertEqual({str(p): p.read_bytes() for p in (self.output / "runs").rglob("*") if p.is_file()}, original)
        with self.assertRaises(ValueError): self.run_batch()
        with self.assertRaises(ValueError): self.run_batch(resume=True, identity={"fixture": "changed"})

    def test_failure_stops_and_resume_preserves_failed_attempt(self):
        (self.folder / "fail-tcp").touch()
        with self.assertRaises(ValueError): self.run_batch()
        tcp_job = next(j for j in self.jobs if j["backend"] == "tcp")
        failed = self.output / "runs" / tcp_job["run_id"] / "attempt-001"
        original = (failed / "status.json").read_bytes()
        self.assertEqual(json.loads(original)["status"], "failed")
        (self.folder / "fail-tcp").unlink()
        self.run_batch(resume=True)
        self.assertEqual((failed / "status.json").read_bytes(), original)
        self.assertTrue((failed.parent / "attempt-002/status.json").is_file())
        with (self.output / "summary.csv").open(newline="") as stream: rows = list(csv.DictReader(stream))
        self.assertEqual([r["status"] for r in rows], ["ok", "failed", "ok"])

    def test_wrong_data_is_rejected_against_synthetic_reference(self):
        (self.folder / "wrong-data").touch()
        with self.assertRaisesRegex(ValueError, "checksum differs"): self.run_batch()

    def test_modified_saved_artifact_is_detected_on_resume(self):
        self.run_batch()
        attempt, _ = runner.successful_attempt(self.output / "runs" / self.jobs[0]["run_id"])
        with (attempt / "stdout.txt").open("a") as stream: stream.write("extra=modified\n")
        with self.assertRaisesRegex(ValueError, "changed"): self.run_batch(resume=True)

    def test_unclean_shutdown_is_not_silently_restarted(self):
        self.run_batch()
        attempt, status = runner.successful_attempt(self.output / "runs" / self.jobs[0]["run_id"])
        status["status"] = "running"  # Simulated loss of the controller before cleanup.
        runner.atomic_json(attempt / "status.json", status)
        before = (self.folder / "calls.txt").read_bytes()
        with self.assertRaisesRegex(ValueError, "no recorded shutdown"): self.run_batch(resume=True)
        self.assertEqual((self.folder / "calls.txt").read_bytes(), before)

    def test_duplicate_or_malformed_fields_are_rejected(self):
        for text in ("x=1\nx=2", "not-a-field"):
            with self.assertRaises(ValueError): runner.key_values(text)

    def test_batch_lock_excludes_second_writer(self):
        self.output.mkdir()
        with runner.batch_lock(self.output):
            with self.assertRaises(OSError):
                with runner.batch_lock(self.output): self.fail("second writer acquired the lock")

    def test_temperature_during_execution_stops_owned_child(self):
        self.output.mkdir()
        calls = 0
        def snapshots():
            nonlocal calls
            calls += 1
            result = environment()
            if calls >= 2: result["temperature_c"] = 81
            return result
        result = runner.monitored_process([sys.executable, "-c", "import time; time.sleep(10)"],
                                           self.output, snapshots, timeout=3, interval=0.02)
        self.assertNotEqual(result["returncode"], 0)
        self.assertTrue(result["environment_errors"])

    def test_timeout_and_cancellation_reap_owned_child(self):
        for cancel in (False, True):
            folder = self.folder / str(cancel); folder.mkdir()
            children = []
            actual = subprocess.Popen
            def capture(*args, **kwargs):
                child = actual(*args, **kwargs); children.append(child); return child
            count = 0
            def snapshots():
                nonlocal count
                count += 1
                if cancel and count > 1: raise KeyboardInterrupt("test cancellation")
                return environment()
            error = KeyboardInterrupt if cancel else TimeoutError
            with patch.object(runner.subprocess, "Popen", side_effect=capture), self.assertRaises(error):
                runner.monitored_process([sys.executable, "-c", "import time; time.sleep(10)"],
                                           folder, snapshots, timeout=0.1, interval=0.02)
            self.assertTrue(children)
            self.assertTrue(all(child.poll() is not None for child in children))

    def test_csv_mismatch_is_detected(self):
        self.run_batch()
        attempt, status = runner.successful_attempt(self.output / "runs" / self.jobs[0]["run_id"])
        path = attempt / "latencies.csv"
        with path.open(newline="") as stream: rows = list(csv.DictReader(stream))
        rows[0]["access_ns"] = "99999"
        with path.open("w", newline="") as stream:
            writer = csv.DictWriter(stream, fieldnames=rows[0].keys()); writer.writeheader(); writer.writerows(rows)
        with self.assertRaises(ValueError): runner.validate_latency_csv(path, status["metrics"], 8)


if __name__ == "__main__":
    unittest.main(verbosity=2)
