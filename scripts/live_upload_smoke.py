"""Opt-in live upload smoke test using an isolated disposable local copy."""

import argparse
import shutil
import sys
import tempfile
from pathlib import Path


REPOSITORY_ROOT = Path(__file__).resolve().parents[1]
if str(REPOSITORY_ROOT) not in sys.path:
    sys.path.insert(0, str(REPOSITORY_ROOT))

import config  # noqa: E402
from auth_manager import AuthManager  # noqa: E402
from file_handler import FileHandler  # noqa: E402
from state_manager import StateManager  # noqa: E402
from upload_manager import UploadManager  # noqa: E402


def parse_args(argv=None):
    parser = argparse.ArgumentParser(
        description=(
            'Upload an isolated copy as an unlisted YouTube video and exercise '
            'processing verification, optional playlist membership, and archival.'
        )
    )
    parser.add_argument('--file', required=True, help='Disposable source video to copy')
    parser.add_argument('--playlist-id', help='Optional required playlist ID')
    parser.add_argument(
        '--confirm-create-unlisted-video',
        action='store_true',
        help='Required acknowledgment that this creates a remote video and consumes quota',
    )
    parser.add_argument(
        '--keep-workdir',
        action='store_true',
        help='Keep isolated state and local copies after successful verification',
    )
    return parser.parse_args(argv)


def validate_args(args):
    if not args.confirm_create_unlisted_video:
        raise ValueError('--confirm-create-unlisted-video is required')
    source = Path(args.file).resolve()
    if not source.is_file():
        raise ValueError(f'Smoke-test source does not exist: {source}')
    if source.suffix.lower() not in config.SUPPORTED_VIDEO_EXTENSIONS:
        raise ValueError(f'Unsupported video extension: {source.suffix}')
    return source


def configure_isolated_state(work_directory):
    state_directory = Path(work_directory) / 'state'
    state_directory.mkdir(parents=True, exist_ok=True)
    mapping = {
        'UPLOAD_HISTORY_FILE': 'upload_history.json',
        'UPLOAD_STATE_FILE': 'upload_state.json',
        'UPLOAD_JOB_DB_FILE': 'upload_jobs.sqlite3',
        'UPLOAD_STATE_BACKUP_DIR': 'state-backups',
        'QUOTA_STATE_FILE': 'quota_state.json',
        'PLAYLIST_SORT_STATE_FILE': 'playlist_sort_state.json',
        'USER_PREFERENCES_FILE': 'preferences.json',
    }
    for name, filename in mapping.items():
        setattr(config, name, str(state_directory / filename))
    config.CLIENT_SECRETS_FILE = str(REPOSITORY_ROOT / 'client_secrets.json')
    config.TOKEN_FILE = str(REPOSITORY_ROOT / 'token.pickle')


def run(args):
    source = validate_args(args)
    work_directory = Path(tempfile.mkdtemp(prefix='youtube-uploader-live-smoke-'))
    watch_directory = work_directory / 'watch'
    watch_directory.mkdir()
    disposable_source = watch_directory / source.name
    shutil.copy2(source, disposable_source)
    configure_isolated_state(work_directory)

    print(f'Live smoke work directory: {work_directory}')
    state_manager = None
    upload_manager = None
    succeeded = False
    try:
        auth_manager = AuthManager(logger=print)
        auth_manager.initialize_youtube_client()
        state_manager = StateManager(logger=print)
        file_handler = FileHandler(logger=print)
        upload_manager = UploadManager(
            auth_manager.get_client(), file_handler, state_manager, logger=print
        )
        upload_manager.set_privacy('unlisted')
        if args.playlist_id:
            upload_manager.set_playlist(args.playlist_id)

        result = upload_manager.upload_video(str(disposable_source), origin='manual')
        print(result.message)
        print(f'Job ID: {result.job_id}')
        print(f'Phase: {result.phase}')
        if result.video_id:
            print(f'Video: https://www.youtube.com/watch?v={result.video_id}')
        succeeded = result.success
        return 0 if succeeded else 1
    finally:
        if upload_manager:
            upload_manager.stop_upload_executor()
            upload_manager.join_upload_executor(timeout=config.CLEANUP_TIMEOUT_SECONDS)
        if state_manager:
            state_manager.close()
        if succeeded and not args.keep_workdir:
            shutil.rmtree(work_directory)
        else:
            print(f'Preserved live smoke evidence at: {work_directory}')


def main(argv=None):
    try:
        return run(parse_args(argv))
    except Exception as error:
        print(f'Live smoke test did not run: {error}', file=sys.stderr)
        return 2


if __name__ == '__main__':
    raise SystemExit(main())
