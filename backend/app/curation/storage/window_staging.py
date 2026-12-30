"""Isolated RAM-backed (tmpfs) staging for individual candidate acquisition windows."""

import shutil
import uuid
from pathlib import Path

from app.core.config import get_settings
from app.curation.storage.ram_buffer import assert_ram_tmpfs, resolve_ram_staging_root


class WindowStagingManager:
    """Keeps each acquisition window's intermediate files isolated in RAM tmpfs."""

    def __init__(self, staging_path: Path | None = None):
        settings = get_settings()
        self.root = resolve_ram_staging_root(settings, staging_path)
        if staging_path is None:
            assert_ram_tmpfs(self.root, settings)
        self.root.mkdir(parents=True, exist_ok=True)

    def get_window_staging_dir(
        self,
        job_id: uuid.UUID | str,
        batch_index: int,
        window_index: int,
    ) -> Path:
        if batch_index < 1 or window_index < 1:
            raise ValueError("batch_index and window_index must be positive")

        job_uuid = uuid.UUID(str(job_id))

        return (
            self.root
            / f"job_{job_uuid}"
            / f"batch_{batch_index:03d}"
            / f"window_{window_index:04d}"
        )

    def get_window_manifest_path(
        self,
        job_id: uuid.UUID | str,
        batch_index: int,
        window_index: int,
    ) -> Path:
        return (
            self.get_window_staging_dir(job_id, batch_index, window_index)
            / "manifest.json"
        )

    def stage_accepted_image(
        self,
        job_id: uuid.UUID | str,
        batch_index: int,
        window_index: int,
        asset_id: uuid.UUID | str,
        file_ext: str,
        source,
    ) -> Path:
        """Atomically stage an accepted image inside RAM tmpfs."""

        asset_uuid = uuid.UUID(str(asset_id))
        ext = file_ext.lstrip(".").lower() if file_ext else "jpg"

        if not ext.isalnum():
            raise ValueError("Invalid image file extension")

        images_dir = (
            self.get_window_staging_dir(job_id, batch_index, window_index)
            / "images"
        )
        images_dir.mkdir(parents=True, exist_ok=True)

        destination = images_dir / f"{asset_uuid}.{ext}"
        temporary = images_dir / f".{asset_uuid}.{uuid.uuid4().hex}.tmp"

        try:
            if hasattr(source, "stage_to_file"):
                source.stage_to_file(temporary)
            elif isinstance(source, Path):
                shutil.copyfile(source, temporary)
            elif isinstance(source, (bytes, bytearray)):
                temporary.write_bytes(source)
            else:
                raise TypeError(f"Unsupported staging source: {type(source)}")

            temporary.replace(destination)
            return destination

        except Exception:
            temporary.unlink(missing_ok=True)
            raise

    def cleanup_window_staging(
        self,
        job_id: uuid.UUID | str,
        batch_index: int,
        window_index: int,
    ) -> bool:
        """Remove only this window's RAM directory and prune empty parent folders."""

        window_dir = self.get_window_staging_dir(
            job_id, batch_index, window_index
        ).resolve()

        if self.root not in window_dir.parents:
            raise ValueError("Window directory is outside the staging root")

        if not window_dir.exists():
            return True

        try:
            shutil.rmtree(window_dir)
        except OSError:
            return False

        if window_dir.exists():
            return False

        # Prune empty batch and job directories inside RAM staging
        batch_dir = window_dir.parent
        job_dir = batch_dir.parent
        for parent in (batch_dir, job_dir):
            try:
                if parent.exists() and parent != self.root and not any(parent.iterdir()):
                    parent.rmdir()
            except OSError:
                pass

        return True
