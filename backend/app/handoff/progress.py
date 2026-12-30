"""Best-effort preparation progress, separate from annotation completion."""

import json
import logging

from app.core.redis_client import get_redis

logger = logging.getLogger(__name__)


def publish_preparation_progress(dataset_id: int, job_id: str, processed: int, total: int, status: str) -> None:
    try:
        get_redis().set(
            f"dataset:{dataset_id}:preparation",
            json.dumps({"job_id": job_id, "processed": processed, "total": total, "status": status}),
            ex=7 * 24 * 3600,
        )
    except Exception:
        logger.debug("Could not publish preparation progress for dataset %s", dataset_id, exc_info=True)


def get_preparation_progress(dataset_id: int) -> dict | None:
    try:
        raw = get_redis().get(f"dataset:{dataset_id}:preparation")
        return json.loads(raw) if raw else None
    except Exception:
        return None
