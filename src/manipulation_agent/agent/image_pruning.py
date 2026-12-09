"""Prune only old image parts in an outbound Responses request.

Uses jinkai's fixed-placeholder approach from habitat-gs/bench/tool/
relay_image_prune_proxy.py. Authored text, item order and current pixels stay intact.
"""
IMAGE_TYPES = {'input_image', 'image', 'image_url'}
PLACEHOLDER = '[omitted stale surround image]'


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


def replace_images(node):
    if is_image(node):
        return {'type': 'input_text', 'text': PLACEHOLDER}
    if isinstance(node, dict):
        return {key: replace_images(value) for key, value in node.items()}
    if isinstance(node, list):
        return [replace_images(value) for value in node]
    return node


def rewrite_image_detail(node, detail):
    if is_image(node):
        return {**node, 'detail': detail}
    if isinstance(node, dict):
        return {key: rewrite_image_detail(value, detail) for key, value in node.items()}
    if isinstance(node, list):
        return [rewrite_image_detail(value, detail) for value in node]
    return node


def _compact_history_output(item):
    """Collapse an older function_call_output into a single lean text line (keeps call_id intact)."""
    if not isinstance(item, dict) or item.get('type') != 'function_call_output':
        return replace_images(item)
    out = item.get('output')
    if not isinstance(out, list):
        return replace_images(item)
    import json as _json
    kept_summary = None
    for part in out:
        if not isinstance(part, dict) or part.get('type') != 'input_text':
            continue
        txt = part.get('text') or ''
        if txt.startswith('{'):
            try:
                obj = _json.loads(txt)
                if isinstance(obj, dict):
                    slim = {}
                    for k in ('ok', 'rev', 'initialized', 'closed', 'effect', 'error', 'batch', 'clock', 'steps_left'):
                        if k in obj:
                            slim[k] = obj[k]
                    kept_summary = _json.dumps(slim, ensure_ascii=False, separators=(',', ':'))
                    break
            except ValueError:
                pass
    if kept_summary is None:
        return replace_images(item)
    return {**item, 'output': [{'type': 'input_text', 'text': kept_summary}]}


def prune_stale_images(payload, keep_latest_items=1, *, force_image_detail=None, compact_history=False):
    """Mutate the request copy; zero keeps all images for matched controls."""
    items = payload.get('input') if isinstance(payload, dict) else None
    stats = {'image_items': 0, 'kept_images': 0, 'dropped_images': 0}
    if compact_history:
        stats['compacted_outputs'] = 0
    if not isinstance(items, list):
        return stats
    counts = [(i, count_images(item)) for i, item in enumerate(items)]
    bearing = [(i, count) for i, count in counts if count]
    stats['image_items'] = len(bearing)
    keep_from = max(0, len(bearing) - keep_latest_items) if keep_latest_items else 0
    latest_kept_idx = bearing[keep_from][0] if (bearing and keep_from < len(bearing)) else len(items)
    for position, (index, count) in enumerate(bearing):
        if position < keep_from:
            items[index] = _compact_history_output(items[index]) if compact_history else replace_images(items[index])
            stats['dropped_images'] += count
            if compact_history:
                stats['compacted_outputs'] += 1
        else:
            if force_image_detail:
                items[index] = rewrite_image_detail(items[index], force_image_detail)
            stats['kept_images'] += count
    if compact_history:
        # Also compact image-free older function_call_outputs (e.g. 0-image stationary turns) before the latest image turn.
        for i in range(latest_kept_idx):
            it = items[i]
            if isinstance(it, dict) and it.get('type') == 'function_call_output' and counts[i][1] == 0:
                compacted = _compact_history_output(it)
                if compacted is not it:
                    items[i] = compacted
                    stats['compacted_outputs'] += 1
    return stats
