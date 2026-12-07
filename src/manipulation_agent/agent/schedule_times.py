"""Exact, conservative comparisons of schedule clocks over nonnegative time intervals."""
from collections import Counter


class ComparisonLimit(Exception):
    """The symbolic comparison exhausted its work budget."""


def bounds(raw):
    if raw is None:
        return 0, None
    if type(raw) is int and raw >= 0:
        return raw, raw
    if isinstance(raw, dict) and raw.keys() == {'min_s', 'max_s'}:
        low, high = raw['min_s'], raw['max_s']
        if type(low) is int and low >= 0 and (high is None or type(high) is int and high >= low):
            return low, high
    raise ValueError('Expected nonnegative seconds, null, or an ordered min_s/max_s interval')


def terms(clock):
    # Each clock is a maximum of affine terms (constant, sorted parameter ids with multiplicity).
    return ((clock, ()),) if isinstance(clock, int) else clock


def add_duration(clock, duration):
    if isinstance(clock, int) and isinstance(duration, int):
        return clock + duration
    # Each primitive duration is a constant or a single parameter, never a maximum.
    value, symbols = terms(duration)[0]
    return tuple((base + value, tuple(sorted(ids + symbols))) for base, ids in terms(clock))


class TimeDomain:
    def __init__(self):
        self.parameters = []
        self.comparisons = 0

    def duration(self, source, interval):
        low, high = interval
        if low == high:
            return low
        idx = len(self.parameters)
        self.parameters.append(dict(source=source, min_s=low, max_s=high))
        return ((0, (idx,)),)

    def term_le(self, left, right):
        self.comparisons += 1
        if self.comparisons > 1_000_000:
            raise ComparisonLimit()
        a, keys = left
        b, other = right
        if keys == other:
            return a <= b
        # Upper bound on left minus right. Identical parameters cancel before bounding.
        diff = Counter(keys)
        diff.subtract(other)
        maximum = a - b
        for key, count in diff.items():
            if count:
                edge = self.parameters[key]['max_s' if count > 0 else 'min_s']
                if edge is None:
                    return False
                maximum += count * edge
        return maximum <= 0

    def no_later(self, left, right):
        if isinstance(left, int) and isinstance(right, int):
            return left <= right
        # Sufficient for maxima: each left term has a dominating right term over the entire box.
        return all(any(self.term_le(a, b) for b in terms(right)) for a in terms(left))

    def latest(self, *clocks):
        if all(isinstance(t, int) for t in clocks):
            return max(clocks)
        keep = []
        for clock in clocks:
            for term in terms(clock):
                if any(self.term_le(term, old) for old in keep):
                    continue
                keep = [old for old in keep if not self.term_le(old, term)]
                keep.append(term)
        if len(keep) == 1 and not keep[0][1]:
            return keep[0][0]
        return tuple(keep)

    def describe(self, clock):
        if isinstance(clock, int):
            return clock
        rows = []
        for base, ids in clock:
            counts = Counter(ids)
            rows.append(dict(constant_s=base, coefficients={f't{i}': n for i, n in counts.items()}))
        return {'max_of': rows}

    def metadata(self):
        return {f't{i}': row for i, row in enumerate(self.parameters)}
