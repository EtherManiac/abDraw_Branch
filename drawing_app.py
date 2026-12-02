# ============================================================================
# FILE: drawing_app.py
# ============================================================================
"""
Main application class for abDraw
"""
import tkinter as tk
from tkinter import ttk, colorchooser, filedialog, messagebox, simpledialog
from hashlib import sha256
import math
from functools import partial

from shapes import Shape, make_primitive_ports, set_port_grid, STANDARD_PINS
from file_manager import FileManager
from image_assets import IMAGE_FORMATS, embed_image
from viewport_rendering import ViewportImages, WirePreview
from canvas_manager import (CanvasManager, LINE_TYPES,
                            DASH_PATTERNS, DASH_ORDER, DASH_LABELS)
from dialogs import (LabelInputDialog, SheetSizeDialog, NoteStyleDialog,
                     PortEditorDialog, SpecialPinsDialog, TextInputDialog)


# Shape types that can take an interior fill color.
FILLABLE_TYPES = {
    "rectangle", "square", "circle", "ellipse", "triangle",
    "mux", "register", "adder", "connector", "connector_on",
    "block_arrow",
}


# Standard sheet-size presets (canvas pixel units; not DPI-calibrated).
SHEET_SIZE_PRESETS = [
    ("Letter (1100 x 850)",   1100, 850),
    ("Legal (1400 x 850)",    1400, 850),
    ("Tabloid (1700 x 1100)", 1700, 1100),
    ("ANSI B (1700 x 1100)",  1700, 1100),
    ("ANSI C (2200 x 1700)",  2200, 1700),
    ("ANSI D (3400 x 2200)",  3400, 2200),
    ("A4 (1170 x 827)",       1170, 827),
    ("A3 (1654 x 1170)",      1654, 1170),
]


class ToolTip:
    def __init__(self, widget, text):
        self.widget = widget
        self.text = text
        self.tooltip = None
        self.widget.bind("<Enter>", self.show_tooltip)
        self.widget.bind("<Leave>", self.hide_tooltip)

    def show_tooltip(self, event=None):
        x, y, _, _ = self.widget.bbox("insert")
        x += self.widget.winfo_rootx() + 25
        y += self.widget.winfo_rooty() + 25
        self.tooltip = tk.Toplevel(self.widget)
        self.tooltip.wm_overrideredirect(True)
        self.tooltip.wm_geometry(f"+{x}+{y}")
        tk.Label(self.tooltip, text=self.text, background="#FFFFE0",
                 relief=tk.SOLID, borderwidth=1, font=("Arial", 9)).pack()

    def hide_tooltip(self, event=None):
        if self.tooltip:
            self.tooltip.destroy()
            self.tooltip = None


class ZoomCanvas(tk.Canvas):
    """A tk.Canvas that renders at a view zoom while the rest of abDraw keeps
    speaking WORLD coordinates. Every coordinate-carrying Canvas method is
    overridden to convert world<->screen using self.zoom as the ONLY factor,
    so drawing, hit-testing, dragging, snapping, the router, netlist, export
    and the save format are all unchanged. Strictly view-only: no stored
    shape data is ever scaled.

      * drawing (create_*) : world coords -> screen; font/width/arrow/dash
                             also scaled so a zoomed view looks truly zoomed.
      * input  (canvasx/y) : screen -> world, so handlers receive world coords.
      * read-back (bbox,   : screen -> world, so code that reads an item and
        coords-getter)       redraws it never double-scales.
      * mutate (move,      : world args -> screen.
        coords-setter,
        find_overlapping)
    """

    def __init__(self, master, **kw):
        super().__init__(master, **kw)
        self.zoom = 1.0
        self._raster_refs = {}
        self._zoom_styles = {}
        self._applied_styles = {}
        self._next_style_tag = 0
        self.pixel_fonts = False

    def create_raster(self, x, y, raster, **kw):
        from PIL import ImageTk

        photo = ImageTk.PhotoImage(raster, master=self)
        return self.place_photo(self._w2s(x), self._w2s(y), photo, **kw)

    def place_photo(self, screen_x, screen_y, photo, **kw):
        item = super().create_image(screen_x, screen_y, image=photo, anchor=tk.NW, **kw)
        self._raster_refs[item] = photo
        return item

    def update_raster(self, item, x, y, raster):
        from PIL import ImageTk

        photo = ImageTk.PhotoImage(raster, master=self)
        self.itemconfigure(item, image=photo)
        self._raster_refs[item] = photo
        self.coords(item, x, y)

    def delete(self, *tags):
        if self._raster_refs:
            for tag in tags:
                if isinstance(tag, int):
                    self._raster_refs.pop(tag, None)
                else:
                    for item in self.find_withtag(tag):
                        self._raster_refs.pop(item, None)
        super().delete(*tags)

    def _w2s(self, v):
        return v * self.zoom

    def _s2w(self, v):
        return v / self.zoom if self.zoom else v

    def _scale_coords(self, args):
        # Accept both create_line(x0, y0, x1, y1, ...) and create_line([...]).
        if len(args) == 1 and isinstance(args[0], (list, tuple)):
            seq = args[0]
            return (type(seq)(self._w2s(c) for c in seq),)
        return tuple(self._w2s(a) if isinstance(a, (int, float)) else a
                     for a in args)

    def _scale_font(self, font, zoom):
        if isinstance(font, (tuple, list)) and len(font) >= 2 \
                and isinstance(font[1], (int, float)):
            size = font[1]
            new = max(1, int(round(abs(size) * zoom)))
            # A negative size tells Tk to use pixels. Agent layout and PNG
            # export size glyphs in world pixels, independent of display DPI.
            new = -new if size < 0 or self.pixel_fonts else new
            return (font[0], new) + tuple(font[2:])
        return font

    # Screen-space UI chrome (selection/marquee/handles/previews): its
    # POSITION scales with zoom so it tracks world features, but its stroke
    # width and dash pattern must NOT scale — otherwise, zoomed out, a 1px
    # dashed marquee collapses to an invisible hairline (and zoomed in it
    # turns into fat chunks). Only true schematic content scales its stroke.
    OVERLAY_TAGS = frozenset((
        "marquee", "group_highlight", "highlight", "resize_handle",
        "endpoint_handle", "snap_indicator", "label_highlight",
        "net_highlight", "ortho_preview", "image_resize_preview",
    ))

    def _is_overlay(self, kw):
        tags = kw.get("tags")
        if not tags:
            return False
        if isinstance(tags, str):
            tags = (tags,)
        return any(t in self.OVERLAY_TAGS for t in tags)

    def _scale_kw(self, kw, zoom=None):
        if self._is_overlay(kw):
            return kw          # chrome keeps a constant screen stroke
        z = self.zoom if zoom is None else zoom
        w = kw.get("width")
        if isinstance(w, (int, float)):
            kw["width"] = w * z
        ar = kw.get("arrowshape")
        if ar:
            try:
                kw["arrowshape"] = tuple(a * z for a in ar)
            except TypeError:
                pass
        dash = kw.get("dash")
        if dash:
            try:
                kw["dash"] = tuple(max(1, int(round(d * z))) for d in dash)
            except TypeError:
                pass
        if "font" in kw:
            kw["font"] = self._scale_font(kw["font"], self.zoom)
        return kw

    def _styled(self, kw):
        if self._is_overlay(kw):
            return kw
        style = tuple((name, tuple(value) if isinstance(value, list) else value)
                      for name in ("width", "arrowshape", "dash", "font")
                      if (value := kw.get(name)) is not None)
        if style:
            tag = self._zoom_styles.get(style)
            if tag is None:
                tag = f"zoom_style_{self._next_style_tag}"
                self._next_style_tag += 1
                self._zoom_styles[style] = tag
            tags = kw.get("tags", ())
            kw["tags"] = ((tags,) if isinstance(tags, str) else tuple(tags)) + (tag,)
        return self._scale_kw(kw)

    def rescale(self, zoom, *, interactive=False):
        """Scale retained vector geometry and update styles by shared tag."""
        ratio = zoom / self.zoom
        self.zoom = zoom
        super().scale("all", 0, 0, ratio, ratio)
        # Bucket paint styles during a gesture. Geometry still uses exact zoom.
        step = 1.25
        style_zoom = step ** round(math.log(zoom, step)) if interactive else zoom
        self.apply_zoom_styles(style_zoom)

    def apply_zoom_styles(self, zoom=None):
        for style, tag in self._zoom_styles.items():
            options = self._scale_kw(dict(style), zoom)
            if options != self._applied_styles.get(tag):
                self.itemconfigure(tag, **options)
                self._applied_styles[tag] = options

    def prune_zoom_styles(self):
        for style, tag in list(self._zoom_styles.items()):
            if not self.find_withtag(tag):
                del self._zoom_styles[style]
                self._applied_styles.pop(tag, None)

    # --- drawing: world -> screen ---
    def create_line(self, *args, **kw):
        return super().create_line(*self._scale_coords(args), **self._styled(kw))

    def create_rectangle(self, *args, **kw):
        return super().create_rectangle(*self._scale_coords(args), **self._styled(kw))

    def create_oval(self, *args, **kw):
        return super().create_oval(*self._scale_coords(args), **self._styled(kw))

    def create_polygon(self, *args, **kw):
        return super().create_polygon(*self._scale_coords(args), **self._styled(kw))

    def create_arc(self, *args, **kw):
        return super().create_arc(*self._scale_coords(args), **self._styled(kw))

    def create_text(self, x, y, **kw):
        return super().create_text(self._w2s(x), self._w2s(y), **self._styled(kw))

    # --- mutate existing items ---
    def coords(self, item, *args):
        if not args:
            return [self._s2w(v) for v in super().coords(item)]
        return super().coords(item, *self._scale_coords(args))

    def move(self, item, dx, dy):
        return super().move(item, self._w2s(dx), self._w2s(dy))

    # --- read-back: return WORLD coords ---
    def bbox(self, *args):
        b = super().bbox(*args)
        if not b:
            return b
        return tuple(self._s2w(v) for v in b)

    # --- hit-testing: accept WORLD coords ---
    def find_overlapping(self, x1, y1, x2, y2):
        return super().find_overlapping(self._w2s(x1), self._w2s(y1),
                                        self._w2s(x2), self._w2s(y2))

    def find_enclosed(self, x1, y1, x2, y2):
        return super().find_enclosed(self._w2s(x1), self._w2s(y1),
                                     self._w2s(x2), self._w2s(y2))

    # --- input: return WORLD coords ---
    def canvasx(self, screenx, gridspacing=None):
        v = super().canvasx(screenx) if gridspacing is None \
            else super().canvasx(screenx, gridspacing)
        return self._s2w(v)

    def canvasy(self, screeny, gridspacing=None):
        v = super().canvasy(screeny) if gridspacing is None \
            else super().canvasy(screeny, gridspacing)
        return self._s2w(v)


class DrawingApp:
    """Main drawing application"""

    def __init__(self, root):
        self.root = root
        self.root.geometry("1200x800")

        self.file_manager = FileManager(self)
        self.canvas_manager = CanvasManager(self)

        # Drawing state
        self.current_tool = "select"
        self.current_color = "black"
        self.theme = "light"   # "light" | "dark" background
        self.current_fill = ""
        self.line_width = 2
        self.annotation_dash = "dashed"   # default Note Line style
        self.block_thickness = 16         # default block-arrow body thickness (px)
        self.corner_radius = 0            # default corner radius for rect/square (px)
        self._prev_color = None           # last selected shape's outline color
        self._prev_fill = None            # last selected shape's fill color

        # Grid
        self.grid_enabled = True
        self.grid_type = "dots"
        self.grid_spacing = 20
        self.snap_to_grid = True
        self.last_canvas_size = (0, 0)
        self._grid_key = None
        self._wheel_target = None
        self._wheel_frame = None
        self._wheel_debounce = None
        self._wheel_active = False
        self._wheel_origin = None
        self._wire_preview = None
        self._raster_scroll = None
        self._zoom_grid_hidden = False
        set_port_grid(self.grid_spacing if self.snap_to_grid else 0)

        # Label editing
        self.editing_label = False
        self.label_shape = None

        # Resize state
        self.resizing_shape = False
        self.resize_handle = None
        self.resize_center = None
        self._resizing_image = None
        self._image_resize_outline = None
        self._clipboard_image_at_copy = None

        # Group (marquee) selection state — Phase A
        self.marquee_start = None   # (x, y) canvas coords, or None
        self.marquee_rect = None    # live rubber-band canvas item id

        # Group move state — Phase B
        self.group_dragging = False
        self.group_anchor = None    # the grouped shape grabbed to start the drag

        # Interaction mode (handler refactor, Phase 1): ONE string naming the
        # in-progress mouse interaction ("move", "resize", "marquee", ...).
        # Stamped on press alongside the legacy flags; on_drag/on_release will
        # be converted to dispatch on it in later phases.
        self.interaction = None

        # Panning owns its mouse gesture independently of the drawing tool.
        self._space_down = False
        self._pan_button = None
        self._pan_world = None
        self._left_drawing = False
        self._left_was_pan = False
        self._cursor_before_pan = None
        self._motion_timer = None
        self._pending_motion = None

        # Ortho multi-click drawing state
        self.ortho_in_progress = False
        self.ortho_start = None
        self.ortho_waypoints = []
        self._ortho_preview_id = None
        self._ortho_preview_points = None

        # Ortho / line waypoint editing state (select tool)
        # Values: None | "start" | "end" | int (waypoint index)
        self.editing_waypoint = None
        self.editing_segment = None   # index of first waypoint of a dragged mid-segment

        # Net / bit-slice label dragging
        self.editing_net_label = None     # Shape whose net label is being moved
        self.editing_slice_label = None   # Shape whose slice label is being moved
        # Default perpendicular distance (px) these labels sit from their
        # wire, used for any label that hasn't been manually dragged.
        self.default_net_label_distance = 9
        self.default_slice_label_distance = 12

        self.setup_ui()
        self.setup_bindings()
        self.setup_menu()

    # ------------------------------------------------------------------
    # Menu
    # ------------------------------------------------------------------

    def setup_menu(self):
        menubar = tk.Menu(self.root)
        self.root.config(menu=menubar)

        file_menu = tk.Menu(menubar, tearoff=0)
        menubar.add_cascade(label="File", menu=file_menu)
        file_menu.add_command(label="New", command=self.file_manager.new_drawing, accelerator="Ctrl+N")
        file_menu.add_command(label="Open...", command=self.file_manager.open_drawing, accelerator="Ctrl+O")
        file_menu.add_command(label="Save", command=self.file_manager.save_drawing, accelerator="Ctrl+S")
        file_menu.add_command(label="Save As...", command=self.file_manager.save_drawing_as, accelerator="Ctrl+Shift+S")
        file_menu.add_separator()
        export_menu = tk.Menu(file_menu, tearoff=0)
        file_menu.add_cascade(label="Export", menu=export_menu)
        export_menu.add_command(label="Sheet as PNG...",
                                command=self.file_manager.export_png)
        export_menu.add_command(label="All Sheets as PNG...",
                                command=self.file_manager.export_png_package)
        export_menu.add_separator()
        export_menu.add_command(label="Sheet as PDF...",
                                command=self.file_manager.export_pdf_sheet)
        export_menu.add_command(label="Package as PDF (multi-page)...",
                                command=self.file_manager.export_pdf_package)
        file_menu.add_separator()
        file_menu.add_command(label="Exit", command=self.root.quit)

        edit_menu = tk.Menu(menubar, tearoff=0)
        menubar.add_cascade(label="Edit", menu=edit_menu)
        edit_menu.add_command(label="Undo", command=self.canvas_manager.undo, accelerator="Ctrl+Z")
        edit_menu.add_command(label="Redo", command=self.canvas_manager.redo, accelerator="Ctrl+Y")
        edit_menu.add_separator()
        edit_menu.add_command(label="Copy", command=self.copy_selection, accelerator="Ctrl+C")
        edit_menu.add_command(label="Paste", command=self.paste_selection, accelerator="Ctrl+V")
        edit_menu.add_command(label="Paste in Place", command=lambda: self.canvas_manager.paste_shape(in_place=True), accelerator="Ctrl+Shift+V")
        edit_menu.add_command(label="Insert Image...", command=self.insert_image)
        edit_menu.add_command(label="Delete", command=self.delete_selected, accelerator="Delete")
        edit_menu.add_separator()
        edit_menu.add_command(label="Add Label to Shape", command=self.add_label_to_selected, accelerator="Ctrl+L")
        edit_menu.add_command(label="Edit Pins...", command=self.edit_ports_of_selected, accelerator="Ctrl+P")
        edit_menu.add_command(label="Special Pins...", command=self.special_pins_of_selected, accelerator="Ctrl+Shift+P")
        edit_menu.add_separator()
        edit_menu.add_command(label="Toggle Bus (wire)", command=self.toggle_bus_of_selected, accelerator="Ctrl+B")
        arrow_menu = tk.Menu(edit_menu, tearoff=0)
        arrow_menu.add_command(label="No Arrowheads", command=lambda: self.set_wire_arrows('none'))
        arrow_menu.add_command(label="One Arrowhead (end)", command=lambda: self.set_wire_arrows('one'))
        arrow_menu.add_command(label="Two Arrowheads (both ends)", command=lambda: self.set_wire_arrows('both'))
        arrow_menu.add_separator()
        arrow_menu.add_command(label="Cycle Arrowheads", command=self.cycle_wire_arrows, accelerator="Ctrl+Shift+A")
        edit_menu.add_cascade(label="Wire Arrowheads", menu=arrow_menu)
        edit_menu.add_command(label="Bit-Slice Label...", command=self.edit_slice_label_of_selected)
        edit_menu.add_command(label="Bit-Slice Label Distance...", command=self.ui_set_slice_label_distance)
        edit_menu.add_command(label="Net Label...", command=self.edit_net_label_of_selected, accelerator="Ctrl+Shift+N")
        edit_menu.add_command(label="Net Label Distance...", command=self.ui_set_net_label_distance)
        edit_menu.add_command(label="Match Selected Color", command=self.match_previous_color, accelerator="Ctrl+M")
        edit_menu.add_command(label="Rotate Connector Port", command=self.rotate_connector_of_selected, accelerator="Ctrl+R")
        edit_menu.add_command(label="Rename Connector...", command=self.rename_connector_of_selected)
        edit_menu.add_command(label="Auto-Route Wire", command=self.auto_route_selected)
        edit_menu.add_separator()
        edit_menu.add_command(label="Select All", command=self.select_all, accelerator="Ctrl+A")

        schem_menu = tk.Menu(menubar, tearoff=0)
        menubar.add_cascade(label="Schematic", menu=schem_menu)
        schem_menu.add_command(label="Generate Netlist...",
                               command=self.file_manager.export_netlist)
        schem_menu.add_command(label="Validate Schematic",
                               command=self.validate_schematic)

        arrange_menu = tk.Menu(menubar, tearoff=0)
        menubar.add_cascade(label="Arrange", menu=arrange_menu)
        arrange_menu.add_command(label="Bring to Front", command=self.canvas_manager.bring_to_front)
        arrange_menu.add_command(label="Send to Back", command=self.canvas_manager.send_to_back)

        shapes_menu = tk.Menu(menubar, tearoff=0)
        menubar.add_cascade(label="Shapes", menu=shapes_menu)
        for _lbl, _tool in [("Square", "square"), ("Triangle", "triangle"),
                            ("Mux", "mux"), ("Adder", "adder")]:
            shapes_menu.add_command(label=_lbl,
                                    command=lambda t=_tool: self.select_tool(t))
        shapes_menu.add_separator()
        for _lbl, _tool in [("Note Arrow", "annotation_arrow"),
                            ("Note Line", "annotation_line")]:
            shapes_menu.add_command(label=_lbl,
                                    command=lambda t=_tool: self.select_tool(t))
        shapes_menu.add_separator()
        for _lbl, _tool in [("Block Arrow", "block_arrow"),
                            ("Block Arrow (outline)", "block_arrow_outline"),
                            ("Block Arrow (double)", "block_arrow_double")]:
            shapes_menu.add_command(label=_lbl,
                                    command=lambda t=_tool: self.select_tool(t))
        shapes_menu.add_command(label="Block Arrow Thickness...",
                                command=self.set_block_thickness)
        shapes_menu.add_command(label="Rotate Block Arrow...",
                                command=self.rotate_block_arrow_prompt)
        shapes_menu.add_separator()
        shapes_menu.add_command(label="Rounded Corners...",
                                command=self.set_corner_radius)

        view_menu = tk.Menu(menubar, tearoff=0)
        menubar.add_cascade(label="View", menu=view_menu)
        self.auto_reload_var = tk.BooleanVar(value=False)
        view_menu.add_checkbutton(label="Auto-Reload on External Changes",
                                  variable=self.auto_reload_var, command=self.file_manager.toggle_auto_reload)
        view_menu.add_command(label="Reload from Disk…", command=self.file_manager.reload_from_disk)
        view_menu.add_separator()
        self.grid_enabled_var = tk.BooleanVar(value=True)
        view_menu.add_checkbutton(label="Show Grid", variable=self.grid_enabled_var,
                                  command=self.toggle_grid, accelerator="Ctrl+G")
        self.snap_enabled_var = tk.BooleanVar(value=True)
        view_menu.add_checkbutton(label="Snap to Grid", variable=self.snap_enabled_var,
                                  command=self.toggle_snap, accelerator="Ctrl+H")
        self.theme_var = tk.StringVar(value=self.theme)
        bg_menu = tk.Menu(view_menu, tearoff=0)
        bg_menu.add_radiobutton(label="Light", value="light",
                                variable=self.theme_var, command=self.apply_theme)
        bg_menu.add_radiobutton(label="Dark", value="dark",
                                variable=self.theme_var, command=self.apply_theme)
        view_menu.add_cascade(label="Background", menu=bg_menu)
        view_menu.add_separator()
        view_menu.add_command(label="Zoom In", command=self.zoom_in, accelerator="Ctrl+=")
        view_menu.add_command(label="Zoom Out", command=self.zoom_out, accelerator="Ctrl+-")
        view_menu.add_command(label="Zoom to Fit", command=self.zoom_fit)
        view_menu.add_command(label="Actual Size (100%)", command=self.zoom_reset,
                              accelerator="Ctrl+0")
        view_menu.add_separator()

        grid_type_menu = tk.Menu(view_menu, tearoff=0)
        view_menu.add_cascade(label="Grid Type", menu=grid_type_menu)
        self.grid_type_var = tk.StringVar(value="dots")
        grid_type_menu.add_radiobutton(label="Lines", variable=self.grid_type_var,
                                       value="lines", command=self.change_grid_type)
        grid_type_menu.add_radiobutton(label="Dots", variable=self.grid_type_var,
                                       value="dots", command=self.change_grid_type)

        grid_spacing_menu = tk.Menu(view_menu, tearoff=0)
        view_menu.add_cascade(label="Grid Spacing", menu=grid_spacing_menu)
        self.grid_spacing_var = tk.IntVar(value=20)
        for spacing in [10, 20, 30, 40, 50]:
            grid_spacing_menu.add_radiobutton(label=f"{spacing} pixels",
                                              variable=self.grid_spacing_var,
                                              value=spacing, command=self.change_grid_spacing)

        view_menu.add_separator()
        sheet_size_menu = tk.Menu(view_menu, tearoff=0)
        view_menu.add_cascade(label="Sheet Size", menu=sheet_size_menu)
        # A check mark marks the preset matching the ACTIVE sheet's size
        # (or "Custom" when no preset matches). Kept in sync by
        # _sync_sheet_size_check() on every sheet switch / size change.
        self.sheet_size_var = tk.StringVar(value="")
        for label, w, h in SHEET_SIZE_PRESETS:
            sheet_size_menu.add_radiobutton(
                label=label, variable=self.sheet_size_var, value=label,
                command=partial(self.ui_set_sheet_size, w, h))
        sheet_size_menu.add_separator()
        sheet_size_menu.add_radiobutton(
            label="Custom...", variable=self.sheet_size_var, value="__custom__",
            command=self.ui_custom_sheet_size)
        self._sync_sheet_size_check()

    # ------------------------------------------------------------------
    # UI setup
    # ------------------------------------------------------------------

    def setup_ui(self):
        self.status_bar = ttk.Label(self.root, text="Ready | Grid: ON | Snap: ON",
                                    relief=tk.SUNKEN, anchor=tk.W)
        self.status_bar.pack(side=tk.BOTTOM, fill=tk.X)

        main_frame = ttk.Frame(self.root)
        main_frame.pack(side=tk.TOP, fill=tk.BOTH, expand=True)

        self.setup_toolbar(main_frame)

        canvas_frame = ttk.Frame(main_frame)
        canvas_frame.pack(side=tk.LEFT, fill=tk.BOTH, expand=True, padx=5, pady=5)

        self.sheet_bar = ttk.Frame(canvas_frame)
        self.sheet_bar.pack(side=tk.TOP, fill=tk.X)

        # Canvas + scrollbars — the sheet/page can exceed the viewport.
        canvas_container = ttk.Frame(canvas_frame)
        canvas_container.pack(fill=tk.BOTH, expand=True)

        vbar = ttk.Scrollbar(canvas_container, orient=tk.VERTICAL)
        hbar = ttk.Scrollbar(canvas_container, orient=tk.HORIZONTAL)
        self.canvas = ZoomCanvas(canvas_container, bg="#B8B8B8", cursor="crosshair",
                                xscrollcommand=lambda *args: self._scroll_notice(hbar, *args),
                                yscrollcommand=lambda *args: self._scroll_notice(vbar, *args))
        self._canvas_inset = sum(self.canvas.winfo_pixels(self.canvas.cget(option))
                                 for option in ("borderwidth", "highlightthickness"))
        self.viewport_images = ViewportImages(self)
        vbar.config(command=lambda *args: self._scroll_view(self.canvas.yview, *args))
        hbar.config(command=lambda *args: self._scroll_view(self.canvas.xview, *args))

        self.canvas.grid(row=0, column=0, sticky="nsew")
        vbar.grid(row=0, column=1, sticky="ns")
        hbar.grid(row=1, column=0, sticky="ew")
        canvas_container.grid_rowconfigure(0, weight=1)
        canvas_container.grid_columnconfigure(0, weight=1)

        self.select_tool("select")
        self.update_scrollregion()
        self.draw_page_boundary()
        self.draw_grid()
        self.refresh_sheet_tabs()
        self.canvas.bind("<Configure>", self.on_canvas_resize)
        self.canvas.after_idle(self.canvas_manager.draw_title_block)

    def setup_toolbar(self, parent):
        toolbar = ttk.Frame(parent, relief=tk.RAISED, borderwidth=2)
        toolbar.pack(side=tk.TOP, fill=tk.X, padx=5, pady=5)

        btn_new = ttk.Button(toolbar, text="📁 New", command=self.file_manager.new_drawing, width=8)
        btn_new.pack(side=tk.LEFT, padx=2)
        ToolTip(btn_new, "New drawing (Ctrl+N)")
        btn_open = ttk.Button(toolbar, text="📂 Open", command=self.file_manager.open_drawing, width=8)
        btn_open.pack(side=tk.LEFT, padx=2)
        ToolTip(btn_open, "Open drawing (Ctrl+O)")
        btn_save = ttk.Button(toolbar, text="💾 Save", command=self.file_manager.save_drawing, width=8)
        btn_save.pack(side=tk.LEFT, padx=2)
        ToolTip(btn_save, "Save drawing (Ctrl+S)")

        image_button = ttk.Button(toolbar, text="🖼 Image", command=self.insert_image)
        image_button.pack(side=tk.LEFT, padx=2)
        ToolTip(image_button, "Insert Image")
        ttk.Separator(toolbar, orient=tk.VERTICAL).pack(side=tk.LEFT, padx=10, fill=tk.Y)

        btn_undo = ttk.Button(toolbar, text="↶ Undo", command=self.canvas_manager.undo, width=8)
        btn_undo.pack(side=tk.LEFT, padx=2)
        ToolTip(btn_undo, "Undo (Ctrl+Z)")
        btn_redo = ttk.Button(toolbar, text="↷ Redo", command=self.canvas_manager.redo, width=8)
        btn_redo.pack(side=tk.LEFT, padx=2)
        ToolTip(btn_redo, "Redo (Ctrl+Y)")

        ttk.Separator(toolbar, orient=tk.VERTICAL).pack(side=tk.LEFT, padx=10, fill=tk.Y)

        tools = [
            ("Select",      "select",      "🖱️",  "Select and move shapes"),
            ("Line",        "line",        "📏",  "Draw line"),
            ("Arrow",       "arrow",       "➡️",  "Draw arrow"),
            ("Note Arrow",  "annotation_arrow", "↗",
             "Annotation arrow — diagonal, non-electrical, never binds to objects"),
            ("Note Line",   "annotation_line", "⇢",
             "Annotation line — dashed, non-electrical, never binds to objects"),
            ("Ortho Line",  "ortho_line",  "⌐",
             "Draw line with 90° turns — left-click to add turns, right-click or Enter to finish, Esc to cancel"),
            ("Ortho Arrow", "ortho_arrow", "⌐→",
             "Draw arrow with 90° turns — left-click to add turns, right-click or Enter to finish, Esc to cancel"),
            ("Rectangle",   "rectangle",   "⬜",  "Draw rectangle"),
            ("Square",      "square",      "◻️",  "Draw square"),
            ("Circle",      "circle",      "⭕",  "Draw circle"),
            ("Ellipse",     "ellipse",     "⬭",   "Draw ellipse"),
            ("Triangle",    "triangle",    "🔺",  "Draw triangle"),
            ("Mux",         "mux",         "◁",   "Draw mux — drag a box, then enter input count"),
            ("Register",    "register",    "⊐",   "Draw register/flip-flop with clock edge"),
            ("Adder",       "adder",       "✚",   "Draw adder block"),
            ("Off-Page",    "connector",   "◯→",  "Off-page connector — click to place, then name it"),
            ("On-Page",     "connector_on","◎",   "On-page connector — same name links nodes on THIS sheet"),
            ("Text",        "text",        "T",   "Add text label"),
        ]

        # Less-used shapes live in the Shapes menu instead of the toolbar.
        moved_to_menu = {"square", "triangle", "mux", "adder",
                         "annotation_arrow", "annotation_line"}
        self.tool_buttons = {}
        for name, tool, icon, tooltip_text in tools:
            if tool in moved_to_menu:
                continue
            btn = ttk.Button(toolbar, text=icon, command=lambda t=tool: self.select_tool(t), width=3)
            btn.pack(side=tk.LEFT, padx=1)
            self.tool_buttons[tool] = btn
            ToolTip(btn, tooltip_text)

        ttk.Separator(toolbar, orient=tk.VERTICAL).pack(side=tk.LEFT, padx=10, fill=tk.Y)

        self.color_btn = tk.Button(toolbar, command=self.choose_color,
                                   font=("Arial", 10, "bold"))
        self.color_btn.pack(side=tk.LEFT, padx=2)
        self._update_color_btn()
        ToolTip(self.color_btn,
                "Outline / line color — sets the default for new shapes and "
                "recolors the selected shape(s), including their labels")

        self.fill_btn = tk.Button(toolbar, text="▣", command=self.choose_fill,
                                  width=3, font=("Arial", 16))
        self.fill_btn.pack(side=tk.LEFT, padx=2)
        self._update_fill_btn()
        ToolTip(self.fill_btn, "Fill color (no fill / pick a color) — applies to the selected shape")

        ttk.Label(toolbar, text="Width:").pack(side=tk.LEFT, padx=5)
        self.width_var = tk.IntVar(value=2)
        width_spin = ttk.Spinbox(toolbar, from_=1, to=10, width=5,
                                 textvariable=self.width_var, command=self.update_width)
        width_spin.pack(side=tk.LEFT, padx=2)
        ToolTip(width_spin, "Line width (1-10)")

        self.note_style_btn = tk.Button(toolbar, text="Line Style…",
                                        command=self.choose_note_style)
        self.note_style_btn.pack(side=tk.LEFT, padx=4)
        ToolTip(self.note_style_btn,
                "Annotation line style (solid / dashed patterns) + width — "
                "sets the default and restyles a selected Note Line/Arrow")

        ttk.Separator(toolbar, orient=tk.VERTICAL).pack(side=tk.LEFT, padx=10, fill=tk.Y)

        btn_delete = ttk.Button(toolbar, text="🗑️ Delete", command=self.delete_selected)
        btn_delete.pack(side=tk.LEFT, padx=2)
        ToolTip(btn_delete, "Delete selected shape (Delete key)")

    @staticmethod
    def _clipboard_image():
        try:
            from PIL import Image, ImageGrab, UnidentifiedImageError
        except ImportError:
            return None

        try:
            contents = ImageGrab.grabclipboard()
            return contents if isinstance(contents, Image.Image) else None
        except (UnidentifiedImageError, Image.DecompressionBombError) as exc:
            raise ValueError(str(exc)) from exc
        except (OSError, NotImplementedError):
            return None

    @staticmethod
    def _image_signature(image):
        return (image.size, image.mode, sha256(image.convert("RGBA").tobytes()).digest())

    def copy_selection(self):
        cm = self.canvas_manager
        if cm.selected_shape or cm.selected_shapes:
            # A fresh abDraw copy takes precedence over an unchanged OS image.
            try:
                image = self._clipboard_image()
                self._clipboard_image_at_copy = self._image_signature(image) if image else None
            except (OSError, ValueError):
                self._clipboard_image_at_copy = None
            cm.copy_shape()

    def paste_selection(self, event=None):
        if event is not None and event.widget.winfo_class() in (
                "Entry", "TEntry", "Text", "Spinbox", "TSpinbox", "TCombobox"):
            return
        try:
            image = self._clipboard_image()
            if image is not None and (self._clipboard_image_at_copy is None
                    or self._image_signature(image) != self._clipboard_image_at_copy):
                data, size = embed_image(image)
                self._add_image_block(data, size)
                self._clipboard_image_at_copy = None
                return "break"
            if image is None:
                self._clipboard_image_at_copy = None
        except (OSError, ValueError, tk.TclError) as exc:
            self._show_image_error(exc)
            return "break"
        self.canvas_manager.paste_shape()

    def insert_image(self):
        filename = filedialog.askopenfilename(
            parent=self.root, title="Insert Image",
            filetypes=[("Image files", "*.png *.jpg *.jpeg *.bmp *.gif"),
                       ("All files", "*.*")])
        if not filename:
            return
        try:
            from PIL import Image
        except ImportError:
            self._show_image_error("Image import requires Pillow. Install it with pip install Pillow.")
            return
        try:
            with Image.open(filename, formats=IMAGE_FORMATS) as image:
                data, size = embed_image(image)
            self._add_image_block(data, size)
        except (OSError, ValueError, Image.DecompressionBombError, tk.TclError) as exc:
            self._show_image_error(exc)

    def _show_image_error(self, error):
        messagebox.showerror("Insert Image", f"Could not load the image.\n\n{error}",
                             parent=self.root)

    def _add_image_block(self, data, size):
        canvas = self.canvas
        width, height = size
        view_width = canvas.winfo_width() / canvas.zoom
        view_height = canvas.winfo_height() / canvas.zoom
        scale = min(1, min(600, view_width * 0.6) / width,
                    min(450, view_height * 0.6) / height)
        width, height = width * scale, height * scale
        x = canvas.canvasx(canvas.winfo_width() / 2) - width / 2
        y = canvas.canvasy(canvas.winfo_height() / 2) - height / 2
        shape = Shape(x, y, x + width, y + height, self.current_color,
                      self.line_width, "image", image_data=data)
        cm = self.canvas_manager
        self.select_tool("select")
        cm.add_shape(shape)
        cm.selected_shape = shape
        self._reapply_selection_highlight()
        self.status_bar.config(text="Image inserted — drag corners to resize or press Ctrl+P to edit pins")

    def setup_bindings(self):
        # Tk's Aqua backend reverses the middle and right button numbers.
        windowing = self.root.tk.call("tk", "windowingsystem")
        self._wheel_delta_unit = 120 if windowing == "win32" else None
        middle, right = (3, 2) if windowing == "aqua" else (2, 3)
        self.canvas.bind("<Button-1>", self._left_press)
        self.canvas.bind("<Double-Button-1>", lambda e: self._left_press(e, double=True))
        self.canvas.bind(f"<Button-{right}>", self.on_right_click)
        self.canvas.bind("<B1-Motion>", self._left_motion)
        self.canvas.bind("<ButtonRelease-1>", self._left_release)
        self.canvas.bind(f"<Button-{middle}>", lambda e: self._start_pan(e, middle))
        self.canvas.bind(f"<B{middle}-Motion>", self._pan_motion)
        self.canvas.bind(f"<ButtonRelease-{middle}>", lambda e: self._end_pan(e, middle))
        self.canvas.bind("<Motion>", self._hover_motion)
        self.root.bind("<KeyPress-space>", self._space_press)
        self.root.bind("<KeyRelease-space>", self._space_release)
        self.root.bind("<FocusOut>", self._clear_space)

        self.root.bind("<Control-n>", lambda e: self.file_manager.new_drawing())
        self.root.bind("<Control-o>", lambda e: self.file_manager.open_drawing())
        self.root.bind("<Control-s>", lambda e: self.file_manager.save_drawing())
        self.root.bind("<Control-z>", lambda e: self.canvas_manager.undo())
        self.root.bind("<Control-y>", lambda e: self.canvas_manager.redo())
        self.root.bind("<Control-c>", lambda e: self.copy_selection())
        self.root.bind("<Control-v>", self.paste_selection)
        self.root.bind("<Control-Shift-V>", lambda e: self.canvas_manager.paste_shape(in_place=True))
        self.root.bind("<Delete>", lambda e: self.delete_selected())
        self.root.bind("<Control-g>", lambda e: self.toggle_grid_shortcut())
        self.root.bind("<Control-h>", lambda e: self.toggle_snap_shortcut())
        self.root.bind("<Control-l>", lambda e: self.add_label_to_selected())
        self.root.bind("<Control-p>", lambda e: self.edit_ports_of_selected())
        self.root.bind("<Control-Shift-P>", lambda e: self.special_pins_of_selected())
        self.root.bind("<Control-Shift-N>", lambda e: self.edit_net_label_of_selected())
        self.root.bind("<Control-b>", lambda e: self.toggle_bus_of_selected())
        self.root.bind("<Control-m>", lambda e: self.match_previous_color())
        self.root.bind("<Control-r>", lambda e: self.rotate_connector_of_selected())
        self.root.bind("<Control-Shift-A>", lambda e: self.cycle_wire_arrows())
        self.root.bind("<Escape>", lambda e: self.deselect_all())
        self.root.bind("<Return>", lambda e: self._finish_ortho_if_active())
        self.root.bind("<r>", lambda e: self._flip_ortho_routing(15))
        self.root.bind("<R>", lambda e: self._flip_ortho_routing(-15))
        self.root.bind("<Control-equal>", lambda e: self.zoom_in())
        self.root.bind("<Control-plus>", lambda e: self.zoom_in())
        self.root.bind("<Control-minus>", lambda e: self.zoom_out())
        self.root.bind("<Control-0>", lambda e: self.zoom_reset())
        self.canvas.bind("<MouseWheel>", self._on_mouse_wheel)
        self.canvas.bind("<Button-4>", lambda e: self.zoom_at_cursor(e, 1.1))
        self.canvas.bind("<Button-5>", lambda e: self.zoom_at_cursor(e, 1 / 1.1))
        navigation_tag = f"abdraw_navigation_{self.canvas}"
        self.canvas.bindtags((navigation_tag,) + self.canvas.bindtags())
        self.canvas.bind_class(navigation_tag, "<KeyPress>", lambda e: self._finish_wheel())
        self.root.bind("<ButtonPress-1>", lambda e: self._finish_wheel(), add="+")

    # ------------------------------------------------------------------
    # Tool selection
    # ------------------------------------------------------------------

    def _reset_interaction_state(self):
        """Clear EVERY in-progress mouse-interaction flag and its canvas
        decoration. One authoritative reset, called on tool switch and sheet
        switch, so no drag state can leak across modes."""
        self.canvas_manager.finish_junctions()
        self._flush_motion(discard=True)
        self._finish_image_resize()
        if self.canvas_manager.temp_shape:
            self.canvas.delete(self.canvas_manager.temp_shape)
            self.canvas_manager.temp_shape = None
        self.interaction = None
        self.editing_label = False
        self.label_shape = None
        self.resizing_shape = False
        self.resize_handle = None
        self.resize_center = None
        self.editing_net_label = None
        self.editing_slice_label = None
        self.editing_segment = None
        self.editing_waypoint = None
        self.group_dragging = False
        self.group_anchor = None
        self.marquee_start = None
        self.marquee_rect = None
        self.canvas_manager.editing_endpoint = None
        for tag in ("label_highlight", "marquee", "snap_indicator"):
            self.canvas.delete(tag)

    def select_tool(self, tool):
        self._finish_wheel()
        if self.ortho_in_progress:
            self._cancel_ortho_drawing()

        self.current_tool = tool
        self.canvas.focus_set()
        self.canvas_manager.clear_selection()
        self._reset_interaction_state()

        for t, btn in self.tool_buttons.items():
            btn.state(['pressed'] if t == tool else ['!pressed'])

        if tool in ("ortho_line", "ortho_arrow"):
            self.status_bar.config(
                text=f"Tool: {tool} — left-click to place points, "
                     f"right-click or Enter to finish, Esc to cancel"
            )
        else:
            self.status_bar.config(text=f"Tool: {tool.capitalize()}")

    def _update_color_btn(self):
        """Show the toolbar Outline button as a labeled swatch of the current
        color, with an auto-contrasting text color so the label stays legible."""
        col = self.current_color or "black"
        try:
            r, g, b = self.color_btn.winfo_rgb(col)
            lum = (0.299 * r + 0.587 * g + 0.114 * b) / 65535.0
            fg = "black" if lum >= 0.5 else "white"
        except Exception:
            fg = "white"
        self.color_btn.config(text="● Outline", bg=col, fg=fg,
                              activebackground=col, activeforeground=fg)

    def match_previous_color(self):
        """Copy the outline + fill color of the previously selected shape onto
        the current selection (single or group). Ctrl+M."""
        if self._prev_color is None and self._prev_fill is None:
            self.status_bar.config(
                text="No previous shape color yet — select a shape, then another.")
            return
        cm = self.canvas_manager
        targets = (list(cm.selected_shapes) if cm.selected_shapes
                   else ([cm.selected_shape] if cm.selected_shape else []))
        if not targets:
            self.status_bar.config(text="Select a shape first to match its color.")
            return
        for s in targets:
            if self._prev_color is not None:
                s.color = self._prev_color
                if getattr(s, 'label', None):
                    s.label_color = self._prev_color
            if s.shape_type in FILLABLE_TYPES:
                s.fill_color = self._prev_fill
            cm.redraw_shape(s)
        cm.redraw_junctions()
        if cm.selected_shapes:
            cm.draw_group_highlight()
        cm.record_state()
        self.file_manager.mark_modified()
        fillc = self._prev_fill if self._prev_fill else "none"
        n = len(targets)
        self.status_bar.config(
            text=f"Matched previous color (outline {self._prev_color}, "
                 f"fill {fillc}) to {n} object{'s' if n != 1 else ''}")

    def choose_color(self):
        cm = self.canvas_manager
        sel = cm.selected_shape or (cm.selected_shapes[0] if cm.selected_shapes else None)
        init = (sel.color if sel and sel.color else self.current_color)
        color = colorchooser.askcolor(initialcolor=init)[1]
        if not color:
            return
        self.current_color = color
        self._update_color_btn()
        # Also recolor the current selection's outline / line color (sets the
        # stored shape.color); the toolbar color remains the default for new
        # shapes. Fill is unaffected (use the Fill button for that).
        cm = self.canvas_manager
        targets = (list(cm.selected_shapes) if cm.selected_shapes
                   else ([cm.selected_shape] if cm.selected_shape else []))
        if not targets:
            return
        for s in targets:
            s.color = color
            # Match the shape's title label to the picked color too, so one
            # click colors outline + label together (Add Label… still lets you
            # set an independent label color).
            if getattr(s, 'label', None):
                s.label_color = color
            cm.redraw_shape(s)
        cm.redraw_junctions()
        if cm.selected_shapes:
            cm.draw_group_highlight()
        cm.record_state()
        self.file_manager.mark_modified()
        n = len(targets)
        self.status_bar.config(
            text=f"Outline/line color set for {n} object{'s' if n != 1 else ''}")

    def update_width(self):
        self.line_width = self.width_var.get()

    def choose_note_style(self):
        """Pick the annotation line dash pattern + width. Sets the default for
        new Note Lines and restyles a selected annotation line/arrow."""
        dlg = NoteStyleDialog(self.root, initial_pattern=self.annotation_dash,
                              initial_width=self.line_width)
        if dlg.result is None:
            return
        pattern, width = dlg.result
        self.annotation_dash = pattern
        self.line_width = width
        self.width_var.set(width)
        sel = self.canvas_manager.selected_shape
        if (sel and sel.shape_type in ("line", "arrow")
                and getattr(sel, 'annotation', False)):
            self.canvas_manager.record_state()
            sel.dash_pattern = pattern
            sel.dashed = (pattern != "solid")
            sel.width = width
            self.canvas_manager.redraw_shape(sel)
            self.file_manager.mark_modified()
        self.status_bar.config(
            text=f"Note line style: {DASH_LABELS.get(pattern, pattern)}, width {width}")

    def _update_fill_btn(self):
        """Reflect the current fill on the toolbar swatch."""
        if self.current_fill:
            self.fill_btn.config(bg=self.current_fill, text="▣")
        else:
            self.fill_btn.config(bg="#f0f0f0", text="⊘")  # no-fill

    def choose_fill(self):
        """Pop a small menu: No Fill or pick a color. Applies to the
        selected fillable shape (if any) and becomes the default for new
        shapes."""
        menu = tk.Menu(self.root, tearoff=0)
        menu.add_command(label="No Fill", command=lambda: self.set_fill(""))
        menu.add_command(label="Choose Color…", command=self._pick_fill_color)
        try:
            x = self.fill_btn.winfo_rootx()
            y = self.fill_btn.winfo_rooty() + self.fill_btn.winfo_height()
            menu.tk_popup(x, y)
        finally:
            menu.grab_release()

    def _pick_fill_color(self):
        sel = self.canvas_manager.selected_shape
        if sel and sel.shape_type in FILLABLE_TYPES and sel.fill_color:
            init = sel.fill_color
        else:
            init = self.current_fill or "#ffffff"
        color = colorchooser.askcolor(initialcolor=init, title="Fill Color")[1]
        if color:
            self.set_fill(color)

    def set_fill(self, color):
        """Set the active fill ("" = no fill) and apply it to the selected
        fillable shape, if one is selected."""
        self.current_fill = color or ""
        self._update_fill_btn()
        sel = self.canvas_manager.selected_shape
        if sel and sel.shape_type in FILLABLE_TYPES:
            self.canvas_manager.record_state()
            sel.fill_color = color or None
            self.canvas_manager.redraw_shape(sel)
            self.status_bar.config(
                text=("Fill: none" if not color else f"Fill: {color}"))

    # ------------------------------------------------------------------
    # Ortho drawing helpers
    # ------------------------------------------------------------------

    def _flip_ortho_routing(self, deg=15):
        """R key: flip an ortho line's routing, or rotate a selected block
        arrow by `deg` degrees about its midpoint (finer than 45°)."""
        sel = self.canvas_manager.selected_shape
        if sel and sel.shape_type in ("ortho_line", "ortho_arrow"):
            self.canvas_manager.flip_routing(sel)
        elif sel and sel.shape_type == "block_arrow":
            self._rotate_block_arrow(sel, deg)

    def _cancel_ortho_drawing(self):
        """Abort an in-progress ortho line."""
        self.ortho_in_progress = False
        self.ortho_start = None
        self.ortho_waypoints = []
        self._clear_ortho_preview()

    def _clear_ortho_preview(self):
        if self._ortho_preview_id is not None:
            self.canvas.delete(self._ortho_preview_id)
        self._ortho_preview_id = None
        self._ortho_preview_points = None

    def _update_ortho_preview(self, mouse_x, mouse_y):
        """Redraw the dashed preview line from start through waypoints to mouse."""
        if not self.ortho_in_progress or not self.ortho_start:
            return
        all_pts = [self.ortho_start] + self.ortho_waypoints + [[mouse_x, mouse_y]]
        path = CanvasManager.ortho_path(all_pts, "h_first")
        flat = [c for pt in path for c in pt]
        if len(flat) < 4 or flat == self._ortho_preview_points:
            return
        self._ortho_preview_points = flat
        if self._ortho_preview_id is None:
            kw = dict(fill=self.canvas_manager.ink(self.current_color), width=self.line_width,
                      dash=(4, 4), joinstyle=tk.MITER, tags="ortho_preview")
            if self.current_tool == "ortho_arrow":
                kw.update(arrow=tk.LAST, arrowshape=(16, 20, 6))
            self._ortho_preview_id = self.canvas.create_line(*flat, **kw)
        else:
            self.canvas.coords(self._ortho_preview_id, *flat)

    def _finalize_ortho_line(self, end_x, end_y):
        """Create the final ortho Shape from all accumulated points."""
        x1, y1 = self.ortho_start
        waypoints = [list(wp) for wp in self.ortho_waypoints]

        self._cancel_ortho_drawing()

        if abs(end_x - x1) < 3 and abs(end_y - y1) < 3 and not waypoints:
            return  # Too small — ignore

        shape = Shape(
            x1=x1, y1=y1, x2=end_x, y2=end_y,
            color=self.current_color, width=self.line_width,
            shape_type=self.current_tool, fill_color=self.current_fill,
            routing="h_first", waypoints=waypoints
        )
        self.canvas_manager.add_shape(shape)
        connected = self._auto_connect_endpoints(shape)
        if not connected:
            n = len(waypoints)
            self.status_bar.config(
                text=f"Added {self.current_tool} with {n} waypoint{'s' if n != 1 else ''} "
                     f"— left-click to place points, right-click or Enter to finish"
            )

    def _finish_ortho_if_active(self):
        """Enter key: finalize using the last placed waypoint as the endpoint."""
        if not self.ortho_in_progress:
            return
        if self.ortho_waypoints:
            last = self.ortho_waypoints.pop()
            self._finalize_ortho_line(last[0], last[1])
        elif self.ortho_start:
            # No waypoints yet — cancel rather than create a zero-length line
            self._cancel_ortho_drawing()
            self.status_bar.config(text="Drawing cancelled — need at least one turn or endpoint")

    # ------------------------------------------------------------------
    # Mouse events
    # ------------------------------------------------------------------

    def _space_press(self, event):
        if event.widget in (self.canvas, self.root):
            self._space_down = True
            return "break"

    def _space_release(self, event):
        self._space_down = False
        if event.widget in (self.canvas, self.root):
            return "break"

    def _clear_space(self, event):
        if event.widget in (self.canvas, self.root):
            self._space_down = False

    def _start_pan(self, event, button):
        if self._pan_button is None:
            self._finish_wheel()
            self._flush_motion()
            self._pan_button = button
            if self._left_drawing:
                # A drawing gesture released during a pan ends where it paused.
                self._pan_world = (self.canvas.canvasx(event.x), self.canvas.canvasy(event.y))
            self._cursor_before_pan = self.canvas.cget("cursor")
            self.canvas.configure(cursor="hand2")
            self.canvas.scan_mark(event.x, event.y)
        return "break"

    def _pan_motion(self, event):
        if self._pan_button is not None:
            # Tk scans in viewport pixels. A gain of one follows the pointer.
            self.canvas.scan_dragto(event.x, event.y, gain=1)
        return "break"

    def _end_pan(self, event, button):
        if self._pan_button == button:
            self._pan_button = None
            self._pan_world = None
            self.canvas.configure(cursor=self._cursor_before_pan)
            self.viewport_images.refresh()
            self.on_mouse_move(event)
        return "break"

    def _left_press(self, event, double=False):
        self._finish_wheel()
        if self._space_down or self._pan_button is not None:
            self._left_was_pan = True
            return self._start_pan(event, 1)
        self._flush_motion()
        self.canvas.focus_set()
        # Tk can count a preceding Space+click toward a double-click.
        use_double = double and not self._left_was_pan
        self._left_was_pan = False
        self._left_drawing = True
        if use_double:
            self.on_double_click(event)
        else:
            self.on_press(event)

    def _left_motion(self, event):
        if self._pan_button is not None:
            return self._pan_motion(event)
        if self._left_drawing:
            self._queue_motion(self.on_drag, event)

    def _left_release(self, event):
        if self._pan_button == 1:
            return self._end_pan(event, 1)
        if self._left_drawing:
            self._flush_motion()
            self._left_drawing = False
            self.on_release(event, world=self._pan_world)
        if self._left_was_pan or self._pan_button is not None:
            return "break"

    def _hover_motion(self, event):
        if self.ortho_in_progress and self._pan_button is None:
            self._queue_motion(self.on_mouse_move, event)

    def _queue_motion(self, handler, event):
        if self._motion_timer is None:
            handler(event)
            self._motion_timer = self.canvas.after(8, self._dispatch_motion)
        else:
            self._pending_motion = (handler, event)

    def _dispatch_motion(self):
        self._motion_timer = None
        pending, self._pending_motion = self._pending_motion, None
        if pending:
            self._queue_motion(*pending)

    def _flush_motion(self, *, discard=False):
        if self._motion_timer is not None:
            self.canvas.after_cancel(self._motion_timer)
            self._motion_timer = None
        pending, self._pending_motion = self._pending_motion, None
        if pending and not discard:
            handler, event = pending
            handler(event)

    def on_mouse_move(self, event):
        """Update ortho preview on plain mouse movement (no button held)."""
        if self.ortho_in_progress and self._pan_button is None:
            x, y = self.canvas.canvasx(event.x), self.canvas.canvasy(event.y)
            x, y = self._snap_wire_draw_point(x, y)
            self._update_ortho_preview(x, y)

    def on_right_click(self, event):
        """Right-click: finalize an in-progress ortho line at the cursor position."""
        if self._pan_button is not None:
            return "break"
        self._finish_wheel()
        if self.ortho_in_progress:
            self._flush_motion(discard=True)
            x, y = self.canvas.canvasx(event.x), self.canvas.canvasy(event.y)
            x, y = self._snap_wire_draw_point(x, y)
            self._finalize_ortho_line(x, y)

    def _snap_wire_draw_point(self, x, y):
        # Image pins may sit between grid points to match a photographed device.
        sx, sy, target = self.canvas_manager.get_snap_point(x, y, max_dist=8)
        if target and target.shape_type == "image":
            return sx, sy
        return self.snap_point(x, y)

    def on_press(self, event):
        # Convert viewport pixels to canvas coords so hit-testing and
        # placement stay correct when the sheet is scrolled.
        x, y = self.canvas.canvasx(event.x), self.canvas.canvasy(event.y)

        # --- Ortho click-to-place drawing ---
        if self.current_tool in ("ortho_line", "ortho_arrow"):
            x, y = self._snap_wire_draw_point(x, y)
            if not self.ortho_in_progress:
                # First click — set start point
                self.ortho_in_progress = True
                self.interaction = "ortho"
                self.ortho_start = [x, y]
                self.ortho_waypoints = []
                self.status_bar.config(
                    text="Click to add turns — right-click or Enter to finish | Esc to cancel"
                )
            else:
                # Subsequent clicks — add waypoint
                self.ortho_waypoints.append([x, y])
                n = len(self.ortho_waypoints)
                self.status_bar.config(
                    text=f"{n} waypoint{'s' if n != 1 else ''} placed — "
                         f"right-click or Enter to finish | Esc to cancel"
                )
            return

        # Snap for regular drawing tools
        if self.current_tool in ("line", "arrow"):
            x, y = self._snap_wire_draw_point(x, y)
        elif self.current_tool != "select" and self.snap_to_grid:
            x, y = self.snap_point(x, y)

        if self.current_tool == "text":
            self.create_text_at_position(x, y)
            return

        if self.current_tool == "select":
            # 0. Group move — if a marquee group exists and the press lands on
            #    one of its members, drag the whole group (Phase B).
            if self.canvas_manager.selected_shapes:
                anchor = self._group_shape_at(x, y)
                if anchor is not None:
                    self.group_dragging = True
                    self.interaction = "group_move"
                    self.group_anchor = anchor
                    self.canvas_manager.drag_data = {
                        "x": x, "y": y, "start_x": x, "start_y": y}
                    n = len(self.canvas_manager.selected_shapes)
                    self.status_bar.config(text=f"Moving group of {n} — drag to reposition")
                    return
                # Pressed outside the group — drop it and fall through to normal
                # single selection / marquee behavior.
                self.canvas_manager.clear_group_selection()

            # 1. Resize handle?
            items = self.canvas.find_overlapping(x - 3, y - 3, x + 3, y + 3)
            for item in reversed(items):
                tags = self.canvas.gettags(item)
                if "resize_handle" in tags:
                    for tag in tags:
                        if tag.endswith("_handle") and tag != "resize_handle":
                            self.resizing_shape = True
                            self.interaction = "resize"
                            self.resize_handle = tag.replace("_handle", "")
                            self.canvas_manager.drag_data = {"x": x, "y": y}
                            shape = self.canvas_manager.selected_shape
                            if shape and shape.shape_type in ("circle", "ellipse"):
                                self.resize_center = (
                                    (shape.x1 + shape.x2) / 2.0,
                                    (shape.y1 + shape.y2) / 2.0
                                )
                            else:
                                self.resize_center = None
                            self.status_bar.config(text="Resizing — drag to adjust size")
                            return

            # 2. Shape label?
            for item in reversed(items):
                if "shape_label" in self.canvas.gettags(item):
                    for shape in self.canvas_manager.shapes:
                        if shape.label_canvas_id == item:
                            self.editing_label = True
                            self.interaction = "label"
                            self.label_shape = shape
                            self.canvas_manager.drag_data = {"x": x, "y": y}
                            bbox = self.canvas.bbox(item)
                            if bbox:
                                self.canvas.delete("label_highlight")
                                self.canvas.create_rectangle(
                                    bbox[0] - 3, bbox[1] - 3, bbox[2] + 3, bbox[3] + 3,
                                    outline="orange", dash=(3, 3), width=2, tags="label_highlight"
                                )
                            self.status_bar.config(text="Moving label — drag to reposition")
                            return

            # 2.5. Net / bit-slice label? (wire decorations, wider hit box —
            # small italic/9pt text is easy to miss otherwise)
            deco_items = self.canvas.find_overlapping(x - 8, y - 8, x + 8, y + 8)
            for item in reversed(deco_items):
                tags = self.canvas.gettags(item)
                for t in tags:
                    if t.startswith("netlabel_"):
                        sid = self._tag_shape_id(t, "netlabel_")
                        shape = self._shape_by_id(sid)
                        if shape:
                            dx, dy = self.canvas_manager.net_label_offset(shape)
                            shape.net_label_dx, shape.net_label_dy = dx, dy
                            self.editing_net_label = shape
                            self.interaction = "net_label"
                            self.canvas_manager.drag_data = {"x": x, "y": y}
                            self.status_bar.config(
                                text=f"Moving net label '{shape.net_name}' — drag to reposition")
                            return
                    if t.startswith("slicelabel_"):
                        sid = self._tag_shape_id(t, "slicelabel_")
                        shape = self._shape_by_id(sid)
                        if shape:
                            dx, dy = self.canvas_manager.slice_label_offset(shape)
                            shape.slice_label_dx, shape.slice_label_dy = dx, dy
                            self.editing_slice_label = shape
                            self.interaction = "slice_label"
                            self.canvas_manager.drag_data = {"x": x, "y": y}
                            self.status_bar.config(
                                text=f"Moving slice label '{shape.slice_label}' — drag to reposition")
                            return

            # 3. Ortho waypoint handle?
            for item in items:
                tags = self.canvas.gettags(item)
                for tag in tags:
                    if tag == "ortho_start_handle":
                        self.editing_waypoint = "start"
                        self.interaction = "waypoint"
                        self.canvas_manager.drag_data = {"x": x, "y": y}
                        self.status_bar.config(text="Dragging start point")
                        return
                    elif tag == "ortho_end_handle":
                        self.editing_waypoint = "end"
                        self.interaction = "waypoint"
                        self.canvas_manager.drag_data = {"x": x, "y": y}
                        self.status_bar.config(text="Dragging end point")
                        return
                    elif tag.startswith("ortho_seg_") and tag.endswith("_handle"):
                        try:
                            self.editing_segment = int(tag[10:-7])
                            self.interaction = "segment"
                            self.canvas_manager.drag_data = {"x": x, "y": y}
                            self.status_bar.config(text="Sliding segment")
                            return
                        except ValueError:
                            pass
                    elif tag.startswith("ortho_wp_") and tag.endswith("_handle"):
                        try:
                            idx = int(tag[9:-7])
                            self.editing_waypoint = idx
                            self.interaction = "waypoint"
                            self.canvas_manager.drag_data = {"x": x, "y": y}
                            self.status_bar.config(text=f"Dragging waypoint {idx + 1}")
                            return
                        except ValueError:
                            pass

            # 4. Regular line endpoint handle?
            for item in items:
                tags = self.canvas.gettags(item)
                if "start_handle" in tags:
                    self.canvas_manager.editing_endpoint = "start"
                    self.interaction = "endpoint"
                    self.canvas_manager.drag_data = {"x": x, "y": y}
                    self.status_bar.config(text="Editing start point — drag to connect")
                    return
                elif "end_handle" in tags:
                    self.canvas_manager.editing_endpoint = "end"
                    self.interaction = "endpoint"
                    self.canvas_manager.drag_data = {"x": x, "y": y}
                    self.status_bar.config(text="Editing end point — drag to connect")
                    return

            # 5. Regular shape selection
            self.handle_selection(x, y)
            if self.canvas_manager.selected_shape:
                self.interaction = "move"
                self.canvas_manager.drag_data = {"x": x, "y": y, "start_x": x, "start_y": y}
            else:
                # Empty canvas — begin a rubber-band marquee (group select).
                self.interaction = "marquee"
                self.marquee_start = (x, y)
                self.marquee_rect = None
        else:
            self.interaction = "draw"
            self.canvas_manager.drag_data = {"x": x, "y": y}

    @staticmethod
    def _tag_shape_id(tag, prefix):
        try:
            return int(tag[len(prefix):])
        except ValueError:
            return None

    def _shape_by_id(self, shape_id):
        if shape_id is None:
            return None
        return next((s for s in self.canvas_manager.shapes if s.shape_id == shape_id), None)

    def on_drag(self, event):
        # Convert viewport pixels to canvas coords so hit-testing and
        # placement stay correct when the sheet is scrolled.
        x, y = self.canvas.canvasx(event.x), self.canvas.canvasy(event.y)

        # Rubber-band marquee selection (started on empty canvas, select tool)
        if self.marquee_start is not None:
            self._update_marquee(x, y)
            return

        # Group move (Phase B)
        if self.group_dragging and self.canvas_manager.selected_shapes:
            self._drag_group_move(x, y)
            return

        # Ortho preview during drag (button held after placing a point)
        if self.ortho_in_progress:
            draw_x, draw_y = (self.snap_point(x, y) if self.snap_to_grid else (x, y))
            self._update_ortho_preview(draw_x, draw_y)
            return

        if self.current_tool == "select":
            # Handler-refactor Phase 2: dispatch on the interaction mode
            # stamped in on_press. Each handler keeps its own legacy-flag
            # guard, so a flag cleared mid-gesture (e.g. by a double-click)
            # still no-ops exactly as the old if-ladder did.
            if self.interaction:
                handler = getattr(self, "_drag_" + self.interaction, None)
                if handler:
                    handler(x, y)
            return

        # Preview for regular (non-ortho) drawing tools
        self._drag_tool_preview(x, y)

    # ------------------------------------------------------------------
    # Per-mode drag handlers (dispatched from on_drag via self.interaction)
    # ------------------------------------------------------------------

    def _drag_group_move(self, x, y):
        dx = x - self.canvas_manager.drag_data["x"]
        dy = y - self.canvas_manager.drag_data["y"]
        if dx or dy:
            self._record_drag_start()
        self._translate_group(dx, dy)
        self.canvas_manager.drag_data["x"] = x
        self.canvas_manager.drag_data["y"] = y
        self.file_manager.mark_modified()

    def _drag_net_label(self, x, y):
        shape = self.editing_net_label
        if shape is None:
            return
        dx = x - self.canvas_manager.drag_data["x"]
        dy = y - self.canvas_manager.drag_data["y"]
        if not (dx or dy):
            return
        self._record_drag_start()
        shape.net_label_dx = (shape.net_label_dx or 0) + dx
        shape.net_label_dy = (shape.net_label_dy or 0) + dy
        self.canvas_manager.drag_data["x"] = x
        self.canvas_manager.drag_data["y"] = y
        self.canvas.move(self.canvas_manager.netlabel_tag(shape), dx, dy)
        self.file_manager.mark_modified()

    def _drag_slice_label(self, x, y):
        shape = self.editing_slice_label
        if shape is None:
            return
        dx = x - self.canvas_manager.drag_data["x"]
        dy = y - self.canvas_manager.drag_data["y"]
        if not (dx or dy):
            return
        self._record_drag_start()
        shape.slice_label_dx = (shape.slice_label_dx or 0) + dx
        shape.slice_label_dy = (shape.slice_label_dy or 0) + dy
        self.canvas_manager.drag_data["x"] = x
        self.canvas_manager.drag_data["y"] = y
        self.canvas.move(self.canvas_manager.slicelabel_tag(shape), dx, dy)
        self.file_manager.mark_modified()

    def _drag_resize(self, x, y):
        shape = self.canvas_manager.selected_shape
        if not (self.resizing_shape and shape):
            return
        if self.snap_to_grid:
            x, y = self.snap_point(x, y)
        drag = self.canvas_manager.drag_data
        if drag.get("resize_point") == (x, y):
            return
        drag["resize_point"] = (x, y)
        self._record_drag_start()

        if shape.shape_type == "image":
            left = self.resize_handle in ("nw", "sw")
            top = self.resize_handle in ("nw", "ne")
            ax = shape.x2 if left else shape.x1
            ay = shape.y2 if top else shape.y1
            dx = ax - x if left else x - ax
            dy = ay - y if top else y - ay
            width, height = shape.x2 - shape.x1, shape.y2 - shape.y1
            length = math.hypot(width, height)
            ux, uy = width / length, height / length
            length = max(8, dx * ux + dy * uy)
            if left:
                shape.x1 = ax - length * ux
            else:
                shape.x2 = ax + length * ux
            if top:
                shape.y1 = ay - length * uy
            else:
                shape.y2 = ay + length * uy
        elif shape.shape_type == "square":
            if self.resize_handle == 'nw':   shape.x1, shape.y1 = x, y
            elif self.resize_handle == 'ne': shape.x2, shape.y1 = x, y
            elif self.resize_handle == 'sw': shape.x1, shape.y2 = x, y
            elif self.resize_handle == 'se': shape.x2, shape.y2 = x, y
            size = max(abs(shape.x2 - shape.x1), abs(shape.y2 - shape.y1))
            if self.resize_handle == 'se':
                shape.x2 = shape.x1 + (size if shape.x2 > shape.x1 else -size)
                shape.y2 = shape.y1 + (size if shape.y2 > shape.y1 else -size)
            elif self.resize_handle == 'nw':
                shape.x1 = shape.x2 - (size if shape.x2 > shape.x1 else -size)
                shape.y1 = shape.y2 - (size if shape.y2 > shape.y1 else -size)
            elif self.resize_handle == 'ne':
                shape.x2 = shape.x1 + (size if shape.x2 > shape.x1 else -size)
                shape.y1 = shape.y2 - (size if shape.y2 > shape.y1 else -size)
            elif self.resize_handle == 'sw':
                shape.x1 = shape.x2 - (size if shape.x2 > shape.x1 else -size)
                shape.y2 = shape.y1 + (size if shape.y2 > shape.y1 else -size)
        elif shape.shape_type == "circle":
            cx, cy = self.resize_center
            radius = max(math.sqrt((x - cx) ** 2 + (y - cy) ** 2), 5)
            shape.x1, shape.y1, shape.x2, shape.y2 = cx-radius, cy-radius, cx+radius, cy+radius
        elif shape.shape_type == "ellipse":
            cx, cy = self.resize_center
            rx = max(abs(x - cx) if self.resize_handle in ('ne', 'se') else abs(cx - x), 5)
            ry = max(abs(y - cy) if self.resize_handle in ('sw', 'se') else abs(cy - y), 5)
            shape.x1, shape.y1, shape.x2, shape.y2 = cx-rx, cy-ry, cx+rx, cy+ry
        else:
            if self.resize_handle == 'nw':   shape.x1, shape.y1 = x, y
            elif self.resize_handle == 'ne': shape.x2, shape.y1 = x, y
            elif self.resize_handle == 'sw': shape.x1, shape.y2 = x, y
            elif self.resize_handle == 'se': shape.x2, shape.y2 = x, y

        outline_only = shape.shape_type == "image" and self._preview_image_resize(shape)
        self.canvas_manager.redraw_shape(shape, retain_body=True, defer_raster=outline_only)
        self.canvas_manager.update_connected_lines(shape, defer_junctions=True)
        self.draw_resize_handles(shape, update=True)
        left, top, right, bottom = shape.get_bounds()
        self.canvas.coords("highlight", left - 5, top - 5, right + 5, bottom + 5)
        self.canvas.tag_raise("resize_handle")
        self.file_manager.mark_modified()

    def _preview_image_resize(self, shape):
        if self._resizing_image is not None and self._resizing_image is not shape:
            self._finish_image_resize()
        if self._resizing_image is None:
            self.viewport_images.begin_resize(shape)
        self._resizing_image = shape
        left, top, right, bottom = bounds = shape.get_bounds()
        pixel_area = (right - left) * (bottom - top) * self.canvas.zoom ** 2
        if self._image_resize_outline is None:
            if pixel_area <= 400_000:
                return False
            self.canvas.itemconfigure(shape.canvas_id, state="hidden")
            self._image_resize_outline = self.canvas.create_rectangle(
                *bounds, outline="#2265c4", dash=(4, 3), width=2,
                tags="image_resize_preview")
        else:
            self.canvas.coords(self._image_resize_outline, *bounds)
        return True

    def _finish_image_resize(self):
        shape, self._resizing_image = self._resizing_image, None
        if self._image_resize_outline is not None:
            self.canvas.delete(self._image_resize_outline)
            self._image_resize_outline = None
        if shape is not None and any(item is shape for item in self.canvas_manager.shapes):
            self.viewport_images.refresh()

    def _drag_label(self, x, y):
        if not (self.editing_label and self.label_shape):
            return
        dx = x - self.canvas_manager.drag_data["x"]
        dy = y - self.canvas_manager.drag_data["y"]
        if not (dx or dy):
            return
        self._record_drag_start()
        self.canvas.move(self.label_shape.label_canvas_id, dx, dy)
        self.canvas.move("label_highlight", dx, dy)
        self.label_shape.label_offset_x += dx
        self.label_shape.label_offset_y += dy
        self.canvas_manager.drag_data["x"] = x
        self.canvas_manager.drag_data["y"] = y
        self.file_manager.mark_modified()

    def _drag_segment(self, x, y):
        # Ortho segment slide — move the whole mid-segment as a unit
        shape = self.canvas_manager.selected_shape
        if self.editing_segment is None or not shape:
            return
        i = self.editing_segment
        if 0 <= i < len(shape.waypoints) - 1:
            cx, cy = self.snap_point(x, y) if self.snap_to_grid else (x, y)
            p0, p1 = shape.waypoints[i], shape.waypoints[i + 1]
            horizontal = abs(p1[0] - p0[0]) >= abs(p1[1] - p0[1])
            axis, value = (1, cy) if horizontal else (0, cx)
            if p0[axis] == p1[axis] == value:
                return
            self._record_drag_start()
            p0[axis] = p1[axis] = value
            shape.user_routed = True
            self._refresh_ortho_drag(shape)

    def _drag_waypoint(self, x, y):
        shape = self.canvas_manager.selected_shape
        if self.editing_waypoint is None or not shape:
            return
        self._record_drag_start()

        if self.editing_waypoint in ("start", "end"):
            # Endpoints participate in shape snapping
            snap_x, snap_y, snap_shape = self.canvas_manager.get_snap_point(x, y, shape)
            if not snap_shape and self.snap_to_grid:
                snap_x, snap_y = self.snap_point(x, y)
            if self.editing_waypoint == "start":
                shape.x1, shape.y1 = snap_x, snap_y
            else:
                shape.x2, shape.y2 = snap_x, snap_y
            # Show/hide snap indicator
            self.canvas.delete("snap_indicator")
            if snap_shape:
                self.canvas.create_oval(
                    snap_x - 8, snap_y - 8, snap_x + 8, snap_y + 8,
                    outline="blue", width=2, dash=(2, 2), tags="snap_indicator"
                )
        else:
            # Interior waypoints snap to grid only
            if self.snap_to_grid:
                x, y = self.snap_point(x, y)
            shape.waypoints[self.editing_waypoint] = [x, y]
            shape.user_routed = True   # explicit manual edit wins

        self._refresh_ortho_drag(shape)

    def _refresh_ortho_drag(self, shape):
        cm = self.canvas_manager
        with cm.routing_batch():
            cm.update_wire_geometry(shape)
        cm.defer_junctions()
        self.draw_ortho_handles(shape, update=True)
        all_x = [shape.x1, shape.x2] + [wp[0] for wp in shape.waypoints]
        all_y = [shape.y1, shape.y2] + [wp[1] for wp in shape.waypoints]
        self.canvas.coords("highlight", min(all_x) - 5, min(all_y) - 5,
                           max(all_x) + 5, max(all_y) + 5)

    def _drag_endpoint(self, x, y):
        if not (self.canvas_manager.editing_endpoint and self.canvas_manager.selected_shape):
            return
        _sel = self.canvas_manager.selected_shape
        if getattr(_sel, 'annotation', False):
            # Annotation lines/arrows never bind electrically. Prefer snapping
            # the dragged end onto a nearby block's edge so it visually
            # touches; otherwise fall back to grid snap.
            ox, oy = ((_sel.x2, _sel.y2)
                      if self.canvas_manager.editing_endpoint == "start"
                      else (_sel.x1, _sel.y1))
            edge = self.canvas_manager.annotation_edge_snap(x, y, ox, oy, exclude=_sel)
            if edge:
                snap_x, snap_y = edge
            else:
                snap_x, snap_y = (self.snap_point(x, y) if self.snap_to_grid else (x, y))
            snap_shape = None
        else:
            snap_x, snap_y, snap_shape = self.canvas_manager.get_snap_point(
                x, y, self.canvas_manager.selected_shape)
            if not snap_shape and self.snap_to_grid:
                snap_x, snap_y = self.snap_point(x, y)
        self._record_drag_start()
        if self.canvas_manager.editing_endpoint == "start":
            self.canvas_manager.selected_shape.x1 = snap_x
            self.canvas_manager.selected_shape.y1 = snap_y
        else:
            self.canvas_manager.selected_shape.x2 = snap_x
            self.canvas_manager.selected_shape.y2 = snap_y
        self.canvas_manager.update_wire_geometry(self.canvas_manager.selected_shape)
        if not _sel.annotation:
            self.canvas_manager.defer_junctions()
        self.canvas.delete("endpoint_handle")
        self.draw_endpoint_handles(self.canvas_manager.selected_shape)
        self.canvas.delete("snap_indicator")
        if snap_shape:
            self.canvas.create_oval(snap_x - 8, snap_y - 8, snap_x + 8, snap_y + 8,
                                    outline="blue", width=2, dash=(2, 2), tags="snap_indicator")

    def _record_drag_start(self):
        cm = self.canvas_manager
        if not cm.drag_data.get("undo_recorded"):
            cm.record_state()
            cm.drag_data["undo_recorded"] = True

    def _drag_move(self, x, y):
        if (not self.canvas_manager.selected_shape
                or self.canvas_manager.editing_endpoint
                or self.resizing_shape
                or self.editing_waypoint is not None):
            return
        dx = x - self.canvas_manager.drag_data["x"]
        dy = y - self.canvas_manager.drag_data["y"]
        if dx == 0 and dy == 0:
            return
        shape = self.canvas_manager.selected_shape
        self._record_drag_start()
        self.canvas.move(shape.canvas_id, dx, dy)
        if shape.shape_type == "image":
            self.viewport_images.move_outline(shape, dx, dy)
        self.canvas.move("highlight", dx, dy)
        self.canvas.move("endpoint_handle", dx, dy)
        self.canvas.move("resize_handle", dx, dy)
        self.canvas.move(f"ports_{shape.shape_id}", dx, dy)
        if shape.label_canvas_id:
            self.canvas.move(shape.label_canvas_id, dx, dy)
        shape.x1 += dx;  shape.y1 += dy
        if shape.shape_type == "text":
            shape.x2 = shape.x1;  shape.y2 = shape.y1
        else:
            shape.x2 += dx;  shape.y2 += dy
        for wp in shape.waypoints:
            wp[0] += dx;  wp[1] += dy
        self.canvas_manager.move_assembly_children(shape, dx, dy)
        self.canvas_manager.update_connected_lines(shape, defer_junctions=True)
        self.canvas_manager.drag_data["x"] = x
        self.canvas_manager.drag_data["y"] = y
        self.file_manager.mark_modified()

    def _drag_tool_preview(self, x, y):
        if self.current_tool in ("line", "arrow"):
            draw_x, draw_y = self._snap_wire_draw_point(x, y)
        else:
            draw_x, draw_y = self.snap_point(x, y)
        drag = self.canvas_manager.drag_data
        if drag.get("preview_point") == (draw_x, draw_y):
            return
        drag["preview_point"] = (draw_x, draw_y)
        self.canvas_manager.temp_shape = self.draw_preview(
            drag["x"], drag["y"], draw_x, draw_y, self.canvas_manager.temp_shape
        )

    def on_release(self, event, world=None):
        # Convert viewport pixels to canvas coords so hit-testing and
        # placement stay correct when the sheet is scrolled.
        x, y = world if world is not None else (
            self.canvas.canvasx(event.x), self.canvas.canvasy(event.y))

        # Handler-refactor Phase 3: capture the mode stamped in on_press,
        # then dispatch. Each _release_* handler keeps its legacy-flag guard.
        mode = self.interaction
        self.interaction = None

        # Finish a rubber-band marquee selection.
        if self.marquee_start is not None:
            self._finish_marquee(x, y)
            return

        # Finish a group move (Phase B).
        if self.group_dragging:
            self._release_group_move(x, y)
            return

        # Ortho lines finalize via right-click or Enter — ignore release
        if self.current_tool in ("ortho_line", "ortho_arrow") and self.ortho_in_progress:
            return

        if self.current_tool == "select":
            if mode:
                handler = getattr(self, "_release_" + mode, None)
                if handler:
                    handler(x, y)
            return

        if self.current_tool in ("annotation_line", "annotation_arrow",
                                 "block_arrow", "block_arrow_outline",
                                 "block_arrow_double"):
            sx = self.canvas_manager.drag_data.get("x", x)
            sy = self.canvas_manager.drag_data.get("y", y)
            edge = self.canvas_manager.annotation_edge_snap(x, y, sx, sy)
            if edge:
                x, y = edge
            elif self.snap_to_grid:
                x, y = self.snap_point(x, y)
        elif self.current_tool in ("line", "arrow"):
            x, y = self._snap_wire_draw_point(x, y)
        elif self.snap_to_grid:
            x, y = self.snap_point(x, y)
        self._release_draw(x, y)

    # ------------------------------------------------------------------
    # Per-mode release handlers (dispatched from on_release)
    # ------------------------------------------------------------------

    def _release_group_move(self, x, y):
        self.group_dragging = False
        sel = self.canvas_manager.selected_shapes
        start_x = self.canvas_manager.drag_data.get("start_x", x)
        start_y = self.canvas_manager.drag_data.get("start_y", y)
        if (abs(x - start_x) > 2 or abs(y - start_y) > 2) and sel:
            # Snap the whole group so the grabbed shape lands on the grid,
            # preserving every shape's relative position.
            if self.snap_to_grid and self.group_anchor is not None:
                sx, sy = self.snap_point(self.group_anchor.x1, self.group_anchor.y1)
                sdx, sdy = sx - self.group_anchor.x1, sy - self.group_anchor.y1
                if abs(sdx) > 0.1 or abs(sdy) > 0.1:
                    self._translate_group(sdx, sdy)
            n = len(sel)
            self.status_bar.config(
                text=f"Moved {n} object{'s' if n != 1 else ''} (group)")
        self.group_anchor = None
        self.canvas_manager.finish_junctions()

    def _release_net_label(self, x, y):
        if self.editing_net_label is None:
            return
        shape = self.editing_net_label
        self.editing_net_label = None
        # Re-anchor the label to the wire point nearest to where the
        # user dropped it (arc-length fraction), so it stays put when
        # the auto-router later rebuilds the wire.
        base = self.canvas_manager.net_label_base_point(shape)
        if base is not None:
            lx = base[0] + (shape.net_label_dx or 0)
            ly = base[1] + (shape.net_label_dy or 0)
            poly = self.canvas_manager.wire_polyline(shape)
            if len(poly) >= 2:
                t = self.canvas_manager.project_to_polyline(poly, lx, ly)
                ax, ay, _ = self.canvas_manager.polyline_point_at(poly, t)
                shape.net_label_t = t
                shape.net_label_dx = lx - ax
                shape.net_label_dy = ly - ay
        self.status_bar.config(text="Net label moved")

    def _release_slice_label(self, x, y):
        if self.editing_slice_label is None:
            return
        self.editing_slice_label = None
        self.status_bar.config(text="Slice label moved")

    def _release_resize(self, x, y):
        self._finish_image_resize()
        if not self.resizing_shape:
            return
        self.resizing_shape = False
        self.resize_handle = None
        self.resize_center = None
        self.canvas_manager.finish_junctions()
        self.status_bar.config(text="Shape resized")

    def _release_label(self, x, y):
        if not self.editing_label:
            return
        self.canvas.delete("label_highlight")
        self.editing_label = False
        self.label_shape = None
        self.status_bar.config(text="Label repositioned")

    def _release_segment(self, x, y):
        if self.editing_segment is None:
            return
        self.editing_segment = None
        self.canvas_manager.finish_junctions()
        self.status_bar.config(text="Segment moved")

    def _release_waypoint(self, x, y):
        if self.editing_waypoint is None:
            return
        if not self.canvas_manager.drag_data.get("undo_recorded"):
            self.editing_waypoint = None
            return
        shape = self.canvas_manager.selected_shape
        if self.editing_waypoint in ("start", "end") and shape:
            # Check for shape snap and update connections
            ex = shape.x1 if self.editing_waypoint == "start" else shape.x2
            ey = shape.y1 if self.editing_waypoint == "start" else shape.y2
            _, _, snap_shape = self.canvas_manager.get_snap_point(ex, ey, shape)
            if snap_shape:
                shape.connections = [c for c in shape.connections
                                     if c.get('endpoint') != self.editing_waypoint]
                port_name = self.canvas_manager.last_snap_port
                shape.connections.append({
                    'target_id': snap_shape.shape_id,
                    'endpoint': self.editing_waypoint,
                    'port_name': port_name
                })
                self.status_bar.config(
                    text=f"Connected {self.editing_waypoint} to "
                         f"{('pin ' + port_name) if port_name else 'shape'}")
            else:
                shape.connections = [c for c in shape.connections
                                     if c.get('endpoint') != self.editing_waypoint]
                self.status_bar.config(text="Point moved")
            self.canvas.delete("snap_indicator")
        else:
            self.status_bar.config(text="Waypoint moved")
        self.editing_waypoint = None
        if shape:
            self.canvas_manager.update_wire_geometry(shape)
        self.canvas_manager.finish_junctions()

    def _release_endpoint(self, x, y):
        if not (self.canvas_manager.editing_endpoint and self.canvas_manager.selected_shape):
            return
        _sel = self.canvas_manager.selected_shape
        if not self.canvas_manager.drag_data.get("undo_recorded"):
            self.canvas_manager.editing_endpoint = None
            return
        if getattr(_sel, 'annotation', False):
            # Annotation arrows never bind; drop any stale connection.
            _sel.connections = [c for c in _sel.connections
                                if c.get('endpoint') != self.canvas_manager.editing_endpoint]
            self.canvas.delete("snap_indicator")
            self.canvas_manager.editing_endpoint = None
            return
        snap_x, snap_y, snap_shape = self.canvas_manager.get_snap_point(
            x, y, self.canvas_manager.selected_shape)
        if not snap_shape and self.snap_to_grid:
            snap_x, snap_y = self.snap_point(x, y)
        if self.canvas_manager.editing_endpoint == "start":
            _sel.x1, _sel.y1 = snap_x, snap_y
        else:
            _sel.x2, _sel.y2 = snap_x, snap_y
        if snap_shape:
            self.canvas_manager.selected_shape.connections = [
                c for c in self.canvas_manager.selected_shape.connections
                if c.get('endpoint') != self.canvas_manager.editing_endpoint
            ]
            port_name = self.canvas_manager.last_snap_port
            self.canvas_manager.selected_shape.connections.append({
                'target_id': snap_shape.shape_id,
                'endpoint': self.canvas_manager.editing_endpoint,
                'port_name': port_name
            })
            self.status_bar.config(
                text=f"Connected {self.canvas_manager.editing_endpoint} to "
                     f"{('pin ' + port_name) if port_name else 'shape'}")
        else:
            self.canvas_manager.selected_shape.connections = [
                c for c in self.canvas_manager.selected_shape.connections
                if c.get('endpoint') != self.canvas_manager.editing_endpoint
            ]
        self.canvas.delete("snap_indicator")
        self.canvas_manager.editing_endpoint = None
        self.canvas_manager.update_wire_geometry(_sel)
        self.canvas.delete("endpoint_handle")
        self.draw_endpoint_handles(_sel)
        self.canvas_manager.finish_junctions()

    def _release_move(self, x, y):
        if not self.canvas_manager.selected_shape:
            return
        start_x = self.canvas_manager.drag_data.get("start_x", x)
        start_y = self.canvas_manager.drag_data.get("start_y", y)
        if self.canvas_manager.drag_data.get("undo_recorded") and (
                abs(x - start_x) > 2 or abs(y - start_y) > 2):
            shape = self.canvas_manager.selected_shape
            if self.snap_to_grid:
                snapped_x1, snapped_y1 = self.snap_point(shape.x1, shape.y1)
                snap_dx = snapped_x1 - shape.x1
                snap_dy = snapped_y1 - shape.y1
                if abs(snap_dx) > 0.1 or abs(snap_dy) > 0.1:
                    self.canvas.move(shape.canvas_id, snap_dx, snap_dy)
                    if shape.shape_type == "image":
                        self.viewport_images.move_outline(shape, snap_dx, snap_dy)
                    self.canvas.move("highlight", snap_dx, snap_dy)
                    self.canvas.move("endpoint_handle", snap_dx, snap_dy)
                    self.canvas.move("resize_handle", snap_dx, snap_dy)
                    self.canvas.move(f"ports_{shape.shape_id}", snap_dx, snap_dy)
                    if shape.label_canvas_id:
                        self.canvas.move(shape.label_canvas_id, snap_dx, snap_dy)
                    shape.x1 = snapped_x1;  shape.y1 = snapped_y1
                    if shape.shape_type == "text":
                        shape.x2 = snapped_x1;  shape.y2 = snapped_y1
                    else:
                        shape.x2 += snap_dx;  shape.y2 += snap_dy
                    for wp in shape.waypoints:
                        wp[0] += snap_dx;  wp[1] += snap_dy
                    self.canvas_manager.move_assembly_children(shape, snap_dx, snap_dy)
                    self.canvas_manager.update_connected_lines(shape, defer_junctions=True)
        self.canvas_manager.finish_junctions()

    def _release_draw(self, x, y):
        if self.current_tool == "text":
            return
        if self.canvas_manager.temp_shape:
            self.canvas.delete(self.canvas_manager.temp_shape)
            self.canvas_manager.temp_shape = None
        shape = self.create_shape(
            self.canvas_manager.drag_data["x"],
            self.canvas_manager.drag_data["y"],
            x, y
        )
        if shape:
            self.canvas_manager.add_shape(shape)
            if shape.shape_type in LINE_TYPES:
                self._auto_connect_endpoints(shape)

    def _auto_connect_endpoints(self, line_shape):
        """When a wire is first drawn, bind either endpoint that lands on a
        shape/pin so the connection exists immediately — no follow-up drag."""
        if getattr(line_shape, 'annotation', False):
            return False  # annotation arrows are non-electrical: never bind
        connected = []
        for endpoint in ("start", "end"):
            ex = line_shape.x1 if endpoint == "start" else line_shape.x2
            ey = line_shape.y1 if endpoint == "start" else line_shape.y2
            # Tight tolerance on purpose: this only binds a click that's
            # actually on (or a couple px from) the shape's edge/corner/pin.
            # A wider tolerance (e.g. grid_spacing-based) would swallow a
            # point the user deliberately placed a full grid space away and
            # drag it onto the nearest corner/edge instead.
            snap_x, snap_y, snap_shape = self.canvas_manager.get_snap_point(
                ex, ey, line_shape, max_dist=8)
            if not snap_shape:
                continue
            port_name = self.canvas_manager.last_snap_port
            if endpoint == "start":
                line_shape.x1, line_shape.y1 = snap_x, snap_y
            else:
                line_shape.x2, line_shape.y2 = snap_x, snap_y
            line_shape.connections = [c for c in line_shape.connections
                                      if c.get('endpoint') != endpoint]
            line_shape.connections.append({
                'target_id': snap_shape.shape_id,
                'endpoint': endpoint,
                'port_name': port_name
            })
            connected.append(('pin ' + port_name) if port_name else 'shape')
        if connected:
            # Re-route from a clean slate so the bound path (and its arrowhead)
            # Hand-placed waypoints mean the user routed this wire on purpose:
            # keep them and mark it manual so the auto router won't override.
            if line_shape.shape_type in ("ortho_line", "ortho_arrow"):
                line_shape.manual_route = bool(line_shape.waypoints)
            self.canvas_manager.redraw_shape(line_shape)
            self.canvas_manager.redraw_junctions()
            self.status_bar.config(text="Wire connected to " + ", ".join(connected))
        return bool(connected)

    def on_double_click(self, event):
        """Open a shape's editor or insert a waypoint on an existing wire."""
        if self.current_tool != "select":
            return
        # Convert viewport pixels to canvas coords so hit-testing and
        # placement stay correct when the sheet is scrolled.
        x, y = self.canvas.canvasx(event.x), self.canvas.canvasy(event.y)
        bounds = (x - 5, y - 5, x + 5, y + 5)
        items = self.canvas.find_overlapping(*bounds)
        for item in reversed(items):
            if "shape" in self.canvas.gettags(item):
                item = self.viewport_images.hit_target(item)
                for shape in self.canvas_manager.shapes:
                    if shape.canvas_id == item and shape.shape_type == "image":
                        self.interaction = None
                        self.edit_ports_of_selected(shape)
                        return
                    if shape.canvas_id == item and shape.shape_type == "text":
                        self.edit_text_shape(shape)
                        return
                    if (shape.canvas_id == item
                            and shape.shape_type in ("connector", "connector_on")):
                        self.rename_connector(shape)
                        return
                    if (shape.canvas_id == item
                            and shape.shape_type in ("ortho_line", "ortho_arrow")):
                        self.insert_waypoint_at(shape, x, y)
                        return

    def insert_waypoint_at(self, shape, x, y):
        """Insert a new draggable bend point into an ortho wire at (x, y).

        The point goes into the segment nearest the click, and the wire is
        flagged user_routed so it honors the manual bend from now on.
        """
        if self.snap_to_grid:
            x, y = self.snap_point(x, y)
        raw = [[shape.x1, shape.y1]] + [list(w) for w in shape.waypoints] + [[shape.x2, shape.y2]]
        # Find the raw segment whose body is closest to the click.
        best_i, best_d = 0, float('inf')
        for i in range(len(raw) - 1):
            d = self._point_segment_dist(x, y, raw[i], raw[i + 1])
            if d < best_d:
                best_d, best_i = d, i
        shape.waypoints.insert(best_i, [x, y])
        shape.user_routed = True
        self.canvas_manager.selected_shape = shape
        self.canvas_manager.redraw_shape(shape)
        self.canvas.delete("endpoint_handle")
        self.draw_ortho_handles(shape)
        self.canvas_manager.update_connected_lines(shape)
        self.canvas_manager.record_state()
        self.status_bar.config(
            text="Waypoint added — drag the blue handle to shape the wire")

    @staticmethod
    def _point_segment_dist(px, py, a, b):
        ax, ay = a
        bx, by = b
        dx, dy = bx - ax, by - ay
        if dx == 0 and dy == 0:
            return ((px - ax) ** 2 + (py - ay) ** 2) ** 0.5
        t = max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / (dx * dx + dy * dy)))
        cx, cy = ax + t * dx, ay + t * dy
        return ((px - cx) ** 2 + (py - cy) ** 2) ** 0.5

    # ------------------------------------------------------------------
    # Drawing helpers
    # ------------------------------------------------------------------

    def draw_preview(self, x1, y1, x2, y2, item=None):
        """Draw preview for regular (single-gesture) drawing tools."""
        cc = self.canvas_manager.ink(self.current_color)

        def draw(create, *coords, **style):
            if item is not None:
                self.canvas.coords(item, *coords)
                return item
            return create(*coords, **style)
        if self.current_tool in ("line", "annotation_line"):
            return draw(self.canvas.create_line, x1, y1, x2, y2,
                                           fill=cc, width=self.line_width, dash=(4, 4))
        elif self.current_tool in ("arrow", "annotation_arrow"):
            return draw(self.canvas.create_line, x1, y1, x2, y2, fill=cc,
                                           width=self.line_width, arrow=tk.LAST,
                                           arrowshape=(16, 20, 6), dash=(4, 4))
        elif self.current_tool in ("block_arrow", "block_arrow_outline",
                                   "block_arrow_double"):
            from canvas_manager import block_arrow_geom
            both = self.current_tool == "block_arrow_double"
            pts = block_arrow_geom(x1, y1, x2, y2, self.line_width, both,
                                   self.block_thickness)
            flat = [c for pt in pts for c in pt]
            return draw(self.canvas.create_polygon, *flat, outline=cc, fill="",
                                              width=self.line_width, dash=(4, 4))
        elif self.current_tool == "rectangle":
            return draw(self.canvas.create_rectangle, x1, y1, x2, y2, outline=cc,
                                                width=self.line_width, dash=(4, 4))
        elif self.current_tool == "square":
            size = max(abs(x2 - x1), abs(y2 - y1))
            x2 = x1 + size if x2 > x1 else x1 - size
            y2 = y1 + size if y2 > y1 else y1 - size
            return draw(self.canvas.create_rectangle, x1, y1, x2, y2, outline=cc,
                                                width=self.line_width, dash=(4, 4))
        elif self.current_tool == "circle":
            r = math.sqrt((x2 - x1) ** 2 + (y2 - y1) ** 2)
            return draw(self.canvas.create_oval, x1 - r, y1 - r, x1 + r, y1 + r,
                                           outline=cc, width=self.line_width, dash=(4, 4))
        elif self.current_tool == "ellipse":
            return draw(self.canvas.create_oval, x1, y1, x2, y2, outline=cc,
                                           width=self.line_width, dash=(4, 4))
        elif self.current_tool == "mux":
            inset = min(20, abs(y2 - y1) * 0.18)
            return draw(self.canvas.create_polygon,
                x1, y1, x1, y2, x2, y2 - inset, x2, y1 + inset,
                outline=cc, fill="", width=self.line_width, dash=(4, 4))
        elif self.current_tool in ("register", "adder"):
            return draw(self.canvas.create_rectangle, x1, y1, x2, y2, outline=cc,
                                                width=self.line_width, dash=(4, 4))
        elif self.current_tool == "triangle":
            cx = (x1 + x2) / 2
            return draw(self.canvas.create_polygon, cx, y1, x1, y2, x2, y2, outline=cc,
                                              fill="", width=self.line_width, dash=(4, 4))
        elif self.current_tool in ("connector", "connector_on"):
            r = 17
            return draw(self.canvas.create_oval, x1 - r, y1 - r, x1 + r, y1 + r,
                                           outline=cc,
                                           width=self.line_width, dash=(4, 4))
        return None

    def create_shape(self, x1, y1, x2, y2):
        """Create a new non-ortho shape from a drag gesture."""
        if self.current_tool in ("connector", "connector_on"):
            r = 17
            on_page = self.current_tool == "connector_on"
            if on_page:
                name = simpledialog.askstring(
                    "On-Page Connector",
                    "Connector name (two on-page connectors sharing a name link "
                    "the same node on THIS sheet):", parent=self.root)
            else:
                name = simpledialog.askstring(
                    "Off-Page Connector",
                    "Connector name (two connectors sharing a name link the same "
                    "node, including across sheets):", parent=self.root)
            if not name or not name.strip():
                return None
            ports = [{'name': 'io', 'side': 'L', 'direction': 'inout',
                      'hide_label': True}]
            return Shape(x1=x1 - r, y1=y1 - r, x2=x1 + r, y2=y1 + r,
                         color=self.current_color, width=self.line_width,
                         shape_type="connector_on" if on_page else "connector",
                         fill_color=self.current_fill or "white",
                         ports=ports, conn_name=name.strip())
        if abs(x2 - x1) < 3 and abs(y2 - y1) < 3:
            return None
        if self.current_tool == "circle":
            r = math.sqrt((x2 - x1) ** 2 + (y2 - y1) ** 2)
            x1, y1, x2, y2 = x1 - r, y1 - r, x1 + r, y1 + r
        elif self.current_tool == "square":
            size = max(abs(x2 - x1), abs(y2 - y1))
            x2 = x1 + size if x2 > x1 else x1 - size
            y2 = y1 + size if y2 > y1 else y1 - size
        if self.current_tool in ("mux", "register", "adder"):
            nx1, ny1 = min(x1, x2), min(y1, y2)
            nx2, ny2 = max(x1, x2), max(y1, y2)
            params = None
            if self.current_tool == "mux":
                n = simpledialog.askinteger(
                    "Mux Inputs", "Number of data inputs (2–16):",
                    initialvalue=2, minvalue=2, maxvalue=16, parent=self.root)
                if not n:
                    n = 2
                ports = make_primitive_ports("mux", n)
                params = {"inputs": n}
            else:
                ports = make_primitive_ports(self.current_tool)
            return Shape(x1=nx1, y1=ny1, x2=nx2, y2=ny2,
                         color=self.current_color, width=self.line_width,
                         shape_type=self.current_tool, fill_color=self.current_fill,
                         ports=ports, params=params)

        if self.current_tool == "annotation_arrow":
            return Shape(x1=x1, y1=y1, x2=x2, y2=y2,
                         color=self.current_color, width=self.line_width,
                         shape_type="arrow", annotation=True)

        if self.current_tool == "annotation_line":
            pat = self.annotation_dash
            return Shape(x1=x1, y1=y1, x2=x2, y2=y2,
                         color=self.current_color, width=self.line_width,
                         shape_type="line", annotation=True,
                         dashed=(pat != "solid"), dash_pattern=pat)

        if self.current_tool in ("block_arrow", "block_arrow_outline",
                                 "block_arrow_double"):
            fill = ("" if self.current_tool == "block_arrow_outline"
                    else (self.current_fill or "#8a94a6"))
            ends = "both" if self.current_tool == "block_arrow_double" else "one"
            return Shape(x1=x1, y1=y1, x2=x2, y2=y2,
                         color=self.current_color, width=self.line_width,
                         shape_type="block_arrow", annotation=True,
                         fill_color=fill, arrow_ends=ends,
                         block_thickness=self.block_thickness)

        cr = self.corner_radius if self.current_tool in ("rectangle", "square") else 0
        return Shape(x1=x1, y1=y1, x2=x2, y2=y2,
                     color=self.current_color, width=self.line_width,
                     shape_type=self.current_tool, fill_color=self.current_fill,
                     corner_radius=cr)

    # ------------------------------------------------------------------
    # Selection & handles
    # ------------------------------------------------------------------

    def handle_selection(self, x, y):
        _outgoing = self.canvas_manager.selected_shape
        if _outgoing is not None:
            self._prev_color = _outgoing.color
            self._prev_fill = _outgoing.fill_color
        self.canvas_manager.clear_selection()
        self.editing_label = False
        self.label_shape = None

        bounds = (x - 5, y - 5, x + 5, y + 5)
        items = self.canvas.find_overlapping(*bounds)
        for item in reversed(items):
            if "shape" in self.canvas.gettags(item):
                item = self.viewport_images.hit_target(item)
                for shape in self.canvas_manager.shapes:
                    if shape.canvas_id == item:
                        self.canvas_manager.selected_shape = shape
                        self.canvas_manager.highlight_net_group(shape)

                        if shape.shape_type == "text":
                            bbox = self.canvas.bbox(item)
                            if bbox:
                                self.canvas.create_rectangle(
                                    bbox[0] - 5, bbox[1] - 5, bbox[2] + 5, bbox[3] + 5,
                                    outline="blue", dash=(5, 5), width=2, tags="highlight"
                                )
                        else:
                            coords = (shape.get_bounds() if shape.shape_type == "image"
                                      else self.canvas.coords(item))
                            if len(coords) >= 4:
                                self.canvas.create_rectangle(
                                    min(coords[0::2]) - 5, min(coords[1::2]) - 5,
                                    max(coords[0::2]) + 5, max(coords[1::2]) + 5,
                                    outline="blue", dash=(5, 5), width=2, tags="highlight"
                                )

                        if shape.shape_type in ("ortho_line", "ortho_arrow"):
                            self.draw_ortho_handles(shape)
                            n = len(shape.waypoints)
                            self.status_bar.config(
                                text=f"Selected {shape.shape_type} "
                                     f"({n} waypoint{'s' if n != 1 else ''}) "
                                     f"— drag any point | R to flip routing"
                            )
                        elif shape.shape_type in ("line", "arrow", "block_arrow"):
                            self.draw_endpoint_handles(shape)
                            self.status_bar.config(
                                text=f"Selected {shape.shape_type} — drag endpoints to connect")
                        elif shape.shape_type in ["image", "rectangle", "square", "circle", "ellipse",
                                                  "triangle", "mux", "register", "adder"]:
                            self.draw_resize_handles(shape)
                            self.status_bar.config(
                                text=f"Selected {shape.shape_type} — drag corners to resize")
                        elif shape.shape_type == "connector":
                            self.status_bar.config(
                                text=f"Selected off-page connector "
                                     f"'{shape.conn_name}' — same name = same node")
                        elif shape.shape_type == "connector_on":
                            self.status_bar.config(
                                text=f"Selected on-page connector "
                                     f"'{shape.conn_name}' — same name = same node on this sheet")
                        else:
                            self.status_bar.config(text=f"Selected {shape.shape_type}")
                        cur = self.status_bar.cget("text")
                        fillc = shape.fill_color if shape.fill_color else "none"
                        self.status_bar.config(
                            text=f"{cur}   |   outline {shape.color}, fill {fillc}")
                        return

        self.status_bar.config(text="No shape selected")

    # ------------------------------------------------------------------
    # Group (marquee) selection — Phase A: select + highlight only
    # ------------------------------------------------------------------
    def _update_marquee(self, x, y):
        x0, y0 = self.marquee_start
        if self.marquee_rect is not None:
            self.canvas.coords(self.marquee_rect, x0, y0, x, y)
            return
        self.marquee_rect = self.canvas.create_rectangle(
            x0, y0, x, y, outline="#2e8b57", dash=(4, 3), width=1,
            fill="", tags="marquee")
        self.status_bar.config(
            text="Selecting region — release to select the shapes it touches")

    def _finish_marquee(self, x, y):
        x0, y0 = self.marquee_start
        self.marquee_start = None
        if self.marquee_rect is not None:
            self.canvas.delete(self.marquee_rect)
            self.marquee_rect = None
        self.canvas.delete("marquee")

        rx1, ry1 = min(x0, x), min(y0, y)
        rx2, ry2 = max(x0, x), max(y0, y)
        # A tiny box is really a click on empty space: clear the selection.
        if (rx2 - rx1) < 3 and (ry2 - ry1) < 3:
            self.canvas_manager.clear_group_selection()
            self.status_bar.config(text="No shape selected")
            return

        picked = []
        for shape in self.canvas_manager.shapes:
            b = self._shape_bounds(shape)
            if b is None:
                continue
            bx1, by1, bx2, by2 = b
            if not (bx1 <= rx2 and bx2 >= rx1 and by1 <= ry2 and by2 >= ry1):
                continue
            # A wire's bbox can span the whole sheet (e.g. a long orthogonal
            # run) while its actual polyline never crosses the marquee box —
            # bbox overlap alone would false-positive it in. Test the real
            # segments for line-like shapes; other shapes keep the bbox test.
            if shape.shape_type in LINE_TYPES or shape.shape_type in ("bus", "ortho_bus"):
                if not self._polyline_intersects_rect(shape, rx1, ry1, rx2, ry2):
                    continue
            picked.append(shape)

        self.canvas_manager.set_group_selection(picked)
        n = len(picked)
        if n:
            self.status_bar.config(
                text=f"Selected {n} object{'s' if n != 1 else ''} (group)")
        else:
            self.status_bar.config(text="No shapes in region")

    @staticmethod
    def _seg_intersects_rect(x1, y1, x2, y2, rx1, ry1, rx2, ry2):
        """True if segment (x1,y1)-(x2,y2) intersects axis-aligned rect."""
        # Either endpoint inside the rect.
        if (rx1 <= x1 <= rx2 and ry1 <= y1 <= ry2) or (rx1 <= x2 <= rx2 and ry1 <= y2 <= ry2):
            return True
        # Liang-Barsky segment-vs-rect clip test.
        dx, dy = x2 - x1, y2 - y1
        p = [-dx, dx, -dy, dy]
        q = [x1 - rx1, rx2 - x1, y1 - ry1, ry2 - y1]
        t0, t1 = 0.0, 1.0
        for pi, qi in zip(p, q):
            if pi == 0:
                if qi < 0:
                    return False
            else:
                tt = qi / pi
                if pi < 0:
                    if tt > t1:
                        return False
                    if tt > t0:
                        t0 = tt
                else:
                    if tt < t0:
                        return False
                    if tt < t1:
                        t1 = tt
        return t0 <= t1

    def _polyline_intersects_rect(self, shape, rx1, ry1, rx2, ry2):
        """True if any segment of a wire's actual routed path (waypoints in
        order, or straight x1,y1-x2,y2 if none) crosses the marquee rect."""
        coords = self.canvas.coords(shape.canvas_id) if shape.canvas_id and shape.shape_type in (
            "ortho_line", "ortho_arrow") else ()
        if coords:
            pts = list(zip(coords[::2], coords[1::2]))
        else:
            pts = [(shape.x1, shape.y1), *(shape.waypoints or ()), (shape.x2, shape.y2)]
        for i in range(len(pts) - 1):
            (ax, ay), (bx, by) = pts[i], pts[i + 1]
            if self._seg_intersects_rect(ax, ay, bx, by, rx1, ry1, rx2, ry2):
                return True
        return False

    def _shape_bounds(self, shape):
        """Axis-aligned bounds (x1, y1, x2, y2) of a shape in canvas coords,
        preferring the rendered bbox so text and glyphs are covered."""
        if shape.shape_type == "image":
            return shape.get_bounds()
        bbox = None
        if getattr(shape, 'canvas_id', None):
            try:
                bbox = self.canvas.bbox(shape.canvas_id)
            except Exception:
                bbox = None
        if bbox:
            return bbox
        xs = [shape.x1, shape.x2]
        ys = [shape.y1, shape.y2]
        for wp in getattr(shape, 'waypoints', None) or []:
            xs.append(wp[0]); ys.append(wp[1])
        return (min(xs), min(ys), max(xs), max(ys))

    def _group_shape_at(self, x, y, pad=4):
        """Return the grouped shape whose bounds contain (x, y), or None.
        A generous bbox test lets the user grab thin wires and hollow shapes."""
        for s in self.canvas_manager.selected_shapes:
            b = self._shape_bounds(s)
            if b and (b[0] - pad) <= x <= (b[2] + pad) and (b[1] - pad) <= y <= (b[3] + pad):
                return s
        return None

    def _translate_group(self, dx, dy):
        """Move every shape in the group selection by (dx, dy), keeping wires
        electrically consistent. A wire endpoint pinned to a block OUTSIDE the
        group stays attached (not translated); endpoints pinned to a block
        INSIDE the group ride along and are re-pinned from the moved block."""
        if dx == 0 and dy == 0:
            return
        cm = self.canvas_manager
        existing = {shape.shape_id: shape for shape in cm.selected_shapes}
        for shape in cm.selected_shapes:
            existing.update((child.shape_id, child) for child in cm.assembly_children(shape))
        sel = list(existing.values())
        by_id = {s.shape_id: s for s in sel}
        sel_ids = set(by_id)

        for s in sel:
            if s.shape_type in LINE_TYPES:
                ext_pinned = {c.get('endpoint') for c in (s.connections or [])
                              if isinstance(c, dict) and c.get('target_id') not in sel_ids}
                if 'start' not in ext_pinned:
                    s.x1 += dx;  s.y1 += dy
                if 'end' not in ext_pinned:
                    s.x2 += dx;  s.y2 += dy
                for wp in (s.waypoints or []):
                    wp[0] += dx;  wp[1] += dy
            else:
                s.x1 += dx;  s.y1 += dy
                s.x2 += dx;  s.y2 += dy
                for wp in (s.waypoints or []):
                    wp[0] += dx;  wp[1] += dy

        # Grid-aligned pin anchors can round differently after translation.
        # Correct only the endpoints and keep the group's translated bends.
        for wire in sel:
            if wire.shape_type in LINE_TYPES:
                for conn in wire.connections:
                    target = by_id.get(conn.get("target_id"))
                    name = conn.get("port_name")
                    if target is not None and name:
                        px, py = cm.get_connection_point(target, wire, conn["endpoint"])
                        if conn["endpoint"] == "start":
                            wire.x1, wire.y1 = px, py
                        else:
                            wire.x2, wire.y2 = px, py

        # Re-pin EXTERNAL wires attached to any moved block (a wire outside
        # the group that's pinned to a block we just moved must follow it).
        # In-group wires are excluded via skip_ids: they were already
        # translated as a rigid unit above, so they must NOT be wiped and
        # rerouted from scratch here (that discarded the group's relative
        # layout and let the auto-router restagger from nothing).
        attached_changed = cm.update_wires_for_blocks(
            (s for s in sel if s.shape_type not in LINE_TYPES), skip_ids=sel_ids)

        # Repaint the group and its highlight from the new geometry.
        with cm.routing_batch():
            for s in sel:
                if s.shape_type in LINE_TYPES:
                    cm.update_wire_geometry(s)
                else:
                    cm.move_block_items(s, dx, dy)
        if attached_changed or any(s.shape_type in LINE_TYPES for s in sel):
            cm.defer_junctions()
        cm.draw_group_highlight()

    def draw_ortho_handles(self, shape, *, update=False):
        """Draw draggable handles at every point of an ortho line."""
        hs = 6
        all_pts = [[shape.x1, shape.y1]] + (shape.waypoints or []) + [[shape.x2, shape.y2]]
        for i, (px, py) in enumerate(all_pts):
            if i == 0:
                tag, fill, outline = "ortho_start_handle", "green", "darkgreen"
            elif i == len(all_pts) - 1:
                tag, fill, outline = "ortho_end_handle", "red", "darkred"
            else:
                tag, fill, outline = f"ortho_wp_{i - 1}_handle", "#4488FF", "darkblue"
            coords = (px - hs, py - hs, px + hs, py + hs)
            if update:
                self.canvas.coords(tag, *coords)
            else:
                self.canvas.create_oval(*coords, fill=fill, outline=outline, width=2,
                                        tags=("endpoint_handle", tag))
        # Orange square at the midpoint of every segment BETWEEN two waypoints —
        # drag it to slide that whole mid-segment as a unit.
        for k in range(1, len(all_pts) - 2):
            mx = (all_pts[k][0] + all_pts[k + 1][0]) / 2
            my = (all_pts[k][1] + all_pts[k + 1][1]) / 2
            coords = (mx - hs, my - hs, mx + hs, my + hs)
            tag = f"ortho_seg_{k - 1}_handle"
            if update:
                self.canvas.coords(tag, *coords)
            else:
                self.canvas.create_rectangle(*coords, fill="orange", outline="#cc7700",
                                             width=2, tags=("endpoint_handle", tag))

    def draw_endpoint_handles(self, shape):
        """Draw handles on straight line/arrow endpoints."""
        if shape.shape_type not in ("line", "arrow", "block_arrow"):
            return
        hs = 6
        self.canvas.create_oval(shape.x1 - hs, shape.y1 - hs, shape.x1 + hs, shape.y1 + hs,
                                 fill="green", outline="darkgreen", width=2,
                                 tags=("endpoint_handle", "start_handle"))
        self.canvas.create_oval(shape.x2 - hs, shape.y2 - hs, shape.x2 + hs, shape.y2 + hs,
                                 fill="red", outline="darkred", width=2,
                                 tags=("endpoint_handle", "end_handle"))

    def draw_resize_handles(self, shape, *, update=False):
        if shape.shape_type in LINE_TYPES or shape.shape_type == "text":
            return
        hs = 5
        x1, y1, x2, y2 = shape.x1, shape.y1, shape.x2, shape.y2
        if x1 > x2: x1, x2 = x2, x1
        if y1 > y2: y1, y2 = y2, y1
        for hid, (hx, hy) in {'nw': (x1,y1), 'ne': (x2,y1), 'sw': (x1,y2), 'se': (x2,y2)}.items():
            coords = (hx - hs, hy - hs, hx + hs, hy + hs)
            tag = f"{hid}_handle"
            if update:
                self.canvas.coords(tag, *coords)
            else:
                self.canvas.create_rectangle(*coords, fill="white", outline="blue",
                                             width=2, tags=("resize_handle", tag))

    # ------------------------------------------------------------------
    # Delete / deselect
    # ------------------------------------------------------------------

    def delete_selected(self):
        # Group delete (Phase C) — remove every marquee-selected shape as one
        # undoable action.
        if self.canvas_manager.selected_shapes:
            self.canvas.delete("group_highlight")
            n = len(self.canvas_manager.selected_shapes)
            self.canvas_manager.delete_shapes(self.canvas_manager.selected_shapes)
            self.group_dragging = False
            self.group_anchor = None
            self.status_bar.config(text=f"Deleted {n} object{'s' if n != 1 else ''} (group)")
            return
        if self.canvas_manager.selected_shape:
            self.canvas.delete("highlight")
            self.canvas.delete("endpoint_handle")
            self.canvas.delete("resize_handle")
            self.canvas.delete("label_highlight")
            self.canvas_manager.delete_shape(self.canvas_manager.selected_shape)
            self.resizing_shape = False
            self.resize_handle = None
            self.resize_center = None
            self.editing_label = False
            self.label_shape = None
            self.editing_waypoint = None
            self.editing_segment = None
            self.editing_net_label = None
            self.editing_slice_label = None

    def deselect_all(self):
        if self.ortho_in_progress:
            self._cancel_ortho_drawing()
            self.status_bar.config(text="Drawing cancelled")
            return
        self.canvas_manager.clear_selection()
        self.status_bar.config(text="Deselected")

    def select_all(self):
        self.status_bar.config(text="Select all not yet implemented")

    def check_unsaved_changes(self):
        return self.file_manager.check_unsaved()

    # ------------------------------------------------------------------
    # Grid
    # ------------------------------------------------------------------

    def toggle_grid(self):
        self.grid_enabled = self.grid_enabled_var.get()
        self.draw_grid()
        self.status_bar.config(text=f"Grid {'enabled' if self.grid_enabled else 'disabled'}")

    def toggle_grid_shortcut(self):
        self.grid_enabled_var.set(not self.grid_enabled_var.get())
        self.toggle_grid()

    def _sync_port_grid(self):
        """Keep port anchors aligned to the active snap grid, then redraw
        every shape so existing pins reposition onto the grid."""
        set_port_grid(self.grid_spacing if self.snap_to_grid else 0)
        for shape in self.canvas_manager.shapes:
            self.canvas_manager.redraw_shape(shape)
            self.canvas_manager.update_connected_lines(shape)

    def toggle_snap(self):
        self.snap_to_grid = self.snap_enabled_var.get()
        self._sync_port_grid()
        self.status_bar.config(text=f"Snap to grid {'enabled' if self.snap_to_grid else 'disabled'}")

    def toggle_snap_shortcut(self):
        self.snap_enabled_var.set(not self.snap_enabled_var.get())
        self.toggle_snap()

    def change_grid_type(self):
        self.grid_type = self.grid_type_var.get()
        if self.grid_enabled:
            self.draw_grid()
        self.status_bar.config(text=f"Grid type: {self.grid_type}")

    def change_grid_spacing(self):
        self.grid_spacing = self.grid_spacing_var.get()
        self._sync_port_grid()
        if self.grid_enabled:
            self.draw_grid()
        self.status_bar.config(text=f"Grid spacing: {self.grid_spacing}px")

    def apply_theme(self):
        """Switch the canvas between light and dark backgrounds. Pure view
        change: shape data is untouched — dark mode only remaps near-black
        inks to a light foreground at draw time (see CanvasManager.ink)."""
        self.theme = self.theme_var.get()
        self.zoom_repaint()
        self.status_bar.config(text=f"{self.theme.capitalize()} background")

    def draw_grid(self):
        """Draw grid sized to the ACTIVE SHEET's page dimensions (not the
        viewport), so the grid covers the real page regardless of window
        size or scroll position."""
        sheet = self.canvas_manager.sheets[self.canvas_manager.active_sheet]
        w = sheet.get('width', 1700)
        h = sheet.get('height', 1100)
        sp = self.grid_spacing
        dark = self.theme == "dark"
        key = (self.grid_enabled, self.grid_type, w, h, sp, dark, self.canvas.zoom)
        if self._grid_key == key:
            return
        self.canvas.delete("grid")
        self._grid_key = key
        if not self.grid_enabled:
            return
        line_col = "#3a3a3a" if dark else "#E0E0E0"
        dot_col = "#4a4a4a" if dark else "#B0B0B0"
        if self.grid_type == "lines":
            for x in range(0, w, sp):
                self.canvas.create_line(x, 0, x, h, fill=line_col, tags="grid", state='disabled')
            for y in range(0, h, sp):
                self.canvas.create_line(0, y, w, y, fill=line_col, tags="grid", state='disabled')
        else:
            self._draw_dot_grid(w, h, sp, dot_col)
        self.canvas.tag_lower("grid")
        self.canvas.tag_raise("grid", "page")

    def _draw_dot_grid(self, width, height, spacing, color):
        """Repeat a shared transparent bitmap strip along the grid rows."""
        zoom = self.canvas.zoom
        radius = max(0.5, zoom)
        top = round(-radius)
        thickness = max(1, round(2 * radius))
        # Bound bitmap widths for large or zoomed sheets.
        columns = max(1, int(2048 / (spacing * zoom)))
        for first in range(0, width, columns * spacing):
            centers = [round(x * zoom) for x in
                       range(first, min(width, first + columns * spacing), spacing)]
            left = centers[0] + top
            bitmap_width = centers[-1] + top + thickness - left
            stride = (bitmap_width + 7) // 8
            bits = bytearray(stride * thickness)
            for row in range(thickness):
                dy = row + 0.5 - thickness / 2
                for col in range(thickness):
                    dx = col + 0.5 - thickness / 2
                    if dx * dx + dy * dy <= radius * radius:
                        for center in centers:
                            x = center - centers[0] + col
                            bits[row * stride + x // 8] |= 1 << (x % 8)
            pixels = ",".join(f"0x{value:02x}" for value in bits)
            bitmap = tk.BitmapImage(
                master=self.canvas, foreground=color, data=(
                    f"#define grid_width {bitmap_width}\n#define grid_height {thickness}\n"
                    f"static unsigned char grid_bits[] = {{ {pixels} }};"))
            for y in range(0, height, spacing):
                self.canvas.place_photo(left, round(y * zoom) + top, bitmap,
                                        tags="grid", state="disabled")

    def snap_point(self, x, y):
        if not self.snap_to_grid:
            return x, y
        sp = self.grid_spacing
        return round(x / sp) * sp, round(y / sp) * sp

    def on_canvas_resize(self, event):
        """Resize the pasteboard margin without redrawing the page or grid."""
        new_size = (event.width, event.height)
        if new_size != self.last_canvas_size:
            self.last_canvas_size = new_size
            self.update_scrollregion()

    # ------------------------------------------------------------------
    # Sheet size (page dimensions)
    # ------------------------------------------------------------------

    def update_scrollregion(self):
        """Sync the canvas scroll region to the active sheet's page size."""
        sheet = self.canvas_manager.sheets[self.canvas_manager.active_sheet]
        w = sheet.get('width', 1700)
        h = sheet.get('height', 1100)
        z = getattr(self.canvas, 'zoom', 1.0)
        # Leave room on both axes even when the whole sheet fits.
        mx = max(60, self.canvas.winfo_width())
        my = max(60, self.canvas.winfo_height())
        self.canvas.config(scrollregion=(-mx, -my, w * z + mx, h * z + my))

    # ------------------------------------------------------------------
    # Zoom (view-only; all shape data stays in world coordinates)
    # ------------------------------------------------------------------

    MIN_ZOOM = 0.2
    MAX_ZOOM = 5.0

    def zoom_repaint(self):
        """Repaint the live sheet at the current zoom. Pure view refresh:
        does not touch shape data, connections, or routing."""
        self._finish_wheel()
        cm = self.canvas_manager
        cm._clear_canvas_items()
        self._clear_ortho_preview()
        self._resizing_image = None
        self._image_resize_outline = None
        self.update_scrollregion()
        self.draw_page_boundary()
        self.draw_grid()
        # The grid can be reused across a repaint with unchanged scale.
        self.canvas.tag_raise("grid", "page")
        cm.draw_shapes()
        cm.draw_title_block()
        self._reapply_selection_highlight()

    def _reapply_selection_highlight(self):
        """Redraw the current selection's dashed box + handles after a
        repaint, without a hit-test, so it survives a zoom at any position."""
        cm = self.canvas_manager
        shape = cm.selected_shape
        if shape and shape in cm.shapes:
            cm.highlight_net_group(shape)
            item = shape.canvas_id
            if shape.shape_type == "text":
                b = self.canvas.bbox(item)
                if b:
                    self.canvas.create_rectangle(
                        b[0] - 5, b[1] - 5, b[2] + 5, b[3] + 5,
                        outline="blue", dash=(5, 5), width=2, tags="highlight")
            else:
                coords = (shape.get_bounds() if shape.shape_type == "image"
                          else self.canvas.coords(item))
                if len(coords) >= 4:
                    self.canvas.create_rectangle(
                        min(coords[0::2]) - 5, min(coords[1::2]) - 5,
                        max(coords[0::2]) + 5, max(coords[1::2]) + 5,
                        outline="blue", dash=(5, 5), width=2, tags="highlight")
            if shape.shape_type in ("ortho_line", "ortho_arrow"):
                self.draw_ortho_handles(shape)
            elif shape.shape_type in ("line", "arrow", "block_arrow"):
                self.draw_endpoint_handles(shape)
            elif shape.shape_type in ["image", "rectangle", "square", "circle", "ellipse",
                                      "triangle", "mux", "register", "adder"]:
                self.draw_resize_handles(shape)
        elif cm.selected_shapes:
            cm.draw_group_highlight()

    def _scrollregion(self):
        try:
            return [float(v) for v in self.canvas.cget("scrollregion").split()]
        except (ValueError, AttributeError):
            return None

    def _move_view_origin(self, x, y):
        region = self._scrollregion()
        if region:
            x1, y1, x2, y2 = region
            inset = self._canvas_inset
            self.canvas.xview_moveto((x + inset - x1) / (x2 - x1))
            self.canvas.yview_moveto((y + inset - y1) / (y2 - y1))

    def _scroll_notice(self, scrollbar, *args):
        scrollbar.set(*args)
        if not self._wheel_active and self._raster_scroll is None:
            self._raster_scroll = self.canvas.after_idle(self._refresh_scrolled_images)

    def _refresh_scrolled_images(self):
        self._raster_scroll = None
        if not self._wheel_active:
            self.viewport_images.refresh(interactive=self._pan_button is not None)

    def _scroll_view(self, command, *args):
        self._finish_wheel()
        command(*args)

    def set_zoom(self, z, focus=None, *, origin=None, interactive=False):
        """Set the view zoom (clamped) and repaint. focus=(wx, wy, vx, vy)
        keeps world point (wx, wy) under viewport pixel (vx, vy) — used for
        zoom-to-cursor and zoom-about-center."""
        if not interactive:
            self._finish_wheel()
        z = max(self.MIN_ZOOM, min(self.MAX_ZOOM, z))
        changed = abs(z - self.canvas.zoom) >= 1e-9
        if not changed and origin is None:
            return
        if changed:
            self.canvas.rescale(z, interactive=interactive)
            self.update_scrollregion()
        if focus:
            wx, wy, vx, vy = focus
            origin = (wx * z - vx, wy * z - vy)
        if origin is not None:
            self._move_view_origin(*origin)
        if not interactive or not self._zoom_grid_hidden:
            self.draw_grid()
        if self._wire_preview is not None:
            self._wire_preview.draw()
        self.viewport_images.refresh(interactive)
        self.status_bar.config(text=f"Zoom: {int(round(z * 100))}%")

    def _confine_zoom_origin(self, x, y, zoom):
        """Apply the canvas scroll limits to each coalesced cursor transform."""
        width, height = self.last_canvas_size
        sheet = self.canvas_manager.sheets[self.canvas_manager.active_sheet]
        mx, my = max(60, width), max(60, height)
        inset = self._canvas_inset
        return (max(-mx - inset, min(x, sheet["width"] * zoom + mx - width + inset)),
                max(-my - inset, min(y, sheet["height"] * zoom + my - height + inset)))

    def zoom_at_cursor(self, event, factor):
        if self._pan_button is not None:
            return "break"
        if self._wheel_target is None:
            self.viewport_images.interrupt()
            z = self.canvas.zoom
            x = self.canvas.canvasx(0) * z
            y = self.canvas.canvasy(0) * z
            if self._wheel_origin is not None:
                ideal_x, ideal_y = self._wheel_origin
                if abs(x - ideal_x) <= 1 and abs(y - ideal_y) <= 1:
                    x, y = ideal_x, ideal_y
        else:
            z, x, y, _ = self._wheel_target
        target = max(self.MIN_ZOOM, min(self.MAX_ZOOM, z * factor))
        ratio = target / z
        x = (x + event.x) * ratio - event.x
        y = (y + event.y) * ratio - event.y
        x, y = self._confine_zoom_origin(x, y, target)
        self._wheel_target = (target, x, y, event)
        if self._wheel_frame is None:
            self._wheel_frame = self.canvas.after(8, self._apply_wheel)
        if self._wheel_debounce is not None:
            self.canvas.after_cancel(self._wheel_debounce)
        self._wheel_debounce = self.canvas.after(125, self._finish_wheel)
        return "break"

    def _apply_wheel(self):
        self._wheel_frame = None
        target, self._wheel_target = self._wheel_target, None
        if target is None:
            return
        z, x, y, event = target
        old_zoom = self.canvas.zoom
        if abs(z - old_zoom) < 1e-9 and (
                abs(x - self.canvas.canvasx(0) * old_zoom) < .5
                and abs(y - self.canvas.canvasy(0) * old_zoom) < .5):
            return
        if not self._wheel_active:
            self._wheel_active = True
            if not self._left_drawing or self.ortho_in_progress:
                self._wire_preview = WirePreview.build(self)
            if self._wire_preview is not None or len(self.canvas_manager.shapes) >= 100 or z >= 2:
                self._zoom_grid_hidden = True
                self.canvas.itemconfigure("grid", state="hidden")
        self.set_zoom(z, origin=(x, y), interactive=True)
        self._wheel_origin = (x, y)
        self.on_mouse_move(event)

    def _finish_wheel(self):
        pending = self._wheel_debounce is not None
        if self._wheel_debounce is not None:
            self.canvas.after_cancel(self._wheel_debounce)
            self._wheel_debounce = None
        if self._wheel_frame is not None:
            self.canvas.after_cancel(self._wheel_frame)
            self._apply_wheel()
        if not self._wheel_active:
            if pending:
                self.viewport_images.refresh()
            return
        self._wheel_active = False
        self._wheel_origin = None
        if self._wire_preview is not None:
            self._wire_preview.close()
            self._wire_preview = None
        self.canvas.apply_zoom_styles()
        self.canvas.prune_zoom_styles()
        if self._zoom_grid_hidden:
            self._zoom_grid_hidden = False
            self.draw_grid()
            self.canvas.itemconfigure("grid", state="disabled")
        self.viewport_images.refresh()

    def _zoom_center(self, factor):
        self._finish_wheel()
        vx = self.canvas.winfo_width() / 2
        vy = self.canvas.winfo_height() / 2
        wx = self.canvas.canvasx(vx)
        wy = self.canvas.canvasy(vy)
        self.set_zoom(self.canvas.zoom * factor, focus=(wx, wy, vx, vy))

    def zoom_in(self):
        self._zoom_center(1.25)

    def zoom_out(self):
        self._zoom_center(1 / 1.25)

    def zoom_reset(self):
        self._zoom_center(1.0 / self.canvas.zoom if self.canvas.zoom else 1.0)

    def zoom_fit(self):
        self._finish_wheel()
        sheet = self.canvas_manager.sheets[self.canvas_manager.active_sheet]
        w = sheet.get('width', 1700)
        h = sheet.get('height', 1100)
        vw = self.canvas.winfo_width()
        vh = self.canvas.winfo_height()
        if vw < 5 or vh < 5 or w <= 0 or h <= 0:
            return
        pad = 40
        z = max(self.MIN_ZOOM, min(self.MAX_ZOOM,
                                   min((vw - pad) / w, (vh - pad) / h)))
        self.set_zoom(z)
        self._move_view_origin((w * z - vw) / 2, (h * z - vh) / 2)
        self.status_bar.config(text=f"Zoom: {int(round(z * 100))}% (fit)")

    def _on_mouse_wheel(self, event):
        if event.delta:
            steps = event.delta / self._wheel_delta_unit if self._wheel_delta_unit else (
                1 if event.delta > 0 else -1)
            return self.zoom_at_cursor(event, 1.1 ** steps)
        return "break"

    def draw_page_boundary(self):
        """Draw the page rectangle (white) on a gray 'pasteboard' background."""
        self.canvas.delete("page")
        sheet = self.canvas_manager.sheets[self.canvas_manager.active_sheet]
        w = sheet.get('width', 1700)
        h = sheet.get('height', 1100)
        if self.theme == "dark":
            self.canvas.config(bg="#2b2b2b")
            self.canvas.create_rectangle(0, 0, w, h, fill="#1e1e1e",
                                         outline="#555555", width=1, tags="page")
        else:
            self.canvas.config(bg="#B8B8B8")
            self.canvas.create_rectangle(0, 0, w, h, fill="white",
                                         outline="#888888", width=1, tags="page")
        self.canvas.tag_lower("page")

    def _sync_sheet_size_check(self):
        """Mark the Sheet Size menu radio matching the active sheet's
        dimensions. First preset whose w/h match wins (some presets share
        dimensions); "Custom" when nothing matches."""
        if not hasattr(self, 'sheet_size_var'):
            return
        cm = self.canvas_manager
        sheet = cm.sheets[cm.active_sheet]
        w, h = sheet.get('width'), sheet.get('height')
        match = "__custom__"
        for label, pw, ph in SHEET_SIZE_PRESETS:
            if pw == w and ph == h:
                match = label
                break
        self.sheet_size_var.set(match)

    def ui_set_sheet_size(self, width, height):
        i = self.canvas_manager.active_sheet
        self.canvas_manager.set_sheet_size(i, width, height)
        self._sync_sheet_size_check()
        self.status_bar.config(text=f"Sheet size set to {width} x {height}")

    def ui_custom_sheet_size(self):
        sheet = self.canvas_manager.sheets[self.canvas_manager.active_sheet]
        dialog = SheetSizeDialog(self.root, "Custom Sheet Size",
                                 sheet.get('width', 1700), sheet.get('height', 1100))
        if dialog.result:
            w, h = dialog.result
            self.ui_set_sheet_size(w, h)

    # ------------------------------------------------------------------
    # Sheet tabs (drawing package)
    # ------------------------------------------------------------------

    def refresh_sheet_tabs(self):
        if not hasattr(self, 'sheet_bar'):
            return
        for w in self.sheet_bar.winfo_children():
            w.destroy()
        cm = self.canvas_manager
        for i, s in enumerate(cm.sheets):
            active = (i == cm.active_sheet)
            b = tk.Button(self.sheet_bar, text=s['name'],
                          relief=(tk.SUNKEN if active else tk.RAISED),
                          bg=("#cfe3ff" if active else "#f0f0f0"),
                          font=("Arial", 9, "bold" if active else "normal"),
                          command=lambda idx=i: self.ui_switch_sheet(idx))
            b.pack(side=tk.LEFT, padx=1, pady=2)
            b.bind("<Double-Button-1>", lambda e, idx=i: self.ui_rename_sheet(idx))
        ttk.Button(self.sheet_bar, text="＋ Add", width=6,
                   command=self.ui_add_sheet).pack(side=tk.LEFT, padx=(8, 1))
        ttk.Button(self.sheet_bar, text="Rename", width=7,
                   command=lambda: self.ui_rename_sheet(cm.active_sheet)).pack(side=tk.LEFT, padx=1)
        ttk.Button(self.sheet_bar, text="Delete", width=7,
                   command=lambda: self.ui_delete_sheet(cm.active_sheet)).pack(side=tk.LEFT, padx=1)
        ttk.Button(self.sheet_bar, text="Duplicate", width=9,
                   command=self.ui_duplicate_sheet).pack(side=tk.LEFT, padx=1)
        ttk.Button(self.sheet_bar, text="◀ Move", width=7,
                   command=lambda: self.ui_move_sheet(-1)).pack(side=tk.LEFT, padx=(8, 1))
        ttk.Button(self.sheet_bar, text="Move ▶", width=7,
                   command=lambda: self.ui_move_sheet(1)).pack(side=tk.LEFT, padx=1)
        ttk.Button(self.sheet_bar, text="Title…", width=7,
                   command=self.ui_edit_package_title).pack(side=tk.RIGHT, padx=1)
        self._sync_sheet_size_check()

    def ui_switch_sheet(self, i):
        self._reset_interaction_state()
        self.canvas_manager.switch_sheet(i)
        self.status_bar.config(
            text=f"Switched to {self.canvas_manager.sheets[i]['name']}")

    def ui_add_sheet(self):
        self.canvas_manager.add_sheet()
        self.status_bar.config(text="Added sheet")

    def ui_duplicate_sheet(self):
        self._reset_interaction_state()
        cm = self.canvas_manager
        if cm.duplicate_sheet(cm.active_sheet):
            self.refresh_sheet_tabs()
            self.draw_page_boundary()
            self.draw_grid()
            self.update_scrollregion()
            self.status_bar.config(
                text=f"Duplicated sheet — now editing '{cm.sheets[cm.active_sheet]['name']}'")

    def ui_move_sheet(self, delta):
        cm = self.canvas_manager
        i = cm.active_sheet
        j = i + delta
        if not (0 <= j < len(cm.sheets)):
            return
        self._reset_interaction_state()
        if cm.move_sheet(i, j):
            self.status_bar.config(
                text=f"Moved '{cm.sheets[j]['name']}' to position {j + 1} of {len(cm.sheets)}")

    def ui_rename_sheet(self, i):
        cur = self.canvas_manager.sheets[i]['name']
        name = simpledialog.askstring("Rename Sheet", "Sheet name:",
                                      initialvalue=cur, parent=self.root)
        if name and name.strip():
            self.canvas_manager.rename_sheet(i, name.strip())

    def ui_delete_sheet(self, i):
        if len(self.canvas_manager.sheets) <= 1:
            messagebox.showinfo("Cannot Delete",
                                "A package must have at least one sheet.")
            return
        name = self.canvas_manager.sheets[i]['name']
        if messagebox.askyesno("Delete Sheet",
                               f"Delete '{name}' and all of its contents?"):
            self.canvas_manager.delete_sheet(i)
            self.status_bar.config(text=f"Deleted {name}")

    def ui_edit_package_title(self):
        cur = self.canvas_manager.package_title
        name = simpledialog.askstring("Package Title", "Drawing package title:",
                                      initialvalue=cur, parent=self.root)
        if name is not None:
            self.canvas_manager.package_title = name.strip() or "Untitled"
            self.canvas_manager.draw_title_block()
            self.file_manager.mark_modified()

    def validate_schematic(self):
        report = self.canvas_manager.build_netlist()
        marked = self.canvas_manager.mark_unconnected_pins()
        nets = report['nets']
        unc = report['unconnected']
        dang = report['dangling']
        lines = [f"Nets found: {len(nets)}",
                 f"Unconnected pins: {len(unc)}  ({marked} ringed on this sheet)",
                 f"Dangling nets (single pin): {len(dang)}"]
        if unc:
            lines.append("")
            lines.append("Unconnected:")
            for (sheet, block, pin) in unc[:12]:
                lines.append(f"   {sheet} / {block} . {pin}")
            if len(unc) > 12:
                lines.append(f"   ... and {len(unc) - 12} more")
        self.status_bar.config(
            text=f"DRC: {len(nets)} nets, {len(unc)} unconnected pins")
        messagebox.showinfo("Schematic Validation", "\n".join(lines))

    # ------------------------------------------------------------------
    # Text
    # ------------------------------------------------------------------

    def create_text_at_position(self, x, y):
        dialog = TextInputDialog(self.root, "Add Text", x, y)
        if dialog.result:
            shape = Shape(x1=x, y1=y, x2=x, y2=y,
                          color=self.current_color, width=self.line_width,
                          shape_type="text", text=dialog.result['text'],
                          font_family=dialog.result['font_family'],
                          font_size=dialog.result['font_size'],
                          font_bold=dialog.result['font_bold'],
                          font_italic=dialog.result['font_italic'],
                          text_align=dialog.result['text_align'])
            self.canvas_manager.add_shape(shape)
            self.status_bar.config(text="Text added")

    def edit_text_shape(self, shape):
        dialog = TextInputDialog(self.root, "Edit Text", shape.x1, shape.y1,
                                 initial_text=shape.text, initial_font=shape.font_family,
                                 initial_size=shape.font_size, initial_bold=shape.font_bold,
                                 initial_italic=shape.font_italic,
                                 initial_align=getattr(shape, 'text_align', 'left'))
        if dialog.result:
            shape.text = dialog.result['text']
            shape.font_family = dialog.result['font_family']
            shape.font_size = dialog.result['font_size']
            shape.font_bold = dialog.result['font_bold']
            shape.font_italic = dialog.result['font_italic']
            shape.text_align = dialog.result['text_align']
            shape.color = self.current_color
            self.canvas_manager.redraw_shape(shape)
            self.canvas_manager.record_state()
            self.status_bar.config(text="Text updated")

    def add_label_to_selected(self):
        if not self.canvas_manager.selected_shape:
            messagebox.showinfo("No Selection", "Please select a shape first to add a label.")
            return
        shape = self.canvas_manager.selected_shape
        if shape.shape_type == "text":
            messagebox.showinfo("Cannot Label Text", "Text shapes cannot have labels.")
            return
        dialog = LabelInputDialog(self.root, "Add Label to Shape",
                                  initial_text=shape.label or "",
                                  initial_font=getattr(shape, 'label_font', 'Arial'),
                                  initial_size=getattr(shape, 'label_size', 10),
                                  initial_color=getattr(shape, 'label_color', 'black'),
                                  initial_bold=getattr(shape, 'label_bold', False),
                                  initial_italic=getattr(shape, 'label_italic', False),
                                  initial_align=getattr(shape, 'label_align', 'center'))
        if dialog.result is not None:
            if dialog.result['text'] == "":
                if shape.label_canvas_id:
                    self.canvas.delete(shape.label_canvas_id)
                    shape.label_canvas_id = None
                shape.label = None
            else:
                shape.label = dialog.result['text']
                shape.label_font = dialog.result['font']
                shape.label_size = dialog.result['size']
                shape.label_color = dialog.result['color']
                shape.label_bold = dialog.result['bold']
                shape.label_italic = dialog.result['italic']
                shape.label_align = dialog.result['align']
                if shape.label_offset_x == 0 and shape.label_offset_y == 0:
                    # Lines: place label above; all other shapes: place below
                    shape.label_offset_y = -20 if shape.shape_type in LINE_TYPES else 20
            self.canvas_manager.redraw_shape(shape)
            self.canvas_manager.record_state()
            self.status_bar.config(text="Label updated")

    def edit_ports_of_selected(self, shape=None):
        shape = shape or self.canvas_manager.selected_shape
        if not shape:
            messagebox.showinfo("No Selection", "Please select a shape first to edit its pins.")
            return
        if shape.shape_type in LINE_TYPES or shape.shape_type == "text":
            messagebox.showinfo("Cannot Add Pins",
                                "Pins can only be added to block shapes "
                                "(rectangle, square, circle, ellipse, triangle).")
            return
        image_pins = shape.shape_type == "image"
        dialog = PortEditorDialog(self.root, "Edit Pins", shape.ports, image_pins=image_pins)
        if dialog.result is not None:
            if image_pins:
                if dialog.result == shape.ports and all(
                        dialog.pin_names.get(p["name"]) == p["name"] for p in shape.ports):
                    return
                self.canvas_manager.record_state()
                for wire in self.canvas_manager.shapes:
                    for conn in wire.connections[:]:
                        if conn.get("target_id") == shape.shape_id:
                            new_name = dialog.pin_names.get(conn.get("port_name"))
                            if new_name is None:
                                wire.connections.remove(conn)
                                self.canvas_manager.redraw_shape(wire)
                            else:
                                conn["port_name"] = new_name
            shape.ports = dialog.result
            # Drop stale port bindings whose pin no longer exists.
            names = {p['name'] for p in shape.ports}
            for s in self.canvas_manager.shapes:
                for c in s.connections:
                    if (c.get('target_id') == shape.shape_id
                            and c.get('port_name') and c['port_name'] not in names):
                        c.pop('port_name', None)
            self.canvas_manager.redraw_shape(shape)
            self.canvas_manager.update_connected_lines(shape)
            if not image_pins:
                self.canvas_manager.record_state()
            self.status_bar.config(text=f"Pins updated ({len(shape.ports)} pin(s))")

    def special_pins_of_selected(self):
        if not self.canvas_manager.selected_shape:
            messagebox.showinfo("No Selection",
                                "Please select a shape first to add special pins.")
            return
        shape = self.canvas_manager.selected_shape
        specs = STANDARD_PINS.get(shape.shape_type)
        if not specs:
            messagebox.showinfo("No Special Pins",
                                f"No special pins are defined for a '{shape.shape_type}'.")
            return
        existing = {p['name'] for p in shape.ports}
        dialog = SpecialPinsDialog(self.root, "Special Pins", specs, existing)
        if dialog.result is None:
            return
        spec_by_name = {s['name']: s for s in specs}
        # Keep all current pins except standard pins the user unchecked.
        new_ports = [p for p in shape.ports
                     if not (p['name'] in dialog.result and not dialog.result[p['name']])]
        have = {p['name'] for p in new_ports}
        # Add checked standard pins that aren't already present.
        for name, checked in dialog.result.items():
            if checked and name not in have:
                new_ports.append(dict(spec_by_name[name]))
        removed = existing - {p['name'] for p in new_ports}
        shape.ports = new_ports
        # Drop stale port bindings whose pin no longer exists.
        if removed:
            for s in self.canvas_manager.shapes:
                for c in s.connections:
                    if (c.get('target_id') == shape.shape_id
                            and c.get('port_name') in removed):
                        c.pop('port_name', None)
        self.canvas_manager.redraw_shape(shape)
        self.canvas_manager.update_connected_lines(shape)
        self.canvas_manager.record_state()
        self.status_bar.config(text=f"Special pins updated ({len(shape.ports)} pin(s))")

    def set_wire_arrows(self, mode):
        """Set arrowhead placement on the selected wire: 'none', 'one', 'both'."""
        shape = self.canvas_manager.selected_shape
        if not shape or shape.shape_type not in LINE_TYPES:
            messagebox.showinfo("Select a Wire",
                                "Select a wire (line/arrow) first to set arrowheads.")
            return
        shape.arrow_ends = mode
        self.canvas_manager.redraw_shape(shape)
        self.canvas_manager.record_state()
        word = {'none': 'no arrowheads',
                'one': 'one arrowhead',
                'both': 'two arrowheads'}[mode]
        self.status_bar.config(text=f"Wire set to {word}")

    def cycle_wire_arrows(self):
        """Cycle the selected wire's arrowheads: none -> one -> both -> none."""
        shape = self.canvas_manager.selected_shape
        if not shape or shape.shape_type not in LINE_TYPES:
            messagebox.showinfo("Select a Wire",
                                "Select a wire (line/arrow) first to set arrowheads.")
            return
        cur = getattr(shape, 'arrow_ends', None)
        if cur is None:  # fall back to the shape-type default
            cur = 'one' if shape.shape_type in ("arrow", "ortho_arrow") else 'none'
        nxt = {'none': 'one', 'one': 'both', 'both': 'none'}[cur]
        self.set_wire_arrows(nxt)

    def toggle_bus_of_selected(self):
        shape = self.canvas_manager.selected_shape
        if not shape or shape.shape_type not in LINE_TYPES:
            messagebox.showinfo("Select a Wire",
                                "Select a wire (line/arrow) first to toggle bus styling.")
            return
        shape.bus = not getattr(shape, "bus", False)
        self.canvas_manager.redraw_shape(shape)
        self.canvas_manager.redraw_junctions()
        self.canvas_manager.record_state()
        self.status_bar.config(text="Bus ON" if shape.bus else "Bus OFF")

    def edit_slice_label_of_selected(self):
        shape = self.canvas_manager.selected_shape
        if not shape or shape.shape_type not in LINE_TYPES:
            messagebox.showinfo("Select a Wire",
                                "Select a wire first to add a bit-slice label.")
            return
        current = getattr(shape, "slice_label", None) or ""
        val = simpledialog.askstring("Bit-Slice Label",
                                     "Bit range (e.g. [7:0]); leave blank to remove:",
                                     initialvalue=current, parent=self.root)
        if val is None:
            return
        shape.slice_label = val.strip() or None
        self.canvas_manager.redraw_shape(shape)
        self.canvas_manager.record_state()
        self.status_bar.config(
            text=f"Slice label: {shape.slice_label}" if shape.slice_label
            else "Slice label removed")

    def ui_set_slice_label_distance(self):
        val = simpledialog.askfloat(
            "Bit-Slice Label Distance",
            "Default distance (px) bit-slice labels sit from their tap point:\n"
            "(only affects labels that haven't been manually dragged)",
            initialvalue=self.default_slice_label_distance,
            minvalue=0, maxvalue=200, parent=self.root)
        if val is None:
            return
        self.default_slice_label_distance = val
        for s in self.canvas_manager.shapes:
            if getattr(s, 'slice_label', None) and s.slice_label_dx is None:
                self.canvas_manager.redraw_shape(s)
        self.status_bar.config(text=f"Default bit-slice label distance: {val}px")

    def rename_connector_of_selected(self):
        shape = self.canvas_manager.selected_shape
        if not shape or shape.shape_type not in ("connector", "connector_on"):
            self.status_bar.config(
                text="Select an on-page or off-page connector first to rename it.")
            return
        self.rename_connector(shape)

    def rename_connector(self, shape):
        """Prompt for a new connector name. Same name = same node
        (across sheets for off-page, on this sheet for on-page)."""
        on_page = shape.shape_type == "connector_on"
        title = "On-Page Connector" if on_page else "Off-Page Connector"
        prompt = ("Connector name (same name = same node on THIS sheet):"
                  if on_page else
                  "Connector name (same name = same node, including across sheets):")
        current = getattr(shape, "conn_name", None) or ""
        name = simpledialog.askstring(title, prompt, initialvalue=current,
                                      parent=self.root)
        if name is None:
            return
        name = name.strip()
        if not name:
            self.status_bar.config(text="Connector name cannot be blank — unchanged.")
            return
        shape.conn_name = name
        self.canvas_manager.redraw_shape(shape)
        self.canvas_manager.record_state()
        self.file_manager.mark_modified()
        kind = "on-page" if on_page else "off-page"
        self.status_bar.config(text=f"Renamed {kind} connector to '{name}'")

    def edit_net_label_of_selected(self):
        shape = self.canvas_manager.selected_shape
        if not shape or shape.shape_type not in LINE_TYPES:
            messagebox.showinfo("Select a Wire",
                                "Select a wire first to set its net label.")
            return
        current = getattr(shape, "net_name", None) or ""
        val = simpledialog.askstring("Net Label",
                                     "Net name (same name = same net); "
                                     "blank to remove:",
                                     initialvalue=current, parent=self.root)
        if val is None:
            return
        shape.net_name = val.strip() or None
        self.canvas_manager.redraw_shape(shape)
        self.canvas_manager.highlight_net_group(shape)
        self.canvas_manager.record_state()
        self.status_bar.config(
            text=f"Net: {shape.net_name}" if shape.net_name else "Net label removed")

    def ui_set_net_label_distance(self):
        val = simpledialog.askfloat(
            "Net Label Distance",
            "Default distance (px) net labels sit from their wire:\n"
            "(only affects labels that haven't been manually dragged)",
            initialvalue=self.default_net_label_distance,
            minvalue=0, maxvalue=200, parent=self.root)
        if val is None:
            return
        self.default_net_label_distance = val
        for s in self.canvas_manager.shapes:
            if getattr(s, 'net_name', None) and s.net_label_dx is None:
                self.canvas_manager.redraw_shape(s)
        self.canvas_manager.redraw_junctions()
        self.status_bar.config(text=f"Default net label distance: {val}px")

    def rotate_connector_of_selected(self):
        shape = self.canvas_manager.selected_shape
        if not shape or shape.shape_type not in ("connector", "connector_on") or not shape.ports:
            messagebox.showinfo("Select a Connector",
                                "Select an off-page connector first to rotate "
                                "its attach side.")
            return
        order = ['L', 'T', 'R', 'B']
        cur = shape.ports[0].get('side', 'L')
        shape.ports[0]['side'] = order[(order.index(cur) + 1) % 4] if cur in order else 'L'
        self.canvas_manager.redraw_shape(shape)
        self.canvas_manager.update_connected_lines(shape)
        self.canvas_manager.record_state()
        self.status_bar.config(
            text=f"Connector attach side: {shape.ports[0]['side']}")

    def _rotate_block_arrow(self, shape, deg):
        """Rotate a block arrow by `deg` degrees about its midpoint."""
        import math
        cx = (shape.x1 + shape.x2) / 2.0
        cy = (shape.y1 + shape.y2) / 2.0
        a = math.radians(deg)
        ca, sa = math.cos(a), math.sin(a)

        def rot(px, py):
            dx, dy = px - cx, py - cy
            return (cx + dx * ca - dy * sa, cy + dx * sa + dy * ca)

        shape.x1, shape.y1 = rot(shape.x1, shape.y1)
        shape.x2, shape.y2 = rot(shape.x2, shape.y2)
        self.canvas_manager.redraw_shape(shape)
        self.canvas.delete("endpoint_handle")
        self.draw_endpoint_handles(shape)
        self.canvas_manager.record_state()
        self.status_bar.config(text=f"Rotated block arrow {deg:+.0f}°")

    def rotate_block_arrow_prompt(self):
        shape = self.canvas_manager.selected_shape
        if not shape or shape.shape_type != "block_arrow":
            messagebox.showinfo("Select a Block Arrow",
                                "Select a block arrow first to rotate it.")
            return
        deg = simpledialog.askfloat(
            "Rotate Block Arrow",
            "Rotation angle in degrees (+ = clockwise):",
            initialvalue=15.0, parent=self.root)
        if deg is None:
            return
        self._rotate_block_arrow(shape, deg)

    def set_corner_radius(self):
        """Set the rectangle/square corner radius: the default for new
        rectangles/squares, and the selected one if it is a rect/square.
        0 = square corners."""
        cur = int(self.corner_radius or 0)
        val = simpledialog.askinteger(
            "Rounded Corners", "Corner radius in pixels (0 = square):",
            initialvalue=cur, minvalue=0, maxvalue=300, parent=self.root)
        if val is None:
            return
        self.corner_radius = val
        shape = self.canvas_manager.selected_shape
        if shape and shape.shape_type in ("rectangle", "square"):
            shape.corner_radius = val
            self.canvas_manager.redraw_shape(shape)
            self.canvas.delete("resize_handle")
            self.draw_resize_handles(shape)
            self.canvas_manager.record_state()
        self.status_bar.config(
            text=("Square corners" if val == 0 else f"Corner radius: {val}px"))

    def set_block_thickness(self):
        """Set the block-arrow body thickness: the default for new block
        arrows, and the selected block arrow if one is picked."""
        cur = int(self.block_thickness or 16)
        val = simpledialog.askinteger(
            "Block Arrow Thickness", "Body thickness in pixels (4–200):",
            initialvalue=cur, minvalue=4, maxvalue=200, parent=self.root)
        if not val:
            return
        self.block_thickness = val
        shape = self.canvas_manager.selected_shape
        if shape and shape.shape_type == "block_arrow":
            shape.block_thickness = val
            self.canvas_manager.redraw_shape(shape)
            self.canvas.delete("endpoint_handle")
            self.draw_endpoint_handles(shape)
            self.canvas_manager.record_state()
        self.status_bar.config(text=f"Block arrow thickness: {val}px")

    def auto_route_selected(self):
        shape = self.canvas_manager.selected_shape
        if not shape or shape.shape_type not in ("ortho_line", "ortho_arrow"):
            messagebox.showinfo("Select an Ortho Wire",
                                "Select an orthogonal wire to clear manual "
                                "routing and re-enable auto-routing.")
            return
        shape.manual_route = False
        shape.user_routed = False
        shape.waypoints = []
        self.canvas_manager.update_connected_lines(shape)
        self.canvas_manager.redraw_shape(shape)
        self.canvas_manager.record_state()
        self.status_bar.config(text="Wire re-routed automatically")
