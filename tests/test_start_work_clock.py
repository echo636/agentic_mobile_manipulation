import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from manipulation_agent.agent import start_work_clock, work_revisits

try:
    from manipulation_agent.agent.planning_subagent import PlanningSubagent
    from manipulation_agent.evidence_server import Feedback
    from test_subagent_review import camera
except ModuleNotFoundError:
    PlanningSubagent = None


@unittest.skipUnless(PlanningSubagent, 'Run with the staged original DAG actor')
class PublicStartClock(unittest.TestCase):
    def test_interrupted_start_survives_reconnect_and_keeps_both_clock_bases(self):
        from test_dag_work_revisits import example
        for enabled in (True, False):
            with self.subTest(enabled=enabled), TemporaryDirectory() as folder:
                graph = example()
                graph.update(version=1, execution={'active':'start','completed':{}})
                (Path(folder) / 'plan.json').write_text(json.dumps(graph))
                def connect():
                    planner = PlanningSubagent(instruction='Prepare parcels', model=None, effort=None,
                                               request=None, output=folder, capabilities='')
                    planner.work_revisits = True
                    planner.start_work_clock = enabled
                    self.addCleanup(planner.events.close)
                    return planner
                p = connect()
                feedback = Feedback('evidence')
                def observe(planner, name, args, rev, value):
                    reply = feedback.receive(name, args, camera(rev, value, 'PRIVATE_VALUE'))
                    planner.observe(name, args, reply)
                def action(planner, primitive, revision):
                    args = {'revision':revision, 'primitive':primitive,
                            'target':{'image_ref':f'{revision}-front', 'point':[.4,.5]}}
                    observe(planner, 'act', args, revision + 1, revision + 30)
                observe(p, 'initialize', {}, 0, 30)
                action(p, 'toggle_on', 0)
                self.assertTrue(p.update([], 'elsewhere', 'Other work')['ok'])
                action(p, 'toggle_on', 1)
                self.assertTrue(p.update([], 'start', 'Resume')['ok'])
                action(p, 'open', 2)
                p = connect()
                observe(p, 'initialize', {}, 3, 32)
                action(p, 'toggle_on', 3)
                result = p.update([{'id':'start','evidence':'Command processed'}], 'check', 'Inspect')
                row, = result['advisor_revisit_estimates']
                self.assertEqual(row['robot_s_since_start_report'], 0)
                self.assertEqual('public_start_work_requests' in row, enabled)
                if enabled:
                    commands = {r['primitive']: r for r in row['public_start_work_requests']}
                    self.assertEqual(set(commands), {'open','toggle_on'})
                    on = commands['toggle_on']
                    self.assertEqual((on['first']['robot_s'],on['last']['robot_s'],on['count']), (2.5,10,2))
                    self.assertEqual(commands['open']['first']['robot_s'], 7.5)
                    self.assertNotIn('PRIVATE_VALUE', json.dumps(row))
                    later = work_revisits.context(connect().plan, 23, 7)['advisor_revisit_estimates'][0]
                    self.assertEqual(later['robot_s_since_start_report'], 13)
                    self.assertEqual(later['public_start_work_requests'], row['public_start_work_requests'])
                self.assertEqual(start_work_clock.clock_field(p, 'act', {'revision':4}, {'ok':True}, 'start'), {})
