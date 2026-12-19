"""The web restore dispatcher accepts only the selected site's original operation and receipt."""
from pathlib import Path
import os
from unittest.mock import Mock, patch

import pytest

ROOT = Path(__file__).resolve().parents[2]
pytestmark = pytest.mark.skipif(os.name != "posix", reason="POSIX server IPC")


@pytest.fixture
def queue(monkeypatch):
    for folder in ("backend/app/services", "deploy/single_yaml", "deploy/release/backup_ops"):
        monkeypatch.syspath_prepend(str(ROOT / folder))
    import maintenance_restore_queue
    return maintenance_restore_queue


def test_snapshot_preserves_original_bytes_and_rejects_incomplete_file_set(queue, tmp_path):
    src = tmp_path / "upload"
    src.mkdir(mode=0o700)
    dst = tmp_path / "private"
    dst.mkdir(mode=0o700)
    (src / "input.zip").write_bytes(b"example")
    (src / "input.zip").chmod(0o600)
    fd = os.open(src, os.O_RDONLY | os.O_DIRECTORY)
    try:
        assert queue.snapshot(fd, dst, os.getuid()).read_bytes() == b"example"
        (src / "input.zip").rename(src / "BUNDLE.json")
        with pytest.raises(ValueError, match="restore_upload_files_invalid"):
            queue.snapshot(fd, dst, os.getuid())
    finally:
        os.close(fd)


@pytest.fixture
def job(queue, tmp_path):
    record = {"public": {"operation_id": "a"*32, "state": "eligible", "preview": {"target_project": "target"}},
              "deadline": 9999999999, "bundle": {"id": "b"*32, "digest": "c"*64}}
    return queue.Task(Mock(), tmp_path, {"requests": 33, "status": 34}, {"station": str(tmp_path)}, record, Mock(), "image")


def test_wrong_confirmation_never_runs_engine(queue, job):
    forged = {"operation_id": job.op, "preview": {"target_project": "source"}}
    with patch.object(queue.enroll, "sealed_packet", return_value=forged), patch.object(job, "stopped", return_value=False), \
            patch.object(job, "apply") as apply, pytest.raises(ValueError, match="restore_confirmation_target_changed"):
        job.confirm()
    apply.assert_not_called()
    assert "confirmed" not in job.record


def test_pending_confirmation_is_idle_until_owner_confirms(queue, job):
    with patch.object(queue.enroll, "sealed_packet", return_value=None), patch.object(job, "stopped", return_value=False), \
            patch.object(job, "apply") as apply:
        assert job.confirm() is False
        apply.assert_not_called()
        original = {"operation_id": job.op, "preview": dict(job.public["preview"])}
        with patch.object(queue.enroll, "sealed_packet", return_value=original):
            assert job.confirm() is True
            assert job.record["confirmed"] and job.public["state"] == "applying"
            apply.assert_called_once()


def test_host_restart_during_apply_requires_original_job_review(queue, job):
    job.public["state"] = "applying"
    with patch.object(queue.enroll, "marker", return_value=job.op), patch.object(queue.Task, "apply") as apply:
        assert queue.tick(job.host, job.state, job.handles, job.cfg, job.record, job.archive, job.image)
        assert job.public["state"] == "needs_review"
        apply.assert_not_called()


def test_success_after_review_removes_prior_error_from_all_receipts(queue, job):
    job.public.update(state="needs_review", code="restore_failed", cleanup="needs_review", cleanup_code="cleanup_failed")
    job.record.update(engine_op="d"*32, confirmed=True)
    job.cfg["instance"] = "test-instance"
    job.public["preview"].update(backup_id="b"*32, gift_count=1)
    proof = dict(operation_id="d"*32, backup_operation_id="b"*32, target=dict(instance_id="test-instance"),
                 gift_count=1, cash_amount_all_gift_records="1.00", temporary_key_removed=True,
                 full_database_and_app_files_verified=True)
    with patch.object(job, "run_engine", return_value=proof), patch.object(job, "cleanup"), \
            patch.object(queue, "retire_submission"):
        job.apply()
    assert not {"code", "cleanup", "cleanup_code"}.intersection(job.public) and job.public["state"] == "succeeded"
    assert len(job.host.publish.call_args_list) == 2
    for call in job.host.publish.call_args_list:
        assert queue.wire.unpack(call.args[2]) == job.public


def test_rejection_before_stop_allows_worker_to_continue_but_cleanup_failure_blocks(queue, job):
    job.record["engine_op"] = "e"*32
    approval = {"operation_id": job.op, "preview": job.public["preview"]}
    with patch.object(queue.enroll, "marker", return_value=job.op), \
            patch.object(queue.enroll, "sealed_packet", return_value=approval), \
            patch.object(queue.Task, "stopped", return_value=False), \
            patch.object(queue.Task, "apply", side_effect=ValueError("dsm_web_registration_missing")), \
            patch.object(queue.Task, "engine_rejected", return_value=True), \
            patch.object(queue.Task, "cleanup") as cleanup, patch.object(queue, "retire_submission") as retire:
        import maintenance_host
        host = job.host
        host.machine_code = maintenance_host.machine_code
        assert queue.tick(host, job.state, job.handles, job.cfg, job.record, job.archive, job.image)
        assert job.public["state"] == "failed" and job.public["code"] == "dsm_web_registration_missing"
        retire.assert_called_once()
        job.public.update(state="eligible")
        cleanup.side_effect = ValueError("temporary_restore_key_cleanup_pending")
        assert queue.tick(host, job.state, job.handles, job.cfg, job.record, job.archive, job.image)
        assert job.public["state"] == "needs_review"
        assert job.public["code"] == "dsm_web_registration_missing"
        assert job.public["cleanup"] == "needs_review"
        assert job.public["cleanup_code"] == "temporary_restore_key_cleanup_pending"
        retire.assert_called_once()
