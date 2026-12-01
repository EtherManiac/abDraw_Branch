"""High-level assemblies, routing, harness graphics, and drawing quality."""
from dataclasses import dataclass
from itertools import combinations
from math import ceil
from types import SimpleNamespace

from abdraw import WIRES, _grid
from canvas_manager import CanvasManager, LINE_TYPES, block_arrow_points
from file_manager import FileManager
from layout_geometry import Box, Issue, Region, motion_hits, near_junction, relation, segments, spatial_pairs, text_box
from layout_router import route, simplify
from shapes import PORT_OUTWARD


@dataclass(frozen=True)
class Preferences:
    margin: int = 48
    padding: int = 18
    gap: int = 36
    channel: int = 230
    pin_spacing: int = 22
    clearance: int = 12
    bend_cost: int = 22
    crossing_cost: int = 125
    image_width: int = 320
    font_size: int = 13
    max_search_states: int = 12000
    direction: str = "horizontal"


class Diagram:
    """Persistent relationships on an otherwise ordinary native sheet."""

    def __init__(self, sheet, preferences=None):
        self.sheet = sheet
        self.p = preferences or Preferences()
        self.state = sheet.properties.setdefault("agent_layout", {})
        self.assemblies = self.state.setdefault("assemblies", {})
        self.routes = self.state.setdefault("routes", {})
        self.permitted = self.state.setdefault("permitted_overlaps", [])
        app = SimpleNamespace(snap_to_grid=True, grid_spacing=20, theme="light")
        self.cm = CanvasManager(app)
        app.canvas_manager = self.cm
        self.exporter = FileManager(app)
        self._routing_issues = []

    def _obj(self, obj):
        return self.sheet.get(obj)

    def _record(self, obj):
        return self.assemblies[str(self._obj(obj).shape_id)]

    def _measure(self, value, size, **style):
        return text_box(self.exporter, value, 0, 0, size, **style)

    def assembly(self, title, *, image=None, components=(), at=None, locked=False,
                 cluster=None, column=None, image_width=None, **style):
        x, y = at or (self.p.margin, self.p.margin)
        style.setdefault("fill_color", "#f5f7f9")
        body = self.sheet.block(x, y, 160, 80, label=title, label_bold=True,
                                label_size=self.p.font_size + 3, **style)
        self.adopt(body, locked=locked, cluster=cluster, column=column, placed=at is not None)
        if image is not None:
            photo = self.sheet.image(image, x, y, width=image_width or self.p.image_width)
            self.adopt_child(body, photo, role="image")
        for component in components:
            self.component(body, **component) if isinstance(component, dict) else self.component(body, component)
        self.fit(body)
        return body

    def pcb(self, title, image, **options):
        return self.assembly(title, image=image, **options)

    def panel(self, title, components, **options):
        return self.assembly(title, components=components, **options)

    def adopt(self, body, children=(), *, locked=False, cluster=None, column=None, placed=True):
        body = self._obj(body)
        if body.shape_type != "rectangle":
            raise ValueError("An assembly needs an electrical rectangle.")
        self.assemblies[str(body.shape_id)] = {
            "children": {}, "auto_pins": [], "locked": locked, "placed": placed,
            "cluster": cluster, "column": column, "minimum": [0, 0],
        }
        for child in children:
            self.adopt_child(body, child)
        return body

    def adopt_child(self, assembly, child, *, role=None):
        child = self._obj(child)
        parent = self._obj(assembly)
        if child is parent or child.shape_type in LINE_TYPES or child.ports:
            raise ValueError("An assembly child must be a graphical object without electrical pins.")
        if str(child.shape_id) in self.assemblies or any(
                str(child.shape_id) in rec["children"] for rec in self.assemblies.values()):
            raise ValueError("A graphical child may have only one assembly owner.")
        role = role or ("image" if child.shape_type == "image" else "graphic")
        x0, y0, x1, y1 = child.get_bounds()
        self._record(parent)["children"][str(child.shape_id)] = {
            "role": role, "offset": [x0 - parent.x1, y0 - parent.y1],
            "size": [x1-x0, y1-y0],
        }
        return child

    def component(self, assembly, name, *, kind="rectangle", **style):
        owner = self._obj(assembly)
        size = self.p.font_size
        width = max(92, self._measure(name, size).width + 25)
        height = max(34, self._measure(name, size).height + 14)
        style.setdefault("fill_color", "#ffffff")
        child = self.sheet.add(kind, owner.x1, owner.y1, owner.x1+width, owner.y1+height,
                               label=name, label_size=size, **style)
        return self.adopt_child(owner, child, role="component")

    def interface(self, assembly, name, side=None, *, position=None, **options):
        body = self._obj(assembly)
        # A side can be specified while its position remains automatic.
        pin = self.sheet.add_pin(body, name, side or "R", position=position, **options)
        if position is None:
            self._record(body)["auto_pins"].append({"name": name, "side": side})
        return pin

    def auto_pin(self, assembly, name, side=None):
        body = self._obj(assembly)
        if not any(p["name"] == name for p in body.ports):
            raise KeyError(name)
        entries = self._record(body)["auto_pins"]
        entries[:] = [entry for entry in entries if entry["name"] != name]
        entries.append({"name": name, "side": side})

    def _pitch(self, body):
        pitch = self.p.pin_spacing
        for key, record in self.routes.items():
            if record.get("harness") and (wire := self.sheet.shapes.get(int(key))):
                if any(ref["target_id"] == body.shape_id for ref in wire.connections):
                    _, spacing = self._breakout_size(record)
                    count = len(record["conductors"])
                    pitch = max(pitch, max(20, (count-1)*spacing) + 2*self.p.font_size + 14)
        return pitch

    def _pin_text(self, pin):
        return self._measure(pin["name"], 9) if not pin.get("hide_label") else Box(0, 0, 0, 0)

    def fit(self, assembly):
        """Size and reflow children, reserving named pin and title clearance."""
        body, rec = self._obj(assembly), self._record(assembly)
        pad = self.p.padding
        sides = {side: body.ports_on_side(side) for side in PORT_OUTWARD}
        title = self._measure(body.label or "", body.label_size, bold=body.label_bold,
                              italic=body.label_italic)
        left, right = [pad + max((self._pin_text(p).width + abs(p.get("label_offset_x", 0)) + 8
                                 for p in sides[s]), default=0) for s in "LR"]
        top = pad + title.height + 12
        if sides["T"]:
            top += max(self._pin_text(p).height + abs(p.get("label_offset_y", 0))
                       for p in sides["T"]) + 16
        bottom = pad + (max(self._pin_text(p).height + abs(p.get("label_offset_y", 0))
                             for p in sides["B"]) + 10 if sides["B"] else 0)
        entries = [(self.sheet.shapes[int(key)], item) for key, item in rec["children"].items()
                   if int(key) in self.sheet.shapes]
        components = [(child, item) for child, item in entries if item["role"] == "component"]
        pin_side = {p["name"]: p.get("side", "L") for p in body.ports}
        role_sides = {pin_side.get(child.label) for child, _ in components}
        aligned_rows = len(components) >= 4 and role_sides in ({"L"}, {"R"}) and not any(
            item["role"] == "image" for _, item in entries)
        columns = 1 if aligned_rows else min(3, max(1, ceil(len(components) ** .5)))
        cell_w = max((item["size"][0] for _, item in components), default=0)
        cell_h = max((item["size"][1] for _, item in components), default=0)
        gap = 12
        pitch = self._pitch(body)
        pin_height = max(len(sides["L"]), len(sides["R"]))*pitch
        images = {}
        for child, item in entries:
            if item["role"] == "image":
                w, h = item["size"]
                # A tall connector bank creates space for a larger inset.
                # Cap growth so a very dense bank cannot dominate the width.
                factor = max(1., min(1.7, (pin_height-2*pad)/h)) if h and not components else 1.
                images[child.shape_id] = (w*factor, h*factor)
        content_w = max([96, cell_w*columns + gap*(columns-1)] + [w for w, _ in images.values()])
        used = 0
        placements = {}
        for child, item in entries:
            if item["role"] == "image":
                w, h = images[child.shape_id]
                placements[child.shape_id] = ((content_w-w)/2, used, w, h)
                used += h + gap
        for i, (child, _) in enumerate(components):
            col, row = i % columns, i // columns
            placements[child.shape_id] = (col*(cell_w+gap), used+row*(cell_h+gap), cell_w, cell_h)
        if components:
            used += ceil(len(components)/columns)*(cell_h+gap)-gap
        for child, item in entries:
            if item["role"] not in ("image", "component"):
                x, y = item["offset"]
                w, h = item["size"]
                # Explicit graphical annotations retain their local coordinates.
                content_w = max(content_w, x+w-left)
                used = max(used, y+h-top)
        width = max(left+content_w+right, title.width+2*pad, rec["minimum"][0],
                    *(len(pins)*max([pitch] + [self._pin_text(p).width+12 for p in pins])+2*pad
                      for pins in (sides["T"], sides["B"])))
        height = max(top+used+bottom, top+bottom+pin_height,
                     rec["minimum"][1])
        self.sheet.resize(body, ceil(width), ceil(height))
        title_y = pad + title.height/2 + (top-pad-title.height-12 if sides["T"] else 0)
        self.sheet.modify(body, label_offset_y=title_y-height/2)
        x_shift = max(0, (width-left-right-content_w)/2)
        for child, item in entries:
            if child.shape_id in placements:
                x, y, w, h = placements[child.shape_id]
                if len(images) == 1 and child.shape_id in images and not components:
                    y = max(0, (height-top-bottom-h)/2)
                self.sheet.move(child, body.x1+left+x_shift+x, body.y1+top+y)
                self.sheet.resize(child, w, h)
        rec["pin_band"] = [top, bottom]
        rec["aligned_rows"] = aligned_rows
        return body

    def move(self, assembly, x, y, *, reroute=True):
        body, rec = self._obj(assembly), self._record(assembly)
        dx, dy = x-body.x1, y-body.y1
        self.sheet.move(body, x, y)
        for child_id in rec["children"]:
            child = self.sheet.shapes.get(int(child_id))
            if child is not None:
                self.sheet.move(child, child.x1+dx, child.y1+dy)
        rec["placed"] = True
        if reroute:
            self.route()

    def resize(self, assembly, width, height):
        self._record(assembly)["minimum"] = [width, height]
        self.fit(assembly)
        self.place_pins()
        self.route()

    def group(self, name, assemblies, *, column=None):
        for body in assemblies:
            record = self._record(body)
            record["cluster"] = name
            if column is not None:
                record["column"] = column

    def lock(self, assembly, locked=True):
        self._record(assembly)["locked"] = locked

    def align(self, assemblies, edge="top"):
        assemblies = list(assemblies)
        if edge not in ("top", "bottom", "left", "right"):
            raise ValueError("Alignment edge must be top, bottom, left, or right.")
        boxes = [Box(*self._obj(obj).get_bounds()) for obj in assemblies]
        if not boxes:
            return
        target = getattr(boxes[0], edge)
        for obj, box in zip(assemblies, boxes):
            if not self._record(obj)["locked"]:
                diff = target-getattr(box, edge)
                self.move(obj, box.left+(diff if edge in ("left", "right") else 0),
                          box.top+(diff if edge in ("top", "bottom") else 0), reroute=False)
        self.place_pins()
        self.route()

    def distribute(self, assemblies, *, direction="row", gap=None):
        if direction not in ("row", "column"):
            raise ValueError("Distribution direction must be row or column.")
        assemblies = list(assemblies)
        if not assemblies:
            return
        x, y, _, _ = self._obj(assemblies[0]).get_bounds()
        gap = self.p.gap if gap is None else gap
        for obj in assemblies:
            if not self._record(obj)["locked"]:
                self.move(obj, x, y, reroute=False)
            box = Box(*self._obj(obj).get_bounds())
            if direction == "row":
                x = box.right+gap
            else:
                y = box.bottom+gap
        self.place_pins()
        self.route()

    def connect(self, start, end, *, name=None, waypoints=(), **style):
        obj = self.sheet.wire(start, end, waypoints=waypoints, net_name=name, **style)
        self.routes[str(obj.shape_id)] = {"auto": not bool(waypoints),
                                          "auto_label": not any(k in style for k in
                                                                ("net_label_dx", "net_label_dy", "net_label_t"))}
        return obj

    def harness(self, identifier, start, end, *, conductors=(), spacing=19, **style):
        obj = self.connect(start, end, name=identifier, bus=True, **style)
        try:
            return self.adopt_harness(obj, identifier, conductors=conductors, spacing=spacing,
                                      auto=self.routes[str(obj.shape_id)]["auto"])
        except Exception:
            self.sheet.shapes.pop(obj.shape_id, None)
            self.routes.pop(str(obj.shape_id), None)
            raise

    def adopt_harness(self, wire, identifier, *, conductors=(), spacing=19, auto=True):
        obj = self._obj(wire)
        if any(rec.get("harness") == identifier for rec in self.routes.values()):
            raise ValueError(f"Harness identifier already exists: {identifier}")
        if (not identifier or spacing <= 0 or obj.shape_type not in ("ortho_line", "ortho_arrow")
                or self._endpoints(obj) is None or obj.annotation):
            raise ValueError("Harness needs an identifier, two named bindings and positive spacing.")
        obj.bus, obj.net_name = True, identifier
        self.routes[str(obj.shape_id)] = dict(auto=auto, harness=identifier, conductors=[],
                                              spacing=spacing, graphics={})
        self.set_conductors(obj, conductors, refresh=False)
        return obj

    def set_conductors(self, harness, conductors, *, refresh=True):
        from PIL import ImageColor

        record = self.routes[str(self._obj(harness).shape_id)]
        values = [dict(name=c) if isinstance(c, str) else dict(c) for c in conductors]
        keys = [c.get("id", c["name"]) for c in values]
        if (not record.get("harness") or any(not isinstance(key, str) or not key for key in keys)
                or len(set(keys)) != len(keys)):
            raise ValueError("Set conductors on a harness, using unique nonempty IDs or names.")
        for conductor in values:
            if not isinstance(conductor["name"], str) or not conductor["name"].strip():
                raise ValueError("Each conductor needs a name.")
            if conductor.get("color"):
                ImageColor.getrgb(conductor["color"])
        record["conductors"] = [dict(c, id=key) for c, key in zip(values, keys)]
        if refresh:
            self.route()

    def add_conductor(self, harness, name, **style):
        record = self.routes[str(self._obj(harness).shape_id)]
        self.set_conductors(harness, [*record["conductors"], dict(name=name, **style)])

    def remove_conductor(self, harness, identifier):
        record = self.routes[str(self._obj(harness).shape_id)]
        self.set_conductors(harness, [c for c in record["conductors"] if c["id"] != identifier])

    def remove_harness(self, harness):
        wire = self._obj(harness)
        record = self.routes.pop(str(wire.shape_id))
        if "graphics" in record:
            self._graphics(wire, record, {})
        self.sheet.delete(wire)

    def _edges(self):
        return [(ref[0]["target_id"], ref[1]["target_id"]) for wire in self.sheet.shapes.values()
                if wire.shape_type in WIRES and not wire.annotation and len(ref := wire.connections) == 2]

    def _ranks(self):
        order = list(map(int, self.assemblies))
        ranks = {i: int(self.assemblies[str(i)]["column"] or 0) for i in order}
        edges = {i: set() for i in order}
        incoming = ranks.fromkeys(order, 0)
        for source, target in set(self._edges()):
            if source in ranks and target in ranks and source != target:
                edges[source].add(target)
                incoming[target] += 1
        pending = list(order)
        while pending:
            source = next((i for i in pending if not incoming[i]), pending[0])
            pending.remove(source)
            for target in edges[source]:
                if target in pending:
                    if self.assemblies[str(target)]["column"] is None:
                        ranks[target] = max(ranks[target], ranks[source]+1)
                    incoming[target] -= 1
        return ranks

    def layout(self, *, incremental=False, fit_page=False):
        """Fit and place assemblies, then place pins, route, and validate."""
        ranks = self._ranks()
        nodes = {i: self.sheet.shapes[i] for i in ranks if i in self.sheet.shapes}
        eligible = {i for i in nodes if not self.assemblies[str(i)]["locked"]
                    and (not incremental or not self.assemblies[str(i)]["placed"])}
        for i in eligible:
            self.fit(i)
        owners = self._owners()
        occupied = [Box(*obj.get_bounds()).grow(self.p.gap/2)
                    for i, obj in self.sheet.shapes.items()
                    if i not in eligible and i not in owners and obj.shape_type not in LINE_TYPES]
        horizontal = self.p.direction != "vertical"
        columns = sorted(set(ranks.values()))
        axis = self.p.margin
        for rank in columns:
            members = [i for i in nodes if ranks[i] == rank]
            members.sort(key=lambda i: (self.assemblies[str(i)]["cluster"] or "", i))
            along = self.p.margin
            extent = 0
            for i in members:
                b = Box(*nodes[i].get_bounds())
                extent = max(extent, b.width if horizontal else b.height)
                if i not in eligible:
                    continue
                while True:
                    x, y = (axis, along) if horizontal else (along, axis)
                    candidate = Box(x, y, x+b.width, y+b.height).grow(self.p.gap/2)
                    hits = [o for o in occupied if o.overlaps(candidate)]
                    if not hits:
                        break
                    along = max((o.bottom if horizontal else o.right) for o in hits) + self.p.gap/2
                self.move(i, x, y, reroute=False)
                occupied.append(candidate)
                along += (b.height if horizontal else b.width) + self.p.gap
            axis += extent+self.p.channel
        self.place_pins(fit_new=eligible)
        self._expand_page()
        self.route()
        self._expand_page()
        if fit_page:
            self.fit_page()
        return self.validate()

    def fit_page(self):
        regions = [r.box for r in self.regions()]
        self.sheet.width = max(200, ceil(max((b.right for b in regions), default=0)+self.p.margin))
        self.sheet.height = max(200, ceil(max((b.bottom for b in regions), default=0)+max(100, self.p.margin)))

    def _expand_page(self):
        regions = [Box(*s.get_bounds()) for s in self.sheet.shapes.values()]
        self.sheet.width = max(self.sheet.width, ceil(max((b.right for b in regions), default=0)+self.p.margin))
        self.sheet.height = max(self.sheet.height, ceil(max((b.bottom for b in regions), default=0)+self.p.margin))

    def place_pins(self, fit_new=()):
        peers = {}
        for wire in self.sheet.shapes.values():
            if wire.shape_type in WIRES and len(wire.connections) == 2 and not wire.annotation:
                a, b = wire.connections
                for source, target in ((a, b), (b, a)):
                    obj = self.sheet.shapes.get(target["target_id"])
                    if obj is not None:
                        order = next((i for i, p in enumerate(obj.ports)
                                      if p["name"] == target.get("port_name")), 0)
                        peers[(source["target_id"], source.get("port_name"))] = (*Box(*obj.get_bounds()).center, order)
        for key, rec in self.assemblies.items():
            if int(key) not in self.sheet.shapes:
                continue
            body = self.sheet.shapes[int(key)]
            center = Box(*body.get_bounds()).center
            pins = {p["name"]: p for p in body.ports}
            auto = {entry["name"]: entry for entry in rec["auto_pins"] if entry["name"] in pins}
            for name, entry in auto.items():
                target = peers.get((body.shape_id, name))
                if entry["side"]:
                    side = entry["side"]
                elif target is not None:
                    dx, dy = target[0]-center[0], target[1]-center[1]
                    side = ("R" if dx >= 0 else "L") if abs(dx) >= abs(dy) else ("B" if dy >= 0 else "T")
                else:
                    side = pins[name].get("side", "R")
                pins[name]["side"] = side
            if body.shape_id in fit_new:
                self.fit(body)
            for side in PORT_OUTWARD:
                ordered = [p for p in body.ports_on_side(side) if p["name"] in auto]
                horizontal = side in ("T", "B")
                axis = 0 if horizontal else 1
                def neighbor_order(pin):
                    peer = peers.get((body.shape_id, pin["name"]), (*center, 0))
                    return peer[axis], peer[2]

                ordered.sort(key=neighbor_order)
                span = abs((body.x2-body.x1) if horizontal else (body.y2-body.y1))
                if not ordered or not span:
                    continue
                start, end = ([self.p.padding, self.p.padding] if horizontal else
                              rec.get("pin_band", [self.p.padding, self.p.padding]))
                fixed = [p["position"]*span for p in body.ports_on_side(side)
                         if p["name"] not in auto and p.get("position") is not None]
                gap = max([self._pitch(body)] +
                          ([self._pin_text(p).width+10 for p in body.ports_on_side(side)] if horizontal else []))
                low, high = start, max(start, span-end)
                proposed = [(low+high)/2] if len(ordered) == 1 else [
                    low + i*(high-low)/(len(ordered)-1) for i in range(len(ordered))]
                if fixed:
                    available = [x for x in range(ceil(low), int(high)+1, max(1, ceil(gap)))
                                 if all(abs(x-f) >= gap for f in fixed)]
                    if len(available) >= len(ordered):
                        proposed = available[:len(ordered)]
                for pin, value in zip(ordered, proposed):
                    pin["position"] = min(1., max(0., value/span))
            if rec.get("aligned_rows"):
                by_name = {p["name"]: p for p in body.ports}
                for ident, item in rec["children"].items():
                    child = self.sheet.shapes.get(int(ident))
                    if child is not None and item["role"] == "component" and child.label in by_name:
                        _, y = body.port_anchor(child.label)
                        height = child.y2-child.y1
                        top = min(body.y2-height-8, max(body.y1+rec["pin_band"][0], y-height/2))
                        self.sheet.move(child, child.x1, top)
        self.place_titles()

    def place_titles(self):
        """Keep assembly titles inside a measured free strip."""
        with _grid(20):
            for ident, rec in self.assemblies.items():
                body = self.sheet.shapes.get(int(ident))
                if body is None or not body.label:
                    continue
                bounds = Box(*body.get_bounds())
                occupied = [r.box for r in self._text_regions(body) if r.kind == "pin_label"]
                for child_id in rec["children"]:
                    child = self.sheet.shapes.get(int(child_id))
                    if child is not None:
                        occupied.append(Box(*child.get_bounds()).grow(2))
                        occupied.extend(r.box for r in self._text_regions(child))
                cx, cy = bounds.center
                x, y = cx+body.label_offset_x, cy+body.label_offset_y
                candidates = [(x, y)]
                candidates.extend((x, y+offset) for step in range(4, ceil(bounds.height)+1, 4)
                                  for offset in (step, -step)
                                  if bounds.top < y+offset < bounds.bottom)
                for tx, ty in candidates:
                    label = text_box(self.exporter, body.label, tx, ty, body.label_size,
                                     bold=body.label_bold, italic=body.label_italic,
                                     anchor="mm", align=body.label_align)
                    if bounds.contains(label) and not any(label.overlaps(b) for b in occupied):
                        body.label_offset_y = ty-cy
                        break

    def _owners(self):
        owners = {int(child): int(parent) for parent, rec in self.assemblies.items()
                  for child in rec["children"]}
        owners.update({obj_id: int(wire) for wire, rec in self.routes.items()
                       for obj_id in rec.get("graphics", {}).values()})
        return owners

    def _wire_paths(self):
        self.cm.shapes = list(self.sheet.shapes.values())
        self.cm._route_state.clear()
        with _grid(20), self.cm.routing_batch():
            return {obj.shape_id: [tuple(p) for p in self.cm.wire_polyline(obj)]
                    for obj in self.cm.shapes if obj.shape_type in LINE_TYPES}

    @staticmethod
    def _width(obj):
        return obj.width + (3 if obj.bus else 0)

    def _text_regions(self, obj):
        ident = obj.shape_id
        if obj.shape_type == "text" and obj.text:
            align = obj.text_align
            yield Region(ident, "text", text_box(
                self.exporter, obj.text, obj.x1, obj.y1, obj.font_size,
                bold=obj.font_bold, italic=obj.font_italic,
                anchor=self.exporter._anchor({"left": "nw", "center": "n", "right": "ne"}.get(align, "nw")),
                align=align), obj.text)
        if obj.label and obj.shape_type != "text":
            x, y = (obj.x1+obj.x2)/2+obj.label_offset_x, (obj.y1+obj.y2)/2+obj.label_offset_y
            yield Region(ident, "label", text_box(self.exporter, obj.label, x, y,
                         obj.label_size, bold=obj.label_bold, italic=obj.label_italic,
                         anchor="mm", align=obj.label_align), obj.label)
        for pin in obj.ports:
            if not pin.get("hide_label"):
                x, y, anchor = obj.pin_label_position(pin)
                yield Region(ident, "pin_label", text_box(
                    self.exporter, pin["name"], x, y, 9, anchor=self.exporter._anchor(anchor)), pin["name"])
        if obj.shape_type in WIRES and not (obj.params or {}).get("layout_proxy"):
            if obj.net_name and (base := self.cm.net_label_base_point(obj)):
                dx, dy = self.cm.net_label_offset(obj)
                yield Region(ident, "wire_label", text_box(
                    self.exporter, obj.net_name, base[0]+dx, base[1]+dy, 9,
                    italic=True, anchor="mm"), obj.net_name)
            if obj.slice_label and (tap := self.cm.slice_tap_point(obj)):
                dx, dy = self.cm.slice_label_offset(obj)
                yield Region(ident, "wire_label", text_box(
                    self.exporter, obj.slice_label, tap[0]+dx, tap[1]+dy, 9, anchor="mm"), obj.slice_label)

    def regions(self):
        """Export-font text bounds, individual segment bounds, and group bounds."""
        paths = self._wire_paths()
        result = []
        with _grid(20), self.cm.routing_batch():
            for obj in self.sheet.shapes.values():
                if obj.shape_type in LINE_TYPES:
                    if not (obj.params or {}).get("layout_proxy"):
                        path = paths.get(obj.shape_id, ())
                        if obj.shape_type == "block_arrow":
                            path = block_arrow_points(obj)
                        result.extend(Region(obj.shape_id, "bus_segment" if obj.bus else "wire_segment",
                                             Box.points((a, b)).grow(self._width(obj)/2))
                                      for a, b in segments(path))
                elif obj.shape_type != "text":
                    result.append(Region(obj.shape_id, "image" if obj.shape_type == "image" else "body",
                                         Box(*obj.get_bounds()).grow(obj.width/2 if obj.shape_type != "image" else 0)))
                result.extend(self._text_regions(obj))
        owners = self._owners()
        for key, rec in self.assemblies.items():
            ident = int(key)
            bounds = [r.box for r in result if r.object_id == ident or owners.get(r.object_id) == ident]
            if bounds:
                combined = bounds[0]
                for box in bounds[1:]:
                    combined = combined.union(box)
                result.append(Region(ident, "assembly", combined))
        for key, rec in self.routes.items():
            if rec.get("breakout"):
                result.append(Region(int(key), "breakout", Box(*rec["breakout"]), rec["harness"]))
        return result

    def bounds(self, obj, kind=None):
        ident = self._obj(obj).shape_id
        boxes = [r.box for r in self.regions() if r.object_id == ident and (kind is None or r.kind == kind)]
        if not boxes:
            return None
        result = boxes[0]
        for box in boxes[1:]:
            result = result.union(box)
        return result

    def query(self, box, *, kinds=None):
        box = box if isinstance(box, Box) else Box(*box)
        return [r for r in self.regions() if r.box.overlaps(box) and (kinds is None or r.kind in kinds)]

    def permit_overlap(self, first, second):
        pair = sorted((self._obj(first).shape_id, self._obj(second).shape_id))
        if pair not in self.permitted:
            self.permitted.append(pair)

    def _endpoints(self, wire):
        refs = {ref["endpoint"]: ref for ref in wire.connections}
        result = []
        for endpoint in ("start", "end"):
            ref = refs.get(endpoint)
            if not ref or ref["target_id"] not in self.sheet.shapes:
                return None
            body = self.sheet.shapes[ref["target_id"]]
            pin = next((p for p in body.ports if p["name"] == ref.get("port_name")), None)
            if pin is None:
                return None
            result.append((body, body.port_anchor(pin["name"]), PORT_OUTWARD[pin.get("side", "L")]))
        return result

    def _obstacles(self, regions, wire_id):
        owners = self._owners()
        return [r for r in regions if r.object_id != wire_id and owners.get(r.object_id) != wire_id
                and (r.kind == "body" and r.object_id not in owners or
                     r.kind == "image" and r.object_id not in owners or
                     r.kind in ("text", "label", "wire_label", "pin_label") or r.kind == "breakout")]

    def _graphics(self, wire, rec, desired):
        retained = rec["graphics"]
        for name in list(retained):
            if name not in desired:
                self.sheet.shapes.pop(retained.pop(name), None)
        for name, (kind, coords, style) in desired.items():
            obj = self.sheet.shapes.get(retained.get(name))
            if obj is None:
                obj = self.sheet.add(kind, *coords, **style)
                retained[name] = obj.shape_id
            else:
                self.sheet.modify(obj, **dict(zip(("x1", "y1", "x2", "y2"), coords)), **style)
        wire.params = dict(wire.params or {}, layout_proxy=bool(desired))

    def _breakout_size(self, rec):
        names = [c["name"] for c in rec["conductors"]] or ["Conductors TBD"]
        length = max(self._measure(n, self.p.font_size).width for n in names)
        return max(102, length+34), max(19, rec["spacing"])

    def _harness_geometry(self, wire, rec, path, obstacles, other_lines, *, commit=True):
        width, spacing = self._breakout_size(rec)
        conductors = rec["conductors"]
        # Avoid crossing an existing electrical segment within the breakout.
        for i, (a, b) in sorted(enumerate(segments(path)),
                                key=lambda item: (item[1][0][1] != item[1][1][1],
                                                  -sum(abs(x-y) for x, y in zip(*item[1])))):
            span = abs(b[0]-a[0])+abs(b[1]-a[1])
            needed = width+32
            if span < needed+8:
                continue
            dx, dy = (b[0]-a[0])/span, (b[1]-a[1])/span
            nx, ny = (0, 1) if dx else (1, 0)
            half = max(10, (len(conductors)-1)*spacing/2)
            for fraction in (.5, .4, .6, .3, .7):
                start = max(4, min(span-needed-4, span*fraction-needed/2))

                def point(u, v=0):
                    return (a[0]+dx*(start+u)+nx*v, a[1]+dy*(start+u)+ny*v)

                left, right = point(0), point(needed)
                frame = Box.points((point(0, -half), point(needed, half))).grow(3)
                desired = {}
                captions = []

                def stroke(key, points, *, color=None, bus=False, thickness=1):
                    coords = (*points[0], *points[-1])
                    desired[key] = ("ortho_line" if bus else "line", coords,
                                    dict(color=color or wire.color, width=thickness,
                                         waypoints=[list(p) for p in points[1:-1]],
                                         user_routed=bus, annotation=True, bus=bus,
                                         params={"layout_harness_graphic": wire.shape_id}))

                def caption(key, value, x, y, bold=False):
                    desired[key] = ("text", (x, y, x, y),
                                    dict(text=value, text_align="center", font_size=self.p.font_size,
                                         font_bold=bold, color=wire.color,
                                         params={"layout_harness_graphic": wire.shape_id}))
                    captions.append(text_box(self.exporter, value, x, y, self.p.font_size,
                                             bold=bold, anchor="ma", align="center"))

                stroke("bundle_start", simplify(path[:i+1]+[left]), bus=True, thickness=wire.width)
                stroke("bundle_end", simplify([right]+path[i+1:]), bus=True, thickness=wire.width)
                if conductors:
                    for j, conductor in enumerate(conductors):
                        key = conductor["id"]
                        v = (j-(len(conductors)-1)/2)*spacing
                        color = conductor.get("color") or wire.color
                        p, q = point(16, v), point(needed-16, v)
                        stroke(f"{key}:fan-in", [left, p], color=color)
                        stroke(f"{key}:run", [p, q], color=color)
                        stroke(f"{key}:fan-out", [q, right], color=color)
                        x, y = point(needed/2, v)
                        if dx:
                            y -= self.p.font_size+5
                        else:
                            # Place horizontal labels outside the vertical fan.
                            x = frame.right + self._measure(conductor["name"], self.p.font_size).width/2 + 9
                            y = frame.top + j*(self.p.font_size+7)
                        caption(f"{key}:label", conductor["name"], x, y)
                else:
                    for suffix, v in (("near", -half), ("far", half)):
                        stroke(f"open-left:{suffix}", [left, point(16, v)])
                        stroke(f"open-right:{suffix}", [point(needed-16, v), right])
                    x, y = point(needed/2)
                    if not dx:
                        x = frame.right + self._measure("Conductors TBD", self.p.font_size).width/2 + 9
                    caption("unknown", "Conductors TBD", x, y-self.p.font_size/2)
                label_top = min([frame.top] + [box.top for box in captions])
                identifier = self._measure(rec["harness"], self.p.font_size, bold=True, anchor="ma")
                caption("identifier", rec["harness"], frame.center[0],
                        label_top-identifier.bottom-5, True)
                area = frame
                for box in captions:
                    area = area.union(box)
                page = Box(0, 0, self.sheet.width, self.sheet.height)
                if (not page.contains(area) or any(area.overlaps(ob.box) for ob in obstacles)
                        or any(motion_hits(p, q, area) for p, q in other_lines)
                        or any(x.overlaps(y) for x, y in combinations(captions, 2))):
                    continue
                if commit:
                    rec["breakout"] = list(area)
                    self._graphics(wire, rec, desired)
                return True
        return False

    def _issue(self, kind, region, ids, detail, fix, severity="error"):
        return Issue(kind, severity, tuple(sorted(set(ids))), region, detail, fix)

    def _store_path(self, wire, path, lead):
        path = list(path)
        if len(path) == 2:
            path.insert(1, lead)
        self.sheet.modify(wire, x1=path[0][0], y1=path[0][1], x2=path[-1][0], y2=path[-1][1],
                          waypoints=[list(p) for p in path[1:-1]], user_routed=True)
        return path

    def route(self):
        """Route managed wires only. Return diagnostics for unsatisfied constraints."""
        self._routing_issues = []
        self._expand_page()
        graphics = {ident for rec in self.routes.values() for ident in rec.get("graphics", {}).values()}
        regions = [r for r in self.regions()
                   if r.kind not in ("wire_segment", "bus_segment", "assembly", "breakout")
                   and r.object_id not in graphics
                   and not (r.kind == "wire_label" and
                            self.routes.get(str(r.object_id), {}).get("auto_label"))]
        paths = self._wire_paths()
        records = [(self.sheet.shapes[int(key)], rec) for key, rec in self.routes.items()
                   if int(key) in self.sheet.shapes]
        managed = {wire.shape_id for wire, _ in records}
        routed = {i: segments(path) for i, path in paths.items() if i not in managed
                  and self.sheet.shapes[i].shape_type in WIRES and not self.sheet.shapes[i].annotation}
        preferred = sorted(records, key=lambda pair: pair[1]["auto"])
        for wire, rec in preferred:
            ends = self._endpoints(wire)
            region = Box(*wire.get_bounds())
            if ends is None:
                self._routing_issues.append(self._issue(
                    "detached_endpoint", region, [wire.shape_id], "Managed wire has a missing named pin.",
                    "Restore the endpoint binding or remove the wire."))
                continue
            objs = self._obstacles(regions, wire.shape_id)
            radius = self.p.clearance + self._width(wire)/2
            previous = [part for parts in routed.values() for part in parts]
            if rec["auto"]:
                targets = [point for _, point, _ in ends]
                leads = [(point[0]+dx*(radius+body.width/2+2), point[1]+dy*(radius+body.width/2+2))
                         for body, point, (dx, dy) in ends]
                blocked = [ob.box.grow(radius) for ob in objs
                           if ob.object_id not in {body.shape_id for body, _, _ in ends}
                           or ob.kind in ("body", "image")]
                unsafe_lead = any(
                    motion_hits(anchor, lead, ob.box.grow(self._width(wire)/2))
                    for (body, anchor, _), lead in zip(ends, leads) for ob in objs
                    if ob.object_id != body.shape_id)
                unsafe_lead |= any(
                    near_junction(anchor, lead, p, q)
                    for (_, anchor, _), lead in zip(ends, leads) for p, q in previous)
                page = Box(8, 8, self.sheet.width-8, self.sheet.height-8)
                minimum = self._breakout_size(rec)[0]+40 if rec.get("harness") else 0
                def find_route(accept=None):
                    return route(*leads, blocked, previous, page, clearance=radius,
                                 bend_cost=self.p.bend_cost, crossing_cost=self.p.crossing_cost,
                                 minimum_span=minimum, max_states=self.p.max_search_states,
                                 accept=accept)

                path = None if unsafe_lead else find_route()
                if path is None:
                    # Leave an existing layout in place and expose the failed constraint.
                    self._routing_issues.append(self._issue(
                        "route_unavailable", region, [wire.shape_id], "No legal route was found.",
                        "Increase the channel or move a blocking object, then reroute."))
                    routed[wire.shape_id] = segments(paths.get(wire.shape_id, ()))
                    continue
                path = self._store_path(wire, simplify([targets[0], *path, targets[1]]), leads[0])
            else:
                self.sheet.sync_connections()
                points = [ends[0][1], *wire.waypoints, ends[1][1]]
                path = simplify([tuple(p) for p in self.cm.ortho_path(points, wire.routing)])
            routed[wire.shape_id] = segments(path)
            if rec.get("harness"):
                rendered = self._harness_geometry(wire, rec, simplify(path), objs, previous)
                if not rendered and rec["auto"]:
                    alternate = find_route(lambda points: self._harness_geometry(
                        wire, rec, simplify([targets[0], *points, targets[1]]), objs, previous, commit=False))
                    if alternate:
                        path = self._store_path(wire, simplify([targets[0], *alternate, targets[1]]), leads[0])
                        routed[wire.shape_id] = segments(path)
                        rendered = self._harness_geometry(wire, rec, simplify(path), objs, previous)
                if not rendered:
                    self._graphics(wire, rec, {})
                    rec.pop("breakout", None)
                    self._routing_issues.append(self._issue(
                        "breakout_unavailable", Box.points(path), [wire.shape_id],
                        "The connected bus remains visible without a breakout.", "Reserve a longer clear run."))
                else:
                    regions = [r for r in regions if r.object_id != wire.shape_id or r.kind != "breakout"]
                    regions.append(Region(wire.shape_id, "breakout", Box(*rec["breakout"]), rec["harness"]))
        self.place_labels()
        return self._routing_issues[:]

    def place_labels(self):
        """Move managed net labels to a measured clear candidate near their wire."""
        paths = self._wire_paths()
        regions = self.regions()
        occupied = [r.box for r in regions if r.kind in ("body", "image", "text", "label",
                                                          "pin_label", "breakout")]
        occupied += [r.box for r in regions if r.kind == "wire_label"
                     and not self.routes.get(str(r.object_id), {}).get("auto_label")]
        electrical = [(a, b, self._width(self.sheet.shapes[ident])/2)
                      for ident, path in paths.items() for a, b in segments(path)]
        page = Box(0, 0, self.sheet.width, self.sheet.height)
        for key, rec in self.routes.items():
            wire = self.sheet.shapes.get(int(key))
            if not wire or not wire.net_name or rec.get("harness") or not rec.get("auto_label"):
                continue
            poly = paths.get(wire.shape_id, [])
            choices = []
            for t in (.5, .35, .65, .24, .76):
                pos = self.cm.polyline_point_at(poly, t) if len(poly) >= 2 else None
                if pos is None:
                    continue
                x, y = pos[:2]
                for dx, dy in ((0, -15), (0, 15), (-32, 0), (32, 0), (0, -28), (0, 28)):
                    box = text_box(self.exporter, wire.net_name, x+dx, y+dy, 9, italic=True, anchor="mm")
                    if (page.contains(box) and not any(box.overlaps(b) for b in occupied)
                            and not any(motion_hits(a, b, box.grow(width)) for a, b, width in electrical)):
                        choices.append((t, dx, dy, box))
                        break
                if choices:
                    break
            if choices:
                wire.net_label_t, wire.net_label_dx, wire.net_label_dy, box = choices[0]
                occupied.append(box)
            else:
                self._routing_issues.append(self._issue("label_unavailable", Box(*wire.get_bounds()),
                    [wire.shape_id], "No measured clear position for the wire label.",
                    "Widen the channel or set a manual label offset."))

    def validate(self):
        """Return structured drawing issues separately from Project.validate()."""
        issues = self._routing_issues[:]
        regions = self.regions()
        owners = self._owners()
        shapes = self.sheet.shapes
        page = Box(0, 0, self.sheet.width, self.sheet.height)
        geometry = [r for r in regions if r.kind in ("body", "image")]
        labels = [r for r in regions if r.kind in ("text", "label", "wire_label", "pin_label")]
        breakouts = [r for r in regions if r.kind == "breakout"]
        permitted = {tuple(pair) for pair in self.permitted}

        def allowed(a, b):
            return tuple(sorted((a, b))) in permitted

        def add(kind, a, b, explanation, suggestion, severity="error"):
            issues.append(self._issue(kind, a.box.union(b.box), [a.object_id, b.object_id],
                                      explanation, suggestion, severity))

        for a, b in spatial_pairs(geometry):
            if allowed(a.object_id, b.object_id):
                continue
            if owners.get(a.object_id) == b.object_id and b.box.contains(a.box):
                continue
            if owners.get(b.object_id) == a.object_id and a.box.contains(b.box):
                continue
            add("object_overlap", a, b, "Graphical bodies overlap outside intentional containment.",
                "Move an assembly or refit its children.")
        for a, b in spatial_pairs(labels):
            if not allowed(a.object_id, b.object_id):
                add("text_overlap", a, b, f"Labels {a.name!r} and {b.name!r} overlap.",
                    "Increase clearance, refit the block or move the labels.")
        for label in labels:
            for body in geometry:
                if not label.box.overlaps(body.box) or allowed(label.object_id, body.object_id):
                    continue
                if (body.kind != "image" and body.box.contains(label.box)
                        and (label.object_id == body.object_id or owners.get(label.object_id) == body.object_id)):
                    continue
                if label.object_id == body.object_id and label.kind == "pin_label" and body.kind != "image":
                    add("clipped_text", label, body, "A pin label spills outside its block.",
                        "Expand the block or move the pin label inward.")
                else:
                    kind = "text_over_image" if body.kind == "image" else "text_over_object"
                    add(kind, label, body, f"Label {label.name!r} obscures a graphical object.",
                        "Move the label outside the graphic or reserve more interior space.")
        for region in [*geometry, *labels, *breakouts,
                       *(r for r in regions if r.kind.endswith("_segment"))]:
            if not page.contains(region.box):
                issues.append(self._issue(
                    "clipped_text" if region in labels else "outside_page", region.box,
                    [region.object_id], "An item extends past the drawing boundary.",
                    "Move it inward or enlarge the sheet."))
        for a, b in spatial_pairs(breakouts):
            if not allowed(a.object_id, b.object_id):
                add("breakout_overlap", a, b, "Harness breakout regions overlap.", "Reroute one harness.")

        paths = self._wire_paths()
        electrical = {}
        references = {}
        for i, path in paths.items():
            obj = shapes[i]
            if obj.shape_type not in WIRES or obj.annotation:
                continue
            parts = segments(path)
            references[i] = {ref.get("target_id") for ref in obj.connections}
            electrical[i] = parts
            with _grid(20):
                bindings = {ref.get("endpoint"): ref for ref in obj.connections}
                for endpoint, at in (("start", (obj.x1, obj.y1)), ("end", (obj.x2, obj.y2))):
                    ref = bindings.get(endpoint)
                    target = shapes.get(ref.get("target_id")) if ref else None
                    name = ref.get("port_name") if ref else None
                    if name and target is not None and any(p["name"] == name for p in target.ports):
                        anchor = target.port_anchor(name)
                        if abs(at[0]-anchor[0])+abs(at[1]-anchor[1]) > 1e-4:
                            issues.append(self._issue("detached_endpoint", Box.points((at, anchor)),
                                [i, target.shape_id], "A bound wire endpoint misses the named pin.",
                                "Synchronize endpoints and reroute."))
                    elif ref and (target is None or name):
                        issues.append(self._issue("detached_endpoint", Box.points((at,)).grow(3), [i],
                            "The wire references an absent object or pin.", "Repair the binding."))
                if len(bindings) == 1:
                    issues.append(self._issue("open_wire", Box(*obj.get_bounds()), [i],
                        "One wire end is floating.", "Attach it if a destination is known.", "warning"))
            for body in geometry:
                ident = body.object_id
                if ident in references[i] or allowed(i, ident) or (body.kind != "image" and ident in owners):
                    continue
                if any(motion_hits(a, b, body.box.grow(self._width(obj)/2)) for a, b in parts):
                    add("wire_through_object", Region(i, "wire", Box.points(path)), body,
                        "A wire enters an unrelated graphical body.", "Reroute around the body.")
        for i, j in combinations(electrical, 2):
            if allowed(i, j):
                continue
            first, second = shapes[i], shapes[j]
            shared = {(r.get("target_id"), r.get("port_name")) for r in first.connections} & {
                      (r.get("target_id"), r.get("port_name")) for r in second.connections}
            area = Box.points(paths[i]).union(Box.points(paths[j]))
            crossings = 0
            for a, b in electrical[i]:
                for c, d in electrical[j]:
                    kind = relation(a, b, c, d)
                    if kind == "crossing" and not near_junction(a, b, c, d):
                        crossings += 1
                    elif kind == "overlap" or (near_junction(a, b, c, d) and not shared):
                        issues.append(self._issue("unintended_junction", area, [i, j],
                            "Electrical wire paths touch at a terminal/bend or share a segment.",
                            "Separate the paths or explicitly permit a documented joint."))
                    elif kind is None:
                        margin = (self._width(first)+self._width(second))/2 + 2
                        parallel = ((a[0] == b[0] and c[0] == d[0]) or
                                    (a[1] == b[1] and c[1] == d[1]))
                        if parallel and Box.points((a,b)).grow(margin/2).overlaps(
                                Box.points((c,d)).grow(margin/2)):
                            issues.append(self._issue("harness_spacing", area, [i, j],
                                "Parallel electrical routes have little clearance.",
                                "Spread the routes or widen the wiring channel.", "warning"))
            if crossings:
                issues.append(self._issue("wire_crossings", area, [i, j],
                    f"{crossings} interior crossing(s) with no junction.", "Consider swapping pin order.",
                    "warning"))
        for ident, path in paths.items():
            wire = shapes[ident]
            if (wire.params or {}).get("layout_proxy"):
                continue
            parts = segments(path)
            for label in labels:
                if (allowed(ident, label.object_id)
                        or (owners.get(ident) is not None
                            and owners.get(ident) == owners.get(label.object_id)
                            and label.kind != "text")):
                    continue
                if any(motion_hits(a, b, label.box.grow(self._width(wire)/2)) for a, b in parts):
                    add("text_over_wire", label, Region(ident, "wire", Box.points(path)),
                        f"Label {label.name!r} crosses a visible wire stroke.",
                        "Move the label or route around its measured bounds.")
        for obj in shapes.values():
            for side in PORT_OUTWARD:
                with _grid(20):
                    positions = sorted(obj.port_anchor(p["name"])[0 if side in "TB" else 1]
                                       for p in obj.ports_on_side(side))
                if any(b-a < 12 for a, b in zip(positions, positions[1:])):
                    issues.append(self._issue("pin_spacing", Box(*obj.get_bounds()), [obj.shape_id],
                        f"Pins on side {side} are close together.", "Spread pins or expand the assembly.", "warning"))
            if obj.shape_type == "text" and obj.font_size < 10:
                issues.append(self._issue("small_text", Box(*obj.get_bounds()), [obj.shape_id],
                    "Standalone text is under 10 drawing units.", "Increase its font size.", "warning"))
            props = obj.params or {}
            if props.get("layout_harness_graphic") is not None and (
                    owners.get(obj.shape_id) != props["layout_harness_graphic"]
                    or props["layout_harness_graphic"] not in shapes):
                issues.append(self._issue("orphaned_label" if obj.shape_type == "text" else "floating_breakout",
                    Box(*obj.get_bounds()), [obj.shape_id], "A harness graphic lacks its registered parent.",
                    "Restore its harness or remove the graphic."))
            if obj.text and "CONDUCTOR BREAKOUT" in obj.text.upper() and obj.shape_id not in owners:
                issues.append(self._issue("floating_breakout", Box(*obj.get_bounds()), [obj.shape_id],
                    "A legacy breakout caption has no routed harness relationship.",
                    "Adopt the route using Diagram.harness or document it as a note.", "warning"))
        for parent, rec in self.assemblies.items():
            body = shapes.get(int(parent))
            if body is None:
                continue
            b = Box(*body.get_bounds())
            for child_id, info in rec["children"].items():
                child = shapes.get(int(child_id))
                if child is None:
                    issues.append(self._issue("orphaned_label", b, [int(parent), int(child_id)],
                        "A registered graphical child is missing.", "Restore or unregister the child."))
                elif info["role"] == "image":
                    image = Box(*child.get_bounds())
                    if image.width*image.height < .20*b.width*b.height:
                        issues.append(self._issue("small_image", image, [int(parent), int(child_id)],
                            "The inset occupies less than 20% of the assembly area.",
                            "Enlarge the image or reduce unused interior space.", "warning"))
        for parent, rec in self.routes.items():
            if not rec.get("harness"):
                continue
            wire = shapes.get(int(parent))
            graphics = rec.get("graphics", {})
            if wire and not rec.get("breakout") and not any(
                    i.type == "breakout_unavailable" and wire.shape_id in i.object_ids for i in issues):
                issues.append(self._issue("breakout_unavailable", Box(*wire.get_bounds()), [wire.shape_id],
                    "This harness has no graphical breakout.", "Run layout or reserve a longer clear run."))
            if wire and any(ident not in shapes for ident in graphics.values()):
                issues.append(self._issue("floating_breakout", Box(*wire.get_bounds()), [wire.shape_id],
                    "A graphical part of this harness is missing.", "Reroute to regenerate the missing part."))
            if wire:
                for key, expected, attr in (("bundle_start", (wire.x1, wire.y1), "start"),
                                            ("bundle_end", (wire.x2, wire.y2), "end")):
                    bundle = shapes.get(graphics.get(key))
                    if bundle is None:
                        continue
                    actual = (bundle.x1, bundle.y1) if attr == "start" else (bundle.x2, bundle.y2)
                    if any(abs(a-b) > 1e-4 for a, b in zip(actual, expected)):
                        issues.append(self._issue("floating_breakout", Box.points((actual, expected)),
                            [wire.shape_id, bundle.shape_id], f"The visible {attr} bundle misses its pin.",
                            "Reroute the harness to restore its attachment."))
        if geometry:
            used = geometry[0].box
            for item in geometry[1:]:
                used = used.union(item.box)
            if used.width*used.height < .16*self.sheet.width*self.sheet.height:
                issues.append(self._issue("unused_page", used, [],
                    "The main drawing occupies a small fraction of the sheet.",
                    "Fit the page to the diagram if the reserve is unnecessary.", "warning"))
        return list(dict.fromkeys(issues))

    def repair(self, *, passes=2, rearrange=False):
        """Bound repair attempts. Preserve locked positions and explicit waypoints."""
        for _ in range(max(0, passes)):
            before = self.validate()
            if not any(issue.severity == "error" for issue in before):
                return before
            if rearrange:
                self.layout()
            else:
                movable = {int(key) for key, rec in self.assemblies.items() if not rec["locked"]}
                for item in before:
                    if item.type == "object_overlap" and len(item.object_ids) == 2:
                        a, b = item.object_ids
                        if b not in movable and a in movable:
                            a, b = b, a
                        if b in movable:
                            first, second = self._obj(a), self._obj(b)
                            self.move(second, second.x1, max(second.y1, first.get_bounds()[3]+self.p.gap),
                                      reroute=False)
                    elif item.type in ("text_overlap", "clipped_text", "text_over_image"):
                        for ident in set(item.object_ids) & movable:
                            self.fit(ident)
                self.place_pins()
                self.route()
            after = self.validate()
            if after == before:
                return after
        return self.validate()

    def metrics(self):
        result = {"objects": len(self.sheet.shapes), "assemblies": len(self.assemblies),
                  "harnesses": sum(bool(rec.get("harness")) for rec in self.routes.values()),
                  "errors": 0, "warnings": 0}
        for issue in self.validate():
            result[issue.severity + "s"] += 1
            result[issue.type] = result.get(issue.type, 0) + 1
        return result
