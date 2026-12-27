"""Encode a slicer's plate preview and object mask for an RGB565 display."""

import io
import struct

from PIL import Image


def encode_skip_object_preview(preview_png: bytes, mask_png: bytes, size: int, *, transparent: bool = False) -> bytes:
    """Encode the preview and pick mask, with an optional trailing alpha plane."""
    with Image.open(io.BytesIO(preview_png)) as preview_source, Image.open(io.BytesIO(mask_png)) as mask_source:
        width, height = mask_source.size
        if preview_source.width * height != width * preview_source.height:
            raise ValueError("Plate preview and mask have different aspect ratios")
        scale = size / max(width, height)
        dimensions = (max(1, round(width * scale)), max(1, round(height * scale)))
        preview = preview_source.convert("RGBA").resize(dimensions, Image.Resampling.LANCZOS)
        mask = mask_source.convert("RGBA").resize(dimensions, Image.Resampling.NEAREST)

    alpha_plane = preview.getchannel("A").tobytes() if transparent else b""
    if transparent:
        rgb = preview.convert("RGB")
    else:
        rgb = Image.new("RGB", dimensions, (24, 24, 24))
        rgb.paste(preview, mask=preview.getchannel("A"))
    pixels = bytearray()
    for red, green, blue in rgb.get_flattened_data():
        pixels.extend(struct.pack("<H", ((red >> 3) << 11) | ((green >> 2) << 5) | (blue >> 3)))

    indexes: dict[int, int] = {}
    mask_bytes = bytearray()
    for red, green, blue, alpha in mask.get_flattened_data():
        object_id = red | (green << 8) | (blue << 16)
        if not alpha or not object_id:
            mask_bytes.append(0)
            continue
        if object_id not in indexes:
            if len(indexes) == 255:
                raise ValueError("Compact mask supports at most 255 objects")
            indexes[object_id] = len(indexes) + 1
        mask_bytes.append(indexes[object_id])

    header = struct.pack("<4sHHH", b"BBS2" if transparent else b"BBS1", *dimensions, len(indexes))
    id_table = b"".join(struct.pack("<I", object_id) for object_id in indexes)
    return header + id_table + pixels + mask_bytes + alpha_plane
