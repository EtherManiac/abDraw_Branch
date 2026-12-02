"""Audit and reflow a copy of the earlier fixture diagram with the reusable API."""
import argparse
from collections import Counter
from hashlib import sha256
import json
from pathlib import Path
from time import perf_counter

from abdraw import Project
from diagram_layout import Preferences
from layout_geometry import Box


def describe(project):
    start = perf_counter()
    diagram = project.diagram()
    issues = diagram.validate()
    inset_fractions = {}
    for parent, record in diagram.assemblies.items():
        body = diagram.sheet.get(int(parent))
        bounds = Box(*body.get_bounds())
        for ident, info in record["children"].items():
            if info["role"] == "image":
                image = Box(*diagram.sheet.get(int(ident)).get_bounds())
                inset_fractions[body.label] = round(image.width*image.height/(bounds.width*bounds.height), 3)
    return {"objects": len(diagram.sheet.shapes), "nets": len(project.netlist()["nets"]),
            "sheet_size": [diagram.sheet.width, diagram.sheet.height],
            "inset_area_fractions": inset_fractions,
            "errors": dict(Counter(i.type for i in issues if i.severity == "error")),
            "warnings": dict(Counter(i.type for i in issues if i.severity == "warning")),
            "audit_and_netlist_seconds": round(perf_counter()-start, 3)}


def run(original, output):
    source_digest = sha256(original.read_bytes()).hexdigest()
    output.mkdir(parents=True, exist_ok=True)
    after_path = output / "fixture-after.abdraw"
    if after_path.resolve() == original.resolve():
        raise ValueError("Benchmark output must be separate from the source.")
    before = Project.load(original)
    diagram = before.diagram()
    sheet = diagram.sheet
    bodies = [obj for obj in sheet.shapes.values() if obj.shape_type == "rectangle" and obj.ports]
    photos = [obj for obj in sheet.shapes.values() if obj.shape_type == "image"]
    # Infer only existing visual containment for a fair before-audit.
    for body in bodies:
        children = [obj for obj in sheet.shapes.values()
                    if obj is not body and obj.shape_type in ("rectangle", "circle", "image", "text")
                    and not obj.ports and Box(*body.get_bounds()).contains(Box(*obj.get_bounds()))]
        diagram.adopt(body, children)
    result = {"before": describe(before)}
    start = perf_counter()
    before.preview_png(output / "fixture-before.png")
    result["before"]["preview_seconds"] = round(perf_counter()-start, 3)

    # Reload independently so the audit's containment records stay local.
    after = Project.load(original)
    diagram = after.diagram(preferences=Preferences(channel=330, gap=60))
    sheet = diagram.sheet
    bodies = [sheet.get(obj.shape_id) for obj in bodies]
    photos = [sheet.get(obj.shape_id) for obj in photos]
    wires = [obj for obj in sheet.shapes.values() if obj.bus and obj.connections and not obj.annotation]
    notes = [obj.text for obj in sheet.shapes.values() if obj.text and "TBD" in obj.text
             and "CONDUCTOR BREAKOUT" not in obj.text]
    small_graphics = {body.shape_id: [obj for obj in sheet.shapes.values()
                      if obj is not body and obj.shape_type in ("circle", "text") and not obj.ports
                      and Box(*body.get_bounds()).contains(Box(*obj.get_bounds()))]
                      for body in bodies if body.shape_id not in {ref["target_id"] for wire in wires
                                                                  for ref in wire.connections}
                      and not any(Box(*body.get_bounds()).contains(Box(*p.get_bounds())) for p in photos)}
    keep = {obj.shape_id for obj in [*bodies, *photos, *wires]}
    keep.update(obj.shape_id for children in small_graphics.values() for obj in children)
    for ident in list(sheet.shapes):
        if ident not in keep:
            sheet.delete(ident)
    source_ids = {wire.connections[0]["target_id"] for wire in wires}
    destination_ids = {wire.connections[1]["target_id"] for wire in wires}
    for body in bodies:
        children = [photo for photo in photos if Box(*body.get_bounds()).contains(Box(*photo.get_bounds()))]
        is_panel = "PANEL" in (body.label or "")
        diagram.adopt(body, children + small_graphics.get(body.shape_id, []),
                      cluster="Panel" if is_panel else "Hardware",
                      column=2 if body.shape_id in destination_ids else 1 if body.shape_id in source_ids else 0)
        if is_panel:
            for pin in body.ports:
                diagram.component(body, pin["name"])
        for pin in body.ports:
            # Existing named connections supply the semantics. Orient the
            # panel banks toward each other; the engine orders and sizes them.
            if any(ref["target_id"] == body.shape_id and ref.get("port_name") == pin["name"]
                   for wire in wires for ref in wire.connections):
                diagram.auto_pin(body, pin["name"], "L" if body.shape_id in destination_ids else "R")
    for wire in wires:
        diagram.adopt_harness(wire, wire.net_name, conductors=())

    info = after.add_sheet("Unresolved interfaces")
    info.text(48, 48, "Fixture engineering follow-up", font_bold=True, font_size=22)
    for n, note in enumerate(dict.fromkeys(notes)):
        info.text(48, 100+n*30, note, font_size=13)
    info.height = max(info.height, 150+len(set(notes))*30)

    start = perf_counter()
    issues = diagram.layout(fit_page=True)
    result["layout_seconds"] = round(perf_counter()-start, 3)
    result["after"] = describe(after)
    result["remaining_diagnostics"] = [
        {"type": i.type, "severity": i.severity, "object_ids": i.object_ids,
         "region": list(i.region), "explanation": i.explanation, "suggestion": i.suggestion}
        for i in issues if i.severity == "error"]
    connectivity = lambda project: {net["name"]: sorted(net["pins"]) for net in project.netlist()["nets"]}
    assert connectivity(before) == connectivity(after), "The fixture's recorded associations changed."
    after.save_copy(after_path)
    start = perf_counter()
    after.preview_png(output / "fixture-after.png")
    result["after"]["preview_seconds"] = round(perf_counter()-start, 3)
    result["source_unchanged"] = sha256(original.read_bytes()).hexdigest() == source_digest
    assert result["source_unchanged"]
    (output / "metrics.json").write_text(json.dumps(result, indent=2), encoding="utf-8")
    print(json.dumps({key: value for key, value in result.items()
                      if key != "remaining_diagnostics"}, indent=2))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    run(args.source, args.output)
