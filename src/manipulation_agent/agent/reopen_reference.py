"""Retrieve a public photo when an open request visually reverses an earlier close."""
from __future__ import annotations

from .action_evidence import distance, load_rgb, signature, valid_point


def changed_tiles(first, second):
    # Use the same 16x16 luminance samples and 16-level change cutoff as access memory.
    return {(i, end > start) for i, (start, end) in enumerate(zip(first, second))
            if abs(end - start) >= 16}


def near_selection(tiles, point):
    return any(abs((i % 16 + .5) / 16 - point[0]) <= .22 and
               abs((i // 16 + .5) / 16 - point[1]) <= .22 for i, _ in tiles)


def access_reference(saved, primitive, target, previous, current, revision):
    """Return the retained close request and, at most once, its original camera photo."""
    if primitive not in ('close', 'open'):
        return saved, None
    target = target or {}
    before = previous.get(target.get('image_ref'))
    point = target.get('point')
    if not before or not valid_point(point):
        return saved, None
    if primitive == 'open' and (not saved or before['view'] != saved['frame']['view']):
        return saved, None
    after = next(f for f in current if f['view'] == before['view'])
    start, end = signature(load_rgb(before)), signature(load_rgb(after))
    if primitive == 'close':
        change = changed_tiles(start, end)
        if 2 <= len(change) <= len(start) / 2 and near_selection(change, point):
            return {'frame': before, 'revision': revision, 'point': list(point),
                    'before_close': start, 'after_close': end}, None
        return None, None
    # Compare the two directions of the change. A static view, a global camera
    # shift, or a different moving region supplies no basis for a comparison.
    closing = changed_tiles(saved['before_close'], saved['after_close'])
    opening = changed_tiles(end, start)
    common = closing & opening
    aligned = (distance(saved['before_close'], end) <= 8 and distance(saved['after_close'], start) <= 8)
    if (aligned and len(common) >= 2 and len(common) >= .7 * len(closing | opening)
            and near_selection(common, saved['point']) and near_selection(common, point)):
        return None, saved
    return saved, None
