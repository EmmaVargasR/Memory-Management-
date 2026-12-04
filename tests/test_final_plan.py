from collections import Counter, defaultdict
from copy import deepcopy
import csv
import hashlib
import json
from pathlib import Path
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
import calibrate_zipf
from generate_experiment_plan import build_plan, write_plan
from run_experiment_batch import load_plan
from finalize_experiment_plan import access_count, build_schedule, write_schedule


class FinalPlanTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        remote = dict(schema='calibracion-remota-v1', transporte='ssh-con-sesion', puerto_local=18092,
            bloque_calibracion_bytes=8, muestras_latencia=300,
            latencia_operacion_minima_media_ns=2880773.823,
            latencia_operacion_minima_p95_ns=6094166,
            ancho_banda_recibido_bits_s=52062000,
            ancho_banda_recibido_bytes_s=6507750)
        # Fixture calibration inputs are test data, not new measurements.
        cls.draft = build_plan(calibrate_zipf.calibrate(268435456), remote)

    def plan(self):
        return build_schedule(self.draft, 'a' * 64)

    def test_original_order_seed_and_factorial_are_preserved(self):
        p = self.plan()
        self.assertEqual(len(p['runs']), 720)
        self.assertEqual(len(p['configurations']), 72)
        self.assertEqual([(r['run_id'], r['seed'], r['order']) for r in p['runs']],
                         [(r['run_id'], r['seed'], r['order']) for r in self.draft['runs']])
        self.assertEqual(set(Counter(r['configuration_id'] for r in p['runs']).values()), {10})

    def test_random_counts_normalize_requests_per_working_set_block(self):
        for r in self.plan()['runs']:
            if r['pattern'] != 'sequential':
                self.assertEqual(r['accesses'] * r['block_size_bytes'], 4 * 268435456)
                self.assertGreaterEqual(r['accesses'], 4096)

    def test_sequential_traverses_every_block_twice(self):
        for r in self.plan()['runs']:
            if r['pattern'] == 'sequential':
                self.assertEqual(r['accesses'], 67108864)
                self.assertEqual(r['accesses'] * 8, 2 * r['working_set_bytes'])

    def test_sd_tcp_and_pressures_have_paired_access_windows(self):
        groups = defaultdict(list)
        for r in self.plan()['runs']:
            groups[r['block_size_bytes'], r['pattern'], r['repetition']].append(r)
        for rows in groups.values():
            self.assertEqual(len(rows), 6)
            self.assertEqual(len({(r['accesses'], r['seed'], r['zipf_theta']) for r in rows}), 1)
        p = self.plan()
        self.assertIn('different N', p['trace_pairing'])

    def test_baselines_are_120_distinct_warm_full_ram_references(self):
        b0 = self.plan()['baseline_b0']
        self.assertFalse(b0['included_in_720'])
        self.assertEqual(len(b0['runs']), 120)
        self.assertEqual(len({r['run_id'] for r in b0['runs']}), 120)
        for r in b0['runs']:
            self.assertEqual((r['baseline'], r['cache_payload_bytes'], r['backend'], r['cache_start']),
                             ('b0', 268435456, 'synthetic', 'warm_full'))
            self.assertIsNone(r['dataset_file'])
            self.assertIsNone(r['tcp_port'])

    def test_exact_latencies_remain_enabled_without_massive_csv(self):
        p = self.plan()
        for r in p['runs'] + p['baseline_b0']['runs']:
            self.assertTrue(r['metrics_enabled'])
            self.assertEqual(r['latency_export'], 'summary_only_exact_in_memory')
            self.assertFalse(r['resource_estimate']['per_access_csv_export'])
        self.assertFalse(p['execution_enabled'])
        with tempfile.TemporaryDirectory() as temp:
            write_schedule(p, Path(temp) / 'plan')
            with self.assertRaises(ValueError):
                load_plan(Path(temp) / 'plan/plan.json')  # pilot runner must refuse this schema

    def test_resource_model_includes_sort_and_b0_payload(self):
        p = self.plan()
        policy = p['resource_policy']
        self.assertEqual(policy['estimated_peak_main_bytes'], 2768 * 1048576)
        self.assertEqual(policy['estimated_peak_b0_bytes'], 2912 * 1048576)
        self.assertGreater(policy['estimated_peak_b0_bytes'], policy['estimated_peak_main_bytes'])
        self.assertIn('not a bound', policy['warning'])

    def test_budget_is_not_presented_as_total_time_or_guarantee(self):
        b = self.plan()['budget']
        self.assertFalse(b['time_upper_bound'])
        self.assertFalse(b['deadline_guarantee'])
        self.assertEqual(sum(r['runs'] for r in b['by_pattern'].values()), 360)
        self.assertIn('SD runs', b['excludes'])
        self.assertIn('not estimated', b['sd_duration'])
        self.assertGreater(b['modeled_remote_backend_hours'], 0)

    def test_source_snapshot_is_independent_and_invalid_counts_rejected(self):
        original = deepcopy(self.draft)
        p = self.plan()
        p['runs'][0]['seed'] = 999
        self.assertEqual(self.draft, original)
        self.assertEqual(p['source_draft_snapshot'], original)
        self.assertEqual(p['source_draft_sha256'], 'a' * 64)
        for pattern, block in [('other', 4096), ('uniform', 1), ('sequential', 0)]:
            with self.assertRaises(ValueError):
                access_count(pattern, block)

    def test_write_roundtrip_preserves_original_and_refuses_overwrite(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            write_plan(self.draft, root / 'draft')
            raw = (root / 'draft/plan.json').read_bytes()
            validated, digest = load_plan(root / 'draft/plan.json')
            p = build_schedule(validated, digest)
            self.assertEqual(digest, hashlib.sha256(raw).hexdigest())
            write_schedule(p, root / 'final')
            for name, count in [('corridas.csv', 720), ('baselines-b0.csv', 120)]:
                with (root / 'final' / name).open(newline='') as stream:
                    rows = list(csv.DictReader(stream))
                self.assertEqual(len(rows), count)
                self.assertTrue(all(int(r['accesses']) > 0 for r in rows))
            stored = json.loads((root / 'final/plan.json').read_text())
            self.assertEqual(stored, p)
            before = (root / 'final/plan.json').read_bytes()
            with self.assertRaises(FileExistsError):
                write_schedule(p, root / 'final')
            self.assertEqual((root / 'final/plan.json').read_bytes(), before)
            self.assertEqual((root / 'draft/plan.json').read_bytes(), raw)


if __name__ == '__main__':
    unittest.main(verbosity=2)
