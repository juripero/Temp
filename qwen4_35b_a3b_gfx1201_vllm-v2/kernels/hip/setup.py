from setuptools import setup
from torch.utils.cpp_extension import BuildExtension, CUDAExtension
import os

os.environ["PYTORCH_ROCM_ARCH"] = "gfx1201"
os.environ["GPU_ARCHS"] = "gfx1201"

setup(
    name="qwen4_gfx1201_ops",
    version="0.2.0",
    ext_modules=[
        CUDAExtension(
            name="qwen4_gfx1201_ops",
            sources=[
                "bindings.cpp",
                "qwen4_gfx1201_bf16_moe.hip",
                "qwen4_gfx1201_mxfp4_moe.hip",
            ],
            extra_compile_args={
                "cxx": ["-O3", "-std=c++17"],
                "nvcc": [
                    "-O3",
                    "-std=c++17",
                    "--offload-arch=gfx1201",
                    "-mcumode",
                    "-D__gfx1201__=1",
                ],
            },
        )
    ],
    cmdclass={"build_ext": BuildExtension},
)
