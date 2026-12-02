"""Summarize repeated public tool requests even when the base changes viewpoint."""

def example(record):
    return {field: record[field] for field in ('revision', 'action', 'image_ref', 'point',
                                               'returned_image_ref', 'controller_status')}

def interval(count, first):
    if count < first or count % first:
        return False
    multiple = count // first
    return not multiple & (multiple - 1)

def recent_sequence(records, allowed):
    """A missing robot revision ends the sequence; it may represent another action."""
    seq = []
    next_revision = records[-1]['revision'] + 1
    for record in reversed(records):
        if record['revision'] + 1 != next_revision or not allowed(record):
            break
        seq.append(record)
        next_revision = record['revision']
    return list(reversed(seq))

def pattern_summary(records):
    current = records[-1]
    action = current['action']
    if current['controller_status'] == 'not_executed' and action in ('open', 'close', 'grasp'):
        seq = recent_sequence(records, lambda r: r['action'] == 'navigate_to' or
                              (r['action'] == action and r['controller_status'] == 'not_executed'))
        requests = [r for r in seq if r['action'] == action]
        if interval(len(requests), 2):
            return dict(observation=f"The controller did not start {len(requests)} recent {action} requests. "
                        "The examples pair each selection with the returned view.",
                        examples=[example(requests[0]), example(requests[-1])])
    if action == 'close':
        seq = recent_sequence(records, lambda r: r['action'] in ('open','close','navigate_to'))
        toggles = [r for r in seq if r['action'] != 'navigate_to']
        pairs = []
        while len(toggles) >= 2 and [r['action'] for r in toggles[-2:]] == ['open','close']:
            pairs.append(toggles[-2])
            del toggles[-2:]
        if interval(len(pairs), 3):
            return dict(observation=f"You have requested {len(pairs)} consecutive open/close pairs during exploration. "
                        "Compare the returned open views to tell which interiors or branches you have inspected.",
                        examples=[example(pairs[-1]),example(pairs[0])])
    if action in ('open', 'navigate_to'):
        seq = recent_sequence(records, lambda r: r['action'] == action)
        threshold = 5 if action == 'open' else 8
        if interval(len(seq), threshold):
            message = ("The returned views can help distinguish already inspected panels." if action == 'open' else
                       "The first departure and the latest arrival are available to compare against your intended route.")
            return dict(observation=f"Your last {len(seq)} physical requests were all {action}. {message}",
                        examples=[example(seq[0]),example(seq[-1])])
    return None
