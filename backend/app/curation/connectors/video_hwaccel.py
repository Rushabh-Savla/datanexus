"""GPU VRAM availability check and FFmpeg NVDEC hardware acceleration helper."""

from __future__ import annotations

import ctypes.util
import logging
import subprocess
from functools import lru_cache

logger = logging.getLogger(__name__)


@lru_cache(maxsize=1)
def _nvdec_runtime_available() -> bool:
    """Return True if libnvcuvid is present and ffmpeg supports cuda hwaccel."""
    if ctypes.util.find_library("nvcuvid") is None:
        return False
    try:
        out = subprocess.run(
            ["ffmpeg", "-hide_banner", "-hwaccels"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        return "cuda" in (out.stdout or "").lower().split()
    except Exception:
        return False


def is_gpu_vram_active(min_free_mb: int = 512) -> bool:
    """Return True if an NVIDIA GPU is active with >= min_free_mb free VRAM and NVDEC support."""
    if not _nvdec_runtime_available():
        return False
    try:
        res = subprocess.run(
            ["nvidia-smi", "--query-gpu=memory.free", "--format=csv,noheader,nounits"],
            capture_output=True,
            text=True,
            timeout=5,
            check=True,
        )
        free_values = [int(line.strip()) for line in (res.stdout or "").splitlines() if line.strip().isdigit()]
        if not free_values:
            return False
        max_free = max(free_values)
        if max_free < min_free_mb:
            logger.info("[VIDEO HWACCEL] GPU free VRAM %d MiB < %d MiB; using CPU decoding.", max_free, min_free_mb)
            return False
        return True
    except Exception as exc:
        logger.debug("[VIDEO HWACCEL] GPU check failed (%s); using CPU decoding.", exc)
        return False


def ffmpeg_hwaccel_input_args(min_free_mb: int = 512) -> list[str]:
    """Return ['-hwaccel', 'cuda'] before '-i' when GPU VRAM is active, else []."""
    if is_gpu_vram_active(min_free_mb=min_free_mb):
        return ["-hwaccel", "cuda"]
    return []
