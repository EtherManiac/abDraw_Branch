# ============================================================================
# FILE: file_manager.py
# ============================================================================
"""
File operations for abDraw (save/load/export)
"""
import os
from pathlib import Path
from tkinter import filedialog, messagebox
from PIL import Image, ImageDraw
import tkinter as tk
from project_io import atomic_save, file_signature, read_project


class FileManager:
    """Handles file operations for drawings"""

    def __init__(self, app):
        self.app = app
        self.current_file = None
        self.modified = False
        self._font_cache = {}
        self.signature = None
        # The headless exporter only needs this class's rendering methods.
        if hasattr(app, "root"):
            from live_reload import LiveReload

            self.live_reload = LiveReload(self)

    def new_drawing(self):
        """Create a new drawing"""
        if not self.check_unsaved():
            return False

        self.app.canvas_manager.reset_package()
        self.current_file = None
        self.signature = None
        self.live_reload.reset()
        self.modified = False
        self.app.root.title("abDraw - Untitled")
        return True

    def open_drawing(self):
        """Open a drawing file"""
        if not self.check_unsaved():
            return False

        filename = filedialog.askopenfilename(
            title="Open Drawing",
            defaultextension=".abdraw",
            filetypes=[("abDraw files", "*.abdraw"), ("All files", "*.*")]
        )

        if not filename:
            return False

        try:
            data, signature = read_project(filename)

            # Load the whole package (v2 multi-sheet, or legacy single-sheet).
            self.app.canvas_manager.load_package(data)

            self.current_file = str(Path(filename).resolve())
            self.signature = signature
            self.live_reload.reset()
            self.modified = False
            self.app.root.title(f"abDraw - {os.path.basename(filename)}")
            self.app.status_bar.config(text=f"Opened: {os.path.basename(filename)}")
            return True

        except Exception as e:
            messagebox.showerror("Error", f"Failed to open file:\n{str(e)}")
            return False

    def save_drawing(self):
        """Save the current drawing"""
        if self.current_file:
            return self.save_to_file(self.current_file)
        else:
            return self.save_drawing_as()

    def save_drawing_as(self):
        """Save drawing with a new filename"""
        filename = filedialog.asksaveasfilename(
            title="Save Drawing As",
            defaultextension=".abdraw",
            filetypes=[("abDraw files", "*.abdraw"), ("All files", "*.*")]
        )

        if not filename:
            return False

        return self.save_to_file(filename)

    def save_to_file(self, filename):
        """Save drawing to specified file"""
        try:
            # Prepare data (full multi-sheet package)
            data = self.app.canvas_manager.serialize_package()

            filename = str(Path(filename).resolve())
            same_file = self.current_file and os.path.normcase(self.current_file) == os.path.normcase(filename)
            self.signature = atomic_save(filename, data, expected=self.signature if same_file else None)
            self.current_file = filename
            self.live_reload.reset()
            self.modified = False
            self.app.root.title(f"abDraw - {os.path.basename(filename)}")
            self.app.status_bar.config(text=f"Saved: {os.path.basename(filename)}")
            return True

        except Exception as e:
            messagebox.showerror("Error", f"Failed to save file:\n{str(e)}")
            return False

    def reload_busy(self):
        app = self.app
        return ((app._left_drawing and app.interaction is not None)
                or app._pan_button is not None or app.ortho_in_progress
                or app._wheel_active or app._wheel_frame is not None
                or app.root.grab_current() is not None)

    def accept_external(self, signature, data):
        """Apply a validated revision on the Tk thread with conflict protection."""
        try:
            if file_signature(self.current_file) != signature:
                return "retry"
        except OSError:
            return "retry"
        if self.modified:
            reload = messagebox.askyesno(
                "Project changed on disk",
                "An external version is available. Reload it and discard the unsaved edits "
                "in this window?\n\nChoose No to keep editing. Use Save As to preserve your "
                "edits in a separate project.",
                parent=self.app.root)
            if not reload:
                self.app.status_bar.config(text="Auto-reload paused · external version kept on disk")
                return "keep"
            try:
                if file_signature(self.current_file) != signature:
                    return "retry"
            except OSError:
                return "retry"

        app, cm = self.app, self.app.canvas_manager
        backup = cm.serialize_package()
        undo, redo = cm.undo_stack[:], cm.redo_stack[:]
        selected = cm.selected_shape.shape_id if cm.selected_shape else None
        group = [shape.shape_id for shape in cm.selected_shapes]
        sheet_index = cm.active_sheet
        sheet_name = cm.sheets[sheet_index]["name"]
        zoom = app.canvas.zoom
        origin = app.canvas.canvasx(0) * zoom, app.canvas.canvasy(0) * zoom
        incoming = dict(data, theme=app.theme)
        sheets = incoming["sheets"]
        matching = (sheet_index if sheet_index < len(sheets) and sheets[sheet_index]["name"] == sheet_name
                    else next((i for i, sheet in enumerate(sheets) if sheet["name"] == sheet_name), None))
        same_sheet = matching is not None
        if same_sheet:
            incoming["active"] = matching

        def restore_view(selection):
            app._move_view_origin(*origin)
            if selection:
                lookup = {shape.shape_id: shape for shape in cm.shapes}
                if group:
                    cm.set_group_selection([lookup[shape_id] for shape_id in group if shape_id in lookup])
                elif selected in lookup:
                    cm.selected_shape = lookup[selected]
                    app._reapply_selection_highlight()

        try:
            cm.load_package(incoming)
        except Exception as exc:
            cm.load_package(backup)
            cm.undo_stack[:], cm.redo_stack[:] = undo, redo
            restore_view(True)
            app.status_bar.config(text=f"External project could not be displayed · {exc}")
            return "failed"
        restore_view(same_sheet)
        self.signature = signature
        self.modified = False
        app.root.title(f"abDraw - {os.path.basename(self.current_file)}")
        app.status_bar.config(text=f"Reloaded external changes · {os.path.basename(self.current_file)}")
        return "loaded"

    def reload_from_disk(self):
        if not self.current_file or self.reload_busy():
            return
        from abdraw import Project

        try:
            project = Project.load(self.current_file)
            errors = project.validate()
            if errors:
                raise ValueError("\n".join(errors))
            outcome = self.accept_external(project.signature, project.to_dict())
            if outcome == "loaded":
                self.live_reload.reset()
        except Exception as exc:
            messagebox.showerror("Reload Project", str(exc), parent=self.app.root)

    def toggle_auto_reload(self):
        enabled = self.app.auto_reload_var.get()
        self.live_reload.set_enabled(enabled)
        status = "enabled" if enabled else "disabled"
        if enabled and self.live_reload.suspended:
            status = "paused · use Reload from Disk or Save As"
        self.app.status_bar.config(text=f"Auto-reload {status}")

    # ------------------------------------------------------------------
    # Image / document export (per-sheet and whole-package)
    # ------------------------------------------------------------------

    def export_png(self):
        """Export the ACTIVE sheet as a PNG image."""
        filename = filedialog.asksaveasfilename(
            title="Export Sheet as PNG", defaultextension=".png",
            filetypes=[("PNG files", "*.png"), ("All files", "*.*")])
        if not filename:
            return
        try:
            img = self.render_sheet_image(self.app.canvas_manager.active_sheet)
            img.save(filename, 'PNG')
            self.app.status_bar.config(text=f"Exported: {os.path.basename(filename)}")
        except ImportError:
            self._pillow_error()
        except Exception as e:
            messagebox.showerror("Error", f"Export failed:\n{str(e)}")

    def export_png_package(self):
        """Export every sheet as a numbered PNG into a chosen folder."""
        folder = filedialog.askdirectory(title="Export All Sheets as PNG (choose folder)")
        if not folder:
            return
        cm = self.app.canvas_manager
        try:
            base = self._safe(cm.package_title)
            for i, rec in enumerate(cm.sheets):
                img = self.render_sheet_image(i)
                name = f"{base}_{i + 1:02d}_{self._safe(rec['name'])}.png"
                img.save(os.path.join(folder, name), 'PNG')
            self.app.status_bar.config(
                text=f"Exported {len(cm.sheets)} sheet(s) to {os.path.basename(folder)}")
        except ImportError:
            self._pillow_error()
        except Exception as e:
            messagebox.showerror("Error", f"Export failed:\n{str(e)}")

    def export_pdf_sheet(self):
        """Export the ACTIVE sheet as a single-page PDF."""
        filename = filedialog.asksaveasfilename(
            title="Export Sheet as PDF", defaultextension=".pdf",
            filetypes=[("PDF files", "*.pdf"), ("All files", "*.*")])
        if not filename:
            return
        try:
            img = self.render_sheet_image(self.app.canvas_manager.active_sheet)
            img.save(filename, 'PDF', resolution=100.0)
            self.app.status_bar.config(text=f"Exported: {os.path.basename(filename)}")
        except ImportError:
            self._pillow_error()
        except Exception as e:
            messagebox.showerror("Error", f"Export failed:\n{str(e)}")

    def export_pdf_package(self):
        """Export the whole package as a single multi-page PDF (one page/sheet)."""
        filename = filedialog.asksaveasfilename(
            title="Export Package as PDF", defaultextension=".pdf",
            filetypes=[("PDF files", "*.pdf"), ("All files", "*.*")])
        if not filename:
            return
        cm = self.app.canvas_manager
        try:
            pages = [self.render_sheet_image(i) for i in range(len(cm.sheets))]
            if not pages:
                return
            pages[0].save(filename, 'PDF', resolution=100.0,
                          save_all=True, append_images=pages[1:])
            self.app.status_bar.config(
                text=f"Exported {len(pages)}-page PDF: {os.path.basename(filename)}")
        except ImportError:
            self._pillow_error()
        except Exception as e:
            messagebox.showerror("Error", f"Export failed:\n{str(e)}")

    def _pillow_error(self):
        messagebox.showerror("Error",
                             "Image/PDF export requires the Pillow library.\n"
                             "Install it with: pip install Pillow")

    @staticmethod
    def _safe(name):
        keep = "-_. "
        s = "".join(c if (c.isalnum() or c in keep) else "_" for c in (name or "")).strip()
        return s.replace(" ", "_") or "sheet"

    def _font(self, size, bold=False, italic=False):
        from PIL import ImageFont
        key = (size, bold, italic)
        if key in self._font_cache:
            return self._font_cache[key]
        candidates = []
        if bold and italic:
            candidates.append("DejaVuSans-BoldOblique.ttf")
        if bold:
            candidates.append("DejaVuSans-Bold.ttf")
        if italic:
            candidates.append("DejaVuSans-Oblique.ttf")
        candidates += ["DejaVuSans.ttf", "Arial.ttf", "arial.ttf"]
        font = None
        for nm in candidates:
            try:
                font = ImageFont.truetype(nm, size)
                break
            except Exception:
                continue
        if font is None:
            try:
                font = ImageFont.load_default(size)
            except Exception:
                font = ImageFont.load_default()
        self._font_cache[key] = font
        return font

    @staticmethod
    def _anchor(tk_anchor):
        # Map Tk text anchors to Pillow text anchors.
        return {"w": "lm", "e": "rm", "n": "ma", "s": "ms",
                "center": "mm", "nw": "la", "ne": "ra",
                "sw": "ld", "se": "rd"}.get(tk_anchor, "la")

    def _text(self, draw, x, y, s, font, fill, anchor="la", align="left",
              allow_light=False):
        # All exported text defaults to black so faint on-screen colors (e.g.
        # the light-blue net labels) stay legible in print. Interior labels
        # that must contrast a dark shape fill pass allow_light=True to keep
        # their auto-contrast color.
        if not allow_light:
            fill = "black"
        try:
            draw.text((x, y), str(s), font=font, fill=fill, anchor=anchor, align=align)
        except Exception:
            try:
                draw.text((x, y), str(s), font=font, fill=fill, anchor=anchor)
            except Exception:
                draw.text((x, y), str(s), font=font, fill=fill)

    def render_sheet_image(self, index):
        """Render one sheet to a white PIL image, reusing the canvas_manager
        routing/port/junction geometry. No Ghostscript needed.

        The page is rendered at the SHEET's defined width/height (so PNG/PDF
        export matches what would actually print), expanding only if shape
        content overflows that defined page size.
        """
        from PIL import Image, ImageDraw
        from canvas_manager import LINE_TYPES
        from image_assets import render_image

        cm = self.app.canvas_manager
        shapes = cm.shapes_for_sheet(index)
        sheet_rec = cm.sheets[index]
        with cm.sheet_geometry(shapes):
            # Start from the sheet's defined page size — this is the floor.
            minx = miny = 0
            maxx = sheet_rec.get('width', 1700)
            maxy = sheet_rec.get('height', 1100)

            def acc(px, py):
                nonlocal minx, miny, maxx, maxy
                minx = min(minx, px); miny = min(miny, py)
                maxx = max(maxx, px); maxy = max(maxy, py)

            for s in shapes:
                if s.shape_type in LINE_TYPES:
                    for px, py in cm.wire_polyline(s):
                        acc(px, py)
                else:
                    acc(s.x1, s.y1); acc(s.x2, s.y2)
                    for p in (getattr(s, 'ports', None) or []):
                        ax, ay = s.port_anchor(p['name'])
                        acc(ax, ay)

            margin = 44
            ox = margin - minx
            oy = margin - miny
            page_w = int((maxx - minx) + 2 * margin)
            page_h = int((maxy - miny) + 2 * margin)

            img = Image.new('RGB', (page_w, page_h), 'white')
            draw = ImageDraw.Draw(img)

            def T(px, py):
                return (px + ox, py + oy)

            blocks = [s for s in shapes if s.shape_type not in LINE_TYPES]
            wires = [s for s in shapes if s.shape_type in LINE_TYPES]

            for s in blocks:
                if s.shape_type == "image":
                    raster = render_image(s)
                    x, y, _, _ = s.get_bounds()
                    img.paste(raster, tuple(round(v) for v in T(x, y)), raster)
                self._img_block(draw, s, T)
            for s in wires:
                if s.shape_type == "block_arrow":
                    self._img_block_arrow(draw, s, T)
                else:
                    self._img_wire(draw, cm, s, T)
            for pt in cm.compute_junctions(shapes):
                x, y = T(pt[0], pt[1])
                draw.ellipse([x - 4, y - 4, x + 4, y + 4], fill='black', outline='black')
            for s in blocks:
                self._img_ports(draw, s, T)

            self._img_title_block(draw, page_w, page_h, index)
            return img

    def export_netlist(self):
        """Write the package netlist to a text file."""
        import datetime
        report = self.app.canvas_manager.build_netlist()
        filename = filedialog.asksaveasfilename(
            title="Export Netlist",
            defaultextension=".net",
            filetypes=[("Netlist", "*.net"), ("Text", "*.txt"), ("All files", "*.*")])
        if not filename:
            return
        title = self.app.canvas_manager.package_title
        lines = [f"abDraw Netlist - {title}",
                 f"Generated {datetime.datetime.now().isoformat(timespec='seconds')}",
                 f"Nets: {len(report['nets'])}   "
                 f"Unconnected pins: {len(report['unconnected'])}   "
                 f"Dangling nets: {len(report['dangling'])}", ""]
        for net in report['nets']:
            lines.append(f"NET {net['name']}")
            for (sheet, block, pin) in net['pins']:
                lines.append(f"    {sheet} / {block} . {pin}")
            lines.append("")
        if report['unconnected']:
            lines.append("UNCONNECTED PINS")
            for (sheet, block, pin) in report['unconnected']:
                lines.append(f"    {sheet} / {block} . {pin}")
            lines.append("")
        try:
            with open(filename, 'w') as f:
                f.write("\n".join(lines))
            self.app.status_bar.config(
                text=f"Netlist exported: {os.path.basename(filename)}")
        except Exception as e:
            messagebox.showerror("Error", f"Netlist export failed:\n{str(e)}")

    def _img_block(self, draw, s, T):
        """Draw a block/primitive body (no ports) to the export image."""
        import math
        col = "black"   # export: force black ink
        fill = "white"   # export: white fill so black labels stay readable
        w = max(1, int(s.width))
        # Normalize: a shape dragged past its opposite corner has x1>x2 or
        # y1>y2 -- Tk's canvas tolerates either order, PIL's ImageDraw does not.
        bx1, by1, bx2, by2 = s.get_bounds()
        if s.shape_type in ("rectangle", "square", "register", "adder"):
            r = getattr(s, 'corner_radius', 0) or 0
            if r > 0 and s.shape_type in ("rectangle", "square"):
                from canvas_manager import rounded_rect_points
                pts = [T(px, py) for px, py in
                       rounded_rect_points(bx1, by1, bx2, by2, r, 10)]
                draw.polygon(pts, outline=col, fill=fill)
                if w > 1:
                    draw.line(pts + [pts[0]], fill=col, width=w, joint="curve")
            else:
                draw.rectangle([T(bx1, by1), T(bx2, by2)], outline=col, fill=fill, width=w)
        elif s.shape_type == "mux":
            inset = min(20, abs(s.y2 - s.y1) * 0.18)
            pts = [T(s.x1, s.y1), T(s.x1, s.y2),
                   T(s.x2, s.y2 - inset), T(s.x2, s.y1 + inset)]
            draw.polygon(pts, outline=col, fill=fill)
            if w > 1:
                draw.line(pts + [pts[0]], fill=col, width=w, joint="curve")
        elif s.shape_type in ("circle", "ellipse"):
            draw.ellipse([T(bx1, by1), T(bx2, by2)], outline=col, fill=fill, width=w)
        elif s.shape_type == "triangle":
            cx = (s.x1 + s.x2) / 2
            pts = [T(cx, s.y1), T(s.x1, s.y2), T(s.x2, s.y2)]
            draw.polygon(pts, outline=col, fill=fill)
            if w > 1:
                draw.line(pts + [pts[0]], fill=col, width=w, joint="curve")
        elif s.shape_type == "connector":
            draw.ellipse([T(bx1, by1), T(bx2, by2)], outline=col,
                         fill="white", width=max(2, w))
            cx, cy = T((s.x1 + s.x2) / 2, (s.y1 + s.y2) / 2)
            self._text(draw, cx, cy, getattr(s, 'conn_name', None) or "?",
                       self._font(12, bold=True),
                       self.app.canvas_manager.label_color_for(s),
                       self._anchor("center"), allow_light=True)
        elif s.shape_type == "connector_on":
            draw.ellipse([T(bx1, by1), T(bx2, by2)], outline=col,
                         fill="white", width=max(2, w))
            ins = min(4, (bx2 - bx1) / 2 - 0.5, (by2 - by1) / 2 - 0.5)
            if ins > 0:
                draw.ellipse([T(bx1 + ins, by1 + ins), T(bx2 - ins, by2 - ins)],
                             outline=col, width=max(1, w - 1))
            cx, cy = T((s.x1 + s.x2) / 2, (s.y1 + s.y2) / 2)
            self._text(draw, cx, cy, getattr(s, 'conn_name', None) or "?",
                       self._font(11, bold=True),
                       self.app.canvas_manager.label_color_for(s),
                       self._anchor("center"), allow_light=True)
        elif s.shape_type == "text":
            tx, ty = T(s.x1, s.y1)
            size = getattr(s, 'font_size', 12) or 12
            align = getattr(s, 'text_align', 'left') or 'left'
            tk_anch = {"left": "nw", "center": "n", "right": "ne"}.get(align, "nw")
            self._text(draw, tx, ty, getattr(s, 'text', '') or '',
                       self._font(int(size), bold=getattr(s, 'font_bold', False)),
                       col, self._anchor(tk_anch), align=align)
        # Block title label (drawn centered like the canvas label).
        if getattr(s, 'label', None) and s.shape_type not in ("text", "connector", "connector_on"):
            lx = (s.x1 + s.x2) / 2 + getattr(s, 'label_offset_x', 0)
            ly = (s.y1 + s.y2) / 2 + getattr(s, 'label_offset_y', 0)
            cx, cy = T(lx, ly)
            self._text(draw, cx, cy, s.label,
                       self._font(int(getattr(s, 'label_size', 10) or 10),
                                  bold=getattr(s, 'label_bold', False),
                                  italic=getattr(s, 'label_italic', False)),
                       getattr(s, 'label_color', 'black') or "black",
                       self._anchor("center"),
                       align=getattr(s, 'label_align', 'center') or 'center')

    def _img_ports(self, draw, s, T):
        """Draw pin dots, labels, clock triangles, adder glyph to the image."""
        import math
        lbl_col = self.app.canvas_manager.label_color_for(s)
        for p in (getattr(s, 'ports', None) or []):
            px, py = s.port_anchor(p['name'])
            side = p.get('side', 'L')
            dx, dy = T(px, py)
            draw.ellipse([dx - 2.5, dy - 2.5, dx + 2.5, dy + 2.5],
                         fill="black", outline="black")
            if not p.get('hide_label'):
                lx, ly, anch = s.pin_label_position(p, (px, py))
                tx, ty = T(lx, ly)
                self._text(draw, tx, ty, p['name'], self._font(9),
                           lbl_col, self._anchor(anch), allow_light=True)
            if p['name'].lower() == 'clk':
                tri = 7
                if side == 'L':
                    pts = [(px, py - tri), (px, py + tri), (px + tri + 2, py)]
                elif side == 'R':
                    pts = [(px, py - tri), (px, py + tri), (px - tri - 2, py)]
                elif side == 'T':
                    pts = [(px - tri, py), (px + tri, py), (px, py + tri + 2)]
                else:
                    pts = [(px - tri, py), (px + tri, py), (px, py - tri - 2)]
                draw.line([T(*pt) for pt in pts] + [T(*pts[0])],
                          fill="black", width=max(1, int(s.width) - 1), joint="curve")
        if s.shape_type == "adder":
            cx, cy = T((s.x1 + s.x2) / 2, (s.y1 + s.y2) / 2)
            self._text(draw, cx, cy, "+", self._font(18, bold=True),
                       lbl_col, self._anchor("center"), allow_light=True)

    @staticmethod
    def _dashed_poly(draw, pts, fill, width, pattern):
        """Stroke a polyline with a dash `pattern` (alternating on/off run
        lengths), since Pillow has no native dash support."""
        import math
        if not pattern:
            draw.line(pts, fill=fill, width=width, joint="curve")
            return
        idx, on, remain = 0, True, float(pattern[0])
        for i in range(len(pts) - 1):
            x0, y0 = pts[i]; x1, y1 = pts[i + 1]
            seg = math.hypot(x1 - x0, y1 - y0)
            if seg == 0:
                continue
            ux, uy = (x1 - x0) / seg, (y1 - y0) / seg
            pos = 0.0
            while pos < seg:
                step = min(remain, seg - pos)
                if on:
                    draw.line([(x0 + ux * pos, y0 + uy * pos),
                               (x0 + ux * (pos + step), y0 + uy * (pos + step))],
                              fill=fill, width=width)
                pos += step
                remain -= step
                if remain <= 1e-9:
                    idx = (idx + 1) % len(pattern)
                    on = not on
                    remain = float(pattern[idx])

    def _img_block_arrow(self, draw, s, T):
        """Draw a filled block arrow to the export image (white fill, black
        outline, matching the schematic export convention)."""
        from canvas_manager import block_arrow_points
        pts = [T(px, py) for (px, py) in block_arrow_points(s)]
        w = max(1, int(s.width))
        draw.polygon(pts, outline="black", fill="white")
        if w > 1:
            draw.line(pts + [pts[0]], fill="black", width=w, joint="curve")

    def _img_wire(self, draw, cm, s, T):
        """Draw a wire (straight/ortho), bus width, arrowhead, slice tap, net label."""
        import math
        params = s.params or {}
        if params.get("layout_proxy"):
            return
        ink = s.color if params.get("layout_harness_graphic") and not s.bus else "black"
        poly = cm.wire_polyline(s)
        if len(poly) < 2:
            return
        bus = getattr(s, 'bus', False)
        w = max(1, int(s.width + (3 if bus else 0)))
        pts = [T(px, py) for px, py in poly]
        from canvas_manager import dash_tuple
        pat = dash_tuple(s)
        if pat:
            self._dashed_poly(draw, pts, ink, w, pat)
        else:
            draw.line(pts, fill=ink, width=w, joint="curve")
        # Arrowheads, honoring an explicit arrow_ends override.
        mode = getattr(s, 'arrow_ends', None)
        if mode is None:
            mode = 'one' if s.shape_type in ("arrow", "ortho_arrow") else 'none'
        size = 20 if bus else 16

        def _arrowhead(tip, base):
            ax, ay = poly[base]
            bx, by = poly[tip]
            ang = math.atan2(by - ay, bx - ax)
            h1 = (bx - size * math.cos(ang - math.pi / 6),
                  by - size * math.sin(ang - math.pi / 6))
            h2 = (bx - size * math.cos(ang + math.pi / 6),
                  by - size * math.sin(ang + math.pi / 6))
            draw.polygon([T(bx, by), T(*h1), T(*h2)], fill="black")

        if mode in ("one", "both"):
            _arrowhead(-1, -2)   # arrowhead at the end
        if mode == "both":
            _arrowhead(0, 1)     # arrowhead at the start
        # Bit-slice tap.
        label = getattr(s, 'slice_label', None)
        if label:
            tap = cm.slice_tap_point(s)
            if tap:
                cx, cy, ux, uy = tap
                draw.line([T(cx - 7, cy + 7), T(cx + 7, cy - 7)],
                          fill="black", width=max(1, int(s.width)))
                dx, dy = cm.slice_label_offset(s)
                tx, ty = T(cx + dx, cy + dy)
                self._text(draw, tx, ty, label, self._font(9), "black",
                           self._anchor("center"))
        # Net label — honor the user's drag override (net_label_dx/dy) just as
        # the canvas does, so exports match the on-screen position.
        net = getattr(s, 'net_name', None)
        if net:
            base = cm.net_label_base_point(s)
            if base:
                mx, my, _ = base
                dx, dy = cm.net_label_offset(s)
                tx, ty = T(mx + dx, my + dy)
                self._text(draw, tx, ty, net, self._font(9, italic=True),
                           "#1f6fc2", self._anchor("center"))

    def _img_title_block(self, draw, page_w, page_h, index):
        import datetime
        cm = self.app.canvas_manager
        bw, bh = 330, 92
        x2, y2 = page_w - 8, page_h - 8
        x1, y1 = x2 - bw, y2 - bh
        r1, r2 = y1 + bh * 0.40, y1 + bh * 0.70
        pad = 8
        sheet = cm.sheets[index]
        draw.rectangle([x1, y1, x2, y2], fill="white", outline="black", width=2)
        draw.line([x1, r1, x2, r1], fill="black", width=1)
        draw.line([x1, r2, x2, r2], fill="black", width=1)
        self._text(draw, x1 + pad, y1 + pad, cm.package_title,
                   self._font(11, bold=True), "black", self._anchor("nw"))
        self._text(draw, x2 - pad, y1 + pad, "abDraw",
                   self._font(9), "black", self._anchor("ne"))
        self._text(draw, x1 + pad, r1 + 5, sheet['name'],
                   self._font(9), "black", self._anchor("nw"))
        self._text(draw, x2 - pad, r1 + 5, f"Sheet {index + 1} of {len(cm.sheets)}",
                   self._font(9), "black", self._anchor("ne"))
        self._text(draw, x1 + pad, r2 + 4, datetime.date.today().isoformat(),
                   self._font(8), "#555555", self._anchor("nw"))

    def check_unsaved(self):
        """Check for unsaved changes and prompt user"""
        if not self.modified:
            return True

        result = messagebox.askyesnocancel(
            "Unsaved Changes",
            "Do you want to save your changes?"
        )

        if result is None:  # Cancel
            return False
        elif result:  # Yes
            return self.save_drawing()
        else:  # No
            return True

    def mark_modified(self):
        """Mark the drawing as modified"""
        if not self.modified:
            self.modified = True
            title = self.app.root.title()
            if not title.endswith("*"):
                self.app.root.title(title + " *")
