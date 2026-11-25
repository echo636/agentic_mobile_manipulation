from types import SimpleNamespace

import pytest
import torch

from manipulation_agent.contracts import SkillError
from manipulation_agent.executors.navigation.movable_obstacles import map_with_movable_objects
from manipulation_agent.executors.navigation.travel_posture import TravelPosture


def test_live_clutter_map_moves_with_items_and_excludes_the_held_load():
    class Item:
        fixed_base = visual_only = False

        def __init__(self, name, x, y, z):
            self.name = name
            lo = torch.tensor([x, y, z])
            self.aabb = lo, lo + .3

    blanket = Item('cloth', 2., 3., .02)
    load = Item('load', 5., 4., .5)
    shelf_item = Item('high', 6., 1., 2.)
    robot = Item('robot', 0., 0., 0.)
    robot.reset_joint_pos_aabb_extent = torch.tensor([.5, .5, 1.5])
    robot._ag_obj_in_hand, robot._ag_release_counter = {'left': load}, {'left': None}
    floor = torch.full((8, 8), 255, dtype=torch.uint8)
    trav = SimpleNamespace(floor_map=[floor], floor_heights=[0.], waypoint_interval=4,
                           world_to_map=lambda xy: xy.flip((0,)).int())
    scene = SimpleNamespace(trav_map=trav, objects=[robot, blanket, load, shelf_item])
    backend = SimpleNamespace(robot=robot, env=SimpleNamespace(scene=scene), astra_control_scope='whole-body',
                              _contents_for=lambda obj: [])
    snapshot, names = map_with_movable_objects(backend, 0)
    assert names == ['cloth']
    assert not snapshot.floor_map[0][3, 2] and snapshot.floor_map[0][4, 5]
    assert snapshot.waypoint_interval == 1 and trav.waypoint_interval == 4
    blanket.aabb = tuple(p + torch.tensor([1., 0., 0.]) for p in blanket.aabb)
    robot._ag_release_counter['left'] = 1
    current, names = map_with_movable_objects(backend, 0)
    assert names == ['cloth', 'load']
    assert current.floor_map[0][3, 2] and not current.floor_map[0][3, 3]
    assert not current.floor_map[0][4, 5] and torch.all(floor == 255)


def test_base_stability_uses_world_up_and_keeps_pure_yaw_valid(tmp_path):
    posture = TravelPosture.__new__(TravelPosture)
    posture.backend = SimpleNamespace(steps=9, output=tmp_path)
    posture.loads = {}
    posture.initial_contacts = {}
    posture._movable_contacts = lambda: set()
    posture.robot = SimpleNamespace(get_position_orientation=lambda: (None, [0., 0., 1., 0.]))
    posture.check_transport()
    posture.robot.get_position_orientation = lambda: (None, [.3, 0., 0., .954])
    with pytest.raises(SkillError) as error:
        posture.check_transport()
    assert error.value.code == 'navigation_unstable'


def test_drive_can_separate_from_an_existing_contact_but_stops_at_recontact(tmp_path):
    class Obstacle:
        name = 'box'

        def get_position_orientation(self):
            return torch.zeros(3), None

    obj = Obstacle()
    posture = TravelPosture.__new__(TravelPosture)
    posture.backend = SimpleNamespace(steps=4, output=tmp_path)
    posture.robot = SimpleNamespace(get_position_orientation=lambda: (None, [0., 0., 0., 1.]))
    posture.loads = {}
    posture.initial_contacts = {obj: torch.zeros(3)}
    touches = {obj}
    posture._movable_contacts = lambda: touches
    posture.check_transport()
    touches.clear()
    posture.check_transport()
    touches.add(obj)
    with pytest.raises(SkillError) as error:
        posture.check_transport()
    assert error.value.code == 'navigation_obstructed'
