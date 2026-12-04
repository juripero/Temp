// SPDX-License-Identifier: Apache-2.0
// PyTorch Extension Bindings for Qwen4 RDNA4 (gfx1201) Wave32 WMMA Ops (BF16 + MXFP4)

#include <torch/extension.h>

torch::Tensor launch_qwen4_bf16_moe_gemm(
    torch::Tensor A_bf16,
    torch::Tensor B_bf16,
    torch::Tensor expert_ids,
    torch::Tensor token_offsets,
    int64_t N);

torch::Tensor launch_qwen4_silu_and_mul_bf16(torch::Tensor gate_up);

torch::Tensor launch_qwen4_mxfp4_moe_gemm(
    torch::Tensor A_fp8,
    torch::Tensor A_scale,
    torch::Tensor B_mxfp4,
    torch::Tensor B_ue8m0,
    torch::Tensor expert_ids,
    torch::Tensor token_offsets,
    int64_t N);

PYBIND11_MODULE(TORCH_EXTENSION_NAME, m) {
    m.def("bf16_moe_gemm_gfx1201", &launch_qwen4_bf16_moe_gemm,
          "Qwen4 RDNA4 (gfx1201) Wave32 Native BF16 WMMA MoE GEMM");
    m.def("silu_and_mul_bf16_gfx1201", &launch_qwen4_silu_and_mul_bf16,
          "Qwen4 RDNA4 (gfx1201) Fused SiLU-and-Mul BF16");
    m.def("mxfp4_moe_gemm_gfx1201", &launch_qwen4_mxfp4_moe_gemm,
          "Qwen4 RDNA4 (gfx1201) Wave32 Exact Per-32-Block MXFP4->FP8 WMMA MoE GEMM");
}
