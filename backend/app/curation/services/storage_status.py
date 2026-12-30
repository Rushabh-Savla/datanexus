"""Read-only filesystem telemetry; never creates paths or changes backpressure."""
from datetime import datetime, timezone
from pathlib import Path
import shutil

from app.core.config import get_settings
from app.curation.storage.ram_buffer import is_tmpfs_path, resolve_ram_staging_root


def volume_status(path: Path) -> dict:
    path = Path(path).resolve()
    result = {"path": str(path), "available": False, "ram_backed": None,
              "total_bytes": None, "used_bytes": None, "free_bytes": None,
              "used_percent": None, "status": "unavailable"}
    try:
        if not path.is_dir():
            return result
        total, used, free = shutil.disk_usage(path)
        # Available space excludes filesystem reservations, so this matches df.
        percent = used / (used + free) * 100 if used + free else 0
        result.update(available=True, ram_backed=is_tmpfs_path(path),
                      total_bytes=total, used_bytes=used, free_bytes=free,
                      used_percent=round(percent, 1),
                      status="critical" if percent >= 90 else "warning" if percent >= 80 else "healthy")
    except OSError:
        pass
    return result


def get_storage_status() -> dict:
    settings = get_settings()
    downloads = volume_status(settings.work_root)
    staging = volume_status(resolve_ram_staging_root(settings))
    staging["quota_bytes"] = settings.ram_staging_max_bytes
    staging["high_watermark_percent"] = settings.ram_staging_high_watermark * 100
    staging["resume_watermark_percent"] = settings.ram_staging_resume_watermark * 100
    if staging["available"]:
        if not staging["ram_backed"]:
            staging["status"] = "misconfigured"
        else:
            capacity = min(staging["total_bytes"], settings.ram_staging_max_bytes)
            fraction = staging["used_bytes"] / capacity if capacity > 0 else 1
            staging["status"] = ("critical" if fraction >= settings.ram_staging_high_watermark
                                 else "warning" if fraction >= settings.ram_staging_resume_watermark
                                 else "healthy")
    return {
        "checked_at": datetime.now(timezone.utc).isoformat(),
        "downloads": downloads,
        "staging": staging,
        "candidate_window": settings.download_candidate_window,
        "batch_accepted_target": settings.batch_accepted_target,
    }
