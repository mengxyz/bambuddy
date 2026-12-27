#ifndef BAMBUDDY_SKIP_OBJECTS_H
#define BAMBUDDY_SKIP_OBJECTS_H

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

#include "lvgl.h"

typedef struct {
    uint32_t id;
    const char *name;
    bool skipped;
    bool selected;
} bb_skip_object_t;

typedef struct {
    lv_obj_t *root;
    lv_obj_t *image;
    lv_obj_t *list;
    lv_obj_t *submit;
    lv_image_dsc_t descriptor;
    const uint8_t *id_table;
    const uint8_t *preview;
    const uint8_t *mask;
    const uint8_t *alpha;
    uint16_t *framebuffer;
    uint16_t mask_ids;
    bb_skip_object_t *objects;
    size_t object_count;
    void (*request_confirmation)(bb_skip_object_t *, size_t, void *);
    void *context;
} bb_skip_view_t;

/* Caller owns the view, asset, framebuffer, and rows until root is deleted.
 * Transparent assets require ceil(3 * width * height / 2) uint16_t buffer
 * elements. A NULL asset enables list-only mode. Call on the LVGL thread. */
bool bb_skip_view_create(bb_skip_view_t *view, lv_obj_t *parent,
                         const uint8_t *asset, size_t asset_bytes,
                         uint16_t *framebuffer, size_t framebuffer_pixels,
                         bb_skip_object_t *objects, size_t object_count,
                         void (*request_confirmation)(bb_skip_object_t *, size_t, void *),
                         void *context);

#endif
