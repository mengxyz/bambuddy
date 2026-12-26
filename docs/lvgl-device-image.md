# Printer artwork for the LVGL Overview

Fetch `GET /api/v1/printers/<printer_id>/device-image` using Bambuddy's numeric printer ID. Use a printer-read API key in the `X-API-Key` header when authentication is enabled.

The API uses the paired printer's model and the artwork installed with Bambuddy. Unknown models use generic artwork. The API works when the paired printer is offline. Bambuddy caches the rendered image by source artwork, so printers of the same model share it.

## Display format

The response is 81,675 bytes (about 80 KiB), with no file header. It contains two tightly packed, row-major planes:

| Plane | Offset | Layout |
|---|---:|---|
| Color | 0 | 54,450 bytes of little-endian RGB565 |
| Alpha | 54,450 | 27,225 bytes of opacity, where 0 is transparent |

The response headers are `X-Image-Format: RGB565A8`, `X-Image-Width: 165`, and `X-Image-Height: 165`.

## LVGL 9

Download on the network task after pairing or switching printers. Check for HTTP 200 and the exact body size before using it. On the P4, keep the buffer in PSRAM and reuse it when opening Overview. Discard stale downloads if the paired printer changes during a request. Show a built-in placeholder until the image is available or if the download fails.

Enable `LV_DRAW_SW_SUPPORT_RGB565A8`. On the LVGL thread, attach the downloaded buffer to a persistent image descriptor:

```c
descriptor = (lv_image_dsc_t){
    .header = {
        .magic = LV_IMAGE_HEADER_MAGIC,
        .cf = LV_COLOR_FORMAT_RGB565A8,
        .w = 165,
        .h = 165,
        .stride = 330,
    },
    .data_size = 81675,
    .data = psram_image,
};
lv_image_set_src(overview_image, &descriptor);
```

Keep both the descriptor and buffer alive while the image uses them. When switching printers, detach the old image and drop its LVGL image cache entry before reusing or freeing its buffer. The artwork's transparent pixels show the actual Overview background.
