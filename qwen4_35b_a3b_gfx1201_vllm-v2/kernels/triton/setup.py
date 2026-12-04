from setuptools import setup

setup(
    name="qwen4_gfx1201_triton",
    version="0.2.0",
    py_modules=[
        "qsa_sparse_gfx1201",
        "qsa_sparse_nvfp4_gfx1201",
        "gdn_wave32_autotune",
    ],
)
