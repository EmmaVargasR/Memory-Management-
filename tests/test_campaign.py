from copy import deepcopy
import csv
import hashlib
import json
from pathlib import Path
import runpy
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
import calibrate_zipf
import generate_experiment_plan as planner
import finalize_experiment_plan as final
import run_campaign as campaign


def environment():
    return dict(timestamp_utc='fixture', hostname='test', governors={'policy0':'performance'},
                wifi_power_save='Power save: off', temperature_c=40.0, throttled_mask=0,
                pswpin=0, pswpout=0, boot_id='fixture')


# Fake child processes test orchestration only. They are not experiment data.
CLIENT = r'''
import hashlib, math, sys
from pathlib import Path
flags = dict(zip(sys.argv[1::2], sys.argv[2::2]))
folder = Path(__file__).parent
backend = flags['--backend']; b0 = flags['--baseline']=='b0'
with (folder/'calls.txt').open('a') as s: s.write(('b0' if b0 else backend)+'\n')
if backend=='tcp' and (folder/'fail').exists(): raise SystemExit(7)
n=int(flags['--accesses']); block=int(flags['--block-size']); capacity=int(flags['--cache-size'])
times=[1000+i for i in range(n)]
hits=n if b0 else 0; misses=n-hits
key=':'.join(flags.get(k,'') for k in ('--pattern','--seed','--accesses','--working-set','--zipf-theta'))
values=dict(backend=backend,baseline='b0' if b0 else 'none',b0_verified='1' if b0 else 'na',
    cache_start='warm_full' if b0 else 'empty',pattern=flags['--pattern'],seed=flags['--seed'],
    block_size_bytes=block,cache_payload_bytes=capacity,working_set_bytes=flags['--working-set'],
    requests=n,hits=hits,misses=misses,evictions=max(0,misses-capacity//block),load_errors=0,
    metrics_enabled=int(flags['--metrics']=='on'),metrics_sample_bytes=24*n,checksum=n*7,
    trace_hash=hashlib.sha256(key.encode()).hexdigest()[:16],
    tcp_requests=misses if backend=='tcp' else 0,tcp_payload_bytes=misses*block if backend=='tcp' else 0,
    tcp_connections=int(backend=='tcp'),sd_open_direct=int(backend=='sd'),
    sd_requests=misses if backend=='sd' else 0,sd_read_calls=misses if backend=='sd' else 0,
    sd_read_bytes=misses*block if backend=='sd' else 0,elapsed_seconds=sum(times)/1e9)
for group in ('all','hit','miss','backend'):
    ns=times if group=='all' or (group=='hit' and b0) else ([] if b0 or group=='hit' else [t-50 if group=='backend' else t for t in times])
    values[f'latency_{group}_count']=len(ns)
    values[f'latency_{group}_sum_ns']=sum(ns) if ns else 'na'
    values[f'latency_{group}_mean_ns']=sum(ns)/len(ns) if ns else 'na'
    values[f'latency_{group}_min_ns']=min(ns) if ns else 'na'
    values[f'latency_{group}_max_ns']=max(ns) if ns else 'na'
    for q in (50,95,99): values[f'latency_{group}_p{q}_ns']=ns[(len(ns)*q+99)//100-1] if ns else 'na'
if '--latency-csv' in flags: raise SystemExit('CSV must never be requested')
if backend=='tcp' and (folder/'wrong').exists(): values['checksum']=0
print('\n'.join(f'{k}={v}' for k,v in values.items()))
'''
TIMER = r'''
import subprocess,sys
code=subprocess.call(sys.argv[5:])
with open(sys.argv[4],'w') as s: s.write(f'wall_seconds=0.01\nmax_rss_kib=1024\nuser_seconds=0.01\nsystem_seconds=0\nexit_status={code}\n')
raise SystemExit(code)
'''


class CampaignTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        remote=dict(schema='calibracion-remota-v1',transporte='ssh-con-sesion',puerto_local=18092,
            bloque_calibracion_bytes=8,muestras_latencia=300,latencia_operacion_minima_media_ns=2880773.823,
            latencia_operacion_minima_p95_ns=6094166,ancho_banda_recibido_bits_s=52062000,
            ancho_banda_recibido_bytes_s=6507750)
        draft=planner.build_plan(calibrate_zipf.calibrate(268435456),remote)
        first=[r for r in draft['runs'] if r['pattern']=='uniform' and r['block_size_bytes']==262144
               and r['cache_payload_bytes']==33554432 and r['repetition']==1]
        first.sort(key=lambda r:r['backend'])
        ids={r['run_id'] for r in first}
        draft['runs']=first+[r for r in draft['runs'] if r['run_id'] not in ids]
        for i,r in enumerate(draft['runs'],1): r['order']=i
        cls.plan=final.build_schedule(draft,'a'*64)

    def setUp(self):
        temp=tempfile.TemporaryDirectory(); self.addCleanup(temp.cleanup)
        self.folder=Path(temp.name); self.output=self.folder/'campaign'
        self.client=self.folder/'client.py'; self.client.write_text(CLIENT)
        self.timer=self.folder/'time.py'; self.timer.write_text(TIMER)
        self.calibrations=0

    def calibrate(self,session,*args):
        self.calibrations+=1
        campaign.core.atomic_json(session/'network.json',{'fixture':True,'call':self.calibrations})

    def run_lot(self,resume=False,max_runs=2,identity=None,**kwargs):
        return campaign.run_lot(self.plan,self.output,identity or {'fixture':'v1'},
            [sys.executable,str(self.client)],timer=[sys.executable,str(self.timer)],
            resume=resume,max_runs=max_runs,timeout=10,environment_reader=environment,
            calibrator=self.calibrate,memory_reader=lambda:4*1048576,**kwargs)

    def rows(self):
        with (self.output/'summary.csv').open(newline='') as s: return list(csv.DictReader(s))

    def test_plan_and_order_include_exactly_720_plus_120(self):
        jobs=campaign.ordered_jobs(self.plan)
        self.assertEqual(len({r['run_id'] for r in jobs}),840)
        self.assertEqual(sum(r['baseline']=='b0' for r in jobs),120)
        self.assertEqual([r['run_id'] for r in jobs if r['baseline']=='none'],
                         [r['run_id'] for r in self.plan['runs']])

    def test_source_validation_and_frozen_policy(self):
        path=self.folder/'plan.json'; path.write_text(json.dumps(self.plan))
        self.assertEqual(campaign.load_schedule(path)[0],self.plan)
        changed=deepcopy(self.plan); changed['runs'][0]['accesses']=10
        path.write_text(json.dumps(changed))
        with self.assertRaises(ValueError): campaign.load_schedule(path)
        changed=deepcopy(self.plan); changed['source_draft_snapshot']['runs'][0]['seed']=999
        path.write_text(json.dumps(changed))
        with self.assertRaises(ValueError): campaign.load_schedule(path)

    def test_commands_keep_large_n_exact_metrics_and_b0_without_csv(self):
        for job in campaign.ordered_jobs(self.plan):
            command=campaign.command_for(Path('build/client'),job)
            flags=dict(zip(command[1::2],command[2::2]))
            self.assertEqual(flags['--metrics'],'on')
            self.assertEqual(flags['--accesses'],str(job['accesses']))
            self.assertEqual(flags['--baseline'],job['baseline'])
            self.assertNotIn('--latency-csv',flags)
        self.assertEqual(max(r['accesses'] for r in self.plan['runs']),67108864)

    def test_serial_lot_resume_keeps_b0_and_sd_then_runs_tcp(self):
        self.assertEqual(self.run_lot(),2)
        before=(self.folder/'calls.txt').read_text().splitlines()
        self.assertEqual(before,['synthetic','b0','sd'])
        self.assertEqual(self.run_lot(resume=True,max_runs=1),3)
        self.assertEqual((self.folder/'calls.txt').read_text().splitlines(),before+['tcp'])
        self.assertEqual(self.calibrations,2)
        self.assertEqual([r['status'] for r in self.rows()],['ok','ok','ok'])
        self.assertFalse(list(self.output.rglob('latencies.csv')))

    def test_tcp_failure_keeps_successes_and_resume_creates_new_attempt(self):
        (self.folder/'fail').touch()
        with self.assertRaises(ValueError): self.run_lot(max_runs=3)
        self.assertEqual([r['status'] for r in self.rows()],['ok','ok','failed'])
        (self.folder/'fail').unlink()
        self.assertEqual(self.run_lot(resume=True,max_runs=1),3)
        rows=self.rows(); self.assertEqual([r['status'] for r in rows],['ok','ok','failed','ok'])
        self.assertEqual(rows[-1]['attempt'],'attempt-002')

    def test_corrupt_saved_evidence_blocks_resume(self):
        self.run_lot()
        path=next((self.output/'runs').glob('*/attempt-001/stdout.txt'))
        path.write_text(path.read_text()+'tampered\n')
        with self.assertRaises(ValueError): self.run_lot(resume=True,max_runs=1)
        self.assertEqual(self.calibrations,1)

    def test_wrong_data_rejected_against_synthetic_reference(self):
        (self.folder/'wrong').touch()
        with self.assertRaises(ValueError): self.run_lot(max_runs=3)
        self.assertEqual(self.rows()[-1]['status'],'failed')

    def test_changed_identity_and_unclean_shutdown_are_rejected(self):
        self.run_lot()
        with self.assertRaises(ValueError): self.run_lot(resume=True,identity={'fixture':'v2'})
        session=next((self.output/'sessions').glob('*/status.json'))
        data=json.loads(session.read_text()); data['status']='running'; session.write_text(json.dumps(data))
        with self.assertRaises(ValueError): self.run_lot(resume=True)

    def test_environment_and_memory_preflight_prevent_measurements(self):
        def bad_env():
            env=environment(); env['throttled_mask']=1; return env
        with patch.object(campaign.core,'environment_errors',return_value=['injected environment failure']):
            with self.assertRaises(ValueError): self.run_lot()
        self.assertFalse((self.folder/'calls.txt').exists())
        with self.assertRaises(ValueError):
            campaign.run_lot(self.plan,self.folder/'low',{'fixture':'v1'},[sys.executable,str(self.client)],
                environment_reader=environment,calibrator=self.calibrate,memory_reader=lambda:1)
        self.assertFalse((self.folder/'calls.txt').exists())

    def test_calibration_error_records_failure_without_launching_client(self):
        def bad(*args): raise ValueError('injected calibration failure')
        with self.assertRaises(ValueError):
            campaign.run_lot(self.plan,self.output,{},[sys.executable,str(self.client)],
                environment_reader=environment,calibrator=bad)
        self.assertFalse((self.folder/'calls.txt').exists())
        self.assertEqual(json.loads(next((self.output/'sessions').glob('*/status.json')).read_text())['status'],'failed')

    def test_network_parser_records_units_and_rejects_loss(self):
        root=self.folder/'network'; root.mkdir()
        def fake(command,folder,*args):
            text=('10 packets transmitted, 10 received, 0% packet loss\nrtt min/avg/max/mdev = 1.0/2.0/3.0/0.5 ms\n'
                  if command[0]=='ping' else json.dumps({'end':{'sum_received':{'bits_per_second':8000000}}}))
            (folder/'stdout.txt').write_text(text)
            return {'returncode':0,'environment_errors':[]}
        with patch.object(campaign.core,'monitored_process',side_effect=fake):
            result=campaign.network_check(root,environment,'example',18094)
        self.assertEqual(result['received_bytes_s'],1000000)
        self.assertEqual(result['ping_rtt_mean_ns'],2000000)
        loss=self.folder/'loss'; loss.mkdir()
        def failed(command,folder,*args):
            (folder/'stdout.txt').write_text('10 packets transmitted, 9 received, 10% packet loss\nrtt min/avg/max/mdev = 1.0/2.0/3.0/0.5 ms\n')
            return {'returncode':0,'environment_errors':[]}
        with patch.object(campaign.core,'monitored_process',side_effect=failed):
            with self.assertRaises(ValueError): campaign.network_check(loss,environment,'example',18094)

    def test_bad_latency_summary_is_not_accepted(self):
        self.run_lot(max_runs=1)
        job=campaign.ordered_jobs(self.plan)[0]
        values=json.loads(next((self.output/'runs').glob('*/attempt-001/status.json')).read_text())['metrics']
        altered=deepcopy(values); altered['latency_all_sum_ns']='1'
        with self.assertRaises(ValueError): campaign.validate(altered,job)
        altered=deepcopy(values); altered['metrics_sample_bytes']='0'
        with self.assertRaises(ValueError): campaign.validate(altered,job)
        altered=deepcopy(values); altered['misses']='1'
        with self.assertRaises(ValueError): campaign.validate(altered,job)

    def test_profile_gate_requires_both_valid_full_length_measurements(self):
        root=self.folder/'profiles'
        for name,baseline,hits,misses in [('perfil-b0-completo-pq8n44d2','b0',67108864,0),
                ('perfil-secuencial-cache-m2juzi6y','none',66977792,131072)]:
            folder=root/name; folder.mkdir(parents=True)
            values=dict(baseline=baseline,requests=67108864,hits=hits,misses=misses,load_errors=0)
            (folder/'stdout.txt').write_text('\n'.join(f'{k}={v}' for k,v in values.items()))
            (folder/'resources.txt').write_text('exit_status=0\nmax_rss_kib=2900000\n')
            (folder/'status.json').write_text(json.dumps({'status':'ok',
                'process':{'returncode':0,'environment_errors':[]}}))
        self.assertEqual(len(campaign.check_profiles(root)),6)
        path=root/'perfil-b0-completo-pq8n44d2/resources.txt'
        path.write_text('exit_status=0\nmax_rss_kib=4000000\n')
        with self.assertRaises(ValueError): campaign.check_profiles(root)

    def test_saved_calibration_cannot_be_edited_between_lots(self):
        self.run_lot(max_runs=1)
        path=next((self.output/'sessions').glob('*/network.json'))
        path.write_text('{}')
        with self.assertRaises(ValueError): self.run_lot(resume=True,max_runs=1)
        self.assertEqual(self.calibrations,1)

    def test_memory_drop_after_reference_prevents_large_allocation(self):
        memory=iter([4*1048576,1])
        with self.assertRaises(ValueError):
            campaign.run_lot(self.plan,self.output,{},[sys.executable,str(self.client)],
                environment_reader=environment,calibrator=self.calibrate,
                memory_reader=lambda:next(memory))
        self.assertEqual((self.folder/'calls.txt').read_text().splitlines(),['synthetic'])
        self.assertFalse(list((self.output/'runs').glob('*/attempt-*')))


if __name__=='__main__': unittest.main(verbosity=2)
