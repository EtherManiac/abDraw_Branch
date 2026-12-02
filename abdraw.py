"""Headless abDraw scripting API. See AGENTS.md for examples and format details."""

from contextlib import contextmanager
from copy import deepcopy
from dataclasses import dataclass, field
from functools import lru_cache
from math import isfinite
from pathlib import Path
from types import SimpleNamespace

from project_io import atomic_save, read_project
from shapes import Shape, port_grid, set_port_grid


WIRES = {"line", "arrow", "ortho_line", "ortho_arrow"}
BLOCKS = {"rectangle", "square", "register", "adder", "mux", "circle",
          "ellipse", "triangle", "connector", "connector_on", "image"}
TYPES = WIRES | BLOCKS | {"text", "block_arrow"}


def _number(value):
    return type(value) in (int, float) and isfinite(value)


@lru_cache(maxsize=16)
def _verify_image(encoded):
    import base64
    from io import BytesIO
    from PIL import Image

    with Image.open(BytesIO(base64.b64decode(encoded, validate=True)), formats=("PNG",)) as image:
        image.verify()


@contextmanager
def _grid(spacing):
    previous = port_grid()
    set_port_grid(spacing)
    try:
        yield
    finally:
        set_port_grid(previous)


@dataclass
class Sheet:
    name: str
    width: int = 1700
    height: int = 1100
    shapes: dict = field(default_factory=dict)
    next_id: int = 1
    properties: dict = field(default_factory=dict)

    def _id(self, shape):
        if isinstance(shape, Shape):
            if self.shapes.get(shape.shape_id) is not shape:
                raise ValueError("Pass a live object from this sheet or its numeric ID.")
            return shape.shape_id
        return shape

    def get(self, shape_id):
        return self.shapes[self._id(shape_id)]

    def add(self, shape_type, x1, y1, x2, y2, *, color="black", width=2, **style):
        if shape_type not in TYPES:
            raise ValueError(f"Unsupported shape type: {shape_type}")
        shape = Shape(x1, y1, x2, y2, color, width, shape_type,
                      shape_id=self.next_id, **style)
        self.shapes[shape.shape_id] = shape
        self.next_id += 1
        return shape

    def block(self, x, y, width, height, *, stroke_width=2, **style):
        return self.add("rectangle", x, y, x + width, y + height, width=stroke_width, **style)

    def image(self, filename, x, y, width=None, height=None, *, stroke_width=2, **style):
        from PIL import Image
        from image_assets import IMAGE_FORMATS, embed_image

        with Image.open(filename, formats=IMAGE_FORMATS) as image:
            data, (natural_w, natural_h) = embed_image(image)
        if width is None:
            width = natural_w if height is None else height * natural_w / natural_h
        if height is None:
            height = width * natural_h / natural_w
        return self.add("image", x, y, x + width, y + height, image_data=data,
                        width=stroke_width, **style)

    def text(self, x, y, text, **style):
        return self.add("text", x, y, x, y, text=text, **style)

    def line(self, x1, y1, x2, y2, **style):
        return self.add("line", x1, y1, x2, y2, **style)

    def modify(self, shape, **changes):
        obj = self.get(shape)
        allowed = vars(obj).keys() - {"shape_id", "shape_type", "canvas_id", "label_canvas_id"}
        if changes.keys() - allowed:
            raise ValueError("Unknown or immutable shape property")
        for name, value in changes.items():
            setattr(obj, name, value)
        return obj

    def move(self, shape, x, y):
        obj = self.get(shape)
        dx, dy = x - obj.x1, y - obj.y1
        return self.modify(obj, x1=x, y1=y, x2=obj.x2 + dx, y2=obj.y2 + dy,
                           waypoints=[[px + dx, py + dy] for px, py in obj.waypoints])

    def resize(self, shape, width, height):
        obj = self.get(shape)
        return self.modify(obj, x2=obj.x1 + width, y2=obj.y1 + height)

    def _detach(self, target, pin=None):
        for wire in self.shapes.values():
            wire.connections = [ref for ref in wire.connections if not (
                ref.get("target_id") == target and (pin is None or ref.get("port_name") == pin))]

    def delete(self, shape):
        self.sync_connections()
        target = self._id(shape)
        del self.shapes[target]
        self._detach(target)

    def add_pin(self, block, name, side="L", *, position=None, offset=0,
                direction="inout", label_offset=(0, 0), hide_label=False):
        obj = self.get(block)
        if obj.shape_type not in BLOCKS or any(p["name"] == name for p in obj.ports):
            raise ValueError("Pins need a block and a unique name.")
        pin = dict(name=name, side=side, direction=direction, hide_label=hide_label)
        if position is not None:
            pin["position"] = position
        if offset:
            pin["offset"] = offset
        if tuple(label_offset) != (0, 0):
            pin["label_offset_x"], pin["label_offset_y"] = label_offset
        obj.ports.append(pin)
        return pin

    def modify_pin(self, block, pin_name, **changes):
        obj = self.get(block)
        pin = next(p for p in obj.ports if p["name"] == pin_name)
        name = changes.get("name", pin_name)
        if name != pin_name and any(p["name"] == name for p in obj.ports):
            raise ValueError("Pin names must be unique on a block.")
        if "label_offset" in changes:
            changes["label_offset_x"], changes["label_offset_y"] = changes.pop("label_offset")
        pin.update(changes)
        if name != pin_name:
            for wire in self.shapes.values():
                for ref in wire.connections:
                    if ref.get("target_id") == obj.shape_id and ref.get("port_name") == pin_name:
                        ref["port_name"] = name
        return pin

    def remove_pin(self, block, pin_name):
        self.sync_connections()
        obj = self.get(block)
        obj.ports.remove(next(p for p in obj.ports if p["name"] == pin_name))
        self._detach(obj.shape_id, pin_name)

    def wire(self, start, end, *, waypoints=(), orthogonal=True, bus=False, **style):
        """Connect two (block or ID, pin name) pairs on this sheet."""
        refs, points = [], []
        for endpoint, (block, name) in zip(("start", "end"), (start, end)):
            obj = self.get(block)
            if not any(pin["name"] == name for pin in obj.ports):
                raise ValueError(f"Unknown pin {name!r} on object {obj.shape_id}.")
            refs.append(dict(endpoint=endpoint, target_id=obj.shape_id, port_name=name))
            with _grid(20):
                points.extend(obj.port_anchor(name))
        bends = [list(point) for point in waypoints]
        if bends and not orthogonal:
            raise ValueError("Manual waypoints require an orthogonal wire.")
        return self.add("ortho_line" if orthogonal else "line", *points, bus=bus,
                        connections=refs, waypoints=bends, user_routed=bool(bends), **style)

    def bus(self, start, end, **style):
        return self.wire(start, end, bus=True, **style)

    def sync_connections(self, grid=20):
        """Refresh named wire endpoints from their blocks, keeping manual bends."""
        with _grid(grid):
            for wire in self.shapes.values():
                for ref in wire.connections:
                    target = self.shapes.get(ref.get("target_id"))
                    name = ref.get("port_name")
                    if target is not None and name and any(p["name"] == name for p in target.ports):
                        x, y = target.port_anchor(name)
                        if ref["endpoint"] == "start":
                            wire.x1, wire.y1 = x, y
                        else:
                            wire.x2, wire.y2 = x, y

    def arrange(self, objects, x, y, *, direction="row", gap=40):
        """Arrange a logical group by its bounds with a uniform gap."""
        if direction not in ("row", "column"):
            raise ValueError("Direction must be row or column.")
        for shape in objects:
            obj = self.get(shape)
            left, top, right, bottom = obj.get_bounds()
            self.move(obj, x + obj.x1 - left, y + obj.y1 - top)
            if direction == "row":
                x += right - left + gap
            else:
                y += bottom - top + gap

    def align(self, objects, *, edge="left", coordinate=None):
        axes = {"left": (0, "x1"), "top": (1, "y1"), "right": (2, "x1"), "bottom": (3, "y1")}
        side, axis = axes[edge]
        objects = [self.get(shape) for shape in objects]
        if not objects:
            return
        if coordinate is None:
            coordinate = objects[0].get_bounds()[side]
        for obj in objects:
            delta = coordinate - obj.get_bounds()[side]
            self.move(obj, obj.x1 + (delta if axis == "x1" else 0),
                      obj.y1 + (delta if axis == "y1" else 0))

    def to_dict(self):
        return dict(deepcopy(self.properties), name=self.name, width=self.width,
                    height=self.height, next_id=self.next_id,
                    shapes=[shape.to_dict() for shape in self.shapes.values()])


class Project:
    def __init__(self, title="Untitled", *, theme="light"):
        self.title = title
        self.theme = theme
        self.active = 0
        self.sheets = [Sheet("Sheet 1")]
        self.properties = {}
        self.path = None
        self.signature = None

    def sheet(self, name=0):
        if isinstance(name, int):
            return self.sheets[name]
        return next(sheet for sheet in self.sheets if sheet.name == name)

    def diagram(self, sheet=0, preferences=None):
        """Open the explicit assembly, routing, and quality API for a sheet."""
        from diagram_layout import Diagram

        return Diagram(self.sheet(sheet), preferences)

    def add_sheet(self, name, *, width=1700, height=1100):
        if any(sheet.name == name for sheet in self.sheets):
            raise ValueError(f"Sheet already exists: {name}")
        sheet = Sheet(name, width, height)
        self.sheets.append(sheet)
        return sheet

    def rename_sheet(self, sheet, name):
        target = self.sheet(sheet)
        if any(other is not target and other.name == name for other in self.sheets):
            raise ValueError(f"Sheet already exists: {name}")
        target.name = name
        return target

    @classmethod
    def from_dict(cls, data):
        if not isinstance(data, dict) or not ("sheets" in data or "shapes" in data):
            raise ValueError("Expected an abDraw project with sheets or a legacy shapes list.")
        project = cls(data.get("package_title", "Untitled"), theme=data.get("theme", "light"))
        project.active = data.get("active", 0)
        project.properties = {key: deepcopy(value) for key, value in data.items()
                              if key not in {"version", "package_title", "theme", "active", "sheets", "shapes"}}
        project.sheets = []
        records = data.get("sheets", [{"name": "Sheet 1", "shapes": data.get("shapes")}])
        if not isinstance(records, list) or not records:
            raise ValueError("A project must have at least one sheet.")
        for index, rec in enumerate(records):
            if not isinstance(rec, dict) or not isinstance(rec.get("shapes"), list):
                raise ValueError("Each sheet needs a shapes list.")
            sheet = Sheet(rec.get("name", f"Sheet {index + 1}"), rec.get("width", 1700),
                          rec.get("height", 1100))
            sheet.properties = {key: deepcopy(value) for key, value in rec.items()
                                if key not in {"name", "width", "height", "next_id", "shapes"}}
            shapes = [Shape.from_dict(deepcopy(raw)) for raw in rec["shapes"]]
            ids = [shape.shape_id for shape in shapes]
            next_id = rec.get("next_id", 1)
            if not all(type(value) is int and value >= 0 for value in ids + [next_id]):
                raise ValueError("Shape identifiers must be nonnegative integers on disk.")
            sheet.next_id = max(next_id, max(ids, default=0) + 1)
            for shape in shapes:
                if shape.shape_id == 0:
                    shape.shape_id = sheet.next_id
                    sheet.next_id += 1
                if shape.shape_id in sheet.shapes:
                    raise ValueError(f"Duplicate shape ID {shape.shape_id} on {sheet.name}.")
                sheet.shapes[shape.shape_id] = shape
            project.sheets.append(sheet)
        return project

    @classmethod
    def load(cls, path):
        data, signature = read_project(path)
        project = cls.from_dict(data)
        project.path = Path(path).resolve()
        project.signature = signature
        return project

    def to_dict(self):
        return dict(deepcopy(self.properties), version="2.0", package_title=self.title,
                    theme=self.theme, active=self.active, sheets=[sheet.to_dict() for sheet in self.sheets])

    def validate(self, *, images=True):
        """Return structural and binding problems. Unwired pins are legal."""
        errors = []
        if not isinstance(self.title, str) or self.theme not in ("light", "dark"):
            errors.append("Invalid project title or theme.")
        if type(self.active) is not int or not 0 <= self.active < len(self.sheets):
            errors.append("Invalid active sheet.")
        for sheet in self.sheets:
            if (not isinstance(sheet.name, str) or not sheet.name
                    or any(type(v) is not int or v <= 0 for v in (sheet.width, sheet.height))):
                errors.append(f"Invalid sheet name or dimensions for {sheet.name!r}.")
            for obj_id, obj in sheet.shapes.items():
                prefix = f"{sheet.name} object {obj_id}"
                if obj.shape_id != obj_id or type(obj_id) is not int or obj_id <= 0:
                    errors.append(f"{prefix} has an invalid ID.")
                if obj.shape_type not in TYPES or not all(map(_number, (obj.x1, obj.x2, obj.y1, obj.y2,
                                                                        obj.width))) or obj.width <= 0:
                    errors.append(f"{prefix} has an invalid type or geometry.")
                if obj.shape_type == "image" and images:
                    try:
                        _verify_image(obj.image_data)
                    except (ValueError, TypeError, OSError, AttributeError) as exc:
                        errors.append(f"{prefix} has an invalid embedded PNG ({exc}).")
                if (not isinstance(obj.ports, list) or not all(isinstance(p, dict) for p in obj.ports)
                        or not isinstance(obj.connections, list)
                        or not all(isinstance(ref, dict) for ref in obj.connections)
                        or not isinstance(obj.waypoints, list)):
                    errors.append(f"{prefix} has invalid pins, connections, or waypoints.")
                    continue
                names = set()
                for pin in obj.ports:
                    name, position = pin.get("name"), pin.get("position")
                    if (not isinstance(name, str) or not name.strip() or name in names
                            or pin.get("side", "L") not in ("L", "R", "T", "B")
                            or pin.get("direction", "inout") not in ("in", "out", "inout")
                            or (position is not None and (not _number(position) or not 0 <= position <= 1))
                            or any(not _number(pin.get(key, 0)) for key in
                                   ("offset", "label_offset_x", "label_offset_y"))):
                        errors.append(f"{prefix} has an invalid or duplicate pin.")
                    if isinstance(name, str):
                        names.add(name)
                endpoints = set()
                for ref in obj.connections:
                    endpoint, name = ref.get("endpoint"), ref.get("port_name")
                    target_id = ref.get("target_id")
                    target = sheet.shapes.get(target_id) if type(target_id) is int else None
                    if (obj.shape_type not in WIRES or endpoint not in ("start", "end")
                            or endpoint in endpoints or target is None
                            or (name and (not isinstance(target.ports, list) or not any(
                                isinstance(p, dict) and p.get("name") == name for p in target.ports)))):
                        errors.append(f"{prefix} has an invalid wire connection.")
                    if isinstance(endpoint, str):
                        endpoints.add(endpoint)
                if any(not isinstance(point, (tuple, list)) or len(point) != 2
                       or not all(map(_number, point)) for point in obj.waypoints):
                    errors.append(f"{prefix} has an invalid waypoint.")
        return errors

    def save(self, path=None):
        """Atomically save to the loaded file, or set the path on first save."""
        if path is None and self.path is None:
            raise ValueError("Specify a path for the first save.")
        path = Path(path if path is not None else self.path).resolve()
        if self.path is not None and path != self.path:
            raise ValueError("Save to the project you loaded. Use save_copy() only for an explicitly requested copy.")
        self.signature = atomic_save(path, self._validated_data(), expected=self.signature)
        self.path = path
        return path

    def save_copy(self, path):
        """Write a deliberately requested copy without changing the active project path."""
        path = Path(path).resolve()
        if path == self.path:
            raise ValueError("Use save() for the project you loaded.")
        atomic_save(path, self._validated_data())
        return path

    def _validated_data(self):
        errors = self.validate()
        if errors:
            raise ValueError("\n".join(errors))
        for sheet in self.sheets:
            sheet.sync_connections()
        return self.to_dict()

    def _geometry(self):
        from canvas_manager import CanvasManager

        app = SimpleNamespace(theme=self.theme, snap_to_grid=True, grid_spacing=20)
        cm = CanvasManager(app)
        app.canvas_manager = cm
        cm.package_title, cm.active_sheet = self.title, self.active
        snapshot = Project.from_dict(self.to_dict())
        for sheet in snapshot.sheets:
            sheet.sync_connections()
        cm.sheets = [sheet.to_dict() for sheet in snapshot.sheets]
        cm.shapes = list(snapshot.sheet(self.active).shapes.values())
        cm.next_shape_id = snapshot.sheet(self.active).next_id
        return app

    def netlist(self):
        """Run the GUI's netlist/DRC algorithm without creating a window."""
        with _grid(20):
            return self._geometry().canvas_manager.build_netlist()

    def preview_png(self, path, sheet=0):
        """Render with the same Pillow exporter used by the GUI."""
        from file_manager import FileManager

        index = sheet if isinstance(sheet, int) else self.sheets.index(self.sheet(sheet))
        with _grid(20):
            app = self._geometry()
            cm = app.canvas_manager
            cm.shapes = cm.shapes_for_sheet(index)
            cm.active_sheet = index
            cm.rebuild_connections(repaint=False)
            FileManager(app).render_sheet_image(index).save(path, "PNG")
