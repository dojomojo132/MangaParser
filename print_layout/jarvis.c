/* Serpentine Jarvis–Judice–Ninke dither, 8-bit gray → 0/255. stdin/stdout raw. */
#include <stdio.h>
#include <stdlib.h>
#include <stdint.h>
#include <string.h>
#ifdef _WIN32
#include <fcntl.h>
#include <io.h>
#endif

int main(int argc, char **argv) {
#ifdef _WIN32
    _setmode(_fileno(stdin), _O_BINARY);
    _setmode(_fileno(stdout), _O_BINARY);
#endif
    if (argc != 3) { fprintf(stderr, "usage: jarvis W H < gray.u8 > out.u8\n"); return 2; }
    int W = atoi(argv[1]), H = atoi(argv[2]);
    if (W <= 0 || H <= 0) return 2;
    size_t n = (size_t)W * (size_t)H;
    uint8_t *src = malloc(n);
    int32_t *acc = calloc(n, sizeof(int32_t));
    uint8_t *out = malloc(n);
    if (!src || !acc || !out) return 3;
    if (fread(src, 1, n, stdin) != n) return 4;
    for (size_t i = 0; i < n; i++) acc[i] = (int32_t)src[i] * 256;

    /* Jarvis weights *16 already scaled? Use *256/48 error in acc (value*256). */
    const int kdx[12] = {1,2, -2,-1,0,1,2, -2,-1,0,1,2};
    const int kdy[12] = {0,0,  1, 1,1,1,1,  2, 2,2,2,2};
    const int kw[12]  = {7,5,  3, 5,7,5,3,  1, 3,5,3,1};
    const int DIV = 48;

    for (int y = 0; y < H; y++) {
        int ltr = (y % 2 == 0);
        int x0 = ltr ? 0 : W - 1, x1 = ltr ? W : -1, step = ltr ? 1 : -1;
        for (int x = x0; x != x1; x += step) {
            int32_t old = acc[(size_t)y*W + x];
            int32_t nv = (old >= 128 * 256) ? 255 * 256 : 0;
            out[(size_t)y*W + x] = (uint8_t)(nv / 256);
            int32_t err = old - nv;
            for (int i = 0; i < 12; i++) {
                int dx = kdx[i], dy = kdy[i];
                if (!ltr) dx = -dx;
                int xx = x + dx, yy = y + dy;
                if ((unsigned)xx < (unsigned)W && (unsigned)yy < (unsigned)H)
                    acc[(size_t)yy*W + xx] += err * kw[i] / DIV;
            }
        }
    }
    if (fwrite(out, 1, n, stdout) != n) return 5;
    free(src); free(acc); free(out);
    return 0;
}
