"""Coordinate-free example of a small control wiring diagram."""
import argparse
from pathlib import Path

from abdraw import Project


def generate():
    project = Project("Controller and operator panel")
    diagram = project.diagram()
    controller = diagram.assembly("Controller")
    panel = diagram.panel("Operator panel", ["Enable", "Status", "Reset"])
    for name in ("Enable", "Status"):
        diagram.interface(controller, name)
        diagram.interface(panel, name)
    diagram.harness("WH-ENABLE", (controller, "Enable"), (panel, "Enable"),
                    conductors=[{"name": "Enable", "color": "#3659b3"}, "Return"])
    diagram.harness("WH-STATUS", (controller, "Status"), (panel, "Status"))
    diagram.interface(panel, "Reset", "B")  # intentionally unwired
    diagram.layout(fit_page=True)
    return project


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    project = generate()
    errors = [issue for issue in project.diagram().validate() if issue.severity == "error"]
    if errors:
        raise SystemExit(errors)
    project.save(args.output)
    project.preview_png(args.output.with_suffix(".png"))
