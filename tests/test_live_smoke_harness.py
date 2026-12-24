import argparse
from pathlib import Path

import pytest

from scripts.live_upload_smoke import validate_args


def make_args(filepath, confirmed):
    return argparse.Namespace(
        file=str(filepath),
        confirm_create_unlisted_video=confirmed,
    )


def test_live_smoke_requires_explicit_remote_creation_confirmation(tmp_path):
    video = tmp_path / 'smoke.mp4'
    video.write_bytes(b'disposable')

    with pytest.raises(ValueError, match='confirm-create-unlisted-video'):
        validate_args(make_args(video, False))


def test_live_smoke_accepts_supported_existing_disposable_file(tmp_path):
    video = tmp_path / 'smoke.mp4'
    video.write_bytes(b'disposable')

    assert validate_args(make_args(video, True)) == video.resolve()
