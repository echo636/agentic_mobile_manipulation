"""Derive two *new* PS12 frozen instances from the exact December pilot.

Only the private benchmark builder knows the geometry. The actor receives the
ordinary public task description. A generated scene still needs a fresh restore,
visual pickup check and reference run before acceptance.
"""
import argparse
import hashlib
import json
from pathlib import Path

PILOT = {
    'three_orders': 'db2762699f4a56fd839540ffc5768b30f97c8ac398ba92a0673ef9e413d36f4d',
    'dessert_service': '5e3e8a4dba5225ca235a13058222da5af305f2037b3d37e0be5fa65d47bacddd',
}


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def save(path, data):
    with path.open('x') as out:
        json.dump(data, out, ensure_ascii=False, indent=2)
        out.write('\n')


def stationary(link):
    link.update(lin_vel=[0.] * 3, ang_vel=[0.] * 3)


def anchor_support(spec, scene):
    # OmniGibson Scene.restore reuses existing bodies by name. A new body
    # is required for fixed_base to actually take effect on a base-scene prop.
    old = spec['roles']['table']
    new = 'service_coffee_table'
    objects = scene['objects_info']['init_info']
    states = scene['state']['registry']['object_registry']
    if new in objects or new in states or objects[old]['args']['category'] != 'coffee_table':
        raise ValueError('Unexpected serving surface')
    objects[new] = objects.pop(old)
    objects[new]['args'].update(name=new, fixed_base=True)
    states[new] = states.pop(old)
    stationary(states[new]['root_link'])
    spec['roles']['table'] = new


def shelve_sandwich(spec, scene):
    roles = spec['roles']
    states = scene['state']['registry']['object_registry']
    item = 'unused_sandwich'  # preserve all existing private process and evaluation bindings
    link = states[roles[item]]['root_link']
    board = states[roles['unused_board']]['root_link']
    # Pinned afwefw and ablfyd native collision bounds, relative to their
    # root links. Use the occupied shelf, leaving the board and oven intact.
    shelf_z = board['pos'][2] + 0.000000223 - 0.018940818 / 2
    sandwich_scale = scene['objects_info']['init_info'][roles[item]]['args']['scale'][2]
    z = shelf_z + sandwich_scale * (0.084839727 / 2 - 0.001956441)
    xy = [8.91, -1.78]
    link.update(pos=[*xy, z], ori=[0., 0., 0., 1.])
    stationary(link)
    states[roles[item]]['is_asleep'] = False
    row, = [r for r in spec['initial_layout'] if r['object'] == item]
    row.update(xy=xy, support_probe_height=.95, initial_relation='Inside')
    name = 'initial_sandwich_Inside'
    spec['evaluation']['predicates'][name] = dict(object=item, state='Inside', target='cabinet')
    spec['initial_assertions']['sandwich_in_cupboard'] = name
    # The rendered dishes are empty-looking native casserole models.
    requirement, = [r for r in spec['requirements'] if r['id'] == 'dishes_baked']
    text = requirement['text'].replace(
        'The round fish casserole and rectangular lasagna start frozen in the refrigerator.',
        'In the refrigerator, the round dish represents frozen fish casserole and the oblong dish represents frozen lasagna.'
    ).replace('The cupboard under the counter holds the sandwich.',
              'The tall kitchen cupboard holds the sandwich.')
    index = spec['public_context'].index(requirement['text'])
    spec['public_context'][index] = requirement['text'] = text


def build(source, output):
    for task, expected in PILOT.items():
        path = source / task / 'task.json'
        if digest(path) != expected:
            raise ValueError(f'Unexpected pilot spec for {task}')
        spec = json.loads(path.read_bytes())
        scene_file = path.parent / 'initial_scene.json'
        if digest(scene_file) != spec['frozen_instance']['sha256']:
            raise ValueError(f'Unexpected pilot scene for {task}')
        scene = json.loads(scene_file.read_bytes())
        anchor_support(spec, scene)
        if task == 'three_orders':
            shelve_sandwich(spec, scene)
        spec.update(instance_id=task + '_seed0_v2', benchmark_ready=False,
                    status='awaiting_physical_validation')
        dest = output / task
        dest.mkdir(parents=True, exist_ok=False)
        save(dest / scene_file.name, scene)
        spec['frozen_instance']['sha256'] = digest(dest / scene_file.name)
        save(dest / 'task.json', spec)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    build(args.source, args.output)
