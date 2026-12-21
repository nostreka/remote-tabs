// SPDX-License-Identifier: MPL-2.0
// Hot loops for opaque BGRA snapshots. No image parsing or allocation from web content.
#include <libdeflate.h>
#include <stdint.h>
#include <string.h>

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

// Text and flat backgrounds compress well with no prediction. Use PNG's Up
// predictor on photographic rows, where small colour differences dominate.
size_t encode(const uint8_t *pixels, const uint8_t *base, int width, int height, Rect r,
              uint8_t *rows, uint8_t *output, size_t cap) {
    if (r.x < 0 || r.y < 0 || r.width <= 0 || r.height <= 0 ||
        r.x > width - r.width || r.y > height - r.height) return 0;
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
