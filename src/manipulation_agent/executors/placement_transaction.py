"""Optional whole-scene rollback of a failed placement after verified release."""
import copy
import os
import random

from ..observations.boundary import RELEASED_STAGES

ROLLBACK_CODES = frozenset({'postcondition_error', 'physics_instability', 'target_changed'})
BUDGET_ROLLBACK_CODES = frozenset({'local_adjustment_exhausted'})
BOOKKEEPING = ('_grasped_payload', '_grasped_registered_ids', '_pregrasp_orientations', '_carrier_registry')


def enabled():
    return os.environ.get('MAS_PLACE_TRANSACTIONAL', 'off') == 'on'


def should_roll_back(exc, *, released):
    if not released or not exc.changed:
        return False
    return (exc.code in ROLLBACK_CODES and exc.stage in RELEASED_STAGES
            or exc.code in BUDGET_ROLLBACK_CODES and exc.stage == 'local_work_budget')


def snapshot(backend):
    import numpy as np
    from .particle_payload import snapshot_particle_state
    from .placement import scene_object_identities
    sim = backend.og.sim
    return {'state': sim.dump_state(serialized=False),
            'identities': scene_object_identities(sim),
            'particles': snapshot_particle_state(sim),
            'rng': (random.getstate(), np.random.get_state(), backend.torch.random.get_rng_state()),
            'book': {k: copy.copy(getattr(backend, k)) for k in BOOKKEEPING if hasattr(backend, k)},
            'held': backend._get_held()}


def restore(backend, snap):
    """Returns (ok, reason). Refuses when transition rules created or removed scene objects (slicing etc.)."""
    import numpy as np
    from .particle_payload import restore_particle_state
    from .placement import scene_object_identities
    sim = backend.og.sim
    if snap['identities'] is None or scene_object_identities(sim) != snap['identities']:
        return False, 'scene_objects_changed'
    sim.load_state(snap['state'], serialized=False)
    restore_particle_state(snap['particles'])
    random.setstate(snap['rng'][0])
    np.random.set_state(snap['rng'][1])
    backend.torch.random.set_rng_state(snap['rng'][2])
    for k, v in snap['book'].items():
        setattr(backend, k, v)
    backend.frames_revision = -1
    if backend._get_held() is not snap['held']:
        return False, 'grasp_not_restored'
    return True, None
