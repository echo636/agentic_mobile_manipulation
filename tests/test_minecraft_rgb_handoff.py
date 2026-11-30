"""Exercise the parent/motor handoff with a motor that reports success without moving."""
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts/minecraft"))
import rgb_policy


class HandoffTest(unittest.TestCase):
    def test_selection_and_motor_report_have_independent_evidence(self):
        observations = []

        class ScriptedSession:
            def __init__(self, root, name, model, instructions, schema):
                self.root = root / name
                self.model = model
                self.thread = name

            def decide(self, obs, img):
                observations.append((self.thread, obs))
                choice = (
                    {"kind": "act", "point": [.25, .4], "instruction": "Move to this tile"},
                    {"kind": "done", "receipt": "Reached the tile."},
                    {"kind": "finish", "reason": "Close the test"},
                )[obs["revision"]]
                return {"revision": obs["revision"], "image_ref": obs["image_ref"], "command": choice}

        # Emulate the three public frames. Nothing moves when a pixel is merely selected.
        game = """
import json, sys
for revision, feedback in enumerate(('Ready.', 'target completed', 'end_skill completed')):
    obs = dict(revision=revision, image_ref=str(revision), walked=4., feedback=feedback)
    print(json.dumps(dict(observation=obs, jpeg='')), flush=True)
    action = json.loads(sys.stdin.readline())
    assert action['kind'] == ('target', 'end_skill', 'finish')[revision]
print(json.dumps({'validation': {'status': 'passed'}}), flush=True)
"""
        with tempfile.TemporaryDirectory() as tmp, patch.object(rgb_policy, "Session", ScriptedSession), patch.dict("os.environ"):
            rgb_policy.run(Path(tmp) / "episode", [sys.executable, "-c", game], "optional")
        self.assertEqual([s for s, _ in observations], ["brain", "motor-001", "brain"])
        self.assertIn("local operation begins", observations[1][1]["feedback"])
        receipt = observations[-1][1]["last_receipt"]
        self.assertEqual(receipt["receipt"], "Reached the tile.")
        self.assertEqual(receipt["execution"], {"controls_sent": {}, "walked_blocks": 0., "image_ref": "1"})
