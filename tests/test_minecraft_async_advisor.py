"""Exercise the same external planner package selected by the episode launcher."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]


def exercise():
    sys.path.insert(0, str(ROOT/'scripts/minecraft'))
    import async_advisor as module

    class AdviceTests(unittest.TestCase):
        def setUp(self):
            temp = tempfile.TemporaryDirectory()
            self.addCleanup(temp.cleanup)
            cfg = dict(instruction='stock the chest',model='test',effort='low',provider='test',
                       gateway=None,output=temp.name)
            self.actor = module.BackgroundAdvice(cfg, 'player inputs')
            self.addCleanup(self.actor.close)
            self.actor.live.observation = {'revision':1}
            self.proc = Mock(pid=12345)
            self.proc.poll.return_value = None
            launcher = patch.object(module.subprocess,'Popen',return_value=self.proc)
            self.launch = launcher.start()
            self.addCleanup(launcher.stop)
            self.ticket = self.actor.start(progress='exploring', intent='Request a dispatch workflow while locating stock.')

        def ready(self):
            graph=dict(nodes=[dict(id='get',work='get stone',after=[]),
                              dict(id='put',work='deposit it',after=['get'])], next=['get'], memory=[])
            folder = self.actor.live.output/'jobs'/self.ticket['id']
            (folder/'result.json').write_text(json.dumps({'ok':True, **graph}))
            self.proc.returncode = self.proc.poll.return_value = 0

        def test_snapshot_duplicate_delivery_and_reconciliation(self):
            ticket = self.actor.start('repeat')
            self.assertEqual(ticket['id'],self.ticket['id'])
            self.launch.assert_called_once()
            self.actor.live.observation = {'revision':3}
            self.ready()
            reply = module.types.CallToolResult(content=[module.block({'ok':True})])
            result = self.actor.receipt('list_skills',{},reply)
            self.assertIsNone(self.actor.live.plan)
            offer = json.loads(result.content[-1].text)['background_advice']
            self.assertEqual((offer['source_revision'],offer['current_revision']),(1,3))
            self.assertEqual(self.actor.receipt('list_skills',{},reply), reply)
            args=dict(advice_id=ticket['id'], active='put',completed=[],progress='stone in inventory')
            self.assertFalse(self.actor.update(reviewed_revision=1,**args)['ok'])
            self.assertFalse(self.actor.update(reviewed_revision=3,**args)['ok'])
            self.assertIsNone(self.actor.live.plan)
            args['completed']=[dict(id='get',evidence='stone visible in inventory')]
            self.assertTrue(self.actor.update(reviewed_revision=3,intent='Select delivery after visual verification.',**args)['ok'])
            self.assertEqual([n['id'] for n in self.actor.live.plan['nodes']],['put'])
            self.assertIsNone(self.actor.proposal)
            self.assertFalse(self.actor.update(reviewed_revision=3,**args)['ok'])

        def test_explicit_poll_delivers_ready_advice_once(self):
            self.ready()
            first = self.actor.start('check current advice')
            self.assertEqual(first['status'], 'ready')
            self.assertEqual(first['id'], self.ticket['id'])
            reply = module.types.CallToolResult(content=[module.block({'ok': True})])
            self.assertEqual(self.actor.receipt('list_skills', {}, reply), reply)
            self.launch.assert_called_once()

        def test_replan_preserves_intervening_edits_and_completions(self):
            self.ready()
            self.assertTrue(self.actor.update(advice_id=self.ticket['id'],reviewed_revision=1,
                                    active='get',completed=[],progress='start')['ok'])
            self.proc.poll.return_value = None
            self.ticket = self.actor.start('reconsider')
            self.assertTrue(self.actor.update(active=None,completed=[],progress='investigate route')['ok'])
            self.assertTrue(self.actor.allows_action())
            self.actor.live.observation = {'revision':2}
            self.assertTrue(self.actor.update(active='put',completed=[dict(id='get',evidence='observed')],
                progress='ready to deposit',changes=dict(remove=[],upsert=[dict(id='put',work='revised destination',after=[])]))['ok'])
            self.ready()  # Old snapshot still proposes getting stone.
            result=self.actor.update(advice_id=self.ticket['id'],reviewed_revision=2,active='put',
                                     completed=[],progress='keep revised route')
            self.assertTrue(result['ok'])
            self.assertEqual(result['remaining'],[dict(id='put',work='revised destination',after=[])])
            self.assertIn('get',self.actor.live.plan['execution']['completed'])

        def test_failed_job_can_retry_and_closing_cancels_pending_work(self):
            self.proc.returncode = self.proc.poll.return_value = 1
            self.actor.poll()
            self.assertEqual(self.actor.message()['status'],'failed')
            self.assertIsNone(self.actor.live.plan)
            self.proc.poll.return_value = None
            retry=self.actor.start('retry from frame')
            self.assertNotEqual(self.ticket['id'],retry['id'])
            self.actor.close()
            self.proc.kill.assert_called_once()
            self.proc.wait.assert_called_once()
            self.assertFalse(self.actor.start('closed')['ok'])

    result=unittest.TextTestRunner().run(unittest.defaultTestLoader.loadTestsFromTestCase(AdviceTests))
    return not result.wasSuccessful()


class ExternalAdvisor(unittest.TestCase):
    @unittest.skipUnless(os.environ.get('MC_ADVISOR_RELEASE'),'Set MC_ADVISOR_RELEASE to the paired advisor release')
    def test_background_lifecycle(self):
        env={**os.environ,'PYTHONPATH':str(Path(os.environ['MC_ADVISOR_RELEASE'])/'src')}
        subprocess.run([sys.executable,'-B',__file__,'--exercise'],env=env,check=True)


if __name__=='__main__':
    if '--exercise' in sys.argv:
        raise SystemExit(exercise())
    unittest.main()
