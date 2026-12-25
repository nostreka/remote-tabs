// SPDX-License-Identifier: MPL-2.0
// Hot loops for opaque BGRA snapshots. No image parsing or allocation from web content.
#include <libdeflate.h>
#include <stdint.h>
#include <string.h>
#ifdef HAVE_JXL
#include <jxl/encode.h>
#endif

enum { BLOCK = 128 };

typedef struct {
    int x, y, width, height;
} Rect;

// On photographs the colour channels often change together. Keep green
// and two reversible differences in separate planes for LZ4. Text and flat
// backgrounds already compress well and skip both transforms.
int separate(const uint8_t *restrict bgra, uint8_t *restrict planes, size_t count) {
    size_t detail = 0;
    for (size_t i = 1; i < count; i += 1013)
        detail += bgra[4*i+1] != bgra[4*i-3];
    if (detail * 1013 * 8 < count) return 0;

    for (size_t i = 0; i < count; i++) {
        uint8_t g = bgra[4*i+1];
        planes[i] = g;
        planes[count+i] = bgra[4*i] - g;
        planes[2*count+i] = bgra[4*i+2] - g;
        planes[3*count+i] = bgra[4*i+3];
    }
    return 1;
}

void combine(const uint8_t *restrict planes, uint8_t *restrict bgra, size_t count,
             size_t first, size_t end) {
    for (size_t i = first; i < end; i++) {
        uint8_t g = planes[i];
        bgra[4*i] = planes[count+i] + g;
        bgra[4*i+1] = g;
        bgra[4*i+2] = planes[2*count+i] + g;
        bgra[4*i+3] = planes[3*count+i];
    }
}

// Compare 128px cells and return their exact dirty bounds, including partial edges.
int changed(const uint8_t *pixels, const uint8_t *base, int width, int height,
            Rect *out, int capacity) {
    int count = 0;
    for (int y = 0; y < height; y += BLOCK) {
        int bottom = y + BLOCK < height ? y + BLOCK : height;
        for (int x = 0; x < width; x += BLOCK) {
            int right = x + BLOCK < width ? x + BLOCK : width;
            int x0 = right, x1 = x, y0 = bottom, y1 = y;
            for (int row = y; row < bottom; row++) {
                size_t start = (size_t)row * width * 4;
                const uint8_t *a = pixels + start, *b = base + start;
                if (!memcmp(a + x * 4, b + x * 4, (right - x) * 4))
                    continue;
                if (y0 == bottom) y0 = row;
                y1 = row + 1;
                for (int i = x; i < x0; i++) {
                    if (memcmp(a + i * 4, b + i * 4, 4)) { x0 = i; break; }
                }
                for (int i = right; i > x1; i--) {
                    if (memcmp(a + (i - 1) * 4, b + (i - 1) * 4, 4)) { x1 = i; break; }
                }
            }
            if (y0 == bottom) continue;
            if (count >= capacity) return -1;
            out[count++] = (Rect){x0, y0, x1 - x0, y1 - y0};
        }
    }
    return count;
}

// A dragged map is the previous picture, moved. Find the part that changed and
// matches its old self at (dx, dy). Returns how many samples need the move, or
// zero if it would harm about as many as it helps.
int moved(const uint8_t *pixels, const uint8_t *base, int width, int height,
          int dx, int dy, Rect *out) {
    enum { STEP = 8 };
    const uint32_t *now = (const uint32_t *)pixels, *old = (const uint32_t *)base;
    int left = dx > 0 ? dx : 0, right = dx < 0 ? width + dx : width;
    int top = dy > 0 ? dy : 0, bottom = dy < 0 ? height + dy : height;
    int gain = 0, loss = 0, x0 = right, y0 = bottom, x1 = left, y1 = top;
    for (int y = top; y < bottom; y += STEP) {
        const uint32_t *a = now + (size_t)y * width, *b = old + (size_t)y * width;
        const uint32_t *from = old + (size_t)(y - dy) * width;
        for (int x = left + y % 7; x < right; x += STEP) {
            if (a[x] == b[x] || a[x] != from[x - dx]) continue;
            gain++;
            if (x < x0) x0 = x;
            if (x >= x1) x1 = x + 1;
            if (y < y0) y0 = y;
            if (y >= y1) y1 = y + 1;
        }
    }
    for (int y = y0; y < y1; y += STEP) {
        const uint32_t *a = now + (size_t)y * width, *b = old + (size_t)y * width;
        const uint32_t *from = old + (size_t)(y - dy) * width;
        for (int x = x0; x < x1; x += STEP) loss += a[x] == b[x] && a[x] != from[x - dx];
    }
    if (gain <= loss * 2) return 0;
    x0 = x0 - STEP > left ? x0 - STEP : left;
    y0 = y0 - STEP > top ? y0 - STEP : top;
    x1 = x1 + STEP < right ? x1 + STEP : right;
    y1 = y1 + STEP < bottom ? y1 + STEP : bottom;
    *out = (Rect){x0, y0, x1 - x0, y1 - y0};
    return gain;
}

// How many more pixels of the page a photo (RGBA) would bring than it would
// spoil, counted on every fourth line. Without a base all are missing. The histograms describe the pixels it would save, as differences
// between neighbours: green, then red and blue against green.
int gain(const uint8_t *pixels, const uint8_t *base, int width, const uint8_t *photo,
         Rect r, uint32_t *histograms) {
    int count = 0;
    for (int j = 0; j < r.height; j += 4) {
        size_t start = ((size_t)(r.y + j) * width + r.x) * 4;
        const uint8_t *a = pixels + start, *b = base ? base + start : 0, *p = photo + (size_t)j * r.width * 4;
        for (int i = 0; i < r.width * 4; i += 4) {
            int same = a[i] == p[i+2] && a[i+1] == p[i+1] && a[i+2] == p[i];
            if (b && !memcmp(a + i, b + i, 4)) { count -= !same; continue; }
            if (!same) continue;
            count++;
            if (!i) continue;
            uint8_t g = p[i+1] - p[i-3], red = p[i] - p[i-4], blue = p[i+2] - p[i-2];
            histograms[g]++;
            histograms[256 + (uint8_t)(red - g)]++;
            histograms[512 + (uint8_t)(blue - g)]++;
        }
    }
    return count;
}

// Draw a photo as the viewer will, and return the sum the viewer checks.
uint32_t place(uint8_t *base, int width, const uint8_t *photo, Rect r) {
    uint32_t sum = 0;
    for (int j = 0; j < r.height; j++) {
        uint8_t *to = base + ((size_t)(r.y + j) * width + r.x) * 4;
        const uint8_t *p = photo + (size_t)j * r.width * 4;
        for (int i = 0; i < r.width * 4; i += 4) {
            to[i] = p[i+2];
            to[i+1] = p[i+1];
            to[i+2] = p[i];
            to[i+3] = 255;
            uint32_t pixel;
            memcpy(&pixel, p + i, 4);
            sum = (sum ^ pixel) * 16777619u;
        }
    }
    return sum;
}

void clear(uint8_t *pixels, int width, Rect r) {
    for (int j = r.y; j < r.y + r.height; j++)
        memset(pixels + ((size_t)j * width + r.x) * 4, 0, (size_t)r.width * 4);
}

// Move a part of the picture in place, as the viewer does on its canvas.
void move(uint8_t *base, int width, Rect from, int dx, int dy) {
    for (int i = 0; i < from.height; i++) {
        int row = from.y + (dy > 0 ? from.height - 1 - i : i);
        memmove(base + ((size_t)(row + dy) * width + from.x + dx) * 4,
                base + ((size_t)row * width + from.x) * 4, (size_t)from.width * 4);
    }
}

static int fits(Rect r, int width, int height) {
    return r.x >= 0 && r.y >= 0 && r.width > 0 && r.height > 0 &&
           r.x <= width - r.width && r.y <= height - r.height;
}

#ifdef HAVE_JXL
// Small differences between neighbouring pixels are common on photos.
// Sharp text edges and flat colours usually cost less as unfiltered PNG.
static int photographic(const uint8_t *pixels, size_t stride, Rect r) {
    size_t detail = 0, samples = 0;
    for (int j = 0; j < r.height; j += 13) {
        const uint8_t *row = pixels + (j + r.y) * stride + r.x * 4;
        for (int x = 1 + j % 71; x < r.width; x += 71) {
            int diff = row[4*x+1] - row[4*x-3];
            detail += diff && diff > -25 && diff < 25;
            samples++;
        }
    }
    return detail * 32 > samples;
}

// Zero tells the caller to use PNG, including on an encoder error.
size_t encode_photo(const uint8_t *pixels, int width, int height, Rect r,
                    uint8_t *rgb, uint8_t *output, size_t cap) {
    if (!fits(r, width, height)) return 0;
    const size_t stride = width * 4;
    if (!photographic(pixels, stride, r)) return 0;
    for (int j = 0; j < r.height; j++) {
        const uint8_t *row = pixels + (j + r.y) * stride + r.x * 4;
        uint8_t *dest = rgb + (size_t)j * r.width * 3;
        for (int x = 0; x < r.width; x++) {
            dest[3*x] = row[4*x+2];
            dest[3*x+1] = row[4*x+1];
            dest[3*x+2] = row[4*x];
        }
    }
    JxlEncoder *encoder = JxlEncoderCreate(NULL);
    if (!encoder) return 0;
    size_t size = 0;
    JxlBasicInfo info;
    JxlEncoderInitBasicInfo(&info);
    info.xsize = r.width;
    info.ysize = r.height;
    info.uses_original_profile = JXL_TRUE;
    JxlColorEncoding colors;
    JxlColorEncodingSetToSRGB(&colors, JXL_FALSE);
    const JxlPixelFormat format = {3, JXL_TYPE_UINT8, JXL_NATIVE_ENDIAN, 0};
    JxlEncoderFrameSettings *frame = JxlEncoderFrameSettingsCreate(encoder, NULL);
    if (frame && JxlEncoderSetBasicInfo(encoder, &info) == JXL_ENC_SUCCESS &&
        JxlEncoderSetColorEncoding(encoder, &colors) == JXL_ENC_SUCCESS &&
        JxlEncoderSetFrameLossless(frame, JXL_TRUE) == JXL_ENC_SUCCESS &&
        JxlEncoderFrameSettingsSetOption(frame, JXL_ENC_FRAME_SETTING_EFFORT, 1) == JXL_ENC_SUCCESS &&
        JxlEncoderAddImageFrame(frame, &format, rgb, (size_t)r.width * r.height * 3) == JXL_ENC_SUCCESS) {
        JxlEncoderCloseInput(encoder);
        size_t left = cap;
        if (JxlEncoderProcessOutput(encoder, &output, &left) == JXL_ENC_SUCCESS)
            size = cap - left;
    }
    JxlEncoderDestroy(encoder);
    return size;
}
#endif

// Text and flat backgrounds compress well with no prediction. Use PNG's Up
// predictor on photographic rows, where small colour differences dominate.
size_t encode(const uint8_t *pixels, const uint8_t *base, int width, int height, Rect r,
              uint8_t *rows, uint8_t *output, size_t cap) {
    if (!fits(r, width, height)) return 0;
    const size_t stride = width * 4;
    const size_t line = r.width * (base ? 4 : 3) + 1;
    for (int j = 0; j < r.height; ++j) {
        const uint8_t *row = pixels + (j + r.y) * stride + r.x * 4;
        uint8_t *dest = rows + j * line;
        // Sparse damage across distant widgets can span almost the whole
        // viewport. Transparent runs retain the exact acknowledged pixels.
        if (base) {
            const uint8_t *old = base + (j + r.y) * stride + r.x * 4;
            *dest++ = 0;
            if (!memcmp(row, old, r.width * 4)) {
                memset(dest, 0, r.width * 4);
                continue;
            }
            for (int i = 0; i < r.width; ++i) {
                if (!memcmp(row + 4*i, old + 4*i, 4)) {
                    memset(dest + 4*i, 0, 4);
                } else {
                    dest[4*i] = row[4*i+2];
                    dest[4*i+1] = row[4*i+1];
                    dest[4*i+2] = row[4*i];
                    dest[4*i+3] = 255;
                }
            }
            continue;
        }
        int detail = 0;
        for (int i = 8; i < r.width; i += 8)
            detail += row[4*i+1] != row[4*i-3];
        if (j && detail * 32 > r.width) {
            const uint8_t *above = row - stride;
            *dest++ = 2;
            for (int i = 0; i < r.width; ++i) {
                dest[3*i] = row[4*i+2] - above[4*i+2];
                dest[3*i+1] = row[4*i+1] - above[4*i+1];
                dest[3*i+2] = row[4*i] - above[4*i];
            }
        } else {
            *dest++ = 0;
            for (int i = 0; i < r.width; ++i) {
                dest[3*i] = row[4*i+2];
                dest[3*i+1] = row[4*i+1];
                dest[3*i+2] = row[4*i];
            }
        }
    }
    struct libdeflate_compressor *c = libdeflate_alloc_compressor(1);
    if (!c) return 0;
    size_t size = libdeflate_zlib_compress(c, rows, line * r.height, output, cap);
    libdeflate_free_compressor(c);
    return size;
}
