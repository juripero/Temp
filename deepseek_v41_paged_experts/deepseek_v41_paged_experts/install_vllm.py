"""Install the matching AMD model and DSpark loader into a reviewed vLLM tree."""

import argparse
import hashlib
import os
import shutil
import tempfile
from pathlib import Path

MODEL = Path("vllm/models/deepseek_v41/amd/model.py")
DRAFT = Path("vllm/v1/worker/gpu/spec_decode/dspark/utils.py")
BASES = {
    "integration": {
        MODEL: {
            "b6b173415841ced1f3a27468287843d5b1a77a1950565bb4137148683ea383fc",
            "cf616a917ecd8696cb31966510998db7a052d834b8622fc3b7fe50eeeb3cd868",
            "c38e993e4641d004cb20be9ca1d1777537f0938b3d871937489e4c99131743a3",
            "4c49e47873352876e9073f29f14bf55753056a61059800e02d2713443fc16c56",
            "f4c8dd2bc9f644c3071ffe7eccb8201379490cdb7199dbd3813c4bec5d387ca0",
            # v0.5.1+gfx1201.paged (in-place upgrade)
            "1f8ca33395396f06a7f4b75c7ab547e26b6e0a92b78a430bb962d9253809525a",
        },
        DRAFT: {
            "8abcf4aa3240428881ee5210825df64fc851f21f6de139fd67cb00c0a6316198",
            # v0.5.1+gfx1201.paged (in-place upgrade)
            "58052dc2bbe3c30ae2fe35341dfa1fce34d2c83f98abdcbaf4282f1bef68063b",
        },
    },
    "integration/v0.34.0": {
        MODEL: {
            "d3570d307c6579ecc4246f071752fdb1d9bc6149cce3986cad4c70e2cea70be8",
            "066b7d60b6452b284bfdd88f9a5c20a16dea46719ced3cd12a7d6a3ab3380a7f",
            "3b1bb5c0c4c8d098eb701f46793c07c9d93d325dd0d3ae92f1dfca071514c27c",
            # v0.5.1+gfx1201.paged (in-place upgrade)
            "f660348d3f57de76afa44fa911426101e9c111568fd9e548dcf70971a74d7aeb",
        },
        DRAFT: {
            "49c08ff8de103b7eb07906bcff31bebf88c5cf532fd938a20ab46943b1d929d4",
            # v0.5.1+gfx1201.paged (in-place upgrade)
            "5adeffd301cb39418141a8f821e5873a69d5faaf237260876c284e2bab7e5d34",
        },
    },
}


def atomic_write(path, data):
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".expert-cache-")
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
        shutil.copymode(path, tmp)
        os.replace(tmp, path)
    finally:
        Path(tmp).unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--vllm-root", type=Path, required=True)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    root = args.vllm_root.resolve()
    package = Path(__file__).resolve().parent
    for path in (MODEL, DRAFT):
        if not (root / path).is_file():
            parser.error(f"Missing vLLM source {root / path}")
    current = {path: (root / path).read_bytes() for path in (MODEL, DRAFT)}
    for folder, hashes in BASES.items():
        new = {path: (package / folder / path).read_bytes() for path in current}
        if all(
            current[p] == new[p] or hashlib.sha256(current[p]).hexdigest() in hashes[p]
            for p in current
        ):
            break
    else:
        parser.error(
            "AMD model and DSpark loader do not match a reviewed vLLM revision. Both files are required."
        )
    changed = [p for p in current if current[p] != new[p]]
    for p in changed:
        compile(new[p], str(root / p), "exec")
    if not changed:
        print("Both integrations are already installed.")
        return
    if not args.apply:
        print(f"Compatible with {folder}. Use --apply to install both integrations.")
        return
    # Preflight both files before any replacement. Preserve byte-for-byte backups.
    for p in changed:
        dest = root / p
        digest = hashlib.sha256(current[p]).hexdigest()[:12]
        backup = dest.with_name(f"{dest.name}.before-expert-cache-{digest}")
        if backup.exists() and backup.read_bytes() != current[p]:
            parser.error(f"Refusing to overwrite different backup {backup}")
        if not backup.exists():
            shutil.copy2(dest, backup)
    written = []
    try:
        for p in changed:
            atomic_write(root / p, new[p])
            written.append(p)
    except BaseException:
        for p in reversed(written):
            atomic_write(root / p, current[p])
        raise
    print(f"Installed AMD model and DSpark loader from {folder} in {root}")


if __name__ == "__main__":
    main()
