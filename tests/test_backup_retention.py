"""변경 전 백업의 검증과 보관 정리의 실행 경계."""

import threading

import pytest
from sqlalchemy import text
from sqlalchemy.orm import Session

from app import db as db_module
from app.services import backup
from tests.test_backup import make_database


def _prepare(tmp_path):
    source = tmp_path / "isolated.db"
    make_database(source)
    first = backup.backup_database(source=source, keep=1)
    return source, first


@pytest.mark.parametrize("finish", ["commit", "rollback"])
def test_checks_new_snapshot_now_and_old_after_outer_transaction(
    client, db, tmp_path, monkeypatch, finish
):
    source, first = _prepare(tmp_path)
    started, proceed = threading.Event(), threading.Event()
    original = backup._is_owned_verified_backup

    def slow(path, owner):
        started.set()
        assert proceed.wait(8)
        return original(path, owner)

    monkeypatch.setattr(backup, "_is_owned_verified_backup", slow)
    db.execute(text("BEGIN IMMEDIATE"))
    try:
        second = backup.before_write(db, lambda: backup.backup_database(source=source, keep=1))
        assert backup.validate_backup(second) and first.exists()
        with db.begin_nested():
            db.execute(text("SELECT 1"))
        assert not started.is_set()
        getattr(db, finish)()
        assert started.wait(5)
        with Session(db_module.engine) as writer:
            writer.execute(text("BEGIN IMMEDIATE"))
            writer.rollback()
        assert first.exists()
    finally:
        proceed.set()
        backup.shutdown_retention()
    assert second.exists() and not first.exists()


def test_prune_does_not_delete_if_verified_replacement_changed(client, db, tmp_path, monkeypatch):
    source, first = _prepare(tmp_path)
    original = backup._is_owned_verified_backup

    def change_during_check(path, owner):
        valid = original(path, owner)
        if path != first:
            path.write_bytes(b"changed after check")
        return valid

    monkeypatch.setattr(backup, "_is_owned_verified_backup", change_during_check)
    db.execute(text("BEGIN IMMEDIATE"))
    backup.before_write(db, lambda: backup.backup_database(source=source, keep=1))
    db.commit()
    backup.shutdown_retention()
    assert first.exists() and backup.validate_backup(first)


def test_retention_errors_do_not_fail_verified_write(client, db, tmp_path, monkeypatch):
    source, first = _prepare(tmp_path)

    def fail(*args):
        raise OSError("synthetic I/O")

    monkeypatch.setattr(backup, "_is_owned_verified_backup", fail)
    db.execute(text("BEGIN IMMEDIATE"))
    second = backup.before_write(db, lambda: backup.backup_database(source=source, keep=1))
    db.commit()
    backup.shutdown_retention()
    assert first.exists() and backup.validate_backup(second)
    assert backup.recovery_status(source)["backup"]["status"] == "verified"


@pytest.mark.parametrize("failure", ["schedule", "list"])
def test_retention_failure_never_turns_a_completed_write_into_an_error(
    client, db, tmp_path, monkeypatch, failure
):
    from pathlib import Path

    from app.models import Team

    source, first = _prepare(tmp_path)

    def fail(*args, **kwargs):
        raise OSError("synthetic retention failure")

    db.execute(text("BEGIN IMMEDIATE"))
    with monkeypatch.context() as patch:
        if failure == "schedule":
            patch.setattr(backup.ThreadPoolExecutor, "submit", fail)
        else:
            patch.setattr(Path, "glob", fail)
        second = backup.before_write(db, lambda: backup.backup_database(source=source, keep=1))
        db.add(Team(name="성공한 변경", color="#abcabc"))
        db.commit()
        backup.shutdown_retention()
    with Session(db_module.engine) as reader:
        assert reader.query(Team).filter_by(name="성공한 변경").count() == 1
    assert first.exists() and backup.validate_backup(second)
    assert backup.recovery_status(source)["backup"]["status"] == "verified"


def test_owner_change_and_incomplete_manifest_leave_prior_backup_intact(client, db, tmp_path):
    import uuid

    source, first = _prepare(tmp_path)
    folder = first.parent
    original_owner = first.name.split("-")[0]
    partial = folder / f"{original_owner}-incomplete.db"
    partial.write_bytes(b"not a complete copy")
    db.execute(text("BEGIN IMMEDIATE"))
    second = backup.before_write(db, lambda: backup.backup_database(source=source, keep=1))
    source.with_name("." + source.name + ".backup-owner").write_text(uuid.uuid4().hex)
    db.commit()
    backup.shutdown_retention()
    assert backup.validate_backup(first) and backup.validate_backup(second)
    assert partial.exists()


def test_unreadable_old_manifest_does_not_count_toward_retention(tmp_path):
    source, first = _prepare(tmp_path)
    first.with_suffix(".json").write_text("{")
    second = backup.backup_database(source=source, keep=1)
    assert first.exists() and backup.validate_backup(second)
