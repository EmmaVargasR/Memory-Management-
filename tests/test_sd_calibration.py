from copy import deepcopy
import json
from pathlib import Path
import runpy
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
import calibrate_sd as calibration

# Reuse orchestration fixtures; these simulated child outputs are NOT data.
fixture = runpy.run_path(str(ROOT / 'tests/test_campaign.py')) if (ROOT / 'tests/test_campaign.py').exists() else runpy.run_path(str(ROOT.parent / 'controlador/tests/test_campaign.py'))
FAKE = fixture['CLIENT']
FAKE = FAKE.replace('times=[1000+i for i in range(n)]', 'times=[1000+block//128+i for i in range(n)]')
FAKE = FAKE.replace("if backend=='tcp' and (folder/'fail').exists(): raise SystemExit(7)",
    "if backend=='sd' and (folder/'fail-block').exists() and flags['--block-size']==(folder/'fail-block').read_text(): raise SystemExit(7)")
FAKE = FAKE.replace("if backend=='tcp' and (folder/'wrong').exists():", "if backend=='sd' and (folder/'wrong').exists():")
FAKE = FAKE.replace("if '--latency-csv' in flags: raise SystemExit('CSV must never be requested')", """if '--latency-csv' in flags:
    import csv
    with open(flags['--latency-csv'],'x',newline='') as stream:
        writer=csv.writer(stream); writer.writerow(['access_index','was_hit','access_ns','backend_ns'])
        writer.writerows((i,0,t,t-50) for i,t in enumerate(times))""")


class SdCalibrationTests(unittest.TestCase):
    def setUp(self):
        temp=tempfile.TemporaryDirectory(); self.addCleanup(temp.cleanup)
        self.folder=Path(temp.name); self.output=self.folder/'calibration'
        self.client=self.folder/'client.py'; self.client.write_text(FAKE)
        self.timer=self.folder/'time.py'; self.timer.write_text(fixture['TIMER'])
        self.plan=calibration.calibration_plan(accesses=8,repetitions=1)
        self.sync_calls=[]

    def run_calibration(self,resume=False,identity=None):
        return calibration.run_calibration(self.plan,self.output,identity or {'fixture':'v1'},
            [sys.executable,str(self.client)],timer=[sys.executable,str(self.timer)],
            resume=resume,environment_reader=fixture['environment'],timeout=10,
            sync_filesystem=lambda:self.sync_calls.append('sync'))

    def test_plan_has_four_blocks_five_new_paired_seeds_and_one_slot(self):
        first=calibration.calibration_plan(); second=calibration.calibration_plan()
        self.assertEqual(first,second)
        self.assertEqual(len(first['jobs']),20)
        self.assertEqual(len({j['run_id'] for j in first['jobs']}),20)
        for block in calibration.BLOCKS:
            rows=[j for j in first['jobs'] if j['block_size_bytes']==block]
            self.assertEqual({j['seed'] for j in rows},set(range(10001,10006)))
            self.assertTrue(all(j['cache_payload_bytes']==block and j['accesses']==2000 for j in rows))
        self.assertFalse(first['policy']['validation_data_used_for_fit'])

    def test_fit_recovers_known_model_without_campaign_measurements(self):
        rows=[{'block_size_bytes':b,'latency_backend_mean_ns':100000+3*b}
              for b in calibration.BLOCKS for _ in range(5)]
        fit=calibration.fit_model(rows)
        self.assertAlmostEqual(fit['alpha_ns'],100000)
        self.assertAlmostEqual(fit['beta_ns_per_byte'],3)
        self.assertAlmostEqual(fit['effective_bandwidth_bytes_s'],1e9/3)
        self.assertAlmostEqual(fit['r_squared_on_calibration'],1)
        self.assertIn('NOT_validation',next(k for k in fit if 'mape' in k))

    def test_nonphysical_or_constant_fit_is_preserved_without_clamping(self):
        fit=calibration.fit_model([{'block_size_bytes':b,'latency_backend_mean_ns':2*b-1000} for b in calibration.BLOCKS])
        self.assertAlmostEqual(fit['alpha_ns'],-1000)
        self.assertFalse(fit['nonnegative_fixed_cost_and_positive_slope'])
        fit=calibration.fit_model([{'block_size_bytes':b,'latency_backend_mean_ns':1000} for b in calibration.BLOCKS])
        self.assertIsNone(fit['effective_bandwidth_bytes_s'])
        self.assertIsNone(fit['r_squared_on_calibration'])
        json.dumps(fit,allow_nan=False)

    def test_invalid_fit_data_is_rejected(self):
        for rows in ([],[{'block_size_bytes':4096,'latency_backend_mean_ns':1}]*2,
            [{'block_size_bytes':b,'latency_backend_mean_ns':float('nan')} for b in calibration.BLOCKS],
            [{'block_size_bytes':b,'latency_backend_mean_ns':0} for b in calibration.BLOCKS]):
            with self.assertRaises(ValueError): calibration.fit_model(rows)

    def test_real_child_orchestration_csv_audit_and_completed_resume(self):
        model=self.run_calibration()
        self.assertEqual(model['observations'],4)
        self.assertEqual(len(list(self.output.glob('runs/*/attempt-001/latencies.csv'))),4)
        self.assertEqual(len(self.sync_calls),4)
        before=(self.folder/'calls.txt').read_text()
        self.run_calibration(resume=True)
        self.assertEqual((self.folder/'calls.txt').read_text(),before)
        self.assertEqual(len(self.sync_calls),4)
        self.assertTrue((self.output/'model.json').is_file())

    def test_failure_preserves_successes_and_resume_uses_second_attempt(self):
        failing=self.plan['jobs'][2]
        (self.folder/'fail-block').write_text(str(failing['block_size_bytes']))
        with self.assertRaises(ValueError): self.run_calibration()
        self.assertFalse((self.output/'model.json').exists())
        successes=[p for p in self.output.glob('runs/*/attempt-001/status.json') if json.loads(p.read_text())['status']=='ok']
        self.assertEqual(len(successes),2)
        before={p:p.read_bytes() for p in successes}
        (self.folder/'fail-block').unlink()
        self.run_calibration(resume=True)
        self.assertTrue((self.output/'runs'/failing['run_id']/'attempt-002/status.json').exists())
        self.assertTrue(all(p.read_bytes()==raw for p,raw in before.items()))

    def test_wrong_checksum_stops_and_does_not_fit(self):
        (self.folder/'wrong').touch()
        with self.assertRaises(ValueError): self.run_calibration()
        self.assertFalse((self.output/'model.json').exists())

    def test_tampered_csv_or_changed_identity_blocks_resume(self):
        self.run_calibration()
        with self.assertRaises(ValueError): self.run_calibration(resume=True,identity={'fixture':'v2'})
        path=next(self.output.glob('runs/*/attempt-001/latencies.csv'))
        path.write_text(path.read_text()+'tampered\n')
        with self.assertRaises(ValueError): self.run_calibration(resume=True)

    def test_pending_running_blocks_without_launching_another_client(self):
        self.run_calibration()
        path=next(self.output.glob('runs/*/attempt-001/status.json'))
        data=json.loads(path.read_text()); data['status']='running'; path.write_text(json.dumps(data))
        before=(self.folder/'calls.txt').read_text()
        with self.assertRaises(ValueError): self.run_calibration(resume=True)
        self.assertEqual((self.folder/'calls.txt').read_text(),before)

    def test_preview_creates_no_output_or_measurements(self):
        with patch.object(sys,'argv',['calibrate_sd.py','--output-dir',str(self.output)]):
            self.assertEqual(calibration.main(),0)
        self.assertFalse(self.output.exists())
        self.assertFalse((self.folder/'calls.txt').exists())

    def test_source_campaign_requires_complete_ids_same_binary_and_helpers(self):
        source=self.folder/'source'; source.mkdir()
        helpers=self.folder/'helpers'; helpers.mkdir()
        helper=helpers/'run_campaign.py'; helper.write_text('# fixture helper\n')
        identity={'client_sha256':calibration.core.digest_file(self.client),
                  'source_sha256':{'run_campaign.py':calibration.core.digest_file(helper)}}
        manifest={'schema':'campaign-execution-v1','identity':identity,
                  'jobs':[{'run_id':f'job-{i}'} for i in range(840)]}
        (source/'campaign.json').write_text(json.dumps(manifest))
        text='run_id,status\n'+''.join(f'job-{i},ok\n' for i in range(840))
        (source/'summary.csv').write_text(text)
        with patch.object(calibration,'__file__',str(helpers/'calibrate_sd.py')):
            result=calibration.check_source_campaign(source,self.client)
            self.assertEqual(result['completed_campaign_jobs'],840)
            helper.write_text('# modified\n')
            with self.assertRaises(ValueError): calibration.check_source_campaign(source,self.client)
            helper.write_text('# fixture helper\n')
            (source/'summary.csv').write_text(text.replace('job-839,ok\n',''))
            with self.assertRaises(ValueError): calibration.check_source_campaign(source,self.client)
            (source/'summary.csv').write_text(text)
            self.client.write_text('modified binary fixture')
            with self.assertRaises(ValueError): calibration.check_source_campaign(source,self.client)


if __name__=='__main__': unittest.main(verbosity=2)
