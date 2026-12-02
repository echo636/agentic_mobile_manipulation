"""Retain one bounded sequence of robot RGB transitions independently of object history."""
import base64
import numpy as np
from .action_evidence import load_rgb, valid_point
from .panorama_landmarks import descriptor, matching_score
from .visual_directed_transition import directed_repeat


def extract(frames):
    return descriptor({f['view']:load_rgb(f) for f in frames})


def pack(features):
    coords,data=features
    return [base64.b64encode(coords.astype('<f4').tobytes()).decode('ascii'),
            base64.b64encode(data.tobytes()).decode('ascii')]


def unpack(encoded):
    return (np.frombuffer(base64.b64decode(encoded[0]),dtype='<f4').reshape(-1,3),
            np.frombuffer(base64.b64decode(encoded[1]),dtype=np.uint8).reshape(-1,32))


class ObservedRoute:
    def __init__(self, saved=None):
        self.state=saved or {}

    def reset(self):
        self.state={}

    def update(self,args,before,after,revision):
        target=args.get('target') or {}
        ref=target.get('image_ref')
        if args.get('primitive')!='navigate_to' or ref not in before or not valid_point(target.get('point')):
            self.reset()
            return None
        if self.state.get('revision')!=revision:
            self.reset()
        self.state['revision']=revision+1
        if self.state.get('reported'):
            return None
        saved=self.state.get('records',[])
        # The previous step's arrival is the next departure on this continuous camera timeline.
        before_key=saved[-1]['after'] if saved else pack(extract(before.values()))
        after_features=extract(after)
        history=[{**r,'before':unpack(r['before']),'after':unpack(r['after'])} for r in saved]
        match=directed_repeat(history,unpack(before_key),after_features,matching_score)
        if match:
            self.state={'revision':revision+1,'reported':True}
            return dict(source='robot_rgb_and_prior_navigation_requests',
                        observation='Multiple camera views at both the start and the end of this move resemble those of an earlier move in the same direction.',
                        earlier_selected_image=match['selected'],earlier_selected_point=match['point'],
                        earlier_returned_images=match['arrived'])
        record=dict(before=before_key,after=pack(after_features),selected=ref,
                    point=list(target['point']),arrived=[f['image_ref'] for f in after])
        self.state['records']=[*saved,record][-12:]
        return None
