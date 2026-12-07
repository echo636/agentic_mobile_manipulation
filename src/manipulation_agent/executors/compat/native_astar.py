"""OmniGibson 3.9.2's map A*, with lazily populated distance scores."""
import heapq
import math


def endpoint_route(start, grid_waypoints, endpoint, grid_length):
    """Join a native grid route to the actual endpoints for the symbolic base."""
    if grid_length == 0:
        # A* returned a single cell. Its world-space grid point is not a
        # waypoint to visit and retrace. Physics also jitters a stationary
        # base by micrometres, which cannot define a travel heading.
        if math.dist(start, endpoint) <= 0.0001:
            return [endpoint]
        return [start, endpoint]
    return [start, *grid_waypoints, endpoint]


def astar(search_map, start, goal, eight_connected=True):
    """Preserve native neighbors, costs and heap tie-breaking without a full-grid dict."""
    import torch

    offsets = [(1, 0), (-1, 0), (0, 1), (0, -1)]
    if eight_connected:
        offsets += [(1, 1), (-1, -1), (1, -1), (-1, 1)]
    rows, cols = search_map.shape
    open_set = [(0, start)]
    came_from = {}
    visited = set()
    # Native code constructs a tensor pair and Python dict entry for every
    # map cell, even for a one-cell move. Missing scores already mean infinity.
    g_score = {start: 0}
    while open_set:
        _, current = heapq.heappop(open_set)
        visited.add(current)
        if current == goal:
            path = [current]
            while current in came_from:
                current = came_from[current]
                path.append(current)
            return torch.tensor(path[::-1])
        for dx, dy in offsets:
            neighbor = (current[0] + dx, current[1] + dy)
            if not (0 <= neighbor[0] < rows and 0 <= neighbor[1] < cols):
                continue
            if search_map[neighbor] == 0 or neighbor in visited:
                continue
            cost = 1 if dx == 0 or dy == 0 else math.sqrt(2)
            tentative = g_score[current] + cost
            if tentative < g_score.get(neighbor, math.inf):
                came_from[neighbor] = current
                g_score[neighbor] = tentative
                distance = math.sqrt((neighbor[0] - goal[0]) ** 2 + (neighbor[1] - goal[1]) ** 2)
                heapq.heappush(open_set, (tentative + distance, neighbor))
    return None


def nearby_floor_cells(occupancy, source, clicked, snap_cells):
    """Walkable endpoints near the click, reachable without a long detour on the native 8-neighbor grid.

    Allow a local diversion by the snap radius on the way in and back. Use the
    unobstructed grid distance so diagonal rasterization consumes no detour allowance.
    Exact walkable clicks never require this search.
    """
    import numpy as np

    rows, cols = occupancy.shape
    reach = math.ceil(snap_cells) + 1  # cells straddling the continuous snap circle
    r, c = clicked
    lo_r, hi_r = max(0, r-reach), min(rows, r+reach+1)
    lo_c, hi_c = max(0, c-reach), min(cols, c+reach+1)
    if lo_r >= hi_r or lo_c >= hi_c or not occupancy[lo_r:hi_r, lo_c:hi_c].any():
        return np.empty((0, 2), dtype=np.intp)

    dy, dx = sorted((abs(source[0]-r), abs(source[1]-c)))
    diagonal = math.sqrt(2)
    budget = dx + (diagonal-1)*dy + 2*snap_cells
    neighbors = ((-1,0,1), (1,0,1), (0,-1,1), (0,1,1),
                 (-1,-1,diagonal), (-1,1,diagonal), (1,-1,diagonal), (1,1,diagonal))
    pending = [(0., *source)]
    best = {source: 0.}
    result = []
    while pending:
        distance, y, x = heapq.heappop(pending)
        if distance != best[y, x]:
            continue
        if lo_r <= y < hi_r and lo_c <= x < hi_c and occupancy[y, x]:
            result.append((y, x))
        for dr, dc, cost in neighbors:
            yy, xx = y+dr, x+dc
            if not (0 <= yy < rows and 0 <= xx < cols and occupancy[yy, xx]):
                continue
            walked = distance + cost
            # Lower bound to any remaining candidate in the click's neighborhood.
            remaining = max(lo_r-yy, yy-hi_r+1, lo_c-xx, xx-hi_c+1, 0)
            if walked+remaining <= budget and walked < best.get((yy, xx), math.inf):
                best[yy, xx] = walked
                heapq.heappush(pending, (walked, yy, xx))
    return np.asarray(result, dtype=np.intp).reshape(-1, 2)


def install_sparse_native_astar():
    from omnigibson.maps import traversable_map

    # Keep TraversableMap's erosion, coordinates, waypoints and path length.
    # Only its search helper changes; other native planners are untouched.
    traversable_map.astar = astar
    return {'status': 'configured', 'scope': 'process_local_TraversableMap_astar',
            'change': 'allocate_distance_scores_only_for_discovered_cells',
            'native_neighbors_costs_tie_breaking_and_paths': 'preserved'}


def sync_open_door_map(backend):
    """Remove only opened doors' baked footprints from the native static map.

    The asset's no-door image supplies the floor underneath each doorway.
    Closed doors retain the original map. This changes neither collision
    geometry nor native erosion / A*, and does not project movable clutter.
    """
    scene = backend.env.scene
    trav = scene.trav_map
    cache = getattr(backend, '_native_door_map_cache', None)
    if cache is None:
        doors = [obj for obj in scene.objects if obj.fixed_base and 'door' in obj.category]
        if not doors:
            backend._native_door_map_cache = ([], [])
            return []
        import cv2
        from pathlib import Path
        from omnigibson.object_states import Open
        from omnigibson.utils.asset_utils import get_scene_path
        from omnigibson.utils.transform_utils import quat2mat

        originals = [floor.clone() for floor in trav.floor_map]
        no_door = {}
        patches = []
        for obj in doors:
            if Open not in obj.states:
                continue
            pos, quat = obj.get_position_orientation()
            rotation = quat2mat(quat)
            center = pos + rotation @ obj.scaled_bbox_center_in_base_frame
            half = rotation.abs() @ (obj.native_bbox * obj.scale) / 2
            floor = min(range(len(originals)), key=lambda i: abs(float(center[2]-half[2])-trav.floor_heights[i]))
            if floor not in no_door:
                path = Path(get_scene_path(scene.scene_model)) / 'layout' / f'floor_trav_no_door_{floor}.png'
                pixels = cv2.imread(str(path), cv2.IMREAD_GRAYSCALE) if path.is_file() else None
                if pixels is not None:
                    pixels = cv2.resize(pixels, tuple(reversed(originals[floor].shape)))
                    pixels[pixels < 255] = 0
                    pixels = backend.torch.as_tensor(pixels)
                no_door[floor] = pixels
            if no_door[floor] is None:
                continue
            lo = trav.world_to_map((center-half)[:2]-trav.map_resolution).tolist()
            hi = trav.world_to_map((center+half)[:2]+trav.map_resolution).tolist()
            window = tuple(slice(min(size, max(0, low)), min(size, max(0, high+2)))
                           for low, high, size in zip(lo, hi, originals[floor].shape))
            original = originals[floor][window]
            opened = backend.torch.maximum(original, no_door[floor][window])
            patches.append((obj.states[Open], obj.name, floor, window, opened))
        cache = backend._native_door_map_cache = (originals, patches)
    originals, patches = cache
    for floor in {patch[2] for patch in patches}:
        trav.floor_map[floor] = originals[floor].clone()
    opened_doors = []
    for state, name, floor, window, opened in patches:
        if state.get_value():
            trav.floor_map[floor][window] = opened
            opened_doors.append(name)
    return opened_doors


def sync_added_fixture_map(backend):
    """Block fixed supports that a task added after the scene's static map was baked.

    The native traversability image only knows the authored scene. A custom
    task's fixed work surface would otherwise be selected as a standing cell,
    and the single endpoint transfer would put the base inside it. Only the
    declared fixtures' footprints are cleared; movable clutter, doors and the
    native erosion / A* are unchanged. Call after ``sync_open_door_map``, which
    rewrites the floors it patches.
    """
    names = getattr(backend, '_native_map_added_fixtures', None)
    if not names:
        return []
    scene = backend.env.scene
    trav = scene.trav_map
    cache = getattr(backend, '_native_fixture_map_cache', None)
    if cache is None:
        cache = []
        for name in names:
            obj = scene.object_registry('name', name, None)
            if obj is None:
                continue
            low, high = obj.aabb
            floor = min(range(len(trav.floor_heights)),
                        key=lambda i: abs(float(low[2])-trav.floor_heights[i]))
            floor_z = float(trav.floor_heights[floor])
            # A mat-like support does not obstruct the base; an overhead one neither.
            if float(high[2]) <= floor_z+.1 or float(low[2]) >= floor_z+1.5:
                continue
            first = trav.world_to_map(low[:2]).tolist()
            second = trav.world_to_map(high[:2]).tolist()
            window = tuple(slice(min(size, max(0, min(a, b))), min(size, max(0, max(a, b)+1)))
                           for a, b, size in zip(first, second, trav.floor_map[floor].shape))
            cache.append((name, floor, window))
        backend._native_fixture_map_cache = cache
    for _, floor, window in cache:
        trav.floor_map[floor][window] = 0
    return [name for name, _, _ in cache]

