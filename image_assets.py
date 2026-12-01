"""Normalize imported rasters for embedding and render them at diagram scale."""

import base64
from functools import lru_cache
from io import BytesIO


IMAGE_FORMATS = ("PNG", "JPEG", "BMP", "GIF")


def embed_image(image):
    """Encode the current frame as PNG, applying camera orientation."""
    from PIL import ImageOps

    raster = ImageOps.exif_transpose(image).convert("RGBA")
    with BytesIO() as output:
        raster.save(output, format="PNG")
        return base64.b64encode(output.getvalue()).decode("ascii"), raster.size


@lru_cache(maxsize=4)
def _decode_image(data):
    from PIL import Image

    with Image.open(BytesIO(base64.b64decode(data))) as raster:
        return raster.convert("RGBA")


def render_image(shape, scale=1.0):
    from PIL import Image

    x1, y1, x2, y2 = shape.get_bounds()
    size = (max(1, round((x2 - x1) * scale)), max(1, round((y2 - y1) * scale)))
    return _decode_image(shape.image_data).resize(size, Image.Resampling.LANCZOS)
