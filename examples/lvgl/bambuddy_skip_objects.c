#include "bambuddy_skip_objects.h"

#include <string.h>

static uint16_t read_u16(const uint8_t *bytes)
{
    return (uint16_t)(bytes[0] | ((uint16_t)bytes[1] << 8));
}

static uint32_t mask_object_id(const bb_skip_view_t *view, uint8_t index)
{
    if (index == 0 || index > view->mask_ids) return 0;

    const uint8_t *bytes = view->id_table + (index - 1U) * 4U;
    return (uint32_t)read_u16(bytes) | ((uint32_t)read_u16(bytes + 2) << 16);
}

static void redraw(bb_skip_view_t *view)
{
    enum { NORMAL, SELECTED, SKIPPED };
    uint8_t tint[256] = {NORMAL};
    bool selection_exists = false;
    for (size_t row = 0; row < view->object_count; ++row) {
        const bb_skip_object_t *object = &view->objects[row];
        lv_obj_t *button = lv_obj_get_child(view->list, (int32_t)row);
        if (object->selected) lv_obj_add_state(button, LV_STATE_CHECKED);
        else lv_obj_remove_state(button, LV_STATE_CHECKED);
        selection_exists |= object->selected && !object->skipped;

        if (!object->selected && !object->skipped) continue;
        for (uint16_t index = 1; index <= view->mask_ids; ++index) {
            if (mask_object_id(view, (uint8_t)index) == object->id) {
                tint[index] = object->skipped ? SKIPPED : SELECTED;
                break;
            }
        }
    }
    if (selection_exists && view->request_confirmation) lv_obj_remove_state(view->submit, LV_STATE_DISABLED);
    else lv_obj_add_state(view->submit, LV_STATE_DISABLED);

    if (!view->image) return;
    const size_t pixels = (size_t)view->descriptor.header.w * view->descriptor.header.h;
    uint8_t *alpha = (uint8_t *)(view->framebuffer + pixels);
    for (size_t i = 0; i < pixels; ++i) {
        const uint16_t base = read_u16(view->preview + i * 2);
        const uint8_t style = tint[view->mask[i]];
        if (view->alpha) alpha[i] = style == NORMAL ? view->alpha[i] : 255;
        switch (style) {
        case SELECTED: view->framebuffer[i] = 0x2e49; break;
        case SKIPPED: view->framebuffer[i] = 0x7bef; break;
        default: view->framebuffer[i] = base; break;
        }
    }
    lv_obj_invalidate(view->image);
}

static void select_row(lv_event_t *event)
{
    bb_skip_view_t *view = lv_event_get_user_data(event);
    int32_t row = lv_obj_get_index(lv_event_get_target_obj(event));
    if (row < 0 || (size_t)row >= view->object_count || view->objects[row].skipped) return;
    view->objects[row].selected = !view->objects[row].selected;
    redraw(view);
}

static void select_pixel(lv_event_t *event)
{
    bb_skip_view_t *view = lv_event_get_user_data(event);
    lv_indev_t *indev = lv_indev_active();
    if (!indev || lv_indev_get_type(indev) != LV_INDEV_TYPE_POINTER) return;

    lv_area_t area;
    lv_point_t point;
    lv_obj_get_coords(view->image, &area);
    lv_indev_get_point(indev, &point);
    int32_t x = point.x - area.x1;
    int32_t y = point.y - area.y1;
    uint16_t width = view->descriptor.header.w;
    uint16_t height = view->descriptor.header.h;
    if (x < 0 || y < 0 || x >= width || y >= height) return;

    uint32_t id = mask_object_id(view, view->mask[(size_t)y * width + x]);
    if (!id) return;
    for (size_t row = 0; row < view->object_count; ++row) {
        if (view->objects[row].id == id && !view->objects[row].skipped) {
            view->objects[row].selected = !view->objects[row].selected;
            redraw(view);
            return;
        }
    }
}

static void confirm_selection(lv_event_t *event)
{
    bb_skip_view_t *view = lv_event_get_user_data(event);
    view->request_confirmation(view->objects, view->object_count, view->context);
}

bool bb_skip_view_create(bb_skip_view_t *view, lv_obj_t *parent,
                         const uint8_t *asset, size_t asset_bytes,
                         uint16_t *framebuffer, size_t framebuffer_pixels,
                         bb_skip_object_t *objects, size_t object_count,
                         void (*request_confirmation)(bb_skip_object_t *, size_t, void *),
                         void *context)
{
    uint16_t width = 0, height = 0, mask_ids = 0;
    size_t pixels = 0, preview_offset = 0;
    bool transparent = false;
    if (asset) {
        if (asset_bytes < 10) return false;
        transparent = memcmp(asset, "BBS2", 4) == 0;
        if (!transparent && memcmp(asset, "BBS1", 4) != 0) return false;
        width = read_u16(asset + 4);
        height = read_u16(asset + 6);
        mask_ids = read_u16(asset + 8);
        if (!width || !height || width > 320 || height > 320 || mask_ids > 255) return false;
        pixels = (size_t)width * height;
        preview_offset = 10U + mask_ids * 4U;
        size_t frame_elements = pixels + (transparent ? (pixels + 1U) / 2U : 0);
        if (asset_bytes != preview_offset + pixels * (transparent ? 4U : 3U) ||
            !framebuffer || framebuffer_pixels < frame_elements) return false;
    }

    *view = (bb_skip_view_t){
        .objects = objects, .object_count = object_count, .mask_ids = mask_ids,
        .framebuffer = framebuffer, .request_confirmation = request_confirmation, .context = context,
    };
    view->root = lv_obj_create(parent);
    lv_obj_set_size(view->root, lv_pct(100), lv_pct(100));
    lv_obj_set_flex_flow(view->root, LV_FLEX_FLOW_ROW);
    if (asset) {
        if (transparent) lv_obj_set_style_bg_opa(view->root, LV_OPA_TRANSP, 0);
        view->id_table = asset + 10;
        view->preview = asset + preview_offset;
        view->mask = view->preview + pixels * 2U;
        view->alpha = transparent ? view->mask + pixels : NULL;
        view->descriptor.header.magic = LV_IMAGE_HEADER_MAGIC;
        view->descriptor.header.cf = transparent ? LV_COLOR_FORMAT_RGB565A8 : LV_COLOR_FORMAT_RGB565;
        view->descriptor.header.w = width;
        view->descriptor.header.h = height;
        view->descriptor.header.stride = width * 2U;
        view->descriptor.data_size = pixels * (transparent ? 3U : 2U);
        view->descriptor.data = (const uint8_t *)framebuffer;
        view->image = lv_image_create(view->root);
        lv_image_set_src(view->image, &view->descriptor);
        lv_obj_add_flag(view->image, LV_OBJ_FLAG_CLICKABLE);
        lv_obj_add_event_cb(view->image, select_pixel, LV_EVENT_CLICKED, view);
    }

    lv_obj_t *sidebar = lv_obj_create(view->root);
    lv_obj_set_height(sidebar, lv_pct(100));
    lv_obj_set_flex_grow(sidebar, 1);
    lv_obj_set_flex_flow(sidebar, LV_FLEX_FLOW_COLUMN);
    view->list = lv_list_create(sidebar);
    lv_obj_set_width(view->list, lv_pct(100));
    lv_obj_set_flex_grow(view->list, 1);
    for (size_t i = 0; i < object_count; ++i) {
        objects[i].selected = false;
        lv_obj_t *row = lv_list_add_button(view->list, NULL, objects[i].name);
        lv_obj_set_style_bg_color(row, lv_color_hex(0x14763c), LV_STATE_CHECKED);
        if (objects[i].skipped) lv_obj_add_state(row, LV_STATE_DISABLED);
        else lv_obj_add_event_cb(row, select_row, LV_EVENT_CLICKED, view);
    }
    view->submit = lv_button_create(sidebar);
    lv_obj_t *label = lv_label_create(view->submit);
    lv_label_set_text(label, "Skip selected");
    lv_obj_center(label);
    lv_obj_add_event_cb(view->submit, confirm_selection, LV_EVENT_CLICKED, view);
    redraw(view);
    return true;
}
