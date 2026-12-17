"""CPU checks for the scene loader's optional filled dishes."""
import hashlib
import json

import pytest

from manipulation_agent.batch.asset_preflight import scene_models
from manipulation_agent.executors.food_mesh import configure_dish, verified_food_asset
from task_designs.parallel_service_v3 import build as dishes


@pytest.fixture
def portion(tmp_path):
    base = tmp_path / 'objects' / 'pasta' / 'sample'
    (base / 'usd').mkdir(parents=True)
    (base / 'material').mkdir()
    (base / 'usd' / 'sample.encrypted.usd').write_bytes(b'geometry')
    (base / 'material' / 'diffuse.png').write_bytes(b'texture')
    return dict(category='pasta', model='sample', offset=[0, 0, -0.1], scale=[1, 2, 1],
                usd_sha256=hashlib.sha256(b'geometry').hexdigest(),
                material_sha256=hashlib.sha256(b'diffuse.png\0' + hashlib.sha256(b'texture').digest()).hexdigest())


def test_contents_are_part_of_the_native_dish(tmp_path, portion):
    entry = dict(class_name='DatasetObject', args=dict(category='dish', model='bowl',
                                                      name='lunch', load_config=dict(existing=True)))
    objects = {'lunch': entry, 'robot': dict(class_name='Robot')}
    scene = dict(objects_info=dict(init_info=objects))
    assert scene_models(scene, tmp_path) == {('dish', 'bowl')}
    configure_dish(entry, portion)
    assert entry['class_name'] == 'DishWithContents'
    assert entry['args']['name'] == 'lunch'
    assert entry['args']['load_config'] == dict(existing=True, visual_contents=portion)
    assert set(objects) == {'lunch', 'robot'}
    assert scene_models(scene, tmp_path) == {('dish', 'bowl'), ('pasta', 'sample')}
    with pytest.raises(ValueError):
        configure_dish(entry, portion)


@pytest.mark.parametrize('change', ['mesh', 'texture', 'missing_texture'])
def test_preflight_rejects_modified_assets(tmp_path, portion, change):
    entry = dict(class_name='DatasetObject', args=dict(category='dish', model='bowl'))
    configure_dish(entry, portion)
    asset = verified_food_asset(tmp_path, portion)
    texture = asset.parent.parent / 'material' / 'diffuse.png'
    if change == 'missing_texture':
        texture.unlink()
    else:
        (asset if change == 'mesh' else texture).write_bytes(b'replaced')
    with pytest.raises(ValueError, match='pinned asset'):
        scene_models(dict(objects_info=dict(init_info={'bowl': entry})), tmp_path)


@pytest.mark.parametrize('change', [
    dict(category='../pasta'), dict(model='../../sample'), dict(scale=[1, 0, 1]),
    dict(scale=[1, 1]), dict(offset=[0, float('nan'), 0]), dict(offset=[True, 0, 1]),
])
def test_invalid_portion_is_rejected_before_reading_assets(tmp_path, portion, change):
    with pytest.raises(ValueError):
        verified_food_asset(tmp_path, {**portion, **change})


@pytest.mark.parametrize('revision', ['three_orders_seed0_v3', 'thaw_then_bake_two_rooms_seed0_r6'])
def test_visible_food_variants_keep_scene_and_recipe_in_sync(tmp_path, monkeypatch, revision):
    # Use small stand-ins for the pinned parent and the externally stored USDs.
    parent, output = tmp_path / 'parent', tmp_path / 'output'
    parent.mkdir()
    roles = {'fish': 'round', 'lasagna': 'rectangular'}
    objects = {name: dict(class_name='DatasetObject', args=dict(name=name))
               for name in ('rectangular', 'round', 'other')}
    scene = dict(objects_info=dict(init_info=objects), state={'round': [1, 2, 3]})
    scene_path = parent / 'initial_scene.json'
    scene_path.write_text(json.dumps(scene))
    spec = dict(roles=roles, native_assets=[dict(name=n) for n in objects],
                public_instruction='Serve both dishes.', timed_processes=[{'seconds': 240}],
                frozen_instance=dict(path=scene_path.name, sha256=hashlib.sha256(scene_path.read_bytes()).hexdigest()))
    task_path = parent / 'task.json'
    task_path.write_text(json.dumps(spec))
    variant, = [v for v in dishes.VARIANTS.values() if v[0] == revision]
    monkeypatch.setitem(dishes.VARIANTS, hashlib.sha256(task_path.read_bytes()).hexdigest(), variant)
    monkeypatch.setattr(dishes, 'verified_food_asset', lambda assets, portion: None)
    dishes.build(parent, output, tmp_path)
    updated = json.loads((output / 'task.json').read_bytes())
    raw = (output / scene_path.name).read_bytes()
    assert updated['instance_id'] == revision
    assert updated['frozen_instance']['sha256'] == hashlib.sha256(raw).hexdigest()
    assert updated['public_instruction'] == spec['public_instruction']
    assert updated['timed_processes'] == spec['timed_processes']
    assets = {row['name']: row for row in updated['native_assets']}
    for role, model in [('fish', 'glrmfn'), ('lasagna', 'eovigz')]:
        name = roles[role]
        portion = assets[name]['visual_contents']
        assert portion['model'] == model
        configure_dish(objects[name], portion)
    assert json.loads(raw) == scene
    assert assets['other'] == {'name': 'other'}
    with pytest.raises(FileExistsError):
        dishes.build(parent, output, tmp_path)
    scene_path.write_text('{}')
    with pytest.raises(ValueError, match='parent scene'):
        dishes.build(parent, tmp_path / 'invalid', tmp_path)
