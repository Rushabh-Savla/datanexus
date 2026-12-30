"""DVC-backed dataset version management for DataNexus projects.

Each project keeps Git/DVC metadata under /data/dvc_repos/<project_id>.
Version objects and recoverable Git bundles live in a dedicated SFTP NAS
namespace selected by DVC_NAS_ROOT. Local data and caches are disposable.
"""

from __future__ import annotations

import fcntl
import contextlib
import posixpath
from urllib.parse import quote
import importlib.util
import json
import logging
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import uuid
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Optional

from sqlalchemy import select
from sqlalchemy.orm import Session, defer

from app.annotation.models import AnnotationSubmission, Assignment, AssignmentItem, Dataset, DatasetFile
from app.curation.connectors.nas.base import open_client, normalize_relpath
from app.curation.db.models.asset import Asset
from app.curation.db.models.job import Job
from app.curation.domain.enums import AssetStatus
from app.curation.domain.nas_video_sequence import nas_media_filename
from app.curation.services.nas_config_service import get_active_storage_params
from app.curation.storage.asset_files import local_path_for_read
from app.ocr.models import OcrAnnotation
from app.project.models import DatasetVersion, Project

logger = logging.getLogger(__name__)

DVC_REPOS_ROOT = Path("/data/dvc_repos")
DVC_REMOTE_ROOT = Path("/data/dvc_remote")  # Legacy/test compatibility only; never production NAS storage.


def _nas_storage_root(params):
    return normalize_relpath(os.getenv("DVC_NAS_ROOT") or params.storage_path)

_PROJECT_LOCKS: dict[str, threading.Lock] = {}
_LOCKS_GUARD = threading.Lock()


@contextlib.contextmanager
def _get_project_lock(project_id: uuid.UUID):
    # Shared filesystem lock covers API downloads and version workers across processes.
    lock_root = DVC_REPOS_ROOT / ".locks"
    lock_root.mkdir(parents=True, exist_ok=True)
    with (lock_root / f"{project_id}.lock").open("a") as lock_file:
        fcntl.flock(lock_file, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lock_file, fcntl.LOCK_UN)


def _run_cmd(cmd: list[str], cwd: Path, *, check: bool = True) -> subprocess.CompletedProcess[str]:
    # The API can start with an absolute venv Python path without activating
    # that venv in PATH. Use the same interpreter for every DVC operation.
    if cmd and cmd[0] == "dvc":
        cmd = [sys.executable, "-m", "dvc", *cmd[1:]]
    res = subprocess.run(
        cmd,
        cwd=str(cwd),
        capture_output=True,
        text=True,
        timeout=600,
        check=False,
    )
    if check and res.returncode != 0:
        raise RuntimeError(
            f"Command {' '.join(cmd)} failed (exit {res.returncode}): "
            f"{(res.stderr or res.stdout or '').strip()}"
        )
    return res


def _link_or_copy(src: Path, dst: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    if dst.exists():
        dst.unlink()
    try:
        os.link(src, dst)
    except OSError:
        shutil.copy2(src, dst)


def _resolve_local_or_nas(path_str: str, nas_params: Any, tmp_dir: Path, fallback_name: str, client=None) -> Optional[Path]:
    if not path_str:
        return None
    if not str(path_str).startswith("nas://"):
        local = Path(local_path_for_read(str(path_str)))
        if local.is_file():
            return local
    if nas_params is not None:
        remote_rel = str(path_str)[6:] if str(path_str).startswith("nas://") else str(path_str)
        dl_path = tmp_dir / fallback_name
        try:
            if client is not None:
                client.download(remote_rel, dl_path)
            else:
                with open_client(nas_params) as connection:
                    connection.download(remote_rel, dl_path)
            if dl_path.is_file():
                return dl_path
        except Exception as exc:
            raise RuntimeError("NAS read failed while building snapshot: " + nas_params.redact(str(exc))) from None
    raise RuntimeError(f"Snapshot source is unavailable: {path_str}")


class DvcVersionService:
    """Manages incremental DVC dataset snapshots per project."""

    @classmethod
    def _configure_remote(cls, repo_dir: Path) -> str:
        from configobj import ConfigObj
        params = get_active_storage_params()
        if params is None or params.protocol != "sftp":
            raise RuntimeError("DVC version storage requires an active SFTP NAS configuration.")
        remote_path = posixpath.join("/", params.share.lstrip("/"), _nas_storage_root(params), "dvc", "objects")
        host = f"[{params.host}]" if ":" in params.host else params.host
        url = f"ssh://{host}:{params.port or 22}{quote(remote_path, safe='/')}"
        _run_cmd(["dvc", "remote", "add", "-d", "-f", "nas_dvc", url], cwd=repo_dir)
        # Never put credentials in argv, tracked config, manifests or logs.
        config_path = repo_dir / ".dvc" / "config.local"
        fd = os.open(config_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        os.close(fd)
        os.chmod(config_path, 0o600)
        config = ConfigObj(str(config_path), encoding="utf-8")
        config['remote "nas_dvc"'] = {"user": params.username, "password": params.password, "jobs": "2"}
        config.write()
        return url

    @classmethod
    def _ensure_repo(cls, repo_dir: Path) -> None:
        repo_dir.mkdir(parents=True, exist_ok=True)

        if not (repo_dir / ".git").exists():
            _run_cmd(["git", "init"], cwd=repo_dir)
            _run_cmd(["git", "config", "user.name", "DataNexus"], cwd=repo_dir)
            _run_cmd(["git", "config", "user.email", "datanexus@local"], cwd=repo_dir)

        if not (repo_dir / ".dvc").exists():
            _run_cmd(["dvc", "init", "--quiet"], cwd=repo_dir)
            cls._configure_remote(repo_dir)
            _run_cmd(["git", "add", ".dvc", ".dvcignore"], cwd=repo_dir)
            _run_cmd(["git", "commit", "-m", "Initialize DVC dataset repository"], cwd=repo_dir)
        else:
            # Ensure remote points to DVC_REMOTE_ROOT
            cls._configure_remote(repo_dir)

    @classmethod
    def freeze_version(
        cls,
        db: Session,
        project: Project,
        version_tag: str,
        export_format: str = "YOLO",
        description: Optional[str] = None,
        progress=None,
    ) -> Dict[str, Any]:
        """Materialize project's current unique images + annotations into DVC and tag version."""
        if importlib.util.find_spec("dvc") is None:
            raise RuntimeError("DVC is not installed in the API Python environment.")

        repo_dir = DVC_REPOS_ROOT / str(project.id)
        nas_params = get_active_storage_params()

        curated_statuses = (
            AssetStatus.COMPLETED,
            AssetStatus.NAS_VERIFIED,
            AssetStatus.READY_FOR_UPLOAD,
            AssetStatus.STANDARDIZED,
            AssetStatus.PROMOTED,
        )

        if progress:
            progress("reading_metadata", 0, 0)
        assets = list(
            db.execute(
                select(Asset).options(defer(Asset.embedding))
                .join(Job, Job.id == Asset.job_id)
                .where(Job.project_id == project.id, Asset.status.in_(curated_statuses))
                .order_by(Asset.discovered_at.asc(), Asset.id.asc())
            )
            .scalars()
            .all()
        )

        # Latest completed annotation overrides per filename stem (from human review / OCR workspace)
        completed_items = list(
            db.execute(
                select(AnnotationSubmission, DatasetFile)
                .select_from(AssignmentItem)
                .join(Assignment, Assignment.id == AssignmentItem.assignment_id)
                .join(Dataset, Dataset.id == Assignment.dataset_id)
                .join(DatasetFile, DatasetFile.id == AssignmentItem.file_id)
                .join(AnnotationSubmission, (
                    (AnnotationSubmission.assignment_id == AssignmentItem.assignment_id)
                    & (AnnotationSubmission.file_id == AssignmentItem.file_id)
                ))
                .where(
                    Dataset.project_id == project.id,
                    AssignmentItem.item_state == "COMPLETED",
                    AnnotationSubmission.validation_state == "VALID",
                    AnnotationSubmission.raw_content.is_not(None),
                )
                .order_by(AnnotationSubmission.created_at.asc(), AnnotationSubmission.id.asc())
            ).all()
        )
        completed_content_by_stem: dict[str, str] = {}
        for submission, df in completed_items:
            # Ascending revision order leaves the latest valid submission.
            completed_content_by_stem[Path(df.basename).stem] = submission.raw_content
        completed_ann_by_stem: dict[str, str] = {}

        ocr_rows = list(
            db.execute(
                select(OcrAnnotation).where(
                    OcrAnnotation.project_id == project.id,
                    OcrAnnotation.ocr_status == "COMPLETED",
                )
            )
            .scalars()
            .all()
        )
        ocr_by_asset_id = {row.asset_id: row for row in ocr_rows if row.asset_id}

        manual_files = list(db.execute(
            select(DatasetFile, Dataset).join(Dataset, Dataset.id == DatasetFile.dataset_id)
            .where(Dataset.project_id == project.id, DatasetFile.file_state == "ELIGIBLE")
        ).all())
        # Detach the read snapshot and end the transaction before any NAS IO.
        db.expunge_all()
        db.commit()
        with _get_project_lock(project.id), contextlib.ExitStack() as stack:
            nas_client = stack.enter_context(open_client(nas_params)) if nas_params else None
            cls._ensure_repo(repo_dir)
            images_dir = repo_dir / "images"
            annotations_dir = repo_dir / "annotations"

            for d in (images_dir, annotations_dir):
                if d.exists():
                    shutil.rmtree(d)
                d.mkdir(parents=True, exist_ok=True)

            total_images = 0
            total_annotations = 0
            seen_stems: set[str] = set()

            with tempfile.TemporaryDirectory(prefix="dvc-stage-") as tmp_str:
                tmp_dir = Path(tmp_str)
                for index, (stem, content) in enumerate(completed_content_by_stem.items()):
                    annotation_file = tmp_dir / f"human_{index}.json"
                    annotation_file.write_text(content, encoding="utf-8")
                    completed_ann_by_stem[stem] = str(annotation_file)

                total_sources = len(assets) + len(manual_files)
                for asset_index, asset in enumerate(assets):
                    if progress and asset_index % 25 == 0:
                        progress("copying", asset_index, total_sources)
                    if not asset.nas_path:
                        raise ValueError(f"Asset {asset.id} has no readable image path")
                    src_img = _resolve_local_or_nas(
                        str(asset.nas_path), nas_params, tmp_dir, f"{asset.id}{Path(str(asset.nas_path)).suffix or '.jpg'}", client=nas_client
                    )
                    if src_img is None:
                        continue

                    ext = src_img.suffix or f".{asset.file_format or 'jpg'}"
                    nas_stem = Path(nas_media_filename(asset, f"{asset.id}{ext}")).stem
                    orig_stem = Path(str(asset.nas_path)).stem if asset.nas_path else str(asset.id)
                    stem = orig_stem if orig_stem in completed_ann_by_stem else nas_stem
                    seen_stems.add(stem)
                    seen_stems.add(str(asset.id))
                    _link_or_copy(src_img, images_dir / f"{stem}{ext}")
                    total_images += 1

                    # Prefer human-completed annotation -> OCR record -> curated annotation_nas_path
                    ann_src_str = (
                        completed_ann_by_stem.get(stem)
                        or completed_ann_by_stem.get(str(asset.id))
                        or (str(asset.annotation_nas_path) if asset.annotation_nas_path else None)
                    )
                    if ann_src_str:
                        src_ann = _resolve_local_or_nas(
                            ann_src_str, nas_params, tmp_dir, f"{stem}.json", client=nas_client
                        )
                        if src_ann is not None:
                            _link_or_copy(src_ann, annotations_dir / f"{stem}{src_ann.suffix or '.json'}")
                            total_annotations += 1
                            continue

                    ocr_rec = ocr_by_asset_id.get(asset.id)
                    if ocr_rec is not None:
                        txt = (ocr_rec.final_transcription or ocr_rec.raw_prediction or "").strip()
                        if txt:
                            payload = {
                                "version": "4.3.4",
                                "flags": {},
                                "checked": False,
                                "shapes": [],
                                "imagePath": f"{stem}{ext}",
                                "imageData": None,
                                "imageHeight": asset.height,
                                "imageWidth": asset.width,
                                "description": txt,
                                "task_type": "OCR",
                                "text": txt,
                            }
                            (annotations_dir / f"{stem}.json").write_text(
                                json.dumps(payload, indent=2), encoding="utf-8"
                            )
                            total_annotations += 1

                # Also include any manually imported DatasetFiles not backed by a curation Asset
                for df, ds in manual_files:
                    stem = Path(df.basename).stem
                    if stem in seen_stems:
                        continue
                    rel_img = f"{ds.remote_path}/{df.normalized_path}".lstrip("/")
                    src_img = _resolve_local_or_nas(f"nas://{rel_img}", nas_params, tmp_dir, df.basename, client=nas_client)
                    if src_img is None:
                        continue
                    seen_stems.add(stem)
                    _link_or_copy(src_img, images_dir / df.basename)
                    total_images += 1
                    ann_override = completed_ann_by_stem.get(stem)
                    if ann_override:
                        src_ann = _resolve_local_or_nas(ann_override, nas_params, tmp_dir, f"{stem}.json", client=nas_client)
                        if src_ann is not None:
                            _link_or_copy(src_ann, annotations_dir / f"{stem}{src_ann.suffix or '.json'}")
                            total_annotations += 1

            meta_payload = {
                "project_id": str(project.id),
                "project_name": project.name,
                "project_code": project.project_code,
                "task_type": project.task_type,
                "version_tag": version_tag,
                "export_format": export_format.upper(),
                "description": description,
                "total_images": total_images,
                "total_annotations": total_annotations,
                "created_at": datetime.now(timezone.utc).isoformat(),
            }
            (repo_dir / "dataset_meta.json").write_text(
                json.dumps(meta_payload, indent=2), encoding="utf-8"
            )

            if not total_images:
                raise ValueError("No readable images available to freeze.")
            if progress:
                progress("indexing", total_sources, total_sources)
            # Track images/ and annotations/ with DVC
            for dvc_target in ("images", "annotations"):
                if (repo_dir / dvc_target).exists():
                    _run_cmd(["dvc", "add", dvc_target], cwd=repo_dir)

            _run_cmd(["git", "add", "-A"], cwd=repo_dir)
            status_res = _run_cmd(["git", "status", "--porcelain"], cwd=repo_dir)
            if status_res.stdout.strip():
                _run_cmd(["git", "commit", "-m", f"Dataset version {version_tag}"], cwd=repo_dir)

            if progress:
                progress("uploading_to_nas", total_sources, total_sources)
            _run_cmd(["dvc", "push"], cwd=repo_dir)
            _run_cmd(["git", "tag", version_tag], cwd=repo_dir)
            if nas_client is not None:
                # Store recoverable Git/DVC metadata beside the NAS object store.
                with tempfile.TemporaryDirectory(prefix="dvc-bundle-") as bundle_tmp:
                    bundle = Path(bundle_tmp) / "repository.bundle"
                    _run_cmd(["git", "bundle", "create", str(bundle), "--all"], cwd=repo_dir)
                    nas_client.upload(bundle, posixpath.join(_nas_storage_root(nas_params), "dvc", "repos", str(project.id), f"{version_tag}.bundle"))

            commit_res = _run_cmd(["git", "rev-parse", "HEAD"], cwd=repo_dir)
            commit_sha = commit_res.stdout.strip()

        return {
            "dvc_managed": True,
            "dvc_repo": str(repo_dir),
            "dvc_remote": _run_cmd(["dvc", "config", "remote.nas_dvc.url"], cwd=repo_dir).stdout.strip(),
            "dvc_tag": version_tag,
            "git_commit": commit_sha,
            "total_images": total_images,
            "total_annotations": total_annotations,
            "storage_path": str(repo_dir),
        }

    @classmethod
    def cleanup_local_cache(cls, project_id):
        repo_dir = DVC_REPOS_ROOT / str(project_id)
        with _get_project_lock(project_id):
            for path in (repo_dir / "images", repo_dir / "annotations", repo_dir / ".dvc" / "cache"):
                if path.is_dir():
                    shutil.rmtree(path)

    @classmethod
    def build_zip_for_version(cls, version: DatasetVersion) -> Path:
        """Serialize Git worktree changes with freezing and cache cleanup."""
        with _get_project_lock(version.project_id):
            return cls._build_zip_locked(version)

    @classmethod
    def _build_zip_locked(cls, version: DatasetVersion) -> Path:
        """Materialize a temporary ZIP archive from a DVC-tagged version on demand."""
        repo_dir = Path(version.storage_path)
        if not (repo_dir / ".git").exists():
            raise FileNotFoundError(f"DVC repository not found at {repo_dir}")

        tag = version.version_tag
        out_zip = Path(tempfile.gettempdir()) / f"dvc_{version.project_id}_{tag}_{uuid.uuid4().hex}.zip"

        with tempfile.TemporaryDirectory(prefix="dvc-export-") as tmp_str:
            worktree_dir = Path(tmp_str) / "checkout"
            _run_cmd(["git", "worktree", "add", "--detach", str(worktree_dir), tag], cwd=repo_dir)
            try:
                saved_remote = (getattr(version, "manifest", None) or {}).get("dvc_remote", "")
                if saved_remote.startswith("ssh://"):
                    current_remote = cls._configure_remote(worktree_dir)
                    if current_remote != saved_remote:
                        raise RuntimeError("NAS version storage configuration changed; restore the saved remote before downloading.")
                local_config = repo_dir / ".dvc" / "config.local"
                if local_config.is_file():
                    shutil.copy2(local_config, worktree_dir / ".dvc" / "config.local")
                _run_cmd(["dvc", "config", "--local", "cache.dir", str(Path(tmp_str) / "cache")], cwd=worktree_dir)
                _run_cmd(["dvc", "pull", "--force"], cwd=worktree_dir)
                with zipfile.ZipFile(out_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
                    for folder in ("images", "annotations"):
                        fdir = worktree_dir / folder
                        if fdir.exists():
                            for f in sorted(fdir.rglob("*")):
                                if f.is_file():
                                    zf.write(f, arcname=f"{folder}/{f.relative_to(fdir).as_posix()}")
                    meta_file = worktree_dir / "dataset_meta.json"
                    if meta_file.is_file():
                        zf.write(meta_file, arcname="dataset_meta.json")
            finally:
                _run_cmd(["git", "worktree", "remove", "--force", str(worktree_dir)], cwd=repo_dir, check=False)

        return out_zip
