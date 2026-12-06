"""Project declared DAG edges onto the work the actor still considers pending."""


def remaining_dependencies(nodes, satisfied, replaced, completed):
    """Reopen incoming edges for retained work. An explicit upsert replaces its inputs."""
    remaining = []
    stored = {}
    for key, node in nodes.items():
        if key in completed:
            continue
        parents = node['after']
        if key in satisfied and key not in replaced:
            parents = list(dict.fromkeys([*parents, *satisfied[key]]))
        pending = [parent for parent in parents if parent not in completed]
        already_done = [parent for parent in parents if parent in completed]
        if already_done:
            stored[key] = already_done
        remaining.append({**node, 'after': pending})
    return remaining, stored


def carried_dependencies(nodes, satisfied, completed):
    """A full replan supplies all live edges. Retain dormant edges to omitted completed work."""
    stored = {}
    for key in nodes:
        parents = [parent for parent in satisfied.get(key, ()) if parent in completed]
        if parents:
            stored[key] = parents
    return stored
