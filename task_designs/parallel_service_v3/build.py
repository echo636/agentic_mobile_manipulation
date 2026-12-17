"""Fill the matched baking dishes in three-orders v2 or two-room meals r5.

Pass the directory containing task.json and initial_scene.json as --parent.
The pinned task selects the output revision. Always build into a new directory.
"""
import argparse
import hashlib
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'src'))
from manipulation_agent.executors.food_mesh import configure_dish, verified_food_asset

# Both parents use the same native dishes at the same scales. Pin the whole
# specification (including the scene digest) before reusing the local offsets.
VARIANTS = {
    'c012a128a8fae3cf93e943e1b1bf8482847d5a63624d62cb6a06771f9dc51e6f': (
        'three_orders_seed0_v3', None,
    ),
    '54528a5eb4e3aefd4664c0a7ce537bdc39bd86e49df172055fcfc29de6dfb0d3': (
        'thaw_then_bake_two_rooms_seed0_r6',
        'r6 (2026-12-16): r5 with the fish and lasagna visuals from three_orders_seed0_v3. '
        'The public instruction, physics, timing and goals are unchanged.',
    ),
}
# Dish-local metres before the existing outer scale. The portions rest on the
# measured inner floor, extend near the rim and leave the handles exposed.
PORTIONS = {
    'fish': dict(category='salmon', model='glrmfn', scale=[1.35, 2.0, 4.0], offset=[0., 0., -.0036],
                 usd_sha256='e02d6c42b4803dc797ff4b34e7eeb9e49ae1d4a17dc88bd9adfd42039b1f091f',
                 material_sha256='c6fa38c313d0a87049db19ae41158a0fe8b9362c415694b186deea0e8fe80a68'),
    'lasagna': dict(category='lasagna', model='eovigz', scale=[2.35, 3.4, 2.1], offset=[0., 0., .0023],
                    usd_sha256='86fc91a3702cc568cd1c829e85c478ccab2e28eb972a9b90333d70f8374e6aab',
                    material_sha256='efbb8a342f92a6c5b04a70765f53f916d6f26b8b5546ce4d3ee310b4d391b4ad'),
}


def build(parent, output, assets):
    if output.exists():
        raise FileExistsError(output)
    raw = (parent / 'task.json').read_bytes()
    variant = VARIANTS.get(hashlib.sha256(raw).hexdigest())
    if variant is None:
        raise ValueError('Unexpected parent task specification')
    instance_id, version_note = variant
    spec = json.loads(raw)
    raw = (parent / spec['frozen_instance']['path']).read_bytes()
    if hashlib.sha256(raw).hexdigest() != spec['frozen_instance']['sha256']:
        raise ValueError('Unexpected parent scene')
    scene = json.loads(raw)
    for role, portion in PORTIONS.items():
        verified_food_asset(assets, portion)
        name = spec['roles'][role]
        native, = [row for row in spec['native_assets'] if row['name'] == name]
        native['visual_contents'] = portion
        configure_dish(scene['objects_info']['init_info'][name], portion)
    spec['instance_id'] = instance_id
    if version_note:
        spec['input_version_note'] = version_note
    spec['status'] = 'awaiting_physical_validation'
    spec['benchmark_ready'] = False
    # Retain the parent's public instruction for a matched visual comparison.
    output.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=output.parent) as temp:
        staging = Path(temp) / 'input'
        staging.mkdir()
        data = (json.dumps(scene, ensure_ascii=False, indent=2) + '\n').encode()
        (staging / 'initial_scene.json').write_bytes(data)
        spec['frozen_instance']['sha256'] = hashlib.sha256(data).hexdigest()
        (staging / 'task.json').write_text(json.dumps(spec, ensure_ascii=False, indent=2) + '\n')
        staging.rename(output)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    for arg in ('parent', 'output', 'assets'):
        parser.add_argument('--' + arg, type=Path, required=True)
    args = parser.parse_args()
    build(args.parent, args.output, args.assets)
