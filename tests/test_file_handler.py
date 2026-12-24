import hashlib
import os
from pathlib import Path

import config
from file_handler import FileHandler


def write_binary_file(path: Path, data: bytes):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)


def test_compute_file_hash_matches_md5(tmp_path):
    path = tmp_path / "clip.mp4"
    data = b"sample-video-bytes"
    write_binary_file(path, data)

    digest = FileHandler().compute_file_hash(str(path))
    assert digest == hashlib.md5(data).hexdigest()


def test_safe_move_moves_file_and_cleans_source(tmp_path):
    source_file = tmp_path / "source" / "video.mp4"
    destination_file = tmp_path / "uploaded" / "video.mp4"
    write_binary_file(source_file, b"content")
    destination_file.parent.mkdir(parents=True, exist_ok=True)

    success, message = FileHandler().safe_move(str(source_file), str(destination_file))

    assert success
    assert "Successfully moved" in message
    assert destination_file.exists()
    assert not source_file.exists()


def test_validate_path_rejects_outside_base_dir(tmp_path):
    base = tmp_path / "watch"
    base.mkdir(parents=True, exist_ok=True)
    outside_file = tmp_path / "other" / "clip.mp4"

    assert not FileHandler().validate_path(str(outside_file), base_dir=str(base))


def test_count_video_files_counts_supported_files_only(tmp_path):
    watch_folder = tmp_path / "watch"
    watch_folder.mkdir()
    write_binary_file(watch_folder / "a.mp4", b"a")
    write_binary_file(watch_folder / "b.mov", b"b")
    write_binary_file(watch_folder / "notes.txt", b"text")
    (watch_folder / "nested.avi").mkdir()

    assert FileHandler().count_video_files(str(watch_folder)) == 2


def test_get_ready_video_files_accepts_marker_or_settled_source(monkeypatch, tmp_path):
    watch_folder = tmp_path / "watch"
    watch_folder.mkdir()
    ready = watch_folder / "ready.mp4"
    stale = watch_folder / "stale.mp4"
    settled = watch_folder / "settled.mp4"
    fresh = watch_folder / "fresh.mp4"
    write_binary_file(ready, b"ready")
    write_binary_file(stale, b"stale")
    write_binary_file(settled, b"settled")
    write_binary_file(fresh, b"fresh")
    ready_marker = Path(str(ready) + ".ready")
    stale_marker = Path(str(stale) + ".ready")
    ready_marker.write_bytes(b"")
    stale_marker.write_bytes(b"")
    stale.write_bytes(b"changed-after-marker")
    stale_stat = stale.stat()
    os.utime(stale_marker, ns=(stale_stat.st_mtime_ns - 1, stale_stat.st_mtime_ns - 1))

    now_ns = max(path.stat().st_mtime_ns for path in [ready, stale, settled, fresh])
    settled_ns = now_ns - ((config.WATCH_FILE_SETTLE_SECONDS + 1) * 1_000_000_000)
    os.utime(settled, ns=(settled_ns, settled_ns))
    monkeypatch.setattr("file_handler.time.time_ns", lambda: now_ns)

    assert FileHandler().get_ready_video_files(str(watch_folder)) == [
        "ready.mp4",
        "settled.mp4",
    ]


def test_get_video_files_requires_valid_path(tmp_path):
    watch_folder = tmp_path / "watch"
    watch_folder.mkdir()
    write_binary_file(watch_folder / "a.mp4", b"a")

    handler = FileHandler()
    validation_calls = []

    def reject_path(filepath, base_dir=None):
        validation_calls.append((filepath, base_dir))
        return False

    handler.validate_path = reject_path

    assert handler.get_video_files(str(watch_folder)) == []
    assert validation_calls == [(str(watch_folder / "a.mp4"), str(watch_folder))]


def test_create_verified_staging_copy_preserves_source_and_matches_hash(tmp_path):
    source = tmp_path / "watch" / "video.mp4"
    staging = tmp_path / "watch" / ".youtube-uploader-staging" / "job" / "video.mp4"
    write_binary_file(source, b"stable-video")

    result = FileHandler().create_verified_staging_copy(str(source), str(staging))

    assert result.success
    assert source.read_bytes() == b"stable-video"
    assert staging.read_bytes() == b"stable-video"
    assert result.sha256 == hashlib.sha256(b"stable-video").hexdigest()
    assert result.md5 == hashlib.md5(b"stable-video").hexdigest()


def test_staging_sync_failure_preserves_source_and_reports_operation(monkeypatch, tmp_path):
    source = tmp_path / 'video.mp4'
    source.write_bytes(b'video-data')
    staging = tmp_path / 'staging' / 'video.mp4'
    logs = []

    def fail_sync(fd):
        raise OSError(9, 'Bad file descriptor')

    monkeypatch.setattr('file_handler.os.fsync', fail_sync)
    result = FileHandler(logger=logs.append).create_verified_staging_copy(
        str(source), str(staging)
    )

    assert not result.success
    assert 'sync temporary snapshot to disk after 10 bytes' in result.message
    assert source.read_bytes() == b'video-data'
    assert not staging.exists()
    assert not Path(str(staging) + '.part').exists()
    assert any('Traceback' in log and str(source) in log for log in logs)


def test_staging_error_survives_logger_failure_and_cleans_partial(monkeypatch, tmp_path):
    source = tmp_path / 'video.mp4'
    source.write_bytes(b'video-data')
    staging = tmp_path / 'staging' / 'video.mp4'

    def fail_sync(fd):
        raise OSError(9, 'Bad file descriptor')

    def fail_logger(message):
        raise RuntimeError('Log unavailable')

    monkeypatch.setattr('file_handler.os.fsync', fail_sync)
    result = FileHandler(logger=fail_logger).create_verified_staging_copy(
        str(source), str(staging)
    )

    assert not result.success
    assert 'Bad file descriptor' in result.message
    assert source.read_bytes() == b'video-data'
    assert not staging.exists()
    assert not Path(str(staging) + '.part').exists()


def test_archive_verified_never_overwrites_unrelated_destination(tmp_path):
    source = tmp_path / "watch" / "video.mp4"
    staging = tmp_path / "watch" / ".youtube-uploader-staging" / "job" / "video.mp4"
    existing = tmp_path / "watch" / "Uploaded" / "video.mp4"
    write_binary_file(source, b"new-video")
    write_binary_file(staging, b"new-video")
    write_binary_file(existing, b"existing-video")
    handler = FileHandler()
    expected = hashlib.sha256(b"new-video").hexdigest()
    destination = handler.select_archive_destination(
        str(source), expected, "12345678-1234-1234-1234-123456789abc"
    )

    result = handler.archive_verified(
        str(source),
        str(staging),
        destination,
        expected,
        "12345678-1234-1234-1234-123456789abc",
    )

    assert result.success
    assert existing.read_bytes() == b"existing-video"
    assert Path(destination).read_bytes() == b"new-video"
    assert not source.exists()


def test_archive_verified_preserves_changed_source(tmp_path):
    source = tmp_path / "watch" / "video.mp4"
    staging = tmp_path / "watch" / ".youtube-uploader-staging" / "job" / "video.mp4"
    write_binary_file(source, b"changed")
    write_binary_file(staging, b"uploaded-snapshot")
    expected = hashlib.sha256(b"uploaded-snapshot").hexdigest()
    handler = FileHandler()
    destination = handler.select_archive_destination(str(source), expected, "job-id")

    result = handler.archive_verified(
        str(source), str(staging), destination, expected, "job-id"
    )

    assert not result.success
    assert source.read_bytes() == b"changed"
    assert staging.read_bytes() == b"uploaded-snapshot"
    assert not Path(destination).exists()


def test_archive_verified_never_deletes_source_when_preexisting_archive_also_exists(tmp_path):
    source = tmp_path / "watch" / "video.mp4"
    staging = tmp_path / "watch" / ".youtube-uploader-staging" / "job" / "video.mp4"
    destination = tmp_path / "watch" / "Uploaded" / "video.mp4"
    write_binary_file(source, b"video")
    write_binary_file(staging, b"video")
    write_binary_file(destination, b"video")
    expected = hashlib.sha256(b"video").hexdigest()

    result = FileHandler().archive_verified(
        str(source), str(staging), str(destination), expected, "job-id"
    )

    assert not result.success
    assert result.verified
    assert destination.read_bytes() == b"video"
    assert source.read_bytes() == b"video"


def test_archive_verified_recovers_after_source_claim_before_publish(tmp_path):
    source = tmp_path / "watch" / "video.mp4"
    staging = tmp_path / "watch" / ".youtube-uploader-staging" / "job" / "video.mp4"
    claim = staging.parent / "source__video.mp4"
    destination = tmp_path / "watch" / "Uploaded" / "video.mp4"
    write_binary_file(source, b"video")
    write_binary_file(staging, b"video")
    source.rename(claim)
    expected = hashlib.sha256(b"video").hexdigest()

    result = FileHandler().archive_verified(
        str(source),
        str(staging),
        str(destination),
        expected,
        "job-id",
        source_claim_path=str(claim),
    )

    assert result.success
    assert destination.read_bytes() == b"video"
    assert not source.exists()
    assert not claim.exists()
