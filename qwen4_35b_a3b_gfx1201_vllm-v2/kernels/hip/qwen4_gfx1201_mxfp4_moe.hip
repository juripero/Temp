// SPDX-License-Identifier: Apache-2.0
// RDNA4 (gfx1201) Wave32 Fused MXFP4 -> FP8 E4M3 WMMA GEMM Kernel (v2 - Exact Per-32 Block Scaling)
// Replaces CDNA4 (gfx950) AITER v_mfma_scale_f32_16x16x128_f8f6f4 assembly kernels.

#include <hip/hip_runtime.h>
#include <hip/hip_bf16.h>
#include <torch/extension.h>
#include <cstdint>

#if defined(__gfx1201__) || defined(__gfx1200__)
#define RDNA4_WMMA_AVAILABLE 1
#endif

typedef int v4i __attribute__((ext_vector_type(4)));
typedef float v8f __attribute__((ext_vector_type(8)));

// Exact E2M1 -> FP8 E4M3fn bit-pattern LUT
__device__ __constant__ uint8_t kE2M1ToFP8E4M3[16] = {
    0x00, 0x30, 0x38, 0x3C, 0x40, 0x44, 0x48, 0x4C,
    0x80, 0xB0, 0xB8, 0xBC, 0xC0, 0xC4, 0xC8, 0xCC
};

__device__ __forceinline__ float ue8m0_to_float(uint8_t exp_bits) {
    if (exp_bits == 0) return 0.0f;
    uint32_t fbits = static_cast<uint32_t>(exp_bits) << 23;
    return __uint_as_float(fbits);
}

/*
 * Exact OCP MXFP4 (block_size = 32) Wave32 FP8 WMMA Grouped MoE GEMM (gfx1201):
 * - Processes BLOCK_K = 64 as TWO distinct 32-element OCP MX blocks (kb = 0, 1).
 * - Each 32-element MX block accumulates into a local FP32 partial accumulator
 *   (two 16x16x16 WMMA instructions) and multiplies by its exact per-output-channel
 *   UE8M0 block scale before adding into the running FP32 accumulator.
 * - LDS usage: 2 * (32*64 + 64*64) = 12,288 B (12 KB) << 65,536 B gfx1201 cap.
 */
template <int BLOCK_M = 32, int BLOCK_N = 64, int BLOCK_K = 64>
__global__ void __launch_bounds__(128, 4)
qwen4_gfx1201_mxfp4_moe_gemm_v2_kernel(
    const uint8_t* __restrict__ A_fp8,       // [total_expanded_tokens, K] FP8 E4M3fn
    const float* __restrict__ A_scale,       // [total_expanded_tokens] FP32 per-token scale
    const uint32_t* __restrict__ B_mxfp4,    // [E, N, K / 8] packed E2M1 nibbles
    const uint8_t* __restrict__ B_ue8m0,     // [E, N, K / 32] UE8M0 block scales
    const int32_t* __restrict__ expert_ids,  // [num_blocks]
    const int32_t* __restrict__ token_offsets,
    __hip_bfloat16* __restrict__ C_bf16,     // [total_expanded_tokens, N]
    int K,
    int N) {

    __shared__ uint8_t smem_A[2][BLOCK_M][BLOCK_K];
    __shared__ uint8_t smem_B[2][BLOCK_N][BLOCK_K];
    __shared__ float   smem_S[2][BLOCK_N][2]; // 2 MX blocks of 32 per BLOCK_K=64 (512 B)

    const int tid = threadIdx.x;
    const int wave_id = tid >> 5;
    const int lane_id = tid & 31;

    const int block_m_idx = blockIdx.x;
    const int block_n_idx = blockIdx.y;
    const int expert_id = expert_ids[block_m_idx];
    if (expert_id < 0) return;

    const int m_start = token_offsets[block_m_idx];
    const int m_end = token_offsets[block_m_idx + 1];
    const int valid_m = m_end - m_start;
    if (valid_m <= 0) return;

    const int n_start = block_n_idx * BLOCK_N;
    const int wave_m_offset = (wave_id >> 1) * 16;
    const int wave_n_offset = (wave_id & 1) * 32;

    v8f acc0 = {0.f, 0.f, 0.f, 0.f, 0.f, 0.f, 0.f, 0.f};
    v8f acc1 = {0.f, 0.f, 0.f, 0.f, 0.f, 0.f, 0.f, 0.f};

    const uint32_t* B_expert = B_mxfp4 + static_cast<size_t>(expert_id) * N * (K / 8);
    const uint8_t*  S_expert = B_ue8m0 + static_cast<size_t>(expert_id) * N * (K / 32);

    const int col_local = lane_id % 16;
    const int num_k_tiles = (K + BLOCK_K - 1) / BLOCK_K;

    for (int kt = 0; kt < num_k_tiles; ++kt) {
        const int k_base = kt * BLOCK_K;
        const int buf = kt & 1;

        // 1. Load A_fp8 [32 x 64]
        {
            int elem_idx = tid * 16;
            int row = elem_idx / BLOCK_K;
            int col = elem_idx % BLOCK_K;
            if (row < valid_m && (k_base + col + 15) < K) {
                *reinterpret_cast<uint4*>(&smem_A[buf][row][col]) =
                    *reinterpret_cast<const uint4*>(&A_fp8[(m_start + row) * K + k_base + col]);
            } else {
                *reinterpret_cast<uint4*>(&smem_A[buf][row][col]) = make_uint4(0, 0, 0, 0);
            }
        }

        // 2. Unpack B_mxfp4 [64 x 64] -> FP8 E4M3 LUT & stage UE8M0 scales for both 32-elem MX blocks
        {
            int n_local = tid >> 1;          // 0..63
            int mx_half = tid & 1;           // 0 or 1 (k_offset 0 or 32)
            int k_half = mx_half * 32;
            int n_global = n_start + n_local;
            int k_global = k_base + k_half;

            if (n_global < N && k_global < K) {
                uint8_t ue8m0 = S_expert[n_global * (K / 32) + (k_global / 32)];
                smem_S[buf][n_local][mx_half] = ue8m0_to_float(ue8m0);

                const uint32_t* src_ptr = &B_expert[n_global * (K / 8) + (k_global / 8)];
                #pragma unroll
                for (int w = 0; w < 4; ++w) {
                    uint32_t packed = src_ptr[w];
                    #pragma unroll
                    for (int nib = 0; nib < 8; ++nib) {
                        uint8_t code = (packed >> (nib * 4)) & 0xF;
                        smem_B[buf][n_local][k_half + w * 8 + nib] = kE2M1ToFP8E4M3[code];
                    }
                }
            } else {
                smem_S[buf][n_local][mx_half] = 0.0f;
                #pragma unroll
                for (int i = 0; i < 32; ++i) {
                    smem_B[buf][n_local][k_half + i] = 0;
                }
            }
        }

        __syncthreads();

        // 3. Process the two 32-element MX blocks with exact per-block UE8M0 scaling
        #pragma unroll
        for (int mx_half = 0; mx_half < 2; ++mx_half) {
            v8f part0 = {0.f, 0.f, 0.f, 0.f, 0.f, 0.f, 0.f, 0.f};
            v8f part1 = {0.f, 0.f, 0.f, 0.f, 0.f, 0.f, 0.f, 0.f};

            #pragma unroll
            for (int ksub = 0; ksub < 32; ksub += 16) {
                int ks = mx_half * 32 + ksub;
                v4i frag_a, frag_b0, frag_b1;

                int a_row = wave_m_offset + col_local;
                int k_lane = ks + (lane_id / 16) * 8;
                frag_a[0] = *reinterpret_cast<const int*>(&smem_A[buf][a_row][k_lane + 0]);
                frag_a[1] = *reinterpret_cast<const int*>(&smem_A[buf][a_row][k_lane + 4]);
                frag_a[2] = 0;
                frag_a[3] = 0;

                int b_col0 = wave_n_offset + col_local;
                int b_col1 = wave_n_offset + 16 + col_local;

                frag_b0[0] = *reinterpret_cast<const int*>(&smem_B[buf][b_col0][k_lane + 0]);
                frag_b0[1] = *reinterpret_cast<const int*>(&smem_B[buf][b_col0][k_lane + 4]);
                frag_b0[2] = 0;
                frag_b0[3] = 0;

                frag_b1[0] = *reinterpret_cast<const int*>(&smem_B[buf][b_col1][k_lane + 0]);
                frag_b1[1] = *reinterpret_cast<const int*>(&smem_B[buf][b_col1][k_lane + 4]);
                frag_b1[2] = 0;
                frag_b1[3] = 0;

#if defined(RDNA4_WMMA_AVAILABLE)
                part0 = __builtin_amdgcn_wmma_f32_16x16x16_fp8_fp8_w32_gfx12(frag_a, frag_b0, part0);
                part1 = __builtin_amdgcn_wmma_f32_16x16x16_fp8_fp8_w32_gfx12(frag_a, frag_b1, part1);
#endif
            }

            // Lane's output column matches B's N index directly (col = lane_id % 16)
            float s0 = smem_S[buf][wave_n_offset + col_local][mx_half];
            float s1 = smem_S[buf][wave_n_offset + 16 + col_local][mx_half];

            #pragma unroll
            for (int j = 0; j < 8; ++j) {
                acc0[j] += part0[j] * s0;
                acc1[j] += part1[j] * s1;
            }
        }

        __syncthreads();
    }

    // 4. Apply per-token activation scale and write BF16 outputs
    const int out_row_base = (lane_id / 16) * 8;

    #pragma unroll
    for (int j = 0; j < 8; ++j) {
        int r_local = wave_m_offset + out_row_base + j;
        if (r_local < valid_m) {
            int global_row = m_start + r_local;
            float token_scale = A_scale[global_row];

            int c0 = n_start + wave_n_offset + col_local;
            if (c0 < N) {
                C_bf16[global_row * N + c0] = __float2bfloat16(acc0[j] * token_scale);
            }

            int c1 = n_start + wave_n_offset + 16 + col_local;
            if (c1 < N) {
                C_bf16[global_row * N + c1] = __float2bfloat16(acc1[j] * token_scale);
            }
        }
    }
}

torch::Tensor launch_qwen4_mxfp4_moe_gemm(
    torch::Tensor A_fp8,
    torch::Tensor A_scale,
    torch::Tensor B_mxfp4,
    torch::Tensor B_ue8m0,
    torch::Tensor expert_ids,
    torch::Tensor token_offsets,
    int64_t N) {

    const int total_tokens = A_fp8.size(0);
    const int K = A_fp8.size(1);
    const int num_blocks = expert_ids.size(0);

    auto C_bf16 = torch::empty({total_tokens, N},
        torch::TensorOptions().dtype(torch::kBFloat16).device(A_fp8.device()));

    dim3 grid(num_blocks, (N + 63) / 64);
    dim3 block(128);

    hipLaunchKernelGGL(
        (qwen4_gfx1201_mxfp4_moe_gemm_v2_kernel<32, 64, 64>),
        grid, block, 0, 0,
        A_fp8.data_ptr<uint8_t>(),
        A_scale.data_ptr<float>(),
        reinterpret_cast<const uint32_t*>(B_mxfp4.data_ptr<uint8_t>()),
        B_ue8m0.data_ptr<uint8_t>(),
        expert_ids.data_ptr<int32_t>(),
        token_offsets.data_ptr<int32_t>(),
        reinterpret_cast<__hip_bfloat16*>(C_bf16.data_ptr<at::BFloat16>()),
        K, static_cast<int>(N)
    );

    return C_bf16;
}
