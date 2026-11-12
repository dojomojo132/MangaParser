"""Дизер: Jarvis серпантин (t429 C-хелпер), порог, серый 8 бит."""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import numpy as np

_HERE = Path(__file__).resolve().parent
_CANDIDATES = [
    _HERE / ("jarvis.exe" if os.name == "nt" else "jarvis"),
    _HERE / "jarvis.exe",
    _HERE / "jarvis",
    Path("/workspace/mp/t429/build/jarvis"),
    Path("/workspace/mp/t449/wip/jarvis"),
]


def find_jarvis() -> Path | None:
    for p in _CANDIDATES:
        if p.is_file() and os.access(p, os.X_OK if os.name != "nt" else os.F_OK):
            return p
    return None


def compile_jarvis(src: Path | None = None, dest: Path | None = None) -> Path:
    src = src or (_HERE / "jarvis.c")
    if dest is None:
        dest = _HERE / ("jarvis.exe" if os.name == "nt" else "jarvis")
    if not src.is_file():
        raise FileNotFoundError(f"нет исходника Jarvis: {src}")
    cc = None
    for cand in ("gcc", "clang", "cc"):
        if _which(cand):
            cc = cand
            break
    if cc is None and os.name == "nt":
        for cand in ("gcc.exe", "clang.exe", "cl.exe"):
            if _which(cand):
                cc = cand
                break
    if cc is None:
        raise RuntimeError("нет компилятора C (gcc/clang/cl) для сборки jarvis")
    if Path(cc).name.lower().startswith("cl"):
        cmd = [cc, "/O2", "/nologo", str(src), f"/Fe:{dest}"]
    else:
        cmd = [cc, "-O3", "-o", str(dest), str(src)]
    subprocess.run(cmd, check=True)
    return dest


def _which(name: str) -> str | None:
    from shutil import which
    found = which(name)
    if found:
        return found
    extras = [
        Path(r"C:\msys64\ucrt64\bin") / name,
        Path(r"C:\msys64\ucrt64\bin") / f"{name}.exe",
        Path(r"C:\msys64\mingw64\bin") / name,
        Path(r"C:\msys64\mingw64\bin") / f"{name}.exe",
    ]
    for p in extras:
        if p.is_file():
            return str(p)
    return None


def ensure_jarvis() -> Path:
    p = find_jarvis()
    if p is not None:
        return p
    return compile_jarvis()


def threshold_dither(gray: np.ndarray, t: int = 127) -> np.ndarray:
    return np.where(gray > int(t), 255, 0).astype(np.uint8)


def jarvis_dither(gray: np.ndarray, helper: Path | None = None) -> np.ndarray:
    """Серпантин Jarvis–Judice–Ninke, u8 → 0/255. Тот же алгоритм, что t429/t434."""
    gray = np.ascontiguousarray(gray, dtype=np.uint8)
    helper = helper or ensure_jarvis()
    flags = 0
    if os.name == "nt":
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    p = subprocess.run(
        [str(helper), str(gray.shape[1]), str(gray.shape[0])],
        input=gray.tobytes(),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=True,
        creationflags=flags,
    )
    out = np.frombuffer(p.stdout, dtype=np.uint8).reshape(gray.shape)
    return out.copy()


def apply_dither(gray: np.ndarray, mode: str = "jarvis", threshold: int = 127) -> np.ndarray:
    mode = (mode or "jarvis").lower()
    if mode in ("gray", "none", "off"):
        return np.ascontiguousarray(gray, dtype=np.uint8)
    if mode in ("threshold", "thresh", "t"):
        return threshold_dither(gray, threshold)
    if mode in ("jarvis", "jjn"):
        return jarvis_dither(gray)
    raise ValueError(f"неизвестный режим дизера: {mode}")


def pack_bits_row(arr01: np.ndarray) -> bytes:
    h, w = arr01.shape
    pad = (8 - (w % 8)) % 8
    if pad:
        arr01 = np.pad(arr01, ((0, 0), (0, pad)), constant_values=0)
    return np.packbits(arr01, axis=1).tobytes()


if __name__ == "__main__":
    print("jarvis:", find_jarvis() or compile_jarvis(), file=sys.stderr)
