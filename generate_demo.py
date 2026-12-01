"""Generate a sample abDraw project in revisions that the GUI can follow."""

import argparse
from pathlib import Path
from tempfile import NamedTemporaryFile
from time import sleep

from abdraw import Project


def generate(path, pause):
    from PIL import Image, ImageDraw

    project = Project("Controller and sensor harness")
    main = project.rename_sheet(0, "Harness")
    main.text(120, 95, "Controller and sensor harness", font_size=24, font_bold=True)
    controller = main.block(140, 230, 220, 250, label="Controller", fill_color="#e6edf7")
    supply = main.block(140, 560, 220, 140, label="5 V supply", fill_color="#eeeeee")
    for i, name in enumerate(("DATA", "CLK", "5V", "GND"), 1):
        main.add_pin(controller, name, "R", position=i / 5)
    main.add_pin(supply, "5V", "R", position=.35)
    main.add_pin(supply, "GND", "R", position=.70)
    project.save(path)
    print(f"Stage 1 - Open {path} in abDraw and enable View > Auto-Reload on External Changes.",
          flush=True)
    pause()

    photo = Image.new("RGBA", (360, 240), "#205846")
    draw = ImageDraw.Draw(photo)
    draw.rounded_rectangle((130, 60, 270, 180), radius=8, fill="#16262b")
    for y in (46, 94, 143, 191):
        draw.rectangle((0, y - 7, 46, y + 7), fill="#d1a855")
    draw.text((155, 105), "SENSOR", fill="white")
    with NamedTemporaryFile(suffix=".png", dir=path.parent, delete=False) as stream:
        asset = Path(stream.name)
    try:
        photo.save(asset)
        sensor = main.image(asset, 850, 230, width=360, label="Sensor module", label_offset_y=145)
    finally:
        asset.unlink()
    for i, name in enumerate(("DATA", "CLK", "5V", "GND"), 1):
        main.add_pin(sensor, name, "L", position=i / 5, label_offset=(45, 0))
    project.save()
    print("Stage 2 - Embedded sensor illustration and pins added.", flush=True)
    pause()

    for i, (name, color) in enumerate((("DATA", "#1554a0"), ("CLK", "#722c8d")), 1):
        y = 230 + i * 50
        main.wire((controller, name), (sensor, name), color=color, net_name=name,
                  waypoints=[(565, y), (565, sensor.port_anchor(name)[1])])
    for name, color, y in (("5V", "#bb2233", 610), ("GND", "black", 660)):
        start_y = supply.port_anchor(name)[1]
        end_y = sensor.port_anchor(name)[1]
        main.bus((supply, name), (sensor, name), color=color, net_name=name,
                 waypoints=[(620, start_y), (620, y), (750, y), (750, end_y)])
    notes = project.add_sheet("Connector notes")
    notes.text(140, 120, "Sensor harness\nDATA and CLK are logic signals.\n5V and GND power the module.",
               font_size=18)
    project.save()
    print("Stage 3 - Wires, buses, and connector notes added.", flush=True)
    return project


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("project", type=Path)
    parser.add_argument("--delay", type=float, default=4)
    parser.add_argument("--step", action="store_true", help="wait for Enter between revisions")
    parser.add_argument("--preview", type=Path, help="also save a PNG of the finished harness")
    args = parser.parse_args()
    if args.project.exists():
        parser.error("choose a new project path")
    pause = (lambda: input("Press Enter for the next revision... ")) if args.step else (
        lambda: sleep(args.delay))
    project = generate(args.project, pause)
    if args.preview:
        project.preview_png(args.preview, "Harness")


if __name__ == "__main__":
    main()
