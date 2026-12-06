"""Stage the original gated DAG release with optional observation review and a public stopwatch.

The output has the usual scripts/run_codex_controller.py entry point. Pass
--subagent-review with --action-feedback evidence and --planner-model to opt in.
Pass --plan-observable-progress to the staged controller to have the planner
preserve evidence of which units have been processed.
Pass --plan-process-window to request separate inspection and completion estimates.
Pass --plan-transfer-cost to compare the handling and travel of candidate move orders.
Pass --work-checkpoints to retain actor-reported partial work across node switches.
Pass --work-evidence-review to let the actor request a second reading of a completion claim.
Pass --active-work-reminder to repeat the selected node's description alongside each action reply.
Pass --advisor-continuation to retain the advisor's proposed order across actor selections.
Pass --retain-work-dependencies to restore declared prerequisites after the actor reopens work.
Pass --navigation-review to request advisor feedback on repeated visually similar navigation.
Pass --navigation-review-history to compare up to eight successive navigation views under the same work.
Pass --work-revisits to retain the advisor's estimated process windows across DAG handoffs.
Pass --revisit-command-clock to show request and reply times during a selected inspection.
Pass --review-edited-work to consult on the execution of a changed work description.
Pass --review-repeated-controls to consult on similar control requests during one work item.
Add --review-control-sequences to also consult during sustained control work with ready alternatives.
Add --control-placement-photos to include the selected pre-release view and four post-release views in that consultation.
Pass --show-launch-options with --work-revisits to relate ready work to background starts in the first plan.
Add --prioritize-launch to move a ready launch prerequisite already in the advisor's segment to its front.
Use --request-handoff to offer independent ready work after the advisor-designated request and retain its return cue.
Add --select-request-handoff to select the advisor's named ready work on that receipt. The actor can reselect before moving.
Use --focused-handoff for a compact action reply and an outstanding inspection tied to the next work boundary.
Use --return-inspection offer or select with --work-revisits to return to a deferred
inspection when the intervening work finishes. The actor can revise the selection.
With --dispatch-advice start or pause the advisor can compare the ready work at that boundary.
Use --dispatch-advice prerequisite to consult when the actor edits a ready node
and selects it while one of its former prerequisites remains unfinished.
Use --dispatch-advice start-select to publish its ready-node choice at a reported start.
The actor can reselect work before issuing any robot command.
Pass --work-place-recall index or photo to return earlier actor-reported placement selections after grasps.
Use --work-place-recall review to have the existing advisor compare a matched earlier placement photo
with the current cameras and describe visual landmarks before the actor chooses its next action.
Pass --track-control-requests to retain unconfirmed public control receipts across work switches.
Pass --start-work-clock with --work-revisits to retain the public request times preceding a start report.
Pass --inline-work-update to select the next ready node with its first act or look call.
With --work-checkpoints that handoff can save an unfinished node's observed and remaining work.
Pass --reopen-reference with RGB history and evidence feedback to compare a prior
camera image when an opening visibly reverses a close in the same view.
Pass --review-reopened-work with --reopen-reference and --work-revisits to ask the
advisor to compare that earlier image at a selected inspection or while its start is
still pending and the matched photos span the advisor-designated command receipt.
Use --revisit-close-photo photo or review to recall the robot's close-request camera
from preparation at the first opening for a scheduled check, including across viewpoints.
The review mode also asks the advisor to compare the two observations.
With review-followup, later point inspections and open requests during the same pending
check also return the preparation photo. The advisor is consulted at the first opening.
New motors use settled four-view captures. Use --robot-camera to hide synthetic
switch markers in that package as well.
Use --cell-route-clock for motors that account for a same-cell move between its actual endpoints.
Use --stable-loaded-surfaces to stage geometry-based release of loaded rigid supports.
Use --clear-inside-descent to prefer room beside existing contents during a container release.
Motors with timed food processes refresh the food's appearance before returning RGB.
Use --access-selection-history to stage the existing RGB history of recent open or close requests.
Its controller accepts --retain-release-selections, --earlier-close-views and --immediate-access-views independently.
Use --placement-history to enable placement-photo support in the staged controller. Its
--placement-history flag adds photos on inspection. The after-grasp option also returns them after pickup requests.
Set MAS_PUBLIC_ELAPSED_CLOCK=1 on the motor to publish a stopwatch in both arms.
Legacy skill bundles that promised grasp metadata now describe optional gripper readings.
"""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory


# This script is also used before the source checkout has been installed.
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from manipulation_agent.records import release_source_digest


BASE_PLACEMENT_HASHES = {
    'placement.py': 'f072d6b342141a8a87c666cad4dd56c8f6ba1e8e38825bedfc08da45d436113a',
    'surface_geometry.py': '310923b94d691c93be2fa0f3e14d3bd79fbdc78ffdb0fe2457176dad5eb46879',
}


def stage(source, destination, role, *, robot_camera=False, cell_route_clock=False, access_selection_history=False,
          sync_timed_visuals=None, stable_loaded_surfaces=False, clear_inside_descent=False, placement_history=False):
    repo = Path(__file__).resolve().parents[1]
    source = source.resolve(strict=True)
    destination = destination.resolve()
    if destination.exists() or destination.is_relative_to(source):
        raise ValueError('Choose a new output directory outside the frozen source')
    original = json.loads((source / 'source_freeze.json').read_text())
    if release_source_digest(source) != original['source_sha256']:
        raise ValueError('Parent release digest mismatch')
    additions = [Path('src/manipulation_agent/runtime/elapsed_clock.py')]
    if access_selection_history:
        if role != 'actor':
            raise ValueError('--access-selection-history applies to the actor feedback wrapper')
        additions.append(Path('src/manipulation_agent/agent/action_evidence.py'))
    patches = ['original_dag_motor_clock.patch']
    if role == 'motor' and (source / 'src/manipulation_agent/runtime/robot_clock.py').is_file():
        patches.append('original_dag_clock_start.patch')
    if role == 'actor':
        additions.append(Path('src/manipulation_agent/agent/subagent_review.py'))
        additions.append(Path('src/manipulation_agent/agent/work_checkpoints.py'))
        additions.append(Path('src/manipulation_agent/agent/advisor_segment.py'))
        additions.append(Path('src/manipulation_agent/agent/work_evidence.py'))
        additions.append(Path('src/manipulation_agent/agent/revisit_photos.py'))
        additions.append(Path('src/manipulation_agent/agent/dag_dependencies.py'))
        additions.append(Path('src/manipulation_agent/agent/work_handoff.py'))
        additions.append(Path('src/manipulation_agent/agent/reopen_reference.py'))
        additions.append(Path('src/manipulation_agent/agent/work_revisits.py'))
        additions.append(Path('src/manipulation_agent/agent/focused_handoff.py'))
        additions.append(Path('src/manipulation_agent/agent/dispatch_advice.py'))
        additions.append(Path('src/manipulation_agent/agent/edited_work.py'))
        additions.append(Path('src/manipulation_agent/agent/control_review.py'))
        additions.append(Path('src/manipulation_agent/agent/control_requests.py'))
        additions.append(Path('src/manipulation_agent/agent/placement_photos.py'))
        additions.append(Path('src/manipulation_agent/agent/work_place_recall.py'))
        additions.append(Path('src/manipulation_agent/agent/start_work_clock.py'))
        additions.append(Path('src/manipulation_agent/agent/navigation_review.py'))
        additions.append(Path('src/manipulation_agent/tools/feedback_help.py'))
        patches = ['original_dag_sensor_clock.patch', 'original_dag_review.patch',
                   'original_dag_observable_progress.patch', 'original_dag_work_checkpoints.patch',
                   'original_dag_work_evidence.patch', 'original_dag_feedback_help.patch',
                   'original_dag_active_work.patch', 'original_dag_reopen_dependencies.patch',
                   'original_dag_inline_work_update.patch', 'original_dag_reopen_reference.patch',
                   'original_dag_work_revisits.patch', 'original_dag_navigation_review.patch',
                   'original_dag_reopened_work_review.patch', 'original_dag_dispatch_advice.patch',
                   'original_dag_work_place_recall.patch', 'original_dag_start_work_clock.patch',
                   'original_dag_dispatch_selection.patch', 'original_dag_navigation_history.patch',
                   'original_dag_revisit_command_clock.patch', 'original_dag_edited_work.patch',
                   'original_dag_control_review.patch', 'original_dag_launch_options.patch',
                   'original_dag_control_sequences.patch', 'original_dag_control_placement_photos.patch',
                   'original_dag_pending_start_clock.patch', 'original_dag_initial_launch_assignment.patch',
                   'original_dag_inspection_return.patch', 'original_dag_prerequisite_review.patch',
                   'original_dag_destination_review.patch', 'original_dag_control_requests.patch']
    if placement_history:
        if role != 'actor':
            raise ValueError('--placement-history applies to the actor feedback wrapper')
        patches.append('original_dag_placement_history.patch')
    if access_selection_history:
        patches.append('original_dag_interaction_history.patch')
    if access_selection_history or placement_history:
        additions.append(Path('src/manipulation_agent/agent/placement_history.py'))
    if role == 'actor':
        patches.append('original_dag_request_handoff.patch')
        patches.append('original_dag_inline_partial_work.patch')
        patches.append('original_dag_select_request_handoff.patch')
        patches.append('original_dag_advisor_segment.patch')
        patches.append('original_dag_revisit_photos.patch')
        patches.append('original_dag_focused_handoff.patch')
    if stable_loaded_surfaces:
        if role != 'motor':
            raise ValueError('--stable-loaded-surfaces applies to the simulator motor')
        # Replace these two files only on the matching executor lineage.
        for filename, expected in BASE_PLACEMENT_HASHES.items():
            relative = Path('src/manipulation_agent/executors') / filename
            if hashlib.sha256((source / relative).read_bytes()).hexdigest() != expected:
                raise ValueError(f'Incompatible frozen placement implementation: {filename}')
            additions.append(relative)
    if clear_inside_descent:
        if role != 'motor':
            raise ValueError('--clear-inside-descent applies to the simulator motor')
        relative = Path('src/manipulation_agent/executors/inside_sampling.py')
        original_inside = 'a5db2b6074ac3a48e118812d545ebebe278d4d26824d249942e03a5946efb373'
        if hashlib.sha256((source / relative).read_bytes()).hexdigest() != original_inside:
            raise ValueError('Incompatible frozen container placement implementation')
        additions.append(relative)
    if cell_route_clock:
        if role != 'motor':
            raise ValueError('--cell-route-clock applies to the simulator motor')
        patches.append('original_dag_cell_route_clock.patch')
    timed_processes = source / 'src/manipulation_agent/executors/timed_processes.py'
    if sync_timed_visuals is None:
        sync_timed_visuals = role == 'motor' and timed_processes.is_file()
    if sync_timed_visuals:
        if role != 'motor':
            raise ValueError('--sync-timed-visuals applies to the simulator motor')
        if 'item_obj.update_visuals()' not in timed_processes.read_text():
            patches.append('original_dag_timed_visuals.patch')
    if role == 'motor':
        harness = (source / 'src/manipulation_agent/runtime/vision_harness.py').read_text()
        if 'if not self.deadline.expired and not self.deadline.stop_requested: self.refresh()' in harness:
            patches.append('original_dag_interrupted_capture.patch')
        camera = (source / 'src/manipulation_agent/executors/omnigibson_rgb.py').read_text()
        if 'OBSERVATION_RENDER_PASSES = 64' not in camera:
            patches.append('original_dag_robot_camera.patch')
    if robot_camera:
        if role != 'motor':
            raise ValueError('--robot-camera applies to the simulator motor')
        patches.append('original_dag_robot_camera_default.patch')
    # The archived custom-task bundle and its actors advertised a mandatory
    # grasp source. The catalog-task bundle already uses different wording.
    action_tool = Path('src/manipulation_agent/tools/action.py')
    legacy_hand_docs = 'Replies report hand.state (empty/holding) and hand.grasp_source' in (source / action_tool).read_text()
    if legacy_hand_docs:
        patches.append('original_dag_hand_description.patch')
    observation_tools = source / 'src/manipulation_agent/tools/observation.py'
    if 'Positive yaw turns left; negative yaw turns right.' in observation_tools.read_text():
        patches.append('original_dag_look_range.patch')
    if role == 'actor' and not (access_selection_history or placement_history):
        # Actors with the RGB history overlay already receive the current feedback module.
        patches.append('original_dag_look_argument_feedback.patch')
    destination.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=destination.parent) as scratch:
        prepared = Path(scratch) / 'source'
        shutil.copytree(source, prepared, ignore=shutil.ignore_patterns('__pycache__', '*.pyc', '.git'))
        for relative in additions:
            shutil.copyfile(repo / relative, prepared / relative)
        for name in patches:
            patch = repo / 'scripts/patches' / name
            subprocess.run(['patch', '-p1', '--batch', '--forward', '--fuzz=0',
                            '--no-backup-if-mismatch', '--input', str(patch)], cwd=prepared, check=True)
        if access_selection_history or placement_history:
            feedback = Path('src/manipulation_agent/evidence_server.py')
            parent_sha = '8e78a3ed9666de94de7fd3161499b955fbbbbd514a5f909dfbc274be673aae4b'
            if hashlib.sha256((prepared / feedback).read_bytes()).hexdigest() != parent_sha:
                raise ValueError('Incompatible frozen RGB feedback implementation')
            shutil.copyfile(repo / feedback, prepared / feedback)
        updated = {**original, 'parent_frozen_sha256': original['source_sha256'],
                   'source_sha256': release_source_digest(prepared), 'role': role}
        if cell_route_clock:
            updated['same_cell_navigation_route'] = 'actual_endpoints_v1'
        if stable_loaded_surfaces:
            updated['loaded_surface_placement'] = 'broad_resting_face_and_support_coverage'
        if clear_inside_descent:
            updated['inside_placement_ranking'] = 'prefer_clear_descent_beside_contents'
        if sync_timed_visuals:
            updated['timed_visuals'] = 'refresh_after_native_thermal_state_write'
        if access_selection_history:
            updated['access_selection_history'] = 'recent_public_rgb_selections'
            updated['interaction_history_options'] = ['retain_release_selections', 'earlier_close_views',
                                                      'immediate_access_views']
        if placement_history:
            updated['placement_history_supported'] = True
        if role == 'motor':
            camera = (prepared / 'src/manipulation_agent/executors/omnigibson_rgb.py').read_text()
            if ('self._wait_for_rgb_annotations(OBSERVATION_RENDER_PASSES' not in camera
                    or (robot_camera and 'self._hide_toggle_markers()' not in camera)):
                raise ValueError('The selected motor has an incompatible camera implementation')
            updated['camera_script_sha256'] = hashlib.sha256(camera.encode()).hexdigest()
            updated['observation_render_passes'] = 64
        if robot_camera:
            updated['native_toggle_markers'] = 'hidden'
        if legacy_hand_docs:
            skill = prepared / 'skills/pick-and-place/SKILL.md'
            updated['pick_and_place_skill_sha256'] = hashlib.sha256(skill.read_bytes()).hexdigest()
        if role == 'actor':
            controller = prepared / 'scripts/run_codex_controller.py'
            updated['controller_script_sha256'] = hashlib.sha256(controller.read_bytes()).hexdigest()
        (prepared / 'source_freeze.json').write_text(json.dumps(updated, indent=2) + '\n')
        prepared.rename(destination)
    return updated


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('role', choices=['actor', 'motor'])
    parser.add_argument('source', type=Path, help='Previously frozen gated-DAG actor or its paired motor')
    parser.add_argument('destination', type=Path)
    parser.add_argument('--robot-camera', action='store_true',
                        help='Stage robot-visible cameras with the verified frozen-time render barrier')
    parser.add_argument('--cell-route-clock', action='store_true',
                        help='Remove the artificial grid-point detour on same-cell navigation')
    parser.add_argument('--stable-loaded-surfaces', action='store_true',
                        help='Stage the loaded rigid surface placement repair')
    parser.add_argument('--clear-inside-descent', action='store_true',
                        help='Prefer a clear descent beside existing contents in a container')
    parser.add_argument('--sync-timed-visuals', action='store_true', default=None,
                        help='Refresh timed food visuals before capture (default on motors with timed food)')
    parser.add_argument('--access-selection-history', action='store_true',
                        help='Include recent open or close selections in the RGB evidence wrapper')
    parser.add_argument('--placement-history', action='store_true',
                        help='Support --placement-history on the staged original DAG controller')
    args = parser.parse_args()
    print(stage(args.source, args.destination, args.role, robot_camera=args.robot_camera,
                cell_route_clock=args.cell_route_clock, access_selection_history=args.access_selection_history,
                sync_timed_visuals=args.sync_timed_visuals, stable_loaded_surfaces=args.stable_loaded_surfaces,
                clear_inside_descent=args.clear_inside_descent, placement_history=args.placement_history)['source_sha256'])
