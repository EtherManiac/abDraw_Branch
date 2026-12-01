"""Geometry and diagnostics for explicit agent layout operations."""
from dataclasses import dataclass
from itertools import combinations
from math import hypot


@dataclass(frozen=True)
class Box:
    left: float
    top: float
    right: float
    bottom: float

    @classmethod
    def points(cls, points):
        x, y = zip(*points)
        return cls(min(x), min(y), max(x), max(y))

    def __iter__(self):
        return iter((self.left, self.top, self.right, self.bottom))

    @property
    def width(self):
        return self.right - self.left

    @property
    def height(self):
        return self.bottom - self.top

    @property
    def center(self):
        return ((self.left + self.right) / 2, (self.top + self.bottom) / 2)

    def grow(self, amount):
        return Box(self.left-amount, self.top-amount, self.right+amount, self.bottom+amount)

    def overlaps(self, other):
        return (min(self.right, other.right) > max(self.left, other.left) + 1e-6
                and min(self.bottom, other.bottom) > max(self.top, other.top) + 1e-6)

    def contains(self, other):
        return (self.left <= other.left + 1e-6 and self.top <= other.top + 1e-6
                and self.right >= other.right - 1e-6 and self.bottom >= other.bottom - 1e-6)

    def union(self, other):
        return Box(min(self.left, other.left), min(self.top, other.top),
                   max(self.right, other.right), max(self.bottom, other.bottom))


@dataclass(frozen=True)
class Region:
    object_id: int
    kind: str
    box: Box
    name: str = ""


@dataclass(frozen=True)
class Issue:
    type: str
    severity: str
    object_ids: tuple
    region: Box
    explanation: str
    suggestion: str


def motion_hits(a, b, box):
    """True if a segment enters a box interior (including diagonal annotations)."""
    lo, hi = 0., 1.
    for start, end, lower, upper in zip(a, b, (box.left, box.top), (box.right, box.bottom)):
        delta = end - start
        if abs(delta) < 1e-9:
            if not lower + 1e-7 < start < upper - 1e-7:
                return False
            continue
        p, q = sorted(((lower-start)/delta, (upper-start)/delta))
        lo, hi = max(lo, p), min(hi, q)
        if lo + 1e-7 >= hi:
            return False
    return True


def relation(a, b, c, d):
    """Distinguish clean interior crossings from endpoint contacts and overlaps."""
    def cross(u, v):
        return u[0]*v[1] - u[1]*v[0]

    e, f, g = (b[0]-a[0], b[1]-a[1]), (d[0]-c[0], d[1]-c[1]), (c[0]-a[0], c[1]-a[1])
    den = cross(e, f)
    if abs(den) <= 1e-8:
        if abs(cross(g, e)) > 1e-7:
            return None
        axis = 0 if abs(e[0]) > abs(e[1]) else 1
        p, q = sorted((a[axis], b[axis]))
        r, s = sorted((c[axis], d[axis]))
        distance = min(q, s) - max(p, r)
        return "overlap" if distance > 1e-6 else "contact" if abs(distance) <= 1e-6 else None
    t, u = cross(g, f)/den, cross(g, e)/den
    if -1e-7 <= t <= 1+1e-7 and -1e-7 <= u <= 1+1e-7:
        return "crossing" if 1e-7 < t < 1-1e-7 and 1e-7 < u < 1-1e-7 else "contact"
    return None


def segments(points):
    return [(a, b) for a, b in zip(points, points[1:]) if hypot(b[0]-a[0], b[1]-a[1]) > 1e-6]


def point_distance(p, a, b):
    dx, dy = b[0]-a[0], b[1]-a[1]
    if not (dx or dy):
        return hypot(p[0]-a[0], p[1]-a[1])
    t = min(1, max(0, ((p[0]-a[0])*dx+(p[1]-a[1])*dy)/(dx*dx+dy*dy)))
    return hypot(p[0]-a[0]-t*dx, p[1]-a[1]-t*dy)


def near_junction(a, b, c, d, tolerance=2.5):
    return (min(point_distance(a, c, d), point_distance(b, c, d),
                point_distance(c, a, b), point_distance(d, a, b)) <= tolerance)


def text_box(exporter, value, x, y, size, *, bold=False, italic=False, anchor="la", align="left"):
    """Use the same Pillow font resolver and anchor fallback as PNG export."""
    from PIL import Image, ImageDraw

    draw = ImageDraw.Draw(Image.new("L", (1, 1)))
    font = exporter._font(int(size), bold, italic)
    try:
        bounds = draw.textbbox((x, y), str(value), font=font, anchor=anchor, align=align)
    except (ValueError, TypeError):
        bounds = draw.textbbox((x, y), str(value), font=font, align=align)
    return Box(*bounds).grow(1)


def spatial_pairs(regions):
    """Sweep by left boundary and emit overlapping region pairs."""
    ordered = sorted(regions, key=lambda r: r.box.left)
    active = []
    for region in ordered:
        active = [prior for prior in active if prior.box.right > region.box.left]
        for prior in active:
            if prior.box.overlaps(region.box):
                yield prior, region
        active.append(region)
