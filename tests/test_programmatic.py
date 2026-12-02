import json
from pathlib import Path
import shutil
import time
import unittest
from unittest.mock import patch
from uuid import uuid4

from abdraw import Project
from project_io import ProjectChangedError, atomic_save, file_signature


class WorkspaceTest(unittest.TestCase):
    def setUp(self):
        self.folder = Path.cwd() / ("abdraw-test-" + uuid4().hex)
        self.folder.mkdir()
        self.addCleanup(shutil.rmtree, self.folder)


class ProjectTests(WorkspaceTest):
    def test_loaded_project_saves_only_to_its_open_path(self):
        live = self.folder / "live.abdraw"
        other = self.folder / "different.abdraw"
        Project("Initial").save(live)
        project = Project.load(live)
        project.title = "New revision"
        with self.assertRaisesRegex(ValueError, "project you loaded"):
            project.save(other)
        self.assertFalse(other.exists())
        project.save_copy(other)
        self.assertEqual(Project.load(live).title, "Initial")
        self.assertEqual(Project.load(other).title, "New revision")
        project.save()
        self.assertEqual(Project.load(live).title, "New revision")

    def test_demo_publishes_three_standalone_revisions(self):
        from generate_demo import generate

        path = self.folder / "demo.abdraw"
        stages = []
        with patch("builtins.print"):
            final = generate(path, lambda: stages.append(Project.load(path)))
        self.assertEqual(len(stages), 2)
        self.assertEqual([len(stage.sheet().shapes) for stage in stages + [final]], [3, 4, 8])
        self.assertTrue(any(shape.image_data for shape in stages[1].sheet().shapes.values()))
        self.assertTrue(final.netlist()["nets"])

    def test_create_modify_and_export(self):
        from PIL import Image

        source = self.folder / "device.png"
        Image.new("RGBA", (32, 16), (200, 50, 60, 160)).save(source)
        path = self.folder / "wiring.abdraw"
        project = Project("Harness")
        project.properties["revision"] = "A"
        sheet = project.rename_sheet(0, "Harness")
        first = sheet.block(100, 100, 100, 80, label="Controller")
        second = sheet.image(source, 400, 120, width=100, label="Sensor")
        sheet.add_pin(first, "A", "R", position=.25, offset=5, label_offset=(12, -4))
        sheet.add_pin(second, "B", "L", position=.5)
        wire = sheet.bus((first, "A"), (second, "B"), net_name="HARNESS",
                         slice_label="[3:0]", color="#335577", width=4,
                         waypoints=[(300, 125), (300, 145)])
        self.assertEqual(first.port_anchor("A"), (200, 125))
        project.add_sheet("Notes").text(100, 100, "Pinout", font_bold=True)
        self.assertEqual(project.validate(), [])
        project.save(path)
        source.unlink()
        project = Project.load(path)
        self.assertEqual(project.properties["revision"], "A")
        sheet = project.sheet("Harness")
        sheet.move(first.shape_id, 120, 200)
        sheet.resize(first.shape_id, 200, 100)
        sheet.modify_pin(first.shape_id, "A", name="DATA", offset=8)
        self.assertEqual(sheet.get(wire.shape_id).connections[0]["port_name"], "DATA")
        self.assertEqual(project.netlist()["nets"][0]["pins"][0], ("Harness", "Controller", "DATA"))
        project.save()
        sheet = Project.load(path).sheet()
        updated = sheet.get(wire.shape_id)
        self.assertEqual((updated.x1, updated.y1), (320, 233))
        self.assertEqual(updated.waypoints, [[300, 125], [300, 145]])
        self.assertTrue(updated.bus and updated.user_routed)
        self.assertEqual((updated.width, updated.color, updated.slice_label), (4, "#335577", "[3:0]"))
        preview = self.folder / "preview.png"
        project.preview_png(preview, "Harness")
        with Image.open(preview) as rendered:
            self.assertEqual(rendered.format, "PNG")
        sheet.remove_pin(first.shape_id, "DATA")
        self.assertEqual(len(updated.connections), 1)
        sheet.delete(second.shape_id)
        self.assertEqual(updated.connections, [])

    def test_legacy_and_sample_project(self):
        arbitrary = {"shape_type": "rectangle", "x1": 10, "x2": 60, "y1": 10, "y2": 50,
                     "color": "black", "width": 2}
        legacy = Project.from_dict({"shapes": [arbitrary, dict(arbitrary, shape_id=8)]})
        self.assertEqual(set(legacy.sheet().shapes), {8, 9})
        self.assertEqual(legacy.sheet().block(0, 0, 20, 20).shape_id, 10)
        shipped = Project.load(Path(__file__).resolve().parents[1] / "output" / "abCore16.abdraw")
        self.assertEqual(len(shipped.sheets), 6)
        self.assertEqual(shipped.validate(), [])
        self.assertTrue(shipped.netlist()["nets"])

    def test_validation_layout_and_atomic_guard(self):
        path = self.folder / "protected.abdraw"
        project = Project()
        sheet = project.sheet()
        first = sheet.block(0, 0, 20, 30)
        second = sheet.block(40, 50, 20, 20)
        sheet.arrange([first, second], 20, 30, direction="column", gap=5)
        sheet.align([first, second], edge="right")
        self.assertEqual(second.get_bounds(), (20, 65, 40, 85))
        pin = sheet.add_pin(first, "bad", position=2)
        self.assertTrue(project.validate())
        pin["position"] = .2
        project.save(path)
        externally = Project.load(path)
        externally.title = "New on disk"
        externally.save()
        project.title = "Old draft"
        with self.assertRaises(ProjectChangedError):
            project.save()
        self.assertEqual(Project.load(path).title, "New on disk")
        self.assertEqual(list(self.folder.glob("*.tmp")), [])


class LiveReloadTests(WorkspaceTest):
    def make_app(self):
        import tkinter as tk
        from drawing_app import DrawingApp

        try:
            root = tk.Tk()
        except tk.TclError as exc:
            self.skipTest(f"Tk display unavailable: {exc}")
        self.addCleanup(root.destroy)
        self.app = DrawingApp(root)
        self.fm = self.app.file_manager
        self.cm = self.app.canvas_manager
        self.fm.live_reload.interval = 20
        self.path = self.folder / "watched.abdraw"
        project = Project("Original")
        second = project.add_sheet("Wiring")
        second.block(100, 100, 180, 90, label="Controller")
        project.active = 1
        project.save(self.path)
        with patch("file_manager.filedialog.askopenfilename", return_value=self.path):
            self.assertTrue(self.fm.open_drawing())
        return project

    def pump(self, until=lambda: False, timeout=.18):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            self.app.root.update()
            if until():
                return True
            time.sleep(.005)
        return False

    def test_reload_partial_direct_atomic_and_viewport(self):
        project = self.make_app()
        self.app.set_zoom(1.5)
        self.app._move_view_origin(105, 125)
        self.cm.selected_shape = self.cm.shapes[0]
        origin = (self.app.canvas.canvasx(0), self.app.canvas.canvasy(0))
        self.path.write_text('{"sheets": [', encoding="utf-8")
        self.pump()
        self.assertEqual(self.cm.package_title, "Original")
        self.fm.live_reload.set_enabled(True)
        with patch("file_manager.messagebox.showerror") as dialog:
            self.pump()
            self.assertEqual(self.cm.package_title, "Original")
            project.title = "Direct"
            self.path.write_text(json.dumps(project.to_dict()), encoding="utf-8")
            self.assertTrue(self.pump(lambda: self.cm.package_title == "Direct", timeout=3))
            dialog.assert_not_called()
        self.assertEqual(self.cm.active_sheet, 1)
        self.assertEqual(self.cm.selected_shape.shape_id, 1)
        self.assertEqual(self.app.canvas.zoom, 1.5)
        self.assertEqual(origin, (self.app.canvas.canvasx(0), self.app.canvas.canvasy(0)))
        self.cm.undo_stack.append({"obsolete": True})
        self.app.ortho_in_progress = True
        for title in ("First replacement", "Latest replacement"):
            project.title = title
            atomic_save(self.path, project.to_dict())
            self.pump()
            self.assertEqual(self.cm.package_title, "Direct")
        self.app.ortho_in_progress = False
        self.assertTrue(self.pump(lambda: self.cm.package_title == "Latest replacement", timeout=3))
        self.assertEqual(self.cm.undo_stack, [])
        self.assertEqual(self.cm.redo_stack, [])

    def test_dirty_conflict_and_unchanged_polling(self):
        project = self.make_app()
        with patch("live_reload.Project.load", wraps=Project.load) as load:
            self.pump()
            load.assert_not_called()
            self.fm.live_reload.set_enabled(True)
            self.pump()
            load.assert_not_called()
            self.assertTrue(self.fm.save_to_file(self.path))
            self.pump()
            load.assert_not_called()
        self.cm.shapes[0].label = "Local draft"
        self.fm.mark_modified()
        project.title = "External"
        atomic_save(self.path, project.to_dict())
        with patch("file_manager.messagebox.askyesno", return_value=False) as confirm:
            self.assertTrue(self.pump(lambda: self.fm.live_reload.suspended, timeout=3))
            self.pump()
            confirm.assert_called_once()
        self.assertEqual(self.cm.shapes[0].label, "Local draft")
        signature = file_signature(self.path)
        with patch("file_manager.messagebox.showerror") as error:
            self.assertFalse(self.fm.save_to_file(self.path))
            error.assert_called_once()
        self.assertEqual(file_signature(self.path), signature)
        with patch("file_manager.messagebox.askyesno", return_value=True):
            self.fm.reload_from_disk()
        self.assertEqual(self.cm.package_title, "External")
        self.assertFalse(self.fm.modified or self.fm.live_reload.suspended)
        self.assertEqual(self.cm.shapes[0].label, "Controller")

    def test_invalid_render_rolls_back_to_current_document(self):
        project = self.make_app()
        self.fm.live_reload.set_enabled(True)
        self.cm.selected_shape = self.cm.shapes[0]
        project.title = "Unrenderable"
        project.sheet("Wiring").get(1).color = "definitely-not-a-tk-color"
        atomic_save(self.path, project.to_dict())
        self.assertTrue(self.pump(lambda: self.fm.live_reload.failed is not None, timeout=3))
        self.assertEqual(self.cm.package_title, "Original")
        self.assertEqual(self.cm.selected_shape.shape_id, 1)
        project.title = "Recovered"
        project.sheet("Wiring").get(1).color = "blue"
        atomic_save(self.path, project.to_dict())
        self.assertTrue(self.pump(lambda: self.cm.package_title == "Recovered", timeout=3))
