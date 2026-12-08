"""Strict allowlist: fail closed if an observer accidentally includes simulator truth."""
import copy
from ..contracts import SkillError

OBS_KEYS = {"images", "observation_mode"}
IMAGE_KEYS = {"image_ref", "view", "width", "height", "mime_type", "sha256"}
CAPTURE_KEYS = {'capture_id','captured_at','sim_step','sim_time_seconds'}
# Simulator clocks never reach the model (v10, benchmark side): host wall-clock values (how long the simulator took,
# when a frame was rendered) depend on machine load, and simulator physics time/step counters are not something a
# real robot has. The robot's own clock is reported separately as `robot_time`. These fields stay in private records.
WALL_CLOCK_KEYS = frozenset({'tool_seconds', 'captured_at', 'action_seconds_since_plan',
                             'sim_time_seconds', 'observed_simulation_seconds', 'sim_step'})


def without_wall_clock(value):
    """Copy of a model-bound payload with simulator clock fields (WALL_CLOCK_KEYS) removed at any depth."""
    if isinstance(value, dict):
        return {k: without_wall_clock(v) for k, v in value.items() if k not in WALL_CLOCK_KEYS}
    if isinstance(value, list):
        return [without_wall_clock(v) for v in value]
    return value

def public_observation(value: dict, revision: int) -> dict:
    if set(value) not in (OBS_KEYS, OBS_KEYS | {'capture'}) or value["observation_mode"] != "rgb_only":
        raise RuntimeError("RGB observation boundary violation")
    if not value["images"]:
        raise RuntimeError("RGB observer returned no image")
    for image in value["images"]:
        if set(image) != IMAGE_KEYS:
            raise RuntimeError("RGB image metadata boundary violation")
    if 'capture' in value:
        capture = value['capture']
        if set(capture) != CAPTURE_KEYS or {i['view'] for i in value['images']} != {'front','back','left','right'} or len(value['images']) != 4:
            raise RuntimeError('Four-camera capture boundary violation')
    return {**copy.deepcopy(value), "revision":revision}

ERROR_MESSAGES = {
    # timed_processes v5 (benchmark side): a declared appliance capacity; what a person sees at a full appliance
    'appliance_full':'There is no room inside for this item: the appliance already holds as much as it can take. The item is still in your hand; take something out first or put this item somewhere else.',
    'articulation_endpoint_unresolved':'The executor could not find a checked, stable open position for the selected object\'s door or lid.',
    'look_rotation_blocked':'The requested turn has no checked clearance for the robot and carried item. Use the current four views; choose a different general approach if needed instead of repeating this turn.',
    'needs_macro_navigation':'The selected target is outside local adjustment range. Use navigate_to for a closer general approach, then select the target in the returned RGB.',
    'local_adjustment_blocked':'The selected target could not be operated on after the approach. Inspect the returned RGB and choose a different general approach or report blocked; do not repeat the same operation or make tiny navigation corrections.',
    'executor_wall_guard':'The action did not finish and its result could not be confirmed. Inspect the returned RGB before choosing the next action.',
    'local_adjustment_exhausted':'The executor reached its approach planning or operation work budget. Inspect the current RGB before choosing a different general approach; do not blindly repeat the same action.',
    "stale_image_ref":"Select a point in the latest returned image.",
    "no_surface_at_point":"The selected pixel could not be grounded to a surface. Inspect RGB and choose another point.",
    "invalid_visual_target":"The selected surface cannot be used for this action. Inspect RGB and select a different visible point.",
    "robot_surface_selected":"The selected pixel is on the robot's own body or arm. Select a visible surface of the intended object in the returned RGB.",
    "target_changed":"The selected object changed during this action and its result could not be verified. Inspect the updated RGB before selecting the next target.",
    "navigation_unreachable":"The motor executor could not reach the selected visual point. Choose a visible alternative.",
    "navigation_search_exhausted":"The navigation search reached its per-action work limit. This does not prove the target is unreachable. Inspect the returned RGB and choose another visible approach.",
    "navigation_invalid_start":"The executor cannot safely navigate from its current base position. Changing the target point will not repair this; stop repeating navigation and report blocked if the limitation persists.",
    "navigation_stalled":"The navigation executor made no progress. Inspect the fresh RGB before trying one alternative; do not repeat the same request.",
    "navigation_path_blocked":"The selected navigation endpoint became blocked or unobserved. Inspect fresh RGB and choose a different visible approach.",
    "navigation_unobserved_route":"No observed free route reaches this point. Inspect fresh RGB and choose a different visible approach.",
    "out_of_reach":"The executor could not reach the selected surface from its attempted stance. Choose a different visible approach with navigate_to, then reselect the target in the returned RGB.",
    "hand_occupied":"The executor cannot perform this action while carrying an object.",
    "empty_hand":"The executor cannot place, attach or release without a held object.",
    "container_closed":"A container involved in this action is closed. Open it before accessing or transferring its contents.",
    "fixed_object":("The selected point is on a fixed object (such as furniture, a counter, a wall, the floor or "
                    "the body of a large fixture), which this executor cannot pick up. If you meant a smaller item, the point was "
                    "not on that item's own body: select a point on the item itself in the latest RGB."),
    "particle_target":"The selected point is on loose particles, which cannot be grasped directly. Select a visible container or a suitable tool instead.",
    "pre_condition_error":"The executor rejected this operation. Reinspect the selected object and action using RGB.",
    "cutting_tool_required":"The held object cannot cut. Grasp a suitable cutting tool before cutting.",
    "cut_target_unsupported":"The selected target cannot be sliced or diced. Use the returned RGB to select the intended unprocessed workpiece.",
    "no_removable_material":"The held tool found no material it can remove from the selected surface. The surface may already be clean, or the tool conditions may not match. Inspect RGB before repeating the operation.",
    "sampling_error":"The executor could not find a valid placement; inspect the new RGB before recovery.",
    "placement_surface_unavailable":"No upward receiving surface was found near the selected point. Select a clear, visible top surface in the returned RGB.",
    "post_condition_error":"The executor could not verify its operation after settling; inspect the new RGB.",
    "physics_instability":"The simulator reported an unstable physical state; do not repeat this action blindly.",
    "postcondition_error":"The requested effect did not remain valid after physics settling. Inspect the new RGB. For placement or closing, check for obstructing contents and try a different placement before retrying; repeating the same command may repeat the failure.",
    "execution_error":"Execution failed or partially completed; inspect the new RGB.",
    "action_timeout":"The executor exhausted this action's time or step budget.",
    "episode_timeout":"The episode wall-clock deadline has expired; no further action can start.",
    "episode_cancelled":"Episode closure was requested; the active action stopped before final scoring.",
    "sampling_budget_exhausted":"The executor exhausted its placement sampling budget.",
    "unsupported_relation":"The selected objects do not support the requested operation.",
    "same_placement_object":"The selected placement reference is the object already being carried. Select a different destination or reference object in the current RGB.",
    "same_transfer_vessel":"The material source and receiving vessel are the same object. A transfer requires two different vessels.",
    "invalid_transfer_destination":"The selected receiving object has no supported volume for loose material. Select the receiving vessel itself.",
    "material_dispenser_off":"The material dispenser is switched off. Enable it with toggle_on before dispensing.",
    "material_source_empty":"No transferable contents or ready dispenser were found. Pour moves loose objects and material; scoop moves material. Check the selected source and its contents.",
    # Minecraft domain (executors/minecraft): fixed texts; each names the next useful call.
    "mc_no_block_at_point":"No block was found at the selected point within about 20 blocks (sky, distant terrain, or a creature). Select a visible block face closer to you in the latest views.",
    "mc_out_of_reach":"The selected block is outside reach (about 4 blocks). Use navigate_to on it first, then repeat this action on the returned views.",
    "mc_no_route":"No walkable route to the selected point was found nearby (within about 24 blocks, steps of one block up and at most three down). Select a different visible point, or clear the way first.",
    "mc_navigation_invalid_start":"The player is not standing on solid ground (for example swimming or falling), so no walk could be planned. Wait briefly or select a nearby floor point.",
    "mc_not_broken":"Attack was held for 30 seconds of game time but the block did not break. A different tool in the selected hotbar slot may be needed, or the block cannot be broken.",
    "mc_empty_hand":"The selected hotbar slot is empty. Use select on a hotbar slot that holds the item first (or select with target=null and item to bring it from the inventory).",
    "mc_not_placed":"Nothing was placed: the selected item cannot be placed there or the space is occupied. Inspect the returned views and the hotbar.",
    "mc_not_hotbar":"select needs a point on one of the nine hotbar slots at the bottom of a view.",
    "mc_unsupported_primitive":"This primitive is not available in this world. Use one listed in the act tool.",
    "mc_item_not_used":"item and count are used only by craft, put, put_fuel and take (item also by select with target=null). Set them to null for this primitive.",
    "mc_item_required":"craft, put and put_fuel need item: the item's English name in lowercase with underscores, for example oak_planks.",
    "mc_select_arguments":"select takes either a point on a hotbar slot with item=null, or target=null with item set to the item to bring into the hotbar.",
    "mc_unknown_item":"No game item has that name. Use the item's English name in lowercase with underscores, for example oak_planks or crafting_table.",
    "mc_no_recipe":"That item has no crafting recipe; it is obtained another way (for example mining, smelting in a furnace, or from creatures).",
    "mc_needs_crafting_table":"This item's recipe needs the 3x3 grid of a crafting table. navigate_to a crafting table, then craft with target set to a point on it.",
    "mc_not_crafting_table":"The selected block is not a crafting table. Select a point on a crafting table, or use target=null to craft in the inventory's 2x2 grid.",
    "mc_missing_ingredients":"Nothing was crafted: the inventory lacks ingredients for this item's recipe. Use act inventory to see what you carry, gather the missing items, then craft again.",
    "mc_not_container":"The selected block is not a container (chest, barrel, furnace ...). Select a point on the container itself.",
    "mc_container_blocked":"The chest cannot be opened because a block sits on top of it. Mine the block above it first.",
    "mc_not_furnace":"put_fuel needs a furnace, smoker or blast furnace as target. Use put for other containers.",
    "mc_not_fuel":"That item cannot be used as furnace fuel. Choose an item that burns.",
    "mc_not_in_inventory":"You do not carry that item. Use act inventory to see what you carry.",
    "mc_container_full":"Nothing was moved: the container (or this furnace slot) has no room for that item. Take items out first, or use use on it to look inside.",
    "mc_nothing_to_take":"Nothing was taken: the container holds no matching item (a furnace result appears only after smelting time). Use use on the container to look inside.",
    "mc_inventory_full":"Your inventory is full, so nothing could be taken. Put items away first.",
}

# Only fixed stages/messages cross the RGB boundary; exception text and private
# maps, positions, object identities and rejection counts stay executor-private.
LOCAL_STANCE_MESSAGES = {
    'local_stance_collision': 'No sampled collision-free operation stance was found within reach of the selected target. Inspect the target surface and surrounding space before choosing a different general approach or reporting blocked. This does not prove the target is globally unreachable.',
    'local_target_visibility': 'Collision-free local stances were considered, but none passed all checks including visibility of the selected point. Inspect all four views and choose a different visible surface point or general approach.',
    'local_departure_clearance': 'Some local stances passed collision and visibility checks but lacked a checked departure. Choose a more open general approach, allowing room for the robot and carried item.',
    'local_articulation_clearance': 'Local preparation could not admit a stance with safe door or lid movement and departure. Choose a different general approach with space around the opening.',
    'local_loaded_departure': 'Local preparation could not admit a safe pickup and departure with the item. Approach from another side with room to lift and carry it.',
    'local_route': 'Operation stances around the selected target passed preliminary checks, but no complete checked route was found. Choose a different general approach; nearby space alone does not establish a usable route.',
    'local_planning_budget': 'Local preparation reached its search budget before finding a fully checked stance and route. This does not prove the approach is impossible. Inspect RGB and choose a materially different approach.',
    'local_candidate_preparation_budget': 'The executor exhausted stance preparation before admitting any route endpoint; route search has not started. Inspect all four views and select another visible point or approach. This does not prove the target is unreachable.',
}


# v8 (benchmark side, all arms): a failure receipt states only what the robot itself could observe --
# which action it made and whether its gripper now holds something. Executor checks that rely on simulator
# knowledge (object identity/fixed base, articulation, semantic capabilities, internal state, simulator health)
# are reported by their physical outcome. The original code stays in the private executor event.
GRASP_PRIMITIVES = frozenset({'grasp'})
PLACE_PRIMITIVES = frozenset({'place_on_top', 'place_inside', 'place_under', 'place_next_to', 'attach', 'hang'})
SIMULATOR_SEMANTIC_CODES = frozenset({
    'fixed_object', 'particle_target', 'invalid_visual_target', 'container_closed', 'pre_condition_error',
    'unsupported_relation', 'cut_target_unsupported', 'cutting_tool_required', 'invalid_transfer_destination',
    'material_dispenser_off', 'material_source_empty', 'no_removable_material',
})
SIMULATOR_UNCONFIRMED_CODES = frozenset({'target_changed', 'physics_instability', 'postcondition_error',
                                         'executor_wall_guard'})
FACTUAL_CODES = ('nothing_lifted', 'not_placed', 'no_visible_change', 'result_unconfirmed')
HAND_TEXT = {'empty': 'Your hand is empty.', 'holding_item': 'You are still holding the item.'}
FACTUAL_MESSAGES = {
    'nothing_lifted': 'The grasp was attempted at the selected point, but nothing was lifted.',
    'not_placed': 'The item was not placed.',
    'no_visible_change': 'The action was attempted at the selected point but had no effect.',
    'result_unconfirmed': 'The result of this action could not be confirmed.',
}
TOOL_PRIMITIVES = frozenset({'wipe', 'sweep', 'vacuum', 'spray', 'spread', 'soak', 'cut', 'pour', 'scoop'})
RELEASED_STAGES = frozenset({'released_placement_unconfirmed', 'released_supported_not_adjacent',
                             'released_supported_payload_unconfirmed', 'released_inside_payload_unconfirmed'})


def _factual_code(code: str, primitive: str | None, changed: bool, hand: str | None) -> str | None:
    if code in SIMULATOR_UNCONFIRMED_CODES or (code in SIMULATOR_SEMANTIC_CODES and changed):
        return 'result_unconfirmed'
    if code not in SIMULATOR_SEMANTIC_CODES:
        return None
    # The robot knows its own hand: hand-state outcomes take priority over every semantic check, so the order
    # of executor checks cannot reveal what kind of object was selected.
    if primitive in GRASP_PRIMITIVES and hand == 'holding_item':
        return 'hand_occupied'
    if primitive in {'open', 'close'} and hand == 'holding_item':
        return 'hand_occupied'
    if (primitive in PLACE_PRIMITIVES or primitive in TOOL_PRIMITIVES) and hand == 'empty':
        return 'empty_hand'
    if primitive in GRASP_PRIMITIVES and hand != 'holding_item':
        return 'nothing_lifted'
    if primitive in PLACE_PRIMITIVES and hand == 'holding_item':
        return 'not_placed'
    return 'no_visible_change'


def factual_execution_error(exc: SkillError, primitive: str | None, hand: str | None) -> dict:
    """v8 public failure receipt: physical outcome + the robot's own gripper state, no simulator knowledge."""
    code = exc.code if exc.code in ERROR_MESSAGES else 'execution_error'
    stage = exc.stage
    if code == 'postcondition_error' and stage in RELEASED_STAGES:
        return {'code': 'result_unconfirmed', 'stage': 'released', 'world_may_have_changed': True,
                'message': 'The object was released; your hand is empty. Where it ended up could not be '
                           'confirmed. Inspect the returned RGB before choosing the next action.'}
    if code == 'postcondition_error' and stage == 'articulation_contents_unconfirmed':
        return {'code': 'result_unconfirmed', 'stage': 'articulation_motion_done', 'world_may_have_changed': True,
                'message': 'The door or lid motion was carried out. Whether it reached the intended state and '
                           'whether existing contents stayed in place could not be confirmed. Inspect the returned '
                           'RGB; repeating the door or lid operation alone does not recover displaced contents.'}
    if stage == 'released_rolled_back' and hand == 'holding_item':
        # rc2 MAS_PLACE_TRANSACTIONAL: the scene was restored with the item in the hand. The local-manipulation
        # wrapper marks every failure after env steps as changed=True, so map by stage, not by the changed flag.
        return {'code': 'not_placed', 'message': ' '.join((FACTUAL_MESSAGES['not_placed'], 'The item is still in your hand.',
                                                           'Inspect the returned RGB.')),
                'world_may_have_changed': bool(exc.changed), 'hand': hand}
    factual = _factual_code(code, primitive, exc.changed, hand)
    if factual is None:
        return public_execution_error(exc)
    if factual in ERROR_MESSAGES:  # hand_occupied / empty_hand: the unchanged robot-perceivable receipt
        return public_execution_error(SkillError(factual, '', changed=exc.changed))
    hand_text = HAND_TEXT.get(hand or '', '')
    if factual == 'not_placed':
        hand_text = 'The item is still in your hand.'
    message = ' '.join(x for x in (FACTUAL_MESSAGES[factual], hand_text, 'Inspect the returned RGB.') if x)
    result = {'code': factual, 'message': message, 'world_may_have_changed': bool(exc.changed or factual == 'result_unconfirmed')}
    if hand in HAND_TEXT:
        result['hand'] = hand
    return result


def public_execution_error(exc: SkillError) -> dict:
    code = exc.code if exc.code in ERROR_MESSAGES else "execution_error"
    result = {"code":code,"message":ERROR_MESSAGES[code],"world_may_have_changed":exc.changed}
    if code == 'appliance_full' and str(exc).strip():
        result.update(message=f'{str(exc).strip()} The item is still in your hand; take something out first '
                      'or put this item somewhere else.')
    if code == 'pre_condition_error' and exc.stage == 'unsupported_object_action':
        result.update(stage=exc.stage, message='The selected object does not support the requested '
                      'open/close or switch action. This is not a blocked mechanism; '
                      'select the intended object or panel in RGB.')
    if code in {'local_adjustment_blocked','local_adjustment_exhausted'} and exc.stage in LOCAL_STANCE_MESSAGES:
        result.update(stage=exc.stage,message=LOCAL_STANCE_MESSAGES[exc.stage])
    if code == 'postcondition_error' and exc.stage == 'released_placement_unconfirmed':
        result.update(stage=exc.stage, message='The object was released; your hand is empty. '
                      'The requested placement was not verified after settling. '
                      'Inspect the returned RGB to locate the object before choosing the next action.')
    if code == 'postcondition_error' and exc.stage == 'released_supported_not_adjacent':
        result.update(stage=exc.stage, message='The object was released and remains on the receiving surface, '
                      'but the requested next-to relation was not verified after settling. '
                      'Your hand is empty. Inspect the returned RGB before choosing the next action.')
    if code == 'postcondition_error' and exc.stage == 'released_supported_payload_unconfirmed':
        result.update(stage=exc.stage, message='The object was released and remains on the receiving surface. '
                      'Your hand is empty. Retention of its carried contents could not be confirmed; '
                      'inspect the returned RGB for displaced contents before choosing the next action.')
    if code == 'postcondition_error' and exc.stage == 'released_inside_payload_unconfirmed':
        result.update(stage=exc.stage, message='The object was released and remains inside the selected container. '
                      'Your hand is empty. Retention of the contents could not be confirmed; '
                      'inspect the returned RGB for displaced contents before choosing the next action.')
    if code == 'postcondition_error' and exc.stage == 'articulation_contents_unconfirmed':
        result.update(stage=exc.stage, message='The requested open or closed state was reached, '
                      'but retention of existing contents could not be confirmed. Inspect the returned RGB '
                      'for displaced contents; repeating the door or lid operation alone does not recover them.')
    return result
