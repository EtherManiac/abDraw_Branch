# Editing abDraw diagrams

Use the headless Python API in `abdraw.py` for generated diagrams. It edits the same `Shape` model used by the GUI. Run scripts with Python 3.8 or newer from the repository root. Pillow is needed for image import, validation of embedded images, and PNG previews. Preview and netlist generation import the shared Tkinter modules but never create a Tk window.

## Always edit the open project

When the user is working in abDraw, load the exact `.abdraw` path they have open and call `project.save()` to publish there. Confirm the path with the user if it is ambiguous. The headless API does not discover which file the GUI has open. Create a separate project or backup only when the user specifically asks for one. `save()` on a loaded project rejects another destination. For a requested copy, call `save_copy(path)`, which keeps the original project bound to its existing path.

## Prefer the layout API for new wiring diagrams

```python
from abdraw import Project
from diagram_layout import Preferences

project = Project("Controller harness")
diagram = project.diagram(preferences=Preferences(channel=280))
controller = diagram.pcb("Controller", "controller.png")
panel = diagram.panel("Operator panel", ["Enable", "Indicator"])
diagram.interface(controller, "Enable")
diagram.interface(panel, "Enable")
diagram.harness("WH-ENABLE", (controller, "Enable"), (panel, "Enable"),
                conductors=[{"id": "signal", "name": "Enable", "color": "#3458a0"},
                            {"id": "return", "name": "Return"}])
issues = diagram.layout(fit_page=True)
if any(issue.severity == "error" for issue in issues):
    issues = diagram.repair(passes=2)
if project.validate() or any(issue.severity == "error" for issue in issues):
    raise ValueError(issues)
project.preview_png("harness-review.png")
# Inspect the preview and verify the netlist before publishing.
project.save("harness.abdraw")
```

Use `assembly`, `pcb`, `panel`, `component`, and `adopt_child` to keep associated artwork and labels with an electrical body. Use `interface` without a side to face the connected peer, with a side to constrain that choice, or with an explicit normalized position to keep that pin fixed. `auto_pin` opts an existing pin into placement. `move` and `resize` on the diagram retain owned graphics and reroute managed cables. `group`, `align`, `distribute`, assigned columns, and the horizontal or vertical preference constrain placement. Mark fixed bodies with `lock` and use `layout(incremental=True)` when adding devices to a placed drawing. Canvas group translations and manual bundle ends also track registered bodies. Use the API to refit or reroute complete layouts after manual changes.

Use unique harness identifiers. When the endpoints are known and the conductors are unresolved, omit the conductor list. The engine inserts an empty opening in the actual visible cable. When the endpoints themselves are unresolved, keep the pins unwired and describe the open mapping in notes. Name and color individual conductors only from supplied engineering information. Each conductor stroke and caption is an editable annotation, while the native bus owns the logical endpoint references. `set_conductors`, `add_conductor` and `remove_conductor` keep the remaining graphical identities stable where possible. Set durable style and label changes in those API specifications before rerouting.

`diagram.regions()`, `bounds`, and `query` expose world-coordinate boxes using PNG export font measurements. `diagram.validate()` reports issues with severity, object IDs, affected region, and suggested fixes. Use `permit_overlap` only for intentional cases. Repair is bounded and keeps locked bodies and manual waypoints. Explicitly resolve any reported routing or breakout failure before publishing. Preview typography and inspect the netlist even when the structural and layout checks pass.

The optional sheet `agent_layout` record stores ownership, placement, and route policies keyed by stable shape IDs. The GUI preserves it across normal saves and sheet duplication. A plain clipboard paste creates independent shapes. Complex group edits, edits to a generated conductor's geometry in the GUI, and manual resizing are best followed by an explicit API refit and layout audit. The layout engine does not run while the GUI pans, zooms, or reloads a file.

### Reproduce the examples

```powershell
python -m examples.layout_demo output\layout-example.abdraw
python -m examples.fixture_layout_benchmark "$env:USERPROFILE\Downloads\Agent_Stress_Test.abdraw" output\layout_benchmark
```

The benchmark writes an independent reflowed project, a before and after PNG, and JSON metrics. The fixture source is read-only. It retains the established assembly and wire IDs and moves unresolved mapping annotations to the test copy's notes sheet.

## Create a project

```python
from abdraw import Project

project = Project("Controller harness")
sheet = project.rename_sheet(0, "Harness")
controller = sheet.block(120, 240, 200, 160, label="Controller", fill_color="#e6edf7")
sensor = sheet.image("sensor.png", 640, 220, width=300, label="Sensor")
sheet.add_pin(controller, "TX", "R", position=0.25, direction="out")
sheet.add_pin(sensor, "RX", "L", position=0.25, offset=4, label_offset=(10, 0))
sheet.wire((controller, "TX"), (sensor, "RX"), net_name="SERIAL", color="#125ea1")
sheet.add_pin(controller, "PWR", "R", position=0.75)
sheet.add_pin(sensor, "PWR", "L", position=0.75)
sheet.bus((controller, "PWR"), (sensor, "PWR"), net_name="POWER", width=3,
          waypoints=[(440, 390), (550, 390)])
sheet.text(120, 120, "Wiring overview", font_size=20, font_bold=True)
project.save("harness.abdraw")
project.preview_png("harness.png", "Harness")
```

Use `sheet.add(shape_type, x1, y1, x2, y2, **style)` for primitives and graphical elements beyond the convenience methods. Style fields come from `Shape` in `shapes.py`. Set `annotation=True` on a line used as a leader. `sheet.arrange(objects, x, y, direction="row", gap=40)` and `sheet.align(objects, edge="left")` position logical groups without changing their membership or routing.

## Edit an existing project

```python
from abdraw import Project

project = Project.load("harness.abdraw")
sheet = project.sheet("Harness")
sensor = sheet.get(2)
sheet.move(sensor, 720, 260)
sheet.modify(sensor, label="Sensor J1")
sheet.modify_pin(sensor, "RX", name="RXD", position=0.35)
assert not project.validate()
report = project.netlist()
project.save()
```

Look up existing objects by ID or inspect `sheet.shapes.values()`. Keep IDs and unrelated objects when revising a file. Use `modify_pin` to rename a connected pin, which updates wire bindings. Removing a pin or block detaches its wires at their last positions. Preserve manual bends unless the layout requires changing them. `save()` refreshes named endpoints and preserves explicit bends. Use `netlist()` to inspect nets, unconnected pins, and dangling connections, which may be intentional.

Call `load()` on the open project, save meaningful revisions atomically with `save()`, and let the GUI watch the file. A save checks the loaded or last-saved file signature. If it has changed, stop and reconcile the latest revision before saving. Avoid writing partial JSON directly to an open project.

Run `python generate_demo.py demo.abdraw --step --preview demo.png` to see the workflow. Open the first revision, enable **View → Auto-Reload on External Changes**, and press Enter in the script to publish the next revision. Finish any live wire or drag in the GUI before expecting a reload.

## Native JSON

- A v2 document contains `version: "2.0"`, `package_title`, `active` (zero-based sheet index), `theme` (light or dark), and `sheets`. Legacy documents use a top-level `shapes` array and are promoted to one sheet by the API.
- Each sheet contains a `shapes` array. `name`, `width`, and `height` default to a numbered name and 1700 × 1100 units when omitted. `next_id` is generated by the API and must exceed all IDs in that sheet.
- Each shape requires `shape_type`, `x1`, `y1`, `x2`, `y2`, `color`, and `width` (stroke width). The API defaults color to black and stroke width to 2. It assigns a positive, sheet-local `shape_id`. Array order controls stacking. Runtime Tk item IDs are excluded.
- Coordinates are world canvas units, equivalent to pixels at 100% zoom, with x increasing right and y increasing down. The default grid is 20 units. Free positioning and sub-grid pins are supported.
- Optional shape fields include `fill_color`, `text`, `font_size`, `label`, `label_offset_x`, `label_offset_y`, `ports`, `connections`, `waypoints`, `routing`, `bus`, `net_name`, `slice_label`, and arrow and dash styles. See the dataclass for defaults.
- A pin requires a unique `name` on its block. `side` is L/R/T/B and defaults to L. `direction` defaults to inout. Optional `position` runs from 0 to 1, measured top-to-bottom or left-to-right. Omit it for automatic spacing. Optional `offset` is signed distance along the edge in world units and is clamped to the edge. Label offsets move just the text, and `hide_label` suppresses it.
- Wire `connections` contain `endpoint` (start or end), `target_id` on the same sheet, and `port_name` for a named pin. Legacy unnamed geometric bindings may omit `port_name`. Orthogonal routing is automatic unless manual waypoints are specified. A bus is a styled electrical wire. Its conductors are not individually modeled by the bus flag.
- An image shape requires `image_data`, a base64 PNG string embedded in JSON without a data URL prefix. Use `sheet.image()` for supported source formats. Transparency is preserved, and the project works without the original image.

`shapes.py` defines shape serialization and pin geometry. `canvas_manager.py` supplies drawing, routing, and netlist calculations. `file_manager.py` renders PNG/PDF. `project_io.py` provides atomic writes and consistent reads. `live_reload.py` monitors project changes. Run `python -m unittest discover -s tests` to verify changes.
