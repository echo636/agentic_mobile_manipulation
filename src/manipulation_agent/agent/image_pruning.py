"""Prune only old image parts in an outbound Responses request.

Uses jinkai's fixed-placeholder approach from habitat-gs/bench/tool/
relay_image_prune_proxy.py. Authored text, item order and current pixels stay intact.
"""
import json

IMAGE_TYPES = {'input_image', 'image', 'image_url'}
PLACEHOLDER = '[Earlier image omitted.]'

CAMERA_TOOLS = {'act', 'look', 'initialize', 'inspect_target', 'finish'}
INVALID_CAMERA_ERRORS = {'observation_unavailable', 'episode_cancelled', 'episode_timeout',
                         'episode_closed', 'initialize_first'}


def is_image(node):
    if not isinstance(node, dict):
        return False
    kind = node.get('type')
    mime = node.get('mimeType') or node.get('mime_type')
    return (isinstance(kind, str) and kind.lower() in IMAGE_TYPES or
            isinstance(mime, str) and mime.startswith('image/') and isinstance(node.get('data'), str))


def count_images(node):
    if is_image(node):
        return 1
    if isinstance(node, dict):
        return sum(count_images(value) for value in node.values())
    if isinstance(node, list):
        return sum(count_images(value) for value in node)
    return 0


def replace_images(node, retained=None):
    if is_image(node):
        return node if node is retained else {'type': 'input_text', 'text': PLACEHOLDER}
    if isinstance(node, dict):
        return {key: replace_images(value, retained) for key, value in node.items()}
    if isinstance(node, list):
        parts = []
        for index, value in enumerate(node):
            if is_image(value) and value is not retained and index:
                previous = node[index - 1]
                label = previous.get('text') if isinstance(previous, dict) else None
                if (isinstance(label, str) and ', image_ref=' in label
                        and label.startswith(('RGB view=', 'Historical RGB for comparison only. '))):
                    # The published reference already identifies the omitted photo.
                    continue
            parts.append(replace_images(value, retained))
        return parts
    return node


def recalled_photo(receipt, parts):
    """Match an explicitly returned reference to its pixels and the current camera observation."""
    reference, observation = receipt.get('reference_image'), receipt.get('observation')
    if not isinstance(reference, dict) or not isinstance(observation, dict):
        return None
    frame, cameras = reference.get('image'), observation.get('images')
    if not isinstance(frame, dict) or not isinstance(cameras, list):
        return None
    ref = frame.get('image_ref')
    current = tuple(view.get('image_ref') if isinstance(view, dict) else None for view in cameras)
    if not isinstance(ref, str) or not ref or not current or not all(current):
        return None
    for label, photo in zip(parts, parts[1:]):
        text = label.get('text') if isinstance(label, dict) else None
        if isinstance(text, str) and text.startswith('Historical RGB for comparison only. '):
            labeled_ref = text.partition(', image_ref=')[2].removesuffix('. Use current RGB for actions.')
            if labeled_ref == ref and is_image(photo):
                return (observation.get('revision'), current), ref, photo
    return None


def camera_history(items):
    """Locate retrieved photos and observations withdrawn by the actual robot tools."""
    calls = {}
    camera_items = {}
    retired_through = -1
    recalls = {}
    for index, item in enumerate(items):
        if not isinstance(item, dict) or not isinstance(item.get('call_id'), str):
            continue
        call_id, kind = item['call_id'], item.get('type')
        if kind in ('function_call', 'custom_tool_call'):
            name = item.get('name', '')
            if isinstance(name, str):
                if name.startswith('mcp__manipulation__'):
                    calls[call_id] = (name.removeprefix('mcp__manipulation__'), item.get('arguments'))
                elif item.get('namespace') == 'mcp__manipulation':
                    calls[call_id] = (name, item.get('arguments'))
            continue
        tool, arguments = calls.get(call_id, (None, None))
        if kind not in ('function_call_output', 'custom_tool_call_output') or tool not in CAMERA_TOOLS:
            continue
        camera_items[index] = (tool, arguments)
        output = item.get('output')
        parts = output if isinstance(output, list) else [{'type': 'input_text', 'text': output}]
        for part in parts:
            if not isinstance(part, dict) or part.get('type') not in ('text', 'input_text'):
                continue
            value = part.get('text')
            if not isinstance(value, str):
                continue
            value = value.rsplit('\nOutput:', 1)[-1].lstrip()
            if not value.startswith('{'):
                continue
            try:
                receipt = json.loads(value)
            except ValueError:
                continue
            if not isinstance(receipt, dict):
                continue
            if tool == 'initialize' and receipt.get('initialized') is True:
                recalled = recalled_photo(receipt, parts)
                if recalled:
                    recalls[index] = recalled
            error = receipt.get('error')
            if ((tool == 'finish' and receipt.get('closed') is True) or
                    (isinstance(error, dict) and isinstance(error.get('code'), str)
                     and error['code'] in INVALID_CAMERA_ERRORS)):
                retired_through = index
            break
    return {index for index in camera_items if index <= retired_through}, recalls, camera_items


def current_rgb_parts(item):
    """Use the published frame labels and their actual pixels as the camera identity."""
    parts = item.get('output')
    if not isinstance(parts, list):
        return ()
    frames = []
    for label, photo in zip(parts, parts[1:]):
        text = label.get('text') if isinstance(label, dict) else None
        if isinstance(text, str) and text.startswith('RGB view=') and ', image_ref=' in text and is_image(photo):
            frames.append((text, photo))
    return tuple(frames)


def distinct_recent_items(items, available, cameras, counts, limit):
    keep = set()
    following = ()
    for index in reversed(available):
        frames = current_rgb_parts(items[index]) if index in cameras else ()
        # Only skip a pure repeat. Crops, selected historical photos and other
        # attachments still receive their ordinary place in the window.
        if frames and frames == following and len(frames) == counts[index]:
            continue
        keep.add(index)
        if len(keep) == limit:
            break
        following = frames
    return keep


def robot_arguments(raw):
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            return {}
    return raw if isinstance(raw, dict) else {}


def recalled_approach(items, cameras, recalls, retired):
    """Keep what the robot clicked on its way to a photo it has explicitly asked to see."""
    if not recalls:
        return {}
    retrieval = max(recalls)
    _, reference, recalled = recalls[retrieval]
    if robot_arguments(cameras[retrieval][1]).get('reference_image_ref') != reference:
        return {}
    route = {}
    started = False
    pending = None
    for index in reversed(cameras):
        if index in retired:
            break
        tool, raw = cameras[index]
        args = robot_arguments(raw)
        if index >= retrieval:
            if index > retrieval and tool == 'act' and args.get('primitive') != 'navigate_to':
                return {}
            continue
        if pending:
            for label, photo in current_rgb_parts(items[index]):
                if label.partition(', image_ref=')[2] == pending:
                    route[index] = photo
                    pending = None
                    break
            if len(route) == 2:
                break
        if tool != 'act':
            continue
        if not started:
            parts = items[index].get('output')
            if not isinstance(parts, list):
                continue
            # A previous pass may have dropped the pixels while preserving the label.
            labels = (p.get('text') for p in parts if isinstance(p, dict))
            if not any(isinstance(t, str) and t.startswith('RGB view=') and
                       t.partition(', image_ref=')[2] == reference for t in labels):
                continue
            started = True
        if pending or args.get('primitive') != 'navigate_to':
            break
        target = args.get('target')
        pending = target.get('image_ref') if isinstance(target, dict) else None
        if not pending:
            break
    if route:
        route[retrieval] = recalled
    return route


def prune_stale_images(payload, keep_latest_items=1, *, distinct_camera_returns=False, keep_recalled_approach=False):
    """Mutate the request copy; zero keeps all images for matched controls."""
    items = payload.get('input') if isinstance(payload, dict) else None
    stats = {'image_items': 0, 'kept_images': 0, 'dropped_images': 0}
    if not isinstance(items, list):
        return stats
    counts = [count_images(item) for item in items]
    bearing = [(i, count) for i, count in enumerate(counts) if count]
    stats['image_items'] = len(bearing)
    retired, recalls, cameras = camera_history(items) if keep_latest_items and bearing else (set(), {}, {})
    available = [index for index, _ in bearing if index not in retired]
    keep = set(available[-keep_latest_items:]) if keep_latest_items else set(available)
    if distinct_camera_returns and keep_latest_items > 1:
        keep = distinct_recent_items(items, available, cameras, counts, keep_latest_items)
    # Multiple actor-selected references retrieved against the same live views form one comparison.
    retained_photos = recalled_approach(items, cameras, recalls, retired) if keep_recalled_approach else {}
    if available and available[-1] in recalls:
        observation = recalls[available[-1]][0]
        seen = set()
        for index in reversed(available):
            if index not in recalls or recalls[index][0] != observation:
                break
            _, ref, photo = recalls[index]
            if index not in keep and ref not in seen:
                retained_photos[index] = photo
            seen.add(ref)
    for index, count in bearing:
        if index not in keep:
            items[index] = replace_images(items[index], retained_photos.get(index))
            retained = int(index in retained_photos)
            stats['dropped_images'] += count - retained
            stats['kept_images'] += retained
        else:
            stats['kept_images'] += count
    return stats
