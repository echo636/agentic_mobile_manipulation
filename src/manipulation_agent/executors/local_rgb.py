"""OmniGibson adapter for local manipulation; GT stays executor-private."""
import json
import logging
import math
from ..contracts import SkillError
from ..records import now
from .local_manipulation import LocalOperation
from types import SimpleNamespace
from .visual_target import LockedTarget


class LocalRGBManipulation:
    def _local_pose(self):
        from .visual_target import rotate
        pos,quat=self.robot.get_position_orientation()
        forward=rotate((1.,0.,0.),quat)
        return float(pos[0]),float(pos[1]),math.atan2(forward[1],forward[0])

    def _local_record(self, **data):
        if getattr(self, '_local_trace_unavailable', False):return
        try:
            with (self.output/'local_manipulation.jsonl').open('a') as stream:
                stream.write(json.dumps({'at':now(),'parent_request_id':getattr(self,'_active_request_id',None),
                                        'env_step':self.steps,'audience':'executor_private',**data})+'\n')
        except OSError as exc:
            # Optional tracing must not abort an action after physical motion.
            # Preserve the failure in the process log; core run records stay strict.
            self._local_trace_unavailable = True
            logging.getLogger(__name__).warning('Local manipulation trace disabled at %s: %s', self.output, exc)

    def _resolve_local_target(self,binding):
        obj,point=binding.resolve(self.env.scene.objects)
        base=self.robot.get_position_orientation()[0]
        return obj,self.torch.tensor(point,dtype=base.dtype,device=base.device)

    def _local_ready(self,primitive,obj,point,operation):
        near=math.dist(self._local_pose()[:2],point[:2])<=operation.reach_m
        # rc5 MAS_LOCAL_OPENING_STANCE (opening_stance.py): decided once, before the first approach; the check after
        # the approach is reach only, so a missing front cell never turns into out_of_reach.
        if getattr(operation,'opening_front_checked',False):
            return near
        operation.opening_front_checked=True
        note=self._local_opening_front(primitive,obj,point)
        if note is not None:
            operation.opening_front_note=note
            self._local_record(phase='opening_front_check',primitive=primitive,opening_front=note)
            if note.get('reposition'):
                return False
        return near

    def _local_opening_front(self,primitive,obj,point):
        """Private note, or None when not applicable. reposition=True when the robot is not in front of the opening."""
        from . import opening_stance as OS
        if not OS.local_enabled() or primitive not in OS.LOCAL_PRIMITIVES:
            return None
        try:
            info=OS.opening_info(self,obj,point,inside_only=True)
        except Exception as exc:
            return {'status':'error','error':f'{type(exc).__name__}: {exc}'[:200]}
        if not info.get('normal'):
            return None
        x,y,_=self._local_pose()
        ok,along,lat=OS.in_front((x,y),info['face_center'],info['normal'])
        return {'body':info.get('body'),'normal':info['normal'],'face_center':info['face_center'],
                'along_m':round(along,3),'lateral_m':round(lat,3),'in_front':ok,'reposition':not ok}

    def _local_reposition(self,primitive,obj,point,operation):
        anchor=SimpleNamespace(get_position_orientation=lambda:(point,None))
        from . import opening_stance as OS
        if OS.local_enabled() and primitive in OS.LOCAL_PRIMITIVES:
            anchor.selected_object=obj
            anchor.local_opening_stance=True
            # rc5c2: already within reach -> move only to a real front cell; no front cell (e.g. the keep-out area of
            # an open drop-down door) -> stay put instead of falling back to the rc1 rule (T3 kiln, rc5c1 reference).
            anchor.front_only=math.dist(self._local_pose()[:2],point[:2])<=operation.reach_m
        return self._navigate(anchor,operation.step_limit-(self.steps-operation.start_steps),
                              for_manipulation=True)

    def _execute_local_manipulation(self,primitive,obj,point,grounding,max_steps,options):
        binding=LockedTarget.bind(obj,point,grounding)
        operation=LocalOperation(self,primitive,binding,max_steps,options)
        self._local_operation=operation
        try:return operation.run()
        finally:self._local_operation=None
