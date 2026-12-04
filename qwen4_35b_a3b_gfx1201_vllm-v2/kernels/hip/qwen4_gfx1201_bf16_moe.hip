// SPDX-License-Identifier: Apache-2.0
// RDNA4 (gfx1201) Wave32 Native BF16 WMMA Fused MoE GEMM Kernel for Qwen4-35B-A3B
// Target: UnquantizedFusedMoEMethod (Full BF16 on 4x R9700 TP=4 or DP=4+EP=4)
// Intrinsic: __builtin_amdgcn_wmma_f32_16x16x16_bf16_w32_gfx12

#include <hip/hip_runtime.h>
#include <hip/hip_bf16.h>
#include <torch/extension.h>
#include <cstdint>
#include <cmath>

#if defined(__gfx1201__) || defined(__gfx1200__)
#define RDNA4_WMMA_AVAILABLE 1
#endif

// Vector types for RDNA4 Wave32 BF16 WMMA (16x16x16):
// Each lane provides 8 BF16 elements (packed as short8 / __bf16 x8) for A and B,
// and accumulates 8 FP32 elements in C/D.
typedef short v8s __attribute__((ext_vector_type(8)));
typedef float v8f __attribute__((ext_vector_type(8)));

/*
 * Wave32 BF16 WMMA Fused MoE Grouped GEMM Kernel (gfx1201):
 * - A_bf16:        [total_expanded_tokens, K] in BF16 (row-major)
 * - B_bf16:        [E, N, K] in BF16 (row-major per expert, TN GEMM: A @ B^T)
 * - expert_ids:    [num_m_blocks] int32
 * - token_offsets: [num_m_blocks + 1] int32 (prefix sums, each block <= BLOCK_M tokens)
 * - C_bf16:        [total_expanded_tokens, N] in BF16
 *
 * LDS Budget (Strict <= 48 KB):
 * - BLOCK_M = 32, BLOCK_N = 64, BLOCK_K = 32 (BF16 = 2 bytes)
 * - smem_A: 2 * 32 * 32 * 2B = 4,096 B
 * - smem_B: 2 * 64 * 32 * 2B = 8,192 B
 * - Total double-buffered LDS = 12,288 B (12 KB) << 65,536 B gfx1201 limit!
 *
 * Supports both TP=4 (N=128/256) and EP=4/TP=1 (N=512/1024/2048) cleanly.
 */
template <int BLOCK_M = 32, int BLOCK_N = 64, int BLOCK_K = 32>
__global__ void __launch_bounds__(128, 4)
qwen4_gfx1201_bf16_moe_gemm_kernel(
    const uint16_t* __restrict__ A_bf16,
    const uint16_t* __restrict__ B_bf16,
    const int32_t* __restrict__ expert_ids,
    const int32_t* __restrict__ token_offsets,
    uint16_t* __restrict__ C_bf16,
    int K,
    int N) {

    __shared__ uint16_t smem_A[2][BLOCK_M][BLOCK_K];
    __shared__ uint16_t smem_B[2][BLOCK_N][BLOCK_K];

    const int tid = threadIdx.x;       // 0..127 (4 x Wave32)
    const int wave_id = tid >> 5;      // 0..3
    const int lane_id = tid & 31;      // 0..31

    const int block_m_idx = blockIdx.x;
    const int block_n_idx = blockIdx.y;
    const int expert_id = expert_ids[block_m_idx];
    if (expert_id < 0) return;

    const int m_start = token_offsets[block_m_idx];
    const int m_end = token_offsets[block_m_idx + 1];
    const int valid_m = m_end - m_start;
    if (valid_m <= 0) return;

    const int n_start = block_n_idx * BLOCK_N;
    const uint16_t* B_expert = B_bf16 + static_cast<size_t>(expert_id) * N * K;

    // 4 waves cover 32x64 tile in a 2x2 grid of 16x32 sub-tiles
    const int wave_m_offset = (wave_id >> 1) * 16;  // 0 or 16
    const int wave_n_offset = (wave_id & 1) * 32;   // 0 or 32

    v8f acc0 = {0.f, 0.f, 0.f, 0.f, 0.f, 0.f, 0.f, 0.f};
    v8f acc1 = {0.f, 0.f, 0.f, 0.f, 0.f, 0.f, 0.f, 0.f};

    const int num_k_tiles = (K + BLOCK_K - 1) / BLOCK_K;

    // Helper lambda-style macro for cooperative loads
    auto load_tile = [&](int buf, int k_base) {
        // Load A: 32 x 32 uint16 = 1024 elems -> 8 elems (16B = uint4) per thread
        {
            int elem_idx = tid * 8;
            int row = elem_idx / BLOCK_K;
            int col = elem_idx % BLOCK_K;
            if (row < valid_m && (k_base + col + 7) < K) {
                *reinterpret_cast<uint4*>(&smem_A[buf][row][col]) =
                    *reinterpret_cast<const uint4*>(&A_bf16[(m_start + row) * K + k_base + col]);
            } else {
                #pragma unroll
                for (int i = 0; i < 8; ++i) {
                    smem_A[buf][row][col + i] =
                        (row < valid_m && (k_base + col + i) < K)
                            ? A_bf16[(m_start + row) * K + k_base + col + i]
                            : 0;
                }
            }
        }
        // Load B: 64 x 32 uint16 = 2048 elems -> 16 elems (2 x uint4) per thread
        {
            int base_elem = tid * 16;
            #pragma unroll
            for (int half = 0; half < 2; ++half) {
                int elem_idx = base_elem + half * 8;
                int n_local = elem_idx / BLOCK_K;
                int k_local = elem_idx % BLOCK_K;
                int n_global = n_start + n_local;
                if (n_global < N && (k_base + k_local + 7) < K) {
                    *reinterpret_cast<uint4*>(&smem_B[buf][n_local][k_local]) =
                        *reinterpret_cast<const uint4*>(&B_expert[n_global * K + k_base + k_local]);
                } else {
                    #pragma unroll
                    for (int i = 0; i < 8; ++i) {
                        smem_B[buf][n_local][k_local + i] =
                            (n_global < N && (k_base + k_local + i) < K)
                                ? B_expert[n_global * K + k_base + k_local + i]
                                : 0;
                    }
                }
            }
        }
    };

    if (num_k_tiles > 0) {
        load_tile(0, 0);
        __syncthreads();
    }

    for (int kt = 0; kt < num_k_tiles; ++kt) {
        int cur_buf = kt & 1;
        int next_buf = cur_buf ^ 1;

        if (kt + 1 < num_k_tiles) {
            load_tile(next_buf, (kt + 1) * BLOCK_K);
        }

        // Two K-steps of 16x16x16 BF16 WMMA across BLOCK_K=32
        #pragma unroll
        for (int ks = 0; ks < BLOCK_K; ks += 16) {
            v8s frag_a;
            v8s frag_b0;
            v8s frag_b1;

            int a_row = wave_m_offset + (lane_id % 16);
            int k_sub = ks + (lane_id / 16) * 8;

            int b_col0 = wave_n_offset + (lane_id % 16);
            int b_col1 = wave_n_offset + 16 + (lane_id % 16);

            #pragma unroll
            for (int i = 0; i < 8; ++i) {
                frag_a[i]  = static_cast<short>(smem_A[cur_buf][a_row][k_sub + i]);
                frag_b0[i] = static_cast<short>(smem_B[cur_buf][b_col0][k_sub + i]);
                frag_b1[i] = static_cast<short>(smem_B[cur_buf][b_col1][k_sub + i]);
            }

#if defined(RDNA4_WMMA_AVAILABLE)
            acc0 = __builtin_amdgcn_wmma_f32_16x16x16_bf16_w32_gfx12(frag_a, frag_b0, acc0);
            acc1 = __builtin_amdgcn_wmma_f32_16x16x16_bf16_w32_gfx12(frag_a, frag_b1, acc1);
#endif
        }

        __syncthreads();
    }

    // Verified RDNA4 Wave32 WMMA output lane mapping:
    //   col = lane_id % 16
    //   row = (lane_id / 16) * 8 + j  (j = 0..7)
    const int out_col_local = lane_id % 16;
    const int out_row_base  = (lane_id / 16) * 8;

    #pragma unroll
    for (int j = 0; j < 8; ++j) {
        int r_local = wave_m_offset + out_row_base + j;
        if (r_local < valid_m) {
            int global_row = m_start + r_local;

            int c0 = n_start + wave_n_offset + out_col_local;
            if (c0 < N) {
                __hip_bfloat16 bf = __float2bfloat16(acc0[j]);
                C_bf16[global_row * N + c0] = *reinterpret_cast<uint16_t*>(&bf);
            }

            int c1 = n_start + wave_n_offset + 16 + out_col_local;
            if (c1 < N) {
                __hip_bfloat16 bf = __float2bfloat16(acc1[j]);
                C_bf16[global_row * N + c1] = *reinterpret_cast<uint16_t*>(&bf);
            }
        }
    }
}

/*
 * Fused SiLU-and-Mul for MoE Gate/Up projection output:
 *   input:  [M, 2 * I] BF16 -> output: [M, I] BF16
 */
__global__ void qwen4_gfx1201_silu_and_mul_bf16_kernel(
    const __hip_bfloat16* __restrict__ in,
    __hip_bfloat16* __restrict__ out,
    int M,
    int I) {
    int idx = blockIdx.x * blockDim.x + threadIdx.x;
    int total = M * I;
    if (idx >= total) return;
    int m = idx / I;
    int col = idx % I;
    float gate = __bfloat162float(in[m * (2 * I) + col]);
    float up   = __bfloat162float(in[m * (2 * I) + I + col]);
    float silu = gate / (1.0f + __expf(-gate));
    out[idx] = __float2bfloat16(silu * up);
}

torch::Tensor launch_qwen4_bf16_moe_gemm(
    torch::Tensor A_bf16,
    torch::Tensor B_bf16,
    torch::Tensor expert_ids,
    torch::Tensor token_offsets,
    int64_t N) {

    TORCH_CHECK(A_bf16.dtype() == torch::kBFloat16, "A_bf16 must be bfloat16");
    TORCH_CHECK(B_bf16.dtype() == torch::kBFloat16, "B_bf16 must be bfloat16");

    const int total_tokens = A_bf16.size(0);
    const int K = A_bf16.size(1);
    const int num_blocks = expert_ids.size(0);

    auto C_bf16 = torch::empty({total_tokens, N},
        torch::TensorOptions().dtype(torch::kBFloat16).device(A_bf16.device()));

    dim3 grid(num_blocks, (N + 63) / 64);
    dim3 block(128);

    hipLaunchKernelGGL(
        (qwen4_gfx1201_bf16_moe_gemm_kernel<32, 64, 32>),
        grid, block, 0, 0,
        reinterpret_cast<const uint16_t*>(A_bf16.data_ptr<at::BFloat16>()),
        reinterpret_cast<const uint16_t*>(B_bf16.data_ptr<at::BFloat16>()),
        expert_ids.data_ptr<int32_t>(),
        token_offsets.data_ptr<int32_t>(),
        reinterpret_cast<uint16_t*>(C_bf16.data_ptr<at::BFloat16>()),
        K, static_cast<int>(N)
    );

    return C_bf16;
}

torch::Tensor launch_qwen4_silu_and_mul_bf16(torch::Tensor gate_up) {
    TORCH_CHECK(gate_up.dtype() == torch::kBFloat16, "gate_up must be bfloat16");
    const int M = gate_up.size(0);
    const int I = gate_up.size(1) / 2;
    auto out = torch::empty({M, I}, gate_up.options());
    int total = M * I;
    int threads = 256;
    int blocks = (total + threads - 1) / threads;
    hipLaunchKernelGGL(
        qwen4_gfx1201_silu_and_mul_bf16_kernel,
        dim3(blocks), dim3(threads), 0, 0,
        reinterpret_cast<const __hip_bfloat16*>(gate_up.data_ptr<at::BFloat16>()),
        reinterpret_cast<__hip_bfloat16*>(out.data_ptr<at::BFloat16>()),
        M, I
    );
    return out;
}
