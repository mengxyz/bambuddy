# Skip Objects on LVGL 9

The [LVGL component](../examples/lvgl/bambuddy_skip_objects.c) shows a plate preview on the left and a scrollable object list on the right. Selecting an object in either pane updates both panes. Selected regions are green and already-skipped regions are gray.

## Load the screen

Use the configured Bambuddy base URL and its numeric printer ID. Send the normal authentication header with each request when authentication is enabled, such as `X-API-Key` for an API key with access to that printer.

1. Fetch `GET /api/v1/printers/<id>/print/objects`. Map each row's `id`, `name`, and `skipped` fields to a `bb_skip_object_t`.
2. Fetch `GET /api/v1/printers/<id>/print/objects/preview?size=128`. The size is the longest image side in pixels and can be 32–320. The response includes both the preview and its aligned ID mask.
3. Copy `bambuddy_skip_objects.c` and `bambuddy_skip_objects.h` from `examples/lvgl/` into your firmware component and add the C file to the build. The LVGL image, list, button, label, and flex support must be enabled. Allocate an aligned RGB565 work buffer of at most `size * size` 16-bit pixels.
4. Call `bb_skip_view_create()` on the LVGL thread after the downloads complete. Keep the view, downloaded bytes, work buffer, and object rows alive until the view is deleted.

To let the LVGL background show through, append `&transparent=true` to the preview URL and use the updated component. It renders the slicer's alpha with `LV_COLOR_FORMAT_RGB565A8`. Enable `LV_DRAW_SW_SUPPORT_RGB565A8` and allocate `(3 * size * size + 1) / 2` 16-bit work-buffer elements for this mode. An opaque background in the source preview remains opaque.

```c
bb_skip_view_create(&skip_view, parent, asset, asset_length,
                    framebuffer, framebuffer_pixels, rows, row_count,
                    show_skip_confirmation, context);
```

The component draws the image at its native pixel size. Pick a size that fits the preview pane. If either of the active plate images is unavailable, or the binary parser rejects the response, call the same function with a NULL asset and zero asset length to show the list alone. A 409 means the print changed while preparing the preview. Refresh the active print before showing selection again.

## Confirm and send

The confirmation callback receives the rows and selection flags. Snapshot the IDs of rows that are selected and have not already been skipped. Show a clear warning when every remaining object is selected. After confirmation, send the ID array to `POST /api/v1/printers/<id>/print/skip-objects` with `Content-Type: application/json`. Example body `[17,42]`.

Handle networking in a worker task. Enable submission during an active print from layer 2 onward and when the user has printer-control permission. Pass a NULL confirmation callback to show a read-only view. Close and reload the screen when the active job or paired printer changes. After a successful request, refresh the object list and re-create the view to show the current skipped flags.

## Binary preview format

The response begins with the ASCII magic `BBS1`, or `BBS2` for a transparent preview. Integers and RGB565 pixels are little-endian. All pixel planes are row-major with no row padding.

| Field | Size |
|---|---|
| Magic `BBS1` or `BBS2` | 4 bytes |
| Width, height, ID count | Three unsigned 16-bit integers |
| Object ID table | One unsigned 32-bit printer object ID per entry |
| Preview | Two RGB565 bytes per pixel |
| Pick mask | One index per pixel. Zero is background. Index 1 points to the first ID in the table. |
| Alpha plane (`BBS2` only) | One byte per pixel, from 0 for transparent to 255 for opaque |

At 128 × 128, the asset uses about 48 KiB plus the ID table. The LVGL component uses another 32 KiB for its tinted RGB565 copy. The preview uses the active plate's exact top view and pick mask. If the slicer omitted either, Bambuddy returns a 404 and the list remains available.
