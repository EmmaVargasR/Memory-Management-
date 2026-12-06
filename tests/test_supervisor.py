from copy import deepcopy
import csv
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
import supervise_campaign as supervisor


class SupervisorTests(unittest.TestCase):
    def simulate(self, gains, codes=None, minutes_per_lot=10, hours=1):
        state={'done':11,'seconds':0,'calls':0}
        snapshots=[]
        def work(minutes):
            i=state['calls']; state['calls']+=1
            state['done']+=gains[i]
            state['seconds']+=minutes_per_lot*60
            return (codes or [0]*len(gains))[i]
        result=supervisor.supervise(work,lambda:state['done'],hours=hours,
            clock=lambda:state['seconds'],persist=lambda r:snapshots.append(deepcopy(r)),
            emit=lambda *a,**kw:None)
        return result,state,snapshots

    def test_chains_lots_until_budget_and_preserves_starting_progress(self):
        code,state,snapshots=self.simulate([10,20,30],minutes_per_lot=10,hours=.5)
        self.assertEqual(code,0); self.assertEqual(state['calls'],3)
        self.assertEqual(snapshots[-1]['complete'],71)
        self.assertEqual(snapshots[-1]['status'],'budget_finished')
        self.assertEqual(snapshots[0]['initial_complete'],11)

    def test_error_stops_without_automatic_retry(self):
        code,state,snapshots=self.simulate([4,2,100],codes=[0,1,0])
        self.assertEqual(code,1); self.assertEqual(state['calls'],2)
        self.assertEqual(snapshots[-1]['complete'],17)
        self.assertEqual(snapshots[-1]['status'],'worker_failed')

    def test_interruption_preserves_progress_and_does_not_restart(self):
        code,state,snapshots=self.simulate([2,100],codes=[130,0])
        self.assertEqual(code,130); self.assertEqual(state['calls'],1)
        self.assertEqual(snapshots[-1]['complete'],13)

    def test_no_progress_stops_instead_of_spinning(self):
        code,state,snapshots=self.simulate([0,100])
        self.assertEqual(code,1); self.assertEqual(state['calls'],1)
        self.assertEqual(snapshots[-1]['status'],'no_progress')

    def test_completion_and_already_complete_do_not_start_extra_lot(self):
        code,state,snapshots=self.simulate([829,100])
        self.assertEqual(code,0); self.assertEqual(state['calls'],1)
        def forbidden(minutes): self.fail('no child should run')
        self.assertEqual(supervisor.supervise(forbidden,lambda:840,emit=lambda *a,**kw:None),0)

    def test_remaining_time_limits_next_lot_and_stop_is_respected(self):
        minutes=[]
        clock=iter([0,0,25*60,30*60])
        done=iter([11,12,13])
        self.assertEqual(supervisor.supervise(lambda m:minutes.append(m) or 0,lambda:next(done),
            hours=.5,clock=lambda:next(clock),emit=lambda *a,**kw:None),0)
        self.assertEqual(minutes,[30,5])
        self.assertEqual(supervisor.supervise(lambda m:self.fail('stopping'),lambda:11,
            stopping=lambda:True,emit=lambda *a,**kw:None),130)

    def test_summary_counts_unique_successes_and_rejects_unknown_jobs(self):
        with tempfile.TemporaryDirectory() as temp:
            root=Path(temp)
            (root/'campaign.json').write_text(json.dumps({'schema':'campaign-execution-v1',
                'jobs':[{'run_id':str(i)} for i in range(840)]}))
            ids=supervisor.campaign_ids(root)
            with (root/'summary.csv').open('w',newline='') as stream:
                stream.write('run_id,status\n1,ok\n1,ok\n2,failed\n2,ok\n3,failed\n')
            self.assertEqual(supervisor.completed_count(root,ids),2)
            (root/'summary.csv').write_text('run_id,status\nunknown,ok\n')
            with self.assertRaises(ValueError): supervisor.completed_count(root,ids)

    def test_worker_command_resumes_correct_directory_without_changing_measurements(self):
        command=supervisor.lot_command(Path('results/campaign-256m-radix-v1'),20)
        self.assertIn('--execute',command); self.assertIn('--resume',command)
        self.assertEqual(command[command.index('--max-runs')+1],'840')
        self.assertEqual(command[command.index('--max-minutes')+1],'20')
        self.assertNotIn('--accesses',command)

    def test_worker_forwards_cancellation_to_its_child(self):
        import signal
        with patch.object(supervisor.subprocess,'Popen') as start:
            process=start.return_value; process.poll.return_value=None; process.wait.return_value=130
            worker=supervisor.Worker(Path('results/example'))
            worker.process=process
            worker.stop(signal.SIGINT,None)
            process.send_signal.assert_called_once_with(signal.SIGINT)
            self.assertTrue(worker.stopping)
            self.assertEqual(worker.run(30),130)
            start.assert_not_called()

    def test_invalid_budgets_are_rejected(self):
        for hours in (0,-1,13,float('nan'),float('inf')):
            with self.assertRaises(ValueError): supervisor.supervise(lambda m:0,lambda:11,hours=hours)
        with self.assertRaises(ValueError): supervisor.supervise(lambda m:0,lambda:11,lot_minutes=0)


if __name__=='__main__': unittest.main(verbosity=2)
