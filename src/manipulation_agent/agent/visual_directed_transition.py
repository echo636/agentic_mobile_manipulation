"""Find a repeated departure and arrival using only the robot's four RGB images."""
def directed_repeat(history, before_features, after_features, score):
    # The existing four-camera landmark scorer requires features from multiple views.
    # Adjacent moves can simply continue a journey; leave one intervening move.
    for item in reversed(history[:-1]):
        start = score(before_features, item['before'])
        if start < 32:
            continue
        end = score(after_features, item['after'])
        if end < 32:
            continue
        # A static view or the opposite direction cannot distinguish this transition.
        if score(before_features, item['after']) >= start or score(after_features, item['before']) >= end:
            continue
        return item
    return None
