"""ram_buffer — RAM-only buffering, memory pool coordination, and tmpfs RAM staging.

Provides:
  - is_tmpfs_path / assert_ram_tmpfs / resolve_ram_staging_root / ram_temp_dir:
    Verifies that the intermediate processing workspace is genuinely backed by
    Linux tmpfs/ramfs (never silently falling back to disk).
  - MemoryManager: Global, byte-based RAM accounting coordinated across Celery
    worker processes via Redis (with lease TTLs so killed/crashed workers cannot
    leak allocations permanently). Falls back to thread-safe local accounting
    when Redis is unavailable during offline unit testing.
  - SpooledCandidateBuffer (aliased as RamCandidateBuffer): Pure in-memory
    candidate container backed by io.BytesIO (never spills to disk via
    SpooledTemporaryFile). Enforces MemoryManager lease budget strictly and
    releases its RAM lease on close.
  - LocalStagingManager (aliased as RamStagingManager): Manages the dedicated
    RAM-backed tmpfs staging directory for intermediate processing, tracking
    tmpfs + cgroup memory usage and enforcing high-water (80%) and resume (65%)
    backpressure without disk fallback.
  - persist_download_source_file / ensure_ram_staged_asset: Keeps permanent
    NVMe download references intact and reconstructs RAM workspace files from
    permanent download storage on retry or container restart.
"""

from __future__ import annotations

import contextlib
import hashlib
import io
import logging
import os
import shutil
import threading
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterator

from PIL import Image

from app.core.config import Settings, get_settings
from app.core.redis_client import get_redis

logger = logging.getLogger(__name__)

# Redis keys for distributed RAM accounting
_REDIS_RAM_ALLOCATED_KEY = "storage:ram:allocated_bytes"
_REDIS_RAM_LEASE_PREFIX = "storage:ram:lease:"
_REDIS_RAM_ACTIVE_LEASES_SET = "storage:ram:active_leases"
_REDIS_STAGING_BACKPRESSURE_KEY = "storage:staging:backpressure"

DEFAULT_LEASE_TTL_S = 120
_TMPFS_FS_TYPES = frozenset({"tmpfs", "ramfs"})


class RAMBudgetExceededError(RuntimeError):
    """Raised when the global RAM buffer quota is exhausted and cannot be allocated within timeout."""


class StagingBackpressureError(RuntimeError):
    """Raised or used to signal that RAM staging is above high watermark (80%)."""


def is_tmpfs_path(path: Path) -> bool:
    """Return True if `path` (or its nearest existing ancestor) resides on tmpfs/ramfs."""
    target = Path(path).resolve()
    probe = target
    while not probe.exists() and probe != probe.parent:
        probe = probe.parent

    try:
        mounts_path = Path("/proc/mounts")
        if mounts_path.exists():
            best_len = -1
            best_fstype = None
            probe_str = str(probe)
            for line in mounts_path.read_text(encoding="utf-8", errors="replace").splitlines():
                parts = line.split()
                if len(parts) < 3:
                    continue
                mount_point = parts[1].replace("\\040", " ")
                fs_type = parts[2]
                if probe_str == mount_point or (
                    mount_point == "/" or probe_str.startswith(mount_point.rstrip("/") + "/")
                ):
                    if len(mount_point) > best_len:
                        best_len = len(mount_point)
                        best_fstype = fs_type
            if best_fstype is not None:
                return best_fstype in _TMPFS_FS_TYPES
    except Exception as exc:
        logger.debug("Could not inspect /proc/mounts for %s: %s", path, exc)

    return False


def resolve_ram_staging_root(
    settings: Settings | None = None,
    explicit_path: Path | None = None,
) -> Path:
    """Resolve the RAM-only staging root from explicit override or Settings."""
    if explicit_path is not None:
        return Path(explicit_path).resolve()
    cfg = settings or get_settings()
    ram_path = getattr(cfg, "ram_staging_path", None)
    local_path = getattr(cfg, "local_staging_path", None)

    if os.environ.get("RAM_STAGING_PATH") or (
        ram_path is not None and Path(ram_path) != Path("./ram_staging")
    ):
        return Path(ram_path).resolve()
    if os.environ.get("LOCAL_STAGING_PATH") or (
        local_path is not None and Path(local_path) != Path("./staging")
    ):
        return Path(local_path).resolve()
    return Path(ram_path or local_path or "./ram_staging").resolve()


def assert_ram_tmpfs(path: Path, settings: Settings | None = None) -> None:
    """Fail closed when REQUIRE_RAM_TMPFS is enabled and `path` is not tmpfs/ramfs."""
    cfg = settings or get_settings()
    if getattr(cfg, "require_ram_tmpfs", False) and not is_tmpfs_path(path):
        raise RuntimeError(
            f"RAM staging path '{path}' is NOT backed by tmpfs/ramfs; "
            "disk-backed fallback is disabled (REQUIRE_RAM_TMPFS=true)."
        )


def ram_temp_dir(settings: Settings | None = None) -> Path:
    """Return a temporary sub-directory inside the verified RAM staging root."""
    cfg = settings or get_settings()
    root = resolve_ram_staging_root(cfg)
    assert_ram_tmpfs(root, cfg)
    tmp_dir = root / "_tmp"
    tmp_dir.mkdir(parents=True, exist_ok=True)
    return tmp_dir


def get_container_memory_pressure() -> tuple[int, int, float] | None:
    """Return (used_bytes, limit_bytes, fraction) from cgroups v2/v1 or /proc/meminfo."""
    try:
        cg_cur = Path("/sys/fs/cgroup/memory.current")
        cg_max = Path("/sys/fs/cgroup/memory.max")
        if cg_cur.exists() and cg_max.exists():
            used = int(cg_cur.read_text().strip())
            max_raw = cg_max.read_text().strip()
            if max_raw != "max":
                limit = int(max_raw)
                if limit > 0:
                    # File/slab caches from NAS walks are reclaimable, unlike
                    # anonymous allocations and tmpfs pages backing live images.
                    stats_path = Path("/sys/fs/cgroup/memory.stat")
                    if stats_path.exists():
                        try:
                            stats = dict(
                                (key, int(value))
                                for key, value in (
                                    line.split() for line in stats_path.read_text().splitlines()
                                )
                            )
                            reclaimable = stats.get("inactive_file", 0) + stats.get("slab_reclaimable", 0)
                            non_reclaimable = sum(stats.get(key, 0) for key in ("anon", "shmem", "slab_unreclaimable"))
                            used = max(non_reclaimable, used - reclaimable)
                        except (OSError, ValueError):
                            pass  # Keep raw usage if optional statistics cannot be read.
                    return used, limit, used / float(limit)
    except Exception:
        pass

    try:
        meminfo = Path("/proc/meminfo")
        if meminfo.exists():
            vals: dict[str, int] = {}
            for line in meminfo.read_text().splitlines():
                if ":" not in line:
                    continue
                k, rest = line.split(":", 1)
                toks = rest.strip().split()
                if toks and toks[0].isdigit():
                    vals[k] = int(toks[0]) * 1024
            total = vals.get("MemTotal", 0)
            avail = vals.get("MemAvailable", 0)
            if total > 0 and avail >= 0:
                used = max(0, total - avail)
                return used, total, used / float(total)
    except Exception:
        pass
    return None


def _get_process_ram_budget(settings: Settings | None = None) -> int:
    cfg = settings or get_settings()
    return int(getattr(cfg, "ram_buffer_max_bytes", 2 * 1024 * 1024 * 1024))


# Lua script for atomic acquisition across distributed worker processes
_LUA_ACQUIRE = """
local current = tonumber(redis.call('GET', KEYS[1]) or '0')
local requested = tonumber(ARGV[1])
local max_limit = tonumber(ARGV[2])
local lease_id = ARGV[3]
local ttl = tonumber(ARGV[4])
local owner = ARGV[5]

if (current + requested) <= max_limit then
    redis.call('INCRBY', KEYS[1], requested)
    redis.call('SET', KEYS[2], tostring(requested) .. ':' .. tostring(owner), 'EX', ttl)
    redis.call('SADD', KEYS[3], lease_id)
    return 1
else
    return 0
end
"""

# Lua script for atomic release with ownership validation
_LUA_RELEASE = """
local lease_val = redis.call('GET', KEYS[2])
if lease_val then
    local separator = string.find(lease_val, ":")
    local size = tonumber(string.sub(lease_val, 1, separator - 1))
    local owner = string.sub(lease_val, separator + 1)

    local caller_owner = ARGV[2]
    if caller_owner and caller_owner ~= "" and owner ~= caller_owner then
        return -1
    end

    redis.call('DEL', KEYS[2])
    redis.call('SREM', KEYS[3], ARGV[1])
    local current = tonumber(redis.call('GET', KEYS[1]) or '0')
    local new_val = current - size
    if new_val < 0 then new_val = 0 end
    redis.call('SET', KEYS[1], new_val)
    return size
else
    redis.call('SREM', KEYS[3], ARGV[1])
    return 0
end
"""

# Lua script for extending lease TTL
_LUA_RENEW = """
local lease_val = redis.call('GET', KEYS[1])
if lease_val then
    local separator = string.find(lease_val, ":")
    local owner = string.sub(lease_val, separator + 1)
    local caller_owner = ARGV[2]
    if caller_owner and caller_owner ~= "" and owner ~= caller_owner then
        return -1
    end
    redis.call('EXPIRE', KEYS[1], tonumber(ARGV[1]))
    return 1
else
    return 0
end
"""


@dataclass
class MemoryLease:
    lease_id: str
    size_bytes: int
    created_at: float
    manager: MemoryManager
    owner_id: str = ""
    released: bool = False

    def release(self) -> int:
        if not self.released:
            self.released = True
            return self.manager.release(self)
        return 0

    def renew(self, ttl_s: int | None = None) -> bool:
        """Extends lease TTL to prevent premature expiration during long tasks."""
        if not self.released:
            return self.manager.renew(self, ttl_s)
        return False

    def __enter__(self) -> MemoryLease:
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        self.release()


class MemoryManager:
    """Byte-based RAM buffer budget manager.

    Coordinates globally across Celery worker processes via Redis atomic Lua scripts
    and per-lease TTL keys. If a worker process abruptly dies or is killed,
    orphaned lease keys expire automatically in Redis and are reconciled,
    preventing permanent budget leakage.
    """

    def __init__(
        self,
        max_bytes: int | None = None,
        lease_ttl_s: int = DEFAULT_LEASE_TTL_S,
        allow_local_fallback: bool | None = None,
    ):
        self.settings: Settings = get_settings()
        self.max_bytes: int = (
            max_bytes if max_bytes is not None else _get_process_ram_budget(self.settings)
        )
        self.lease_ttl_s: int = lease_ttl_s
        self.owner_id: str = f"{os.getpid()}_{uuid.uuid4().hex[:6]}"
        if allow_local_fallback is not None:
            self.allow_local_fallback = allow_local_fallback
        else:
            self.allow_local_fallback = bool(os.environ.get("PYTEST_CURRENT_TEST"))

        self._local_lock = threading.Lock()
        self._local_allocated: int = 0
        self._local_leases: dict[str, tuple[int, str]] = {}

    def _get_redis_safe(self):
        try:
            client = get_redis()
            client.ping()
            return client
        except Exception:
            return None

    def acquire(self, size_bytes: int, timeout_s: float = 30.0) -> MemoryLease:
        """Acquires a RAM lease for `size_bytes`.

        Blocks/waits up to `timeout_s` if current memory usage would exceed `max_bytes`.
        Raises `RAMBudgetExceededError` if quota cannot be fulfilled within `timeout_s`
        or if Redis is unavailable in production (fail-closed).
        """
        if size_bytes <= 0:
            return MemoryLease(
                lease_id=str(uuid.uuid4()),
                size_bytes=0,
                created_at=time.time(),
                manager=self,
                owner_id=self.owner_id,
            )

        if size_bytes > self.max_bytes:
            raise RAMBudgetExceededError(
                f"Requested allocation {size_bytes} bytes exceeds total global capacity {self.max_bytes} bytes"
            )

        deadline = time.monotonic() + timeout_s
        lease_id = str(uuid.uuid4())
        reconciled_once = False

        while True:
            r = self._get_redis_safe()
            if r is not None:
                allocated = self._acquire_redis(r, lease_id, size_bytes)
                if allocated:
                    return MemoryLease(
                        lease_id=lease_id,
                        size_bytes=size_bytes,
                        created_at=time.time(),
                        manager=self,
                        owner_id=self.owner_id,
                    )
                if not reconciled_once:
                    reconciled_once = True
                    self.reconcile_leases()
                    if self._acquire_redis(r, lease_id, size_bytes):
                        return MemoryLease(
                            lease_id=lease_id,
                            size_bytes=size_bytes,
                            created_at=time.time(),
                            manager=self,
                            owner_id=self.owner_id,
                        )
            elif self.allow_local_fallback:
                allocated = self._acquire_local(lease_id, size_bytes)
                if allocated:
                    return MemoryLease(
                        lease_id=lease_id,
                        size_bytes=size_bytes,
                        created_at=time.time(),
                        manager=self,
                        owner_id=self.owner_id,
                    )
            else:
                raise RAMBudgetExceededError(
                    "Redis coordination is unavailable and local fallback is disabled in production. "
                    "Failing closed to prevent unbounded RAM usage across worker processes."
                )

            if time.monotonic() >= deadline:
                current_used = self.get_allocated_bytes()
                raise RAMBudgetExceededError(
                    f"RAM buffer budget full: cannot allocate {size_bytes} bytes within {timeout_s}s. "
                    f"Current usage: {current_used}/{self.max_bytes} bytes"
                )

            time.sleep(0.05)

    def _acquire_redis(self, r, lease_id: str, size_bytes: int) -> bool:
        lease_key = f"{_REDIS_RAM_LEASE_PREFIX}{lease_id}"
        keys = [_REDIS_RAM_ALLOCATED_KEY, lease_key, _REDIS_RAM_ACTIVE_LEASES_SET]
        args = [size_bytes, self.max_bytes, lease_id, self.lease_ttl_s, self.owner_id]
        try:
            res = r.eval(_LUA_ACQUIRE, len(keys), *keys, *args)
            return bool(res == 1)
        except Exception as e:
            if self.allow_local_fallback:
                logger.warning(f"Redis memory allocation error: {e}, falling back to local lock")
                return self._acquire_local(lease_id, size_bytes)
            logger.error(f"Redis memory allocation failed: {e}")
            return False

    def _acquire_local(self, lease_id: str, size_bytes: int) -> bool:
        with self._local_lock:
            if self._local_allocated + size_bytes <= self.max_bytes:
                self._local_allocated += size_bytes
                self._local_leases[lease_id] = (size_bytes, self.owner_id)
                return True
            return False

    def release(self, lease: MemoryLease) -> int:
        """Releases the memory reserved by `lease` after validating ownership."""
        if lease.size_bytes <= 0:
            return 0

        r = self._get_redis_safe()
        if r is not None:
            lease_key = f"{_REDIS_RAM_LEASE_PREFIX}{lease.lease_id}"
            keys = [_REDIS_RAM_ALLOCATED_KEY, lease_key, _REDIS_RAM_ACTIVE_LEASES_SET]
            args = [lease.lease_id, lease.owner_id]
            try:
                freed = r.eval(_LUA_RELEASE, len(keys), *keys, *args)
                if freed == -1:
                    raise PermissionError(
                        f"Cannot release lease {lease.lease_id}: ownership mismatch (owned by another worker)"
                    )
                return int(freed or 0)
            except PermissionError:
                raise
            except Exception as e:
                logger.warning(f"Redis memory release error: {e}, releasing locally")

        with self._local_lock:
            stored = self._local_leases.get(lease.lease_id)
            if stored is not None:
                size, owner = stored
                if lease.owner_id and owner and lease.owner_id != owner:
                    raise PermissionError(
                        f"Cannot release lease {lease.lease_id}: ownership mismatch (local)"
                    )
                self._local_leases.pop(lease.lease_id)
                self._local_allocated = max(0, self._local_allocated - size)
                return size
            return 0

    def renew(self, lease: MemoryLease, ttl_s: int | None = None) -> bool:
        """Renews the lease TTL in Redis to support long tasks."""
        if lease.size_bytes <= 0:
            return True
        ttl = ttl_s or self.lease_ttl_s
        r = self._get_redis_safe()
        if r is not None:
            lease_key = f"{_REDIS_RAM_LEASE_PREFIX}{lease.lease_id}"
            keys = [lease_key]
            args = [ttl, lease.owner_id]
            try:
                res = r.eval(_LUA_RENEW, len(keys), *keys, *args)
                return bool(res == 1)
            except Exception as e:
                logger.warning(f"Failed to renew lease {lease.lease_id}: {e}")
                return False
        return True

    def get_allocated_bytes(self) -> int:
        """Returns the current number of allocated RAM bytes."""
        r = self._get_redis_safe()
        if r is not None:
            try:
                val = r.get(_REDIS_RAM_ALLOCATED_KEY)
                return int(val) if val is not None else 0
            except Exception:
                pass
        with self._local_lock:
            return self._local_allocated

    def reconcile_leases(self) -> int:
        """Reconciles Redis memory accounting by sweeping active leases whose TTL has expired."""
        r = self._get_redis_safe()
        if r is None:
            return self.get_allocated_bytes()

        try:
            active_ids = r.smembers(_REDIS_RAM_ACTIVE_LEASES_SET) or set()
            total_active = 0
            expired_ids = []

            for raw_id in active_ids:
                lid = raw_id.decode() if isinstance(raw_id, bytes) else str(raw_id)
                lease_key = f"{_REDIS_RAM_LEASE_PREFIX}{lid}"
                val = r.get(lease_key)
                if val is not None:
                    sval = val.decode() if isinstance(val, bytes) else str(val)
                    size_str = sval.split(":", 1)[0]
                    total_active += int(size_str)
                else:
                    expired_ids.append(lid)

            if expired_ids:
                r.srem(_REDIS_RAM_ACTIVE_LEASES_SET, *expired_ids)
                logger.info(f"[RAM RECONCILIATION] Cleaned up {len(expired_ids)} expired lease(s)")

            r.set(_REDIS_RAM_ALLOCATED_KEY, total_active)
            return total_active
        except Exception as e:
            logger.warning(f"Error during RAM lease reconciliation: {e}")
            return self.get_allocated_bytes()

    @contextlib.contextmanager
    def reserve(self, size_bytes: int, timeout_s: float = 30.0) -> Iterator[MemoryLease]:
        """Context manager for acquiring and safely releasing a RAM lease."""
        lease = self.acquire(size_bytes, timeout_s=timeout_s)
        try:
            yield lease
        finally:
            lease.release()


class SpooledCandidateBuffer:
    """Pure RAM-only candidate container backed by io.BytesIO.

    Never spills to disk (no SpooledTemporaryFile disk rollover).
    Acquires and enforces a MemoryLease for all bytes held in memory.
    Upon close(), the in-memory BytesIO buffer and RAM lease are released.
    """

    def __init__(
        self,
        memory_manager: MemoryManager | None = None,
        max_spool_bytes: int | None = None,
        initial_reservation: int = 1024 * 1024,
        timeout_s: float = 30.0,
    ):
        self.memory_manager = memory_manager or MemoryManager()
        self.max_spool_bytes = max_spool_bytes
        self._file = io.BytesIO()
        self.lease: MemoryLease = self.memory_manager.acquire(
            initial_reservation, timeout_s=timeout_s
        )
        self._aux_leases: list[MemoryLease] = []
        self.total_bytes: int = 0
        self._closed: bool = False

    @property
    def is_rolled_to_disk(self) -> bool:
        """Always False: RAM-only buffer never spills to disk."""
        return False

    @property
    def reserved_bytes(self) -> int:
        return self.lease.size_bytes + sum(l.size_bytes for l in self._aux_leases)

    def write(self, data: bytes) -> int:
        if self._closed:
            raise ValueError("I/O operation on closed RamCandidateBuffer")
        new_total = self.total_bytes + len(data)
        reserved = self.reserved_bytes
        if new_total > reserved:
            extra = new_total - reserved
            extra_lease = self.memory_manager.acquire(extra, timeout_s=30.0)
            self._aux_leases.append(extra_lease)
        n = self._file.write(data)
        self.total_bytes = new_total
        return n

    def load_from_path(self, path: Path, chunk_size: int = 65536) -> int:
        """Read a permanently stored file into this RAM-only buffer."""
        with open(path, "rb") as f_in:
            while chunk := f_in.read(chunk_size):
                self.write(chunk)
        self._file.seek(0)
        return self.total_bytes

    def seek(self, offset: int, whence: int = 0) -> int:
        return self._file.seek(offset, whence)

    def read(self, size: int = -1) -> bytes:
        return self._file.read(size)

    def get_bytes(self) -> bytes:
        """Reads all bytes without changing the caller's logical position."""
        pos = self._file.tell()
        self._file.seek(0)
        content = self._file.read()
        self._file.seek(pos)
        return content

    def to_pil_image(self) -> Image.Image:
        """Opens and returns a PIL Image directly from the in-memory stream."""
        self._file.seek(0)
        return Image.open(self._file)

    def validate_image(self, min_w: int = 64, min_h: int = 64) -> tuple[int, int]:
        """Validates image integrity and resolution directly from RAM without disk writes."""
        self._file.seek(0)
        try:
            with Image.open(self._file) as img:
                img.verify()
        except Exception as e:
            raise ValueError(f"Corrupt or unreadable image stream: {e}") from e

        self._file.seek(0)
        with Image.open(self._file) as img:
            width, height = img.size

        if width < min_w or height < min_h:
            raise ValueError(f"Image {width}x{height} below minimum resolution {min_w}x{min_h}")
        return width, height

    def compute_sha256(self) -> str:
        """Computes SHA256 checksum streaming from RAM without intermediate disk saving."""
        pos = self._file.tell()
        self._file.seek(0)
        h = hashlib.sha256()
        while chunk := self._file.read(65536):
            h.update(chunk)
        self._file.seek(pos)
        return h.hexdigest()

    def compute_phash(self) -> str | None:
        """Computes perceptual hash (pHash) directly from in-memory PIL image."""
        try:
            import imagehash

            self._file.seek(0)
            with Image.open(self._file) as img:
                return str(imagehash.phash(img))
        except Exception as e:
            logger.debug(f"pHash calculation failed on buffer: {e}")
            return None

    def compute_clip_embedding(self) -> list[float] | None:
        """Computes normalized CLIP embedding directly from in-memory PIL image."""
        try:
            import torch
            from app.curation.services.standardization_service import _load_clip_model

            model, preprocess, device = _load_clip_model()
            self._file.seek(0)
            with Image.open(self._file) as img:
                image_input = preprocess(img.convert("RGB")).unsqueeze(0).to(device)
            with torch.no_grad():
                features = model.encode_image(image_input)
                features = features / features.norm(dim=-1, keepdim=True)
            return features.squeeze(0).cpu().tolist()
        except Exception as e:
            logger.debug(f"CLIP embedding failed on buffer: {e}")
            return None

    def stage_to_file(self, dest_path: Path) -> Path:
        """Atomically writes RAM buffer contents to destination path."""
        dest_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = dest_path.with_suffix(f"{dest_path.suffix}.tmp_{uuid.uuid4().hex[:8]}")
        self._file.seek(0)
        try:
            with open(tmp_path, "wb") as f_out:
                shutil.copyfileobj(self._file, f_out)
            tmp_path.replace(dest_path)
        except Exception:
            tmp_path.unlink(missing_ok=True)
            raise
        return dest_path

    def close(self):
        """Closes the in-memory buffer and releases the global RAM leases."""
        if not self._closed:
            self._closed = True
            try:
                self._file.close()
            finally:
                try:
                    self.lease.release()
                finally:
                    for aux in self._aux_leases:
                        aux.release()
                    self._aux_leases.clear()

    def __enter__(self) -> SpooledCandidateBuffer:
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        self.close()


RamCandidateBuffer = SpooledCandidateBuffer


class LocalStagingManager:
    """Manages the dedicated RAM-backed (tmpfs) staging workspace and backpressure.

    Directory structure (all inside tmpfs):
      {ram_staging_path}/job_{job_id}/batch_{batch_index}/images/{asset_id}.ext
      {ram_staging_path}/job_{job_id}/batch_{batch_index}/manifest.json

    Backpressure:
      - High watermark (default 80%): pauses/throttles new candidate processing & downloads.
      - Resume watermark (default 65%): resumes once staged batches are persisted/cleaned.
      - Never falls back to permanent disk when RAM capacity is full.
    """

    _shared_backpressure: bool = False
    _lock = threading.Lock()

    def __init__(self, staging_path: Path | None = None, max_bytes: int | None = None):
        self.settings = get_settings()
        self.staging_path = resolve_ram_staging_root(self.settings, staging_path)

        if max_bytes is not None:
            self.max_bytes = max_bytes
        elif os.environ.get("RAM_STAGING_MAX_BYTES") or (
            getattr(self.settings, "ram_staging_max_bytes", None) is not None
            and not os.environ.get("LOCAL_STAGING_MAX_BYTES")
        ):
            self.max_bytes = int(self.settings.ram_staging_max_bytes)
        else:
            self.max_bytes = int(self.settings.local_staging_max_bytes)

        self.high_watermark = float(
            getattr(self.settings, "ram_staging_high_watermark", self.settings.local_staging_high_watermark)
        )
        self.resume_watermark = float(
            getattr(self.settings, "ram_staging_resume_watermark", self.settings.local_staging_resume_watermark)
        )

        if staging_path is None:
            assert_ram_tmpfs(self.staging_path, self.settings)

        self.staging_path.mkdir(parents=True, exist_ok=True)

    def _get_redis_safe(self):
        try:
            client = get_redis()
            client.ping()
            return client
        except Exception:
            return None

    def get_staging_disk_usage(self) -> tuple[int, float]:
        """Calculates bytes currently used in the RAM staging workspace and usage fraction."""
        staging_size = 0
        if not self.staging_path.exists():
            raise FileNotFoundError(f"RAM staging path {self.staging_path} does not exist")

        for root, _, files in os.walk(self.staging_path):
            for f in files:
                try:
                    staging_size += os.path.getsize(os.path.join(root, f))
                except OSError:
                    pass

        is_tmpfs = is_tmpfs_path(self.staging_path)
        effective_used = staging_size
        effective_max = self.max_bytes

        try:
            total_fs, used_fs, free_fs = shutil.disk_usage(self.staging_path)
            if is_tmpfs and total_fs > 0:
                effective_used = max(staging_size, used_fs)
                effective_max = min(self.max_bytes, total_fs) if self.max_bytes > 0 else total_fs
                min_free_reserve = min(64 * 1024 * 1024, max(1, int(total_fs * 0.10)))
                if free_fs < min_free_reserve:
                    return effective_used, 0.99
            elif not is_tmpfs and total_fs > 0:
                if free_fs < 2 * 1024 * 1024 * 1024:
                    return effective_used, 0.99
        except OSError:
            pass

        if effective_max <= 0:
            return effective_used, 1.0

        quota_fraction = effective_used / float(effective_max)

        # Also respect container cgroup/host memory pressure to prevent OOM crashes
        if not os.environ.get("PYTEST_CURRENT_TEST"):
            pressure = get_container_memory_pressure()
            if pressure is not None:
                _, _, mem_frac = pressure
                if mem_frac >= 0.90:
                    quota_fraction = max(quota_fraction, mem_frac)

        return effective_used, quota_fraction

    get_staging_usage = get_staging_disk_usage

    def is_staging_backpressure_active(self) -> bool:
        """Evaluates RAM staging backpressure with hysteresis:

        Triggers at >= high_watermark (80%), clears only when <= resume_watermark (65%).
        Fails safely (returns True) if staging metrics are unavailable or tmpfs check fails.
        """
        try:
            _, fraction = self.get_staging_disk_usage()
            if fraction is None or not (0.0 <= fraction <= 10.0):
                logger.error("[RAM BACKPRESSURE] Invalid RAM usage fraction. Failing safely with backpressure active.")
                return True
        except Exception as e:
            logger.error(f"[RAM BACKPRESSURE] Failed to inspect RAM staging usage: {e}. Failing safely with backpressure active.")
            return True

        marker_file = self.staging_path / ".staging_backpressure_active"
        r = self._get_redis_safe()
        with LocalStagingManager._lock:
            currently_active = LocalStagingManager._shared_backpressure
        if r is not None:
            try:
                currently_active = bool(r.exists(_REDIS_STAGING_BACKPRESSURE_KEY))
                with LocalStagingManager._lock:
                    LocalStagingManager._shared_backpressure = currently_active
            except Exception:
                pass
        elif marker_file.exists():
            currently_active = True
            with LocalStagingManager._lock:
                LocalStagingManager._shared_backpressure = True

        if fraction >= self.high_watermark:
            with LocalStagingManager._lock:
                LocalStagingManager._shared_backpressure = True
            try:
                marker_file.touch(exist_ok=True)
            except Exception:
                pass
            if not currently_active:
                logger.warning(
                    f"[RAM BACKPRESSURE] RAM staging usage ({fraction * 100:.1f}%) "
                    f"exceeded high watermark ({self.high_watermark * 100:.0f}%). Throttling/pausing processing."
                )
            if r is not None:
                try:
                    r.set(_REDIS_STAGING_BACKPRESSURE_KEY, "1")
                except Exception:
                    pass
            return True

        if fraction <= self.resume_watermark:
            with LocalStagingManager._lock:
                LocalStagingManager._shared_backpressure = False
            try:
                if marker_file.exists():
                    marker_file.unlink()
            except Exception:
                pass
            if currently_active:
                logger.info(
                    f"[RAM BACKPRESSURE] RAM staging usage dropped to ({fraction * 100:.1f}%) "
                    f"<= resume watermark ({self.resume_watermark * 100:.0f}%). Resuming processing."
                )
            if r is not None:
                try:
                    r.delete(_REDIS_STAGING_BACKPRESSURE_KEY)
                except Exception:
                    pass
            return False

        return currently_active

    def wait_for_ram_capacity(
        self,
        required_bytes: int = 0,
        timeout_s: float = 60.0,
        poll_interval_s: float = 0.25,
    ) -> None:
        """Throttle caller until RAM staging has capacity for `required_bytes`.

        Raises StagingBackpressureError on timeout (never falls back to disk).
        """
        deadline = time.monotonic() + max(0.0, timeout_s)
        while True:
            backpressure = self.is_staging_backpressure_active()
            used, _ = self.get_staging_disk_usage()
            fits = (self.max_bytes <= 0) or ((used + max(0, required_bytes)) <= self.max_bytes)
            if not backpressure and fits:
                return
            if time.monotonic() >= deadline:
                raise StagingBackpressureError(
                    f"RAM staging capacity exhausted ({used}/{self.max_bytes} bytes used, "
                    f"requested {required_bytes} bytes); refusing disk fallback."
                )
            time.sleep(poll_interval_s)

    def get_batch_staging_dir(self, job_id: uuid.UUID, batch_index: int) -> Path:
        """Returns the isolated RAM staging folder for a specific batch."""
        return self.staging_path / f"job_{job_id}" / f"batch_{batch_index:03d}"

    def stage_accepted_image(
        self,
        job_id: uuid.UUID,
        batch_index: int,
        asset_id: uuid.UUID,
        file_ext: str,
        source: SpooledCandidateBuffer | bytes | Path,
    ) -> Path:
        """Atomically stages an accepted asset into RAM-only tmpfs staging:

        {ram_staging_path}/job_{job_id}/batch_{batch_index}/images/{asset_id}.ext
        """
        ext = f".{file_ext.lstrip('.')}" if file_ext else ".jpg"
        batch_dir = self.get_batch_staging_dir(job_id, batch_index)
        images_dir = batch_dir / "images"
        images_dir.mkdir(parents=True, exist_ok=True)

        dest_path = images_dir / f"{asset_id}{ext}"

        if isinstance(source, SpooledCandidateBuffer):
            source.stage_to_file(dest_path)
        elif isinstance(source, Path):
            tmp_path = dest_path.with_suffix(f"{dest_path.suffix}.tmp_{uuid.uuid4().hex[:8]}")
            shutil.copyfile(source, tmp_path)
            tmp_path.replace(dest_path)
        elif isinstance(source, (bytes, bytearray)):
            tmp_path = dest_path.with_suffix(f"{dest_path.suffix}.tmp_{uuid.uuid4().hex[:8]}")
            tmp_path.write_bytes(source)
            tmp_path.replace(dest_path)
        else:
            raise TypeError(f"Unsupported source type for staging: {type(source)}")

        return dest_path

    def cleanup_candidate(self, source: SpooledCandidateBuffer | Path | None) -> None:
        """Immediately cleans up temporary buffers or files for rejected or duplicate images."""
        if source is None:
            return
        if isinstance(source, SpooledCandidateBuffer):
            source.close()
        elif isinstance(source, Path) and source.exists():
            try:
                source.unlink()
            except OSError as e:
                logger.warning(f"Could not delete temporary candidate file {source}: {e}")

    def cleanup_batch_staging(self, job_id: uuid.UUID, batch_index: int) -> bool:
        """Deletes RAM staging directory for a batch and prunes empty parent job dir."""
        batch_dir = self.get_batch_staging_dir(job_id, batch_index)
        if not batch_dir.exists():
            return True

        try:
            shutil.rmtree(batch_dir)
        except OSError as e:
            logger.error(f"[RAM CLEANUP] Failed to remove batch RAM staging folder {batch_dir}: {e}")
            return False

        if batch_dir.exists():
            logger.error(f"[RAM CLEANUP] RAM staging directory still exists after deletion attempt: {batch_dir}")
            return False

        job_dir = batch_dir.parent
        try:
            if job_dir.exists() and not any(job_dir.iterdir()):
                job_dir.rmdir()
        except OSError:
            pass

        logger.info(f"[RAM CLEANUP] Confirmed removal of RAM staging for batch at {batch_dir}")
        return True

    def cleanup_job_staging(self, job_id: uuid.UUID | str) -> None:
        """Remove all RAM staging and transient SAM3 directories for a job."""
        job_str = str(job_id)
        for target in (
            self.staging_path / f"job_{job_str}",
            self.staging_path / "sam3_annotations" / job_str,
        ):
            if target.exists():
                shutil.rmtree(target, ignore_errors=True)


RamStagingManager = LocalStagingManager


def persist_download_source_file(
    job_id: uuid.UUID | str,
    asset_id: uuid.UUID | str,
    src_path: Path,
    *,
    subdir: str = "images",
    settings: Settings | None = None,
) -> Path:
    """Ensure a permanently downloaded source file is retained on NVMe under work_root/downloads.

    Uses zero-copy hardlink when src_path and work_root reside on the same filesystem,
    falling back to atomic copy otherwise.
    """
    cfg = settings or get_settings()
    src = Path(src_path)
    ext = src.suffix.lower() or ".jpg"
    dest_dir = Path(cfg.work_root).resolve() / "downloads" / f"job_{job_id}" / subdir
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest = dest_dir / f"{asset_id}{ext}"

    if dest.exists() and dest.stat().st_size > 0:
        return dest

    try:
        if src.resolve() == dest.resolve():
            return dest
    except OSError:
        pass

    tmp_dest = dest.with_suffix(f"{ext}.tmp_{uuid.uuid4().hex[:8]}")
    try:
        try:
            os.link(src, tmp_dest)
        except OSError:
            shutil.copy2(src, tmp_dest)
        tmp_dest.replace(dest)
    except Exception:
        tmp_dest.unlink(missing_ok=True)
        raise
    return dest


def ensure_ram_staged_asset(
    asset: Any,
    *,
    settings: Settings | None = None,
) -> Path | None:
    """Return a readable local path for `asset`, reconstructing it in RAM tmpfs from
    its permanent NVMe download source if RAM staging was wiped (e.g. restart/retry).
    """
    if asset is None or not getattr(asset, "nas_path", None):
        return None
    nas_path_str = str(asset.nas_path)
    if nas_path_str.startswith("nas://"):
        return None

    target = Path(nas_path_str)
    if target.is_file() and target.stat().st_size > 0:
        return target

    meta = getattr(asset, "asset_metadata", None) or {}
    dl_src_str = meta.get("download_source_path")
    if not dl_src_str:
        return None

    dl_src = Path(dl_src_str)
    if not dl_src.is_file() or dl_src.stat().st_size == 0:
        return None

    cfg = settings or get_settings()
    ram_root = resolve_ram_staging_root(cfg)
    assert_ram_tmpfs(ram_root, cfg)

    # Reconstruct into the target RAM staging path if it is inside ram_root,
    # otherwise allocate a fresh path under ram_root/reconstructed/.
    try:
        target.resolve().relative_to(ram_root)
        dest = target
    except ValueError:
        dest = ram_root / f"job_{asset.job_id}" / "reconstructed" / "images" / dl_src.name
        asset.nas_path = str(dest)

    mgr = LocalStagingManager(staging_path=ram_root)
    mgr.wait_for_ram_capacity(required_bytes=dl_src.stat().st_size, timeout_s=30.0)

    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(f"{dest.suffix}.tmp_{uuid.uuid4().hex[:8]}")
    try:
        shutil.copyfile(dl_src, tmp)
        tmp.replace(dest)
    except Exception:
        tmp.unlink(missing_ok=True)
        raise

    # Also reconstruct source annotation if recorded and missing
    dl_ann_str = meta.get("download_annotation_path")
    ann_target_str = getattr(asset, "annotation_nas_path", None)
    if dl_ann_str and ann_target_str and not str(ann_target_str).startswith("nas://"):
        dl_ann = Path(dl_ann_str)
        ann_target = Path(str(ann_target_str))
        if dl_ann.is_file() and not ann_target.is_file():
            ann_target.parent.mkdir(parents=True, exist_ok=True)
            ann_tmp = ann_target.with_suffix(f"{ann_target.suffix}.tmp_{uuid.uuid4().hex[:8]}")
            try:
                shutil.copyfile(dl_ann, ann_tmp)
                ann_tmp.replace(ann_target)
            except Exception:
                ann_tmp.unlink(missing_ok=True)

    logger.info(
        "[RAM RECONSTRUCT] Restored RAM staged file %s from permanent download %s",
        dest,
        dl_src,
    )
    return dest


def _prune_empty_download_parents(path: Path, downloads_root: Path) -> None:
    """Prune empty subdir (images/annotations) and job_<id> folders under downloads_root."""
    try:
        cur = path.parent.resolve()
        root_resolved = downloads_root.resolve()
        while cur != root_resolved:
            try:
                cur.relative_to(root_resolved)
            except ValueError:
                break
            if any(cur.iterdir()):
                break
            cur.rmdir()
            cur = cur.parent
    except OSError:
        pass


def cleanup_download_source_files(
    assets_or_metas: Any,
    *,
    settings: Settings | None = None,
) -> int:
    """Delete NVMe source files recorded in download_source_path / download_annotation_path.

    Only removes files located strictly under `<work_root>/downloads` so permanent
    dataset outputs or shared caches are never touched.
    """
    cfg = settings or get_settings()
    downloads_root = (Path(cfg.work_root).resolve() / "downloads").resolve()
    if not downloads_root.exists():
        return 0

    removed = 0
    for item in assets_or_metas or ():
        meta = item if isinstance(item, dict) else (getattr(item, "asset_metadata", None) or {})
        for key in ("download_source_path", "download_annotation_path"):
            raw = meta.get(key)
            if not raw:
                continue
            try:
                p = Path(str(raw)).resolve()
                p.relative_to(downloads_root)
            except (OSError, ValueError):
                continue
            try:
                if p.is_file() or p.is_symlink():
                    p.unlink(missing_ok=True)
                    removed += 1
                    _prune_empty_download_parents(p, downloads_root)
            except OSError:
                pass
    return removed


def cleanup_job_download_sources(
    job_id: uuid.UUID | str,
    *,
    settings: Settings | None = None,
) -> bool:
    """Remove the entire `<work_root>/downloads/job_<job_id>` directory immediately."""
    cfg = settings or get_settings()
    dl_dir = Path(cfg.work_root).resolve() / "downloads" / f"job_{job_id}"
    if dl_dir.exists():
        shutil.rmtree(dl_dir, ignore_errors=True)
        return not dl_dir.exists()
    return True
