#include <math.h>

#include "dl_image.hpp"

extern "C" void _ZN2dl5image11warp_affineIsEEvPNS_6TensorIT_EES5_PNS_4math6MatrixIfEE(
    dl::Tensor<short> *input, dl::Tensor<short> *output, dl::math::Matrix<float> *M_inv)
{
    const int src_h = input->shape[0];
    const int src_w = input->shape[1];
    const int channels = input->shape.size() > 2 ? input->shape[2] : 1;
    const int dst_h = output->shape[0];
    const int dst_w = output->shape[1];
    const int src_stride = src_w * channels;
    const short *src = input->element;
    short *dst = output->element;
    float **M = M_inv->array;

    for (int i = 0; i < dst_h; ++i) {
        for (int j = 0; j < dst_w; ++j) {
            const float x_src = M[0][0] * j + M[0][1] * i + M[0][2];
            const float y_src = M[1][0] * j + M[1][1] * i + M[1][2];
            if (x_src < 0 || y_src < 0 || x_src >= (src_w - 1) || y_src >= (src_h - 1)) {
                for (int k = 0; k < channels; ++k) {
                    *dst++ = 0;
                }
                continue;
            }

            const int x1 = (int)floorf(x_src);
            const int y1 = (int)floorf(y_src);
            const int x2 = x1 + 1;
            const int y2 = y1 + 1;
            const float wx2 = x_src - x1;
            const float wx1 = (float)x2 - x_src;
            const float wy2 = y_src - y1;
            const float wy1 = (float)y2 - y_src;

            for (int k = 0; k < channels; ++k) {
                const float value =
                    src[y1 * src_stride + x1 * channels + k] * wx1 * wy1 +
                    src[y1 * src_stride + x2 * channels + k] * wx2 * wy1 +
                    src[y2 * src_stride + x1 * channels + k] * wx1 * wy2 +
                    src[y2 * src_stride + x2 * channels + k] * wx2 * wy2;
                *dst++ = (short)rintf(value);
            }
        }
    }
}
