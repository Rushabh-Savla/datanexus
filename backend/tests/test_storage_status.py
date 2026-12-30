"""Storage telemetry must distinguish missing paths, disk staging, and RAM quotas."""
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from app.curation.services.storage_status import get_storage_status, volume_status


def test_missing_path_is_unavailable(tmp_path):
    missing = tmp_path / "missing"
    result = volume_status(missing)
    assert result["status"] == "unavailable"
    assert result["used_bytes"] is None
    assert not missing.exists()


def test_disk_usage_includes_reserved_space(tmp_path):
    with patch("app.curation.services.storage_status.shutil.disk_usage", return_value=(1000, 850, 50)):
        result = volume_status(tmp_path)
    assert result["used_percent"] == 94.4
    assert result["status"] == "critical"


def test_staging_quota_and_mount_validation(tmp_path):
    settings = SimpleNamespace(
        work_root=tmp_path, ram_staging_max_bytes=100,
        ram_staging_high_watermark=.8, ram_staging_resume_watermark=.65,
        download_candidate_window=600, batch_accepted_target=600,
    )
    module = "app.curation.services.storage_status"
    with patch(f"{module}.get_settings", return_value=settings), \
         patch(f"{module}.resolve_ram_staging_root", return_value=tmp_path), \
         patch(f"{module}.shutil.disk_usage", return_value=(1000, 85, 915)), \
         patch(f"{module}.is_tmpfs_path", return_value=True):
        assert get_storage_status()["staging"]["status"] == "critical"
    with patch(f"{module}.get_settings", return_value=settings), \
         patch(f"{module}.resolve_ram_staging_root", return_value=tmp_path), \
         patch(f"{module}.is_tmpfs_path", return_value=False):
        assert get_storage_status()["staging"]["status"] == "misconfigured"
