"""View-only raster work for navigation. Tk objects stay on the GUI thread."""

from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from math import ceil, floor
from time import perf_counter
import tkinter as tk


class PixelCache:
    """LRU bounded by approximate RGBA storage, including duplicate-size assets."""

    def __init__(self, budget, bytes_per_pixel=4):
        self.budget = budget
        self.bytes_per_pixel = bytes_per_pixel
        self.entries = OrderedDict()
        self.bytes = 0

    def get(self, key):
        entry = self.entries.get(key)
        if entry is not None:
            self.entries.move_to_end(key)
            return entry[0]
        return None

    def put(self, key, image, size):
        old = self.entries.pop(key, None)
        if old is not None:
            self.bytes -= old[1]
        cost = size[0] * size[1] * self.bytes_per_pixel
        if cost <= self.budget:
            while self.bytes + cost > self.budget:
                _, (_, discarded) = self.entries.popitem(last=False)
                self.bytes -= discarded
            self.entries[key] = (image, cost)
            self.bytes += cost


def pixel_size(bounds, zoom):
    x1, y1, x2, y2 = bounds
    return max(1, round((x2 - x1) * zoom)), max(1, round((y2 - y1) * zoom))


class ViewportImages:
    """Show visible image blocks and progressively prepare their current zoom."""

    def __init__(self, app):
        self.app = app
        self.canvas = app.canvas
        self.sources = PixelCache(8 * 1024 * 1024)
        self.photos = PixelCache(32 * 1024 * 1024)
        self.preview_photos = PixelCache(16 * 1024 * 1024)
        self.displayed = {}
        self.outlines = {}
        self.outline_targets = {}
        self.wanted = {}
        self.executor = None
        self.future = None
        self.running_key = None
        self.upload = None
        self.delivery = None
        self.timer = None
        self.canvas.bind("<Destroy>", self.close, add="+")

    def close(self, event):
        if event.widget is self.canvas:
            if self.timer is not None:
                self.canvas.after_cancel(self.timer)
                self.timer = None
            if self.executor is not None:
                self.executor.shutdown(wait=False)
            self.wanted.clear()

    def remember(self, shape, raster):
        """Seed previews from an image already rendered by the editing path."""
        if self.sources.get(shape.image_data) is None:
            from PIL import Image

            thumb = raster.copy() if max(raster.size) <= 384 else raster.resize(
                tuple(max(1, round(n * 384 / max(raster.size))) for n in raster.size),
                Image.Resampling.BILINEAR)
            self.sources.put(shape.image_data, thumb, thumb.size)
        key = (shape.image_data, raster.size)
        self.displayed[shape.canvas_id] = (key, True)
        self.photos.put(key, self.canvas._raster_refs[shape.canvas_id], raster.size)
        self._remove_outline(shape.canvas_id)

    def restore_cached(self, shape):
        """Reattach an exact-scale image when repainting or reloading a sheet."""
        bounds = shape.get_bounds()
        key = (shape.image_data, pixel_size(bounds, self.canvas.zoom))
        photo = self.photos.get(key)
        if photo is None:
            return False
        zoom = self.canvas.zoom
        shape.canvas_id = self.canvas.place_photo(bounds[0] * zoom, bounds[1] * zoom,
                                                 photo, tags="shape")
        self.displayed[shape.canvas_id] = (key, True)
        return True

    def hit_target(self, item):
        return self.outline_targets.get(item, item)

    def move_outline(self, shape, dx, dy):
        outline = self.outlines.get(shape.canvas_id)
        if outline is not None:
            self.canvas.move(outline, dx, dy)

    def begin_resize(self, shape):
        item = shape.canvas_id
        self._remove_outline(item)
        self.displayed.pop(item, None)
        for key, shapes in list(self.wanted.items()):
            pending = [s for s in shapes if s is not shape]
            if pending:
                self.wanted[key] = pending
            else:
                del self.wanted[key]
        if self.upload is not None and self.upload[0] not in self.wanted:
            self.upload = None

    def interrupt(self):
        self.wanted.clear()
        self.upload = None
        self.delivery = None

    def _remove_outline(self, item):
        outline = self.outlines.pop(item, None)
        if outline is not None:
            self.outline_targets.pop(outline, None)
            self.canvas.delete(outline)

    def _outline(self, shape, bounds):
        item = shape.canvas_id
        if item in self.outlines:
            self.canvas.coords(self.outlines[item], *bounds)
        else:
            outline = self.canvas.create_rectangle(
                *bounds, fill="",
                outline="#788798", tags=("shape", "zoom_image_outline"))
            self.canvas.tag_lower(outline, item)
            self.outlines[item] = outline
            self.outline_targets[outline] = item
        if self.displayed.get(item) is not None:
            self.canvas.itemconfigure(item, state="hidden", image="")
            self.canvas._raster_refs.pop(item, None)
            self.displayed.pop(item)

    def _show(self, shape, key, photo, full, offset=(0, 0)):
        item = shape.canvas_id
        if self.displayed.get(item) != (key, full):
            self.canvas.itemconfigure(item, image=photo, state="normal")
            self.canvas._raster_refs[item] = photo
            self.displayed[item] = (key, full)
        left, top, _, _ = shape.get_bounds()
        self.canvas.coords(item, left + offset[0] / self.canvas.zoom,
                           top + offset[1] / self.canvas.zoom)
        self._remove_outline(item)

    def _show_draft(self, shape, key, crop):
        from PIL import Image, ImageTk

        left, top, right, bottom = crop
        width, height = key[1]
        draft_key = (key, crop)
        if self.displayed.get(shape.canvas_id) == (draft_key, False):
            return
        photo = self.preview_photos.get(draft_key)
        if photo is None:
            source = self.sources.get(shape.image_data)
            if source is None:
                from image_assets import render_image

                scale = self.canvas.zoom * min(1, 384 / max(width, height))
                source = render_image(shape, scale, preview=True)
                self.sources.put(shape.image_data, source, source.size)
            size = (right - left, bottom - top)
            box = (left / width * source.width, top / height * source.height,
                   right / width * source.width, bottom / height * source.height)
            draft = source.resize(size, Image.Resampling.NEAREST, box=box)
            photo = ImageTk.PhotoImage(draft, master=self.canvas)
            self.preview_photos.put(draft_key, photo, size)
        self._show(shape, draft_key, photo, False, (left, top))

    def refresh(self, interactive=False):
        canvas = self.canvas
        x0, y0 = canvas.canvasx(0), canvas.canvasy(0)
        x1 = x0 + canvas.winfo_width() / canvas.zoom
        y1 = y0 + canvas.winfo_height() / canvas.zoom
        live = {}
        wanted = {}
        zoom = canvas.zoom
        for shape in self.app.canvas_manager.shapes:
            if shape.shape_type != "image" or shape is self.app._resizing_image:
                continue
            item = shape.canvas_id
            live[item] = shape
            bounds = left, top, right, bottom = shape.get_bounds()
            size = pixel_size(bounds, canvas.zoom)
            key = (shape.image_data, size)
            current = self.displayed.get(item)
            # Even offscreen, replace any wrongly scaled hit box with its outline.
            if right < x0 or left > x1 or bottom < y0 or top > y1:
                if current != (key, True):
                    self._outline(shape, bounds)
                continue
            if current == (key, True):
                continue
            area = size[0] * size[1]
            # Reattaching a large cached photo is itself expensive on Tk.
            full = self.photos.get(key) if area <= 120_000 else None
            if full is not None:
                self._show(shape, key, full, True)
                continue
            if not interactive:
                wanted.setdefault(key, []).append(shape)
            margin = 12
            crop = (max(0, floor((x0 - left) * zoom) - margin),
                    max(0, floor((y0 - top) * zoom) - margin),
                    min(size[0], ceil((x1 - left) * zoom) + margin),
                    min(size[1], ceil((y1 - top) * zoom) + margin))
            if crop[0] < crop[2] and crop[1] < crop[3]:
                self._show_draft(shape, key, crop)
        for item in self.outlines.keys() - live.keys():
            if not (self.app._resizing_image and item == self.app._resizing_image.canvas_id):
                self._remove_outline(item)
        for item in self.displayed.keys() - live.keys():
            if not (self.app._resizing_image and item == self.app._resizing_image.canvas_id):
                del self.displayed[item]
        self.wanted = wanted
        if self.upload is not None and self.upload[0] not in wanted:
            self.upload = None
        if self.delivery is not None and self.delivery[0] not in wanted:
            self.delivery = None
        self._schedule()

    def _schedule(self):
        if self.wanted and self.future is None and self.upload is None and self.delivery is None:
            from image_assets import resize_asset

            key = next(iter(self.wanted))
            photo = self.photos.get(key)
            if photo is not None:
                self.delivery = (key, photo)
            else:
                if self.executor is None:
                    self.executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="abdraw-image")
                self.running_key = key
                self.future = self.executor.submit(resize_asset, *key)
        if (self.future is not None or self.upload is not None or self.delivery is not None
                ) and self.timer is None:
            self.timer = self.canvas.after(8, self._poll)

    def _publish(self):
        key, photo = self.delivery
        shapes = self.wanted.get(key, [])
        deadline = perf_counter() + 0.004
        while shapes:
            shape = shapes.pop()
            if self.canvas.type(shape.canvas_id):
                self._show(shape, key, photo, True)
            if perf_counter() >= deadline:
                break
        if not shapes:
            self.wanted.pop(key, None)
            self.delivery = None

    def _poll(self):
        from PIL import ImageTk

        self.timer = None
        if self.delivery is not None:
            self._publish()
            self._schedule()
            return
        if self.future is not None and self.future.done():
            future, self.future = self.future, None
            key = self.running_key
            if key in self.wanted:
                try:
                    raster = future.result()
                except Exception:
                    self.wanted.pop(key)
                    self.app.status_bar.config(text="Could not render an image at this zoom")
                else:
                    self.upload = (key, raster, None, 0)
        if self.upload is not None:
            key, raster, photo, y = self.upload
            w, h = raster.size
            if w * h <= 200_000:
                photo = ImageTk.PhotoImage(raster, master=self.canvas)
                y = h
            else:
                # Transfer large images in small strips. The old preview stays
                # visible until the complete image can replace it in one swap.
                if photo is None:
                    photo = ImageTk.PhotoImage("RGBA", size=raster.size, master=self.canvas)
                deadline = perf_counter() + 0.004
                rows = max(1, 96_000 // w)
                while y < h:
                    end = min(h, y + rows)
                    tile = ImageTk.PhotoImage(raster.crop((0, y, w, end)), master=self.canvas)
                    self.canvas.tk.call(str(photo), "copy", str(tile), "-to", 0, y)
                    y = end
                    if perf_counter() >= deadline:
                        break
            if y == h:
                self.photos.put(key, photo, raster.size)
                self.upload = None
                self.delivery = (key, photo)
            else:
                self.upload = (key, raster, photo, y)
        self._schedule()


class WirePreview:
    """Viewport composite of one uninterrupted, undecorated wire layer."""

    def __init__(self, canvas, raster, bounds, density, first_item, tag, ink):
        self.canvas = canvas
        self.raster = raster
        self.bounds = bounds
        self.density = density
        self.first_item = first_item
        self.tag = tag
        self.ink = ink
        self.item = None
        self.photo = None
        # Tk retains the XBM source text as well as the native bitmaps.
        self.frames = PixelCache(12 * 1024 * 1024, bytes_per_pixel=1)

    @classmethod
    def build(cls, app):
        if len(app.canvas_manager.shapes) < 160:
            return None
        canvas = app.canvas
        by_item = {s.canvas_id: s for s in app.canvas_manager.shapes}
        layer = []
        ink = None
        # Only composite a contiguous top layer. Interleaved image/shape
        # paint order and decorated, dashed, or arrowed wires stay native.
        for item in reversed(canvas.find_withtag("shape")):
            shape = by_item.get(item)
            if not shape or not app.canvas_manager.plain_preview_wire(shape):
                break
            color = app.canvas_manager.ink(shape.color)
            if ink is not None and color != ink:
                break
            ink = color
            layer.append((item, shape))
        if len(layer) < 160:
            return None
        try:
            from PIL import Image, ImageDraw
        except ImportError:
            return None
        tag = "zoom_wire_layer"
        paths = [(item, shape, canvas.coords(item)) for item, shape in reversed(layer)]
        left = min(min(coords[::2]) for _, _, coords in paths) - 5
        top = min(min(coords[1::2]) for _, _, coords in paths) - 5
        right = max(max(coords[::2]) for _, _, coords in paths) + 5
        bottom = max(max(coords[1::2]) for _, _, coords in paths) + 5
        density = min(2, max(1, canvas.zoom), (3_000_000 / ((right-left)*(bottom-top))) ** .5)
        if density < .65:
            return None
        raster = Image.new("1", (max(1, round((right-left)*density)),
                                max(1, round((bottom-top)*density))))
        draw = ImageDraw.Draw(raster)
        for item, shape, coords in paths:
            points = [((x-left)*density, (y-top)*density)
                      for x, y in zip(coords[::2], coords[1::2])]
            draw.line(points, fill=1, width=max(1, round(shape.width*density)), joint="curve")
            canvas.addtag_withtag(tag, item)
        canvas.itemconfigure(tag, state="hidden")
        return cls(canvas, raster, (left, top), density, paths[0][0], tag, ink)

    def draw(self):
        from PIL import Image

        canvas = self.canvas
        size = (canvas.winfo_width(), canvas.winfo_height())
        x, y = canvas.canvasx(0), canvas.canvasy(0)
        scale = self.density / canvas.zoom
        key = (size, round(canvas.zoom, 9), round(x*canvas.zoom), round(y*canvas.zoom))
        photo = self.frames.get(key)
        if photo is None:
            raster = self.raster.transform(
                size, Image.Transform.AFFINE,
                (scale, 0, (x-self.bounds[0])*self.density,
                 0, scale, (y-self.bounds[1])*self.density),
                Image.Resampling.NEAREST)
            pixels = raster.tobytes("xbm").decode("ascii")
            photo = tk.BitmapImage(master=canvas, foreground=self.ink, data=(
                f"#define wires_width {size[0]}\n#define wires_height {size[1]}\n"
                f"static unsigned char wires_bits[] = {{ {pixels} }};"))
            self.frames.put(key, photo, size)
        self.photo = photo
        if self.item is None:
            self.item = canvas.place_photo(x*canvas.zoom, y*canvas.zoom, self.photo)
            canvas.tag_lower(self.item, self.first_item)
        else:
            canvas.itemconfigure(self.item, image=self.photo)
            canvas._raster_refs[self.item] = self.photo
            canvas.coords(self.item, x, y)

    def close(self):
        if self.item is not None:
            self.canvas.delete(self.item)
        self.canvas.itemconfigure(self.tag, state="normal")
        self.canvas.dtag(self.tag, self.tag)
