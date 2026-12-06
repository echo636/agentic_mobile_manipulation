import base64
import hashlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np
from mcp import types
from PIL import Image

from manipulation_agent.agent import work_place_recall as places
from manipulation_agent.agent.approach_memory import matching_view


def photo(seed):
    cells = np.random.default_rng(seed).integers(0, 256, (18, 18, 3), dtype=np.uint8)
    frame = Image.fromarray(cells).resize((128,128), Image.Resampling.NEAREST)
    encoded = io.BytesIO()
    frame.save(encoded, 'PNG')
    raw = encoded.getvalue()
    return hashlib.sha256(raw).hexdigest(), types.ImageContent(type='image', mimeType='image/png',
        data=base64.b64encode(raw).decode())


def scene(revision, seeds):
    frames, parts = [], []
    for view, seed in zip(('front','back','left','right'),seeds):
        digest, part = photo(seed)
        frames.append({'view':view,'image_ref':f'{revision}-{view}','mime_type':'image/png','sha256':digest})
        parts.append(part)
    return {'revision':revision, 'images':frames},parts


class WorkApproach(unittest.TestCase):
    def exercise(self, mode='approach', *, gap=False, duplicate=False):
        temp=tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root=Path(temp.name)
        planner=SimpleNamespace(output=root,work_place_recall=mode,
            plan={'version':1,'nodes':[{'id':'before','work':'Stage the parcel.'},
                                       {'id':'return','work':'Return to the loading shelf.'}],
                  'execution':{'active':'before','completed':{}}})
        def apply(r,primitive,old,new,view):
            previous=scene(r,old)
            planner.observation,planner.images=scene(r+1,new)
            body={'observation':planner.observation,'ok':True,'effect':{'status':'request_processed','primitive':primitive},'evaluator':'PRIVATE_FIELD'}
            result=types.CallToolResult(content=[types.TextContent(type='text',text=json.dumps(body))])
            args={'revision':r,'primitive':primitive,'target':{'image_ref':f'{r}-{view}','point':[.23,.64]}}
            places.capture(planner,args,result,previous)
            return places.grasp_context(planner,args,result,mode)
        apply(0,'navigate_to',[1,2,3,4],[5,6,7,8],'right')
        r=2 if gap else 1
        apply(r,'place_on_top',[5,6,7,8],[9,10,11,12],'front')
        done={'before':{'evidence':'Parcel at the loading shelf.'}}
        places.bind_completion(planner,['before'],set(),done)
        planner.plan['execution']={'active':'return','completed':done}
        frames=[4,4,13,14] if duplicate else [15,16,4,17]
        result=apply(r+1,'navigate_to',[18,19,20,21],frames,'front')
        again=apply(r+2,'navigate_to',frames,frames,'left')
        self.assertEqual(again, [])
        return result, root
    def test_matching_other_camera_returns_only_historical_marks_once(self):
        result,root=self.exercise()
        note=json.loads(result[0].text)['earlier_approach']
        self.assertEqual(note['similar_current_view'],'3-left')
        self.assertEqual(note['work'],'before')
        self.assertNotIn('PRIVATE_FIELD',result[0].text)
        self.assertEqual(result[1].mimeType,'image/jpeg')
        self.assertTrue((root/'recalled_approaches.json').is_file())
    def test_intervening_action_or_ambiguous_current_view_does_not_trigger(self):
        self.assertEqual(self.exercise(gap=True)[0],[])
        self.assertEqual(self.exercise(duplicate=True)[0],[])
    def test_ordinary_photo_mode_does_not_add_navigation_storage(self):
        result,root=self.exercise('photo')
        self.assertEqual(result,[])
        self.assertFalse((root/'prior_approach.json').exists())
