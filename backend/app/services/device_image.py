"""Model artwork for the embedded printer Overview."""

import struct
from functools import lru_cache
from pathlib import Path

from PIL import Image, ImageOps

from backend.app.utils.printer_models import normalize_printer_model, normalize_printer_model_id

DEVICE_IMAGE_SIZE = 165
_ARTWORK_MODELS = frozenset(
    ("a1", "a1f", "a1mini", "a2l", "h2c", "h2d", "h2dpro", "h3c", "p1p", "p1s", "p2s", "p3c", "x1c", "x1e", "x2d")
)
_ARTWORK_ALIASES = {"h2s": "o1s", "x1": "x1c", "x1carbon": "x1c"}


def get_device_image(artwork_dir: Path, model: str | None) -> bytes:
    model = normalize_printer_model_id(model.strip().upper() if model else None)
    model = normalize_printer_model(model) or ""
    key = model.lower().replace("bambu lab ", "").replace(" ", "").replace("-", "")
    filename = _ARTWORK_ALIASES.get(key, key if key in _ARTWORK_MODELS else "default")
    path = artwork_dir / f"{filename}.png"
    if not path.is_file():
        path = artwork_dir / "default.png"
    return _render_device_image(path, path.stat().st_mtime_ns)


@lru_cache(maxsize=32)
def _render_device_image(path: Path, mtime_ns: int) -> bytes:
    """Cache by artwork rather than printer ID, including across shared models."""
    del mtime_ns
    size = (DEVICE_IMAGE_SIZE, DEVICE_IMAGE_SIZE)
    with Image.open(path) as source:
        resized = ImageOps.contain(source.convert("RGBA"), size, Image.Resampling.LANCZOS)
    canvas = Image.new("RGBA", size)
    canvas.paste(resized, ((size[0] - resized.width) // 2, (size[1] - resized.height) // 2))

    colors = bytearray()
    for red, green, blue in canvas.convert("RGB").get_flattened_data():
        colors.extend(struct.pack("<H", ((red >> 3) << 11) | ((green >> 2) << 5) | (blue >> 3)))
    return bytes(colors) + canvas.getchannel("A").tobytes()
