from PIL import Image

from abdraw import Project
from diagram_layout import Preferences
from layout_geometry import Box, motion_hits, segments
from test_programmatic import WorkspaceTest


def errors(diagram):
    return [issue for issue in diagram.validate() if issue.severity == "error"]


class LayoutTests(WorkspaceTest):
    def test_gui_retains_metadata_and_moves_assembly_without_layout(self):
        import tkinter as tk
        from drawing_app import DrawingApp
        from diagram_layout import Diagram

        try:
            root = tk.Tk()
        except tk.TclError as exc:
            self.skipTest(f"Tk display unavailable: {exc}")
        self.addCleanup(root.destroy)
        p = Project()
        d = p.diagram()
        first = d.panel("Source", ["Pilot lamp"])
        second = d.assembly("Destination")
        d.interface(first, "TX")
        d.interface(second, "RX")
        wire = d.harness("WH-GUI", (first, "TX"), (second, "RX"))
        d.layout(fit_page=True)
        child_id = int(next(iter(d._record(first)["children"])))
        graphics = d.routes[str(wire.shape_id)]["graphics"]
        incoming = self.folder / "source.abdraw"
        p.save(incoming)
        app = DrawingApp(root)
        root.update()
        fm, cm = app.file_manager, app.canvas_manager
        with patch("file_manager.filedialog.askopenfilename", return_value=incoming):
            self.assertTrue(fm.open_drawing())
        shape_by_id = {shape.shape_id: shape for shape in cm.shapes}
        live = shape_by_id[first.shape_id]
        child = shape_by_id[child_id]
        caption = shape_by_id[graphics["unknown"]]
        pin_item = app.canvas.find_withtag("port_label")[0]
        for zoom in (0.5, 1, 1.1, 1.5, 2, 1):
            app.set_zoom(zoom, interactive=True)
            for item, size in ((caption.canvas_id, caption.font_size),
                               (live.label_canvas_id, live.label_size), (pin_item, 9)):
                font = app.canvas.tk.splitlist(app.canvas.itemcget(item, "font"))
                self.assertEqual(int(font[1]), -max(1, round(size * zoom)))
        before = child.get_bounds()
        cm.selected_shape = live
        cm.drag_data = {"x": live.x1, "y": live.y1}
        with patch.object(Diagram, "layout", side_effect=AssertionError("Unexpected layout")), patch.object(
                Diagram, "route", side_effect=AssertionError("Unexpected router")):
            app._drag_move(live.x1+12, live.y1+20)
            app.set_zoom(1.4)
            root.update()
        self.assertEqual(child.get_bounds(), tuple(v+d for v, d in zip(before, (12, 20, 12, 20))))
        start = shape_by_id[graphics["bundle_start"]]
        self.assertEqual((start.x1, start.y1), live.port_anchor("TX"))
        self.assertTrue(fm.save_to_file(self.folder / "gui-copy.abdraw"))
        saved = Project.load(self.folder / "gui-copy.abdraw")
        self.assertIn("agent_layout", saved.sheet().properties)
        self.assertEqual(saved.diagram()._record(first.shape_id)["children"].keys(), {str(child_id)})

    def test_parallel_harnesses_and_graphical_editing(self):
        project = Project()
        diagram = project.diagram()
        source = diagram.assembly("Controller")
        panel = diagram.panel("Meter panel", ["DATA 1", "DATA 2", "DATA 3", "DATA 4"])
        wires = []
        for i in range(1, 5):
            name = f"DATA {i}"
            diagram.interface(source, f"Long connector name {i}", "R")
            diagram.interface(panel, name, "L")
            wires.append(diagram.harness(f"WH-{i}", (source, f"Long connector name {i}"), (panel, name),
                                         conductors=[{"name": "Signal", "color": "#2255a0"}, "Return"]))
        diagram.interface(panel, "Spare", "B")
        diagram.layout(fit_page=True)
        self.assertEqual(errors(diagram), [])
        self.assertEqual(len(project.netlist()["nets"]), 4)
        self.assertEqual(len(project.netlist()["unconnected"]), 1)
        wire = wires[0]
        record = diagram.routes[str(wire.shape_id)]
        ids = record["graphics"].copy()
        original = Box(*record["breakout"])
        diagram.move(panel, panel.x1 + 80, panel.y1)
        self.assertEqual(errors(diagram), [])
        self.assertEqual(record["graphics"], ids)
        self.assertGreater(Box(*record["breakout"]).center[0], original.center[0])
        diagram.remove_conductor(wire, "Return")
        self.assertNotIn("Return:run", record["graphics"])
        diagram.add_conductor(wire, "Sense", color="red")
        self.assertIn("Sense:run", record["graphics"])
        self.assertEqual(record["graphics"]["Signal:run"], ids["Signal:run"])
        self.assertTrue(all(not diagram.sheet.get(i).connections for i in record["graphics"].values()))
        self.assertEqual(errors(diagram), [])
        path = self.folder / "parallel.abdraw"
        project.save(path)
        reopened = Project.load(path)
        self.assertEqual(errors(reopened.diagram()), [])
        self.assertEqual(len(reopened.netlist()["nets"]), 4)
        png = self.folder / "parallel.png"
        reopened.preview_png(png)
        with Image.open(png) as im:
            self.assertTrue(any(rgb == (34, 85, 160) for _, rgb in im.getcolors(65536)))

    def test_image_and_multiline_label_measurement(self):
        file = self.folder / "board.png"
        Image.new("RGBA", (500, 300), (70, 130, 71, 200)).save(file)
        p = Project()
        d = p.diagram()
        board = d.pcb("Board", file)
        panel = d.panel("Control panel", ["A very long enable label", "Status"])
        d.interface(board, "CTRL")
        d.interface(panel, "CTRL")
        d.harness("WH-A", (board, "CTRL"), (panel, "CTRL"))
        d.layout(fit_page=True)
        self.assertEqual(errors(d), [])
        child = d.sheet.get(int(next(iter(d._record(board)["children"]))))
        bounds = Box(*child.get_bounds())
        self.assertTrue(d.bounds(board, "body").contains(bounds))
        self.assertAlmostEqual(bounds.width/bounds.height, 5/3)
        d.move(board, board.x1+20, board.y1+30)
        moved = Box(*child.get_bounds())
        self.assertEqual(moved.left-bounds.left, 20)
        self.assertEqual(moved.top-bounds.top, 30)
        d.resize(board, 540, 340)
        self.assertTrue(d.bounds(board, "body").contains(d.bounds(child)))
        first = d.sheet.text(60, 600, "An intentionally long title\nSecond line", font_size=22)
        second = d.sheet.text(65, 625, "Second caption", font_size=18)
        self.assertTrue(d.bounds(first, "text").overlaps(d.bounds(second, "text")))
        self.assertTrue(any(i.type == "text_overlap" and first.shape_id in i.object_ids for i in errors(d)))
        self.assertIn(second.shape_id, [r.object_id for r in d.query(d.bounds(first), kinds={"text"})])
        d.permit_overlap(first, second)
        self.assertFalse(any(i.type == "text_overlap" and first.shape_id in i.object_ids for i in errors(d)))

    def test_obstacle_manual_wire_and_incremental_device(self):
        p = Project()
        d = p.diagram(preferences=Preferences(channel=260))
        a = d.assembly("Source", at=(45, 90), locked=True)
        b = d.assembly("Destination", at=(740, 90), locked=True)
        obstruction = d.assembly("Obstacle", at=(335, 85), locked=True)
        d.resize(obstruction, 190, 135)
        for obj, side in [(a, "R"), (b, "L")]:
            d.interface(obj, "Signal", side, position=.45)
            d.interface(obj, "Manual", side, position=.8)
        managed = d.connect((a, "Signal"), (b, "Signal"), name="Signal path")
        manual = d.connect((a, "Manual"), (b, "Manual"),
                           waypoints=[(240, 250), (650, 250)])
        before = manual.waypoints[:]
        d.layout()
        self.assertEqual(manual.waypoints, before)
        self.assertTrue(managed.waypoints)
        obstacle = d.bounds(obstruction, "body")
        path = d._wire_paths()[managed.shape_id]
        self.assertFalse(any(motion_hits(x, y, obstacle) for x, y in segments(path)))
        self.assertEqual(errors(d), [])
        bounds = [body.get_bounds() for body in (a, b, obstruction)]
        third = d.assembly("Late addition")
        d.layout(incremental=True)
        self.assertEqual([body.get_bounds() for body in (a, b, obstruction)], bounds)
        self.assertEqual(errors(d), [])
        self.assertFalse(d.bounds(third).overlaps(d.bounds(a)))

    def test_repair_and_unsatisfied_routing_are_reported(self):
        p = Project()
        d = p.diagram()
        a = d.assembly("A", at=(60, 60), locked=True)
        b = d.assembly("B", at=(70, 70))
        self.assertTrue(any(i.type == "object_overlap" for i in errors(d)))
        d.repair()
        self.assertEqual(errors(d), [])
        self.assertEqual(a.get_bounds()[:2], (60, 60))
        d.interface(a, "A1", "R", position=.5)
        d.interface(b, "B1", "L", position=.5)
        d.lock(b)
        d.move(b, a.x2+4, a.y1, reroute=False)
        w = d.harness("UNSAT", (a, "A1"), (b, "B1"))
        d.route()
        self.assertTrue(any(i.type in ("route_unavailable", "breakout_unavailable")
                            and w.shape_id in i.object_ids for i in errors(d)))
        self.assertEqual(len(w.connections), 2)
from unittest.mock import patch

