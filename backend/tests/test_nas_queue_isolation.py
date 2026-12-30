"""NAS recovery must run even when all download worker slots are occupied."""
from app.curation.tasks.celery_app import celery_app


def test_nas_delivery_and_health_do_not_share_download_workers():
    router = celery_app.amqp.router
    for namespace in ('app.tasks', 'app.curation.tasks'):
        for task in ('process_nas_upload_queue', 'reconcile_nas_transfers', 'monitor_nas_health'):
            route = router.route({}, f'{namespace}.nas_tasks.{task}')
            assert route['queue'].name == 'nas_transfer'
    route = router.route({}, 'app.tasks.ingest_tasks.download_kaggle_dataset')
    assert route['queue'].name == 'download'


def test_nas_recovery_has_its_own_periodic_trigger():
    schedule = celery_app.conf.beat_schedule['nas-transfer-reconcile']
    assert schedule['task'] == 'app.tasks.nas_tasks.reconcile_nas_transfers'
    assert schedule['schedule'] == 30.0


def test_concurrent_reconciliation_cannot_rewrite_an_active_manifest():
    from unittest.mock import Mock, patch
    from app.curation.tasks import nas_tasks
    redis = Mock()
    redis.lock.return_value.acquire.return_value = False
    with patch.object(nas_tasks, 'get_redis', return_value=redis), \
         patch.object(nas_tasks, '_reconcile_nas_transfers') as recover:
        result = nas_tasks.reconcile_nas_transfers.run()
    assert result['reason'] == 'reconciliation_in_progress'
    recover.assert_not_called()
    redis.lock.return_value.release.assert_not_called()


def test_reconciliation_releases_its_lock_on_failure():
    from unittest.mock import Mock, patch
    from app.curation.tasks import nas_tasks
    redis = Mock()
    with patch.object(nas_tasks, 'get_redis', return_value=redis), \
         patch.object(nas_tasks, '_reconcile_nas_transfers', side_effect=RuntimeError('offline')):
        try:
            nas_tasks.reconcile_nas_transfers.run()
        except RuntimeError:
            pass
        else:
            raise AssertionError('Recovery errors must propagate')
    redis.lock.return_value.release.assert_called_once()


def test_late_assets_get_a_supplemental_manifest_without_reopening_the_batch():
    import uuid
    from contextlib import nullcontext
    from types import SimpleNamespace
    from unittest.mock import Mock, patch
    from app.curation.tasks import nas_tasks

    batch = SimpleNamespace(id=uuid.uuid4(), job_id=uuid.uuid4())
    transfer = SimpleNamespace(transfer_metadata={'asset_ids': ['late-image']})
    db = Mock()
    db.execute.return_value.scalars.return_value.all.return_value = [batch]
    db.get.return_value = transfer
    repo = Mock()
    repo.list_actionable.return_value = []
    orchestrator = Mock()
    orchestrator.create_batch_manifest.return_value = '/permanent/manifest.json'
    with patch.object(nas_tasks, 'session_scope', return_value=nullcontext(db)), \
         patch('app.curation.services.nas_config_service.is_storage_active', return_value=True), \
         patch('app.curation.storage.nas_writer.is_cooldown_active', return_value=False), \
         patch('app.curation.tasks.batch_orchestration.BatchOrchestrator', return_value=orchestrator), \
         patch('app.curation.storage.nas_writer.enqueue_nas_batch', return_value=uuid.uuid4()) as enqueue, \
         patch('app.curation.db.repositories.image_batch_repository.NasTransferBatchRepository', return_value=repo):
        result = nas_tasks._reconcile_nas_transfers()
    orchestrator.create_batch_manifest.assert_called_once_with(batch.id, set_batch_status=False)
    enqueue.assert_called_once_with(batch.id, batch.job_id, '/permanent/manifest.json', db=db)
    assert transfer.transfer_metadata == {'asset_ids': ['late-image'], 'supplemental_manifest': True}
    db.commit.assert_called_once()
    assert result['status'] == 'idle'
