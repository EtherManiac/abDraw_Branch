"""A bounded rectilinear visibility router for explicit agent operations."""
from heapq import heappop, heappush
from itertools import count

from layout_geometry import motion_hits, near_junction, relation, segments


def simplify(points):
    result = []
    for p in points:
        if result and p == result[-1]:
            continue
        if len(result) >= 2:
            a, b = result[-2:]
            if any(a[i] == b[i] == p[i] and (b[1-i]-a[1-i])*(p[1-i]-b[1-i]) >= 0
                   for i in (0, 1)):
                result.pop()
        result.append(p)
    return result


def route(start, end, obstacles, existing, page, *, clearance, bend_cost, crossing_cost,
          minimum_span=0, max_states=20000, accept=None):
    """Return an orthogonal path or None. Existing segment contacts are forbidden."""
    def step(a, b):
        if any(motion_hits(a, b, box) for box in obstacles):
            return None
        crosses = 0
        for c, d in existing:
            kind = relation(a, b, c, d)
            if kind in ("contact", "overlap") or near_junction(a, b, c, d):
                return None
            axis = 0 if a[1] == b[1] else 1
            if c[1-axis] == d[1-axis] and abs(a[1-axis]-c[1-axis]) < clearance - 1e-6:
                p, q = sorted((a[axis], b[axis]))
                r, s = sorted((c[axis], d[axis]))
                if min(q, s) - max(p, r) > 1e-6:
                    return None
            crosses += kind == "crossing"
        return distance(a, b) + crosses * crossing_cost

    def distance(a, b):
        return abs(a[0]-b[0]) + abs(a[1]-b[1])

    def score(points):
        points = simplify(points)
        costs = [step(a, b) for a, b in segments(points)]
        if None in costs or not any(distance(a, b) >= minimum_span for a, b in segments(points)):
            return None
        return sum(costs) + bend_cost * max(0, len(points)-2), points

    sx, sy = start
    ex, ey = end
    xs = {sx, ex, page.left, page.right}
    ys = {sy, ey, page.top, page.bottom}
    for box in obstacles:
        xs.update((box.left, box.right))
        ys.update((box.top, box.bottom))
    for a, b in existing:
        xs.update((a[0]-clearance, a[0]+clearance, b[0]-clearance, b[0]+clearance))
        ys.update((a[1]-clearance, a[1]+clearance, b[1]-clearance, b[1]+clearance))
    xs = sorted(x for x in xs if page.left <= x <= page.right)
    ys = sorted(y for y in ys if page.top <= y <= page.bottom)
    if sx not in xs or ex not in xs or sy not in ys or ey not in ys:
        return None

    # Cheap L/Z candidates handle ordinary channels and long breakout runs.
    candidates = [[start, (sx, ey), end], [start, (ex, sy), end]]
    candidates += [[start, (x, sy), (x, ey), end] for x in xs]
    candidates += [[start, (sx, y), (ex, y), end] for y in ys]
    valid = [result for points in candidates if (result := score(points)) is not None]
    for _, points in sorted(valid):
        if accept is None or accept(points):
            return points
    if accept is not None:
        return None

    initial = (xs.index(sx), ys.index(sy), -1)
    target = (xs.index(ex), ys.index(ey))
    serial = count()
    queue = [(distance(start, end), next(serial), initial)]
    costs, prior = {initial: 0}, {}
    visited = set()
    while queue and len(visited) < max_states:
        _, _, state = heappop(queue)
        if state in visited:
            continue
        visited.add(state)
        i, j, direction = state
        if (i, j) == target:
            path = []
            while state is not None:
                path.append((xs[state[0]], ys[state[1]]))
                state = prior.get(state)
            result = score(list(reversed(path)))
            return result[1] if result else None
        here = (xs[i], ys[j])
        for di, dj, axis in ((1, 0, 0), (-1, 0, 0), (0, 1, 1), (0, -1, 1)):
            ix, iy = i+di, j+dj
            if not (0 <= ix < len(xs) and 0 <= iy < len(ys)):
                continue
            there = (xs[ix], ys[iy])
            edge = step(here, there)
            if edge is None:
                continue
            total = costs[state] + edge + (bend_cost if direction not in (-1, axis) else 0)
            neighbor = (ix, iy, axis)
            if total < costs.get(neighbor, float("inf")):
                costs[neighbor], prior[neighbor] = total, state
                heappush(queue, (total+distance(there, end), next(serial), neighbor))
    return None
