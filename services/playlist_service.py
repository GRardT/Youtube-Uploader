"""Playlist API operations, including verified minimum-call sorting."""

import json
import threading
import time
from contextlib import contextmanager
from datetime import datetime

import config
from googleapiclient.errors import HttpError

from services.playlist_sort_planner import (
    PlaylistItemSnapshot,
    PlaylistSortResult,
    PlaylistSortStatus,
    build_sort_analysis,
)
from utils.logging import LoggerMixin


class PlaylistService(LoggerMixin):
    def __init__(
        self,
        youtube_client,
        state_manager,
        logger=None,
        quota_recorder=None,
        upload_error_cls=None,
    ):
        self.youtube = youtube_client
        self.state_manager = state_manager
        self.logger = logger
        self.quota_recorder = quota_recorder
        self.upload_error_cls = upload_error_cls
        self._playlist_locks = {}
        self._playlist_locks_guard = threading.Lock()

    def set_youtube_client(self, youtube_client):
        self.youtube = youtube_client

    def set_logger(self, logger):
        self.logger = logger

    def _raise_upload_error(self, message):
        if self.upload_error_cls:
            raise self.upload_error_cls(message)
        raise Exception(message)

    def _get_playlist_lock(self, playlist_id):
        with self._playlist_locks_guard:
            return self._playlist_locks.setdefault(playlist_id, threading.RLock())

    @contextmanager
    def playlist_mutation(self, playlist_id):
        """Serializes app-owned mutations for one playlist in this process."""
        with self._get_playlist_lock(playlist_id):
            yield

    def create_playlist(self, title, privacy_status):
        try:
            response = self.youtube.playlists().insert(
                part="snippet,status",
                body={
                    "snippet": {"title": title},
                    "status": {"privacyStatus": privacy_status},
                },
            ).execute()
            playlist_id = response.get("id")
            if not playlist_id:
                message = f"Playlist created but response did not include an ID: {title}"
                self._log(message)
                return False, message, None
            message = f"Created playlist '{title}' ({playlist_id})"
            self._log(message)
            return True, message, playlist_id
        except HttpError as error:
            message = f"YouTube API error creating playlist '{title}': {error}"
            self._log(message)
            return False, message, None
        except Exception as error:
            message = f"Unexpected error creating playlist '{title}': {error}"
            self._log(message)
            return False, message, None

    def add_video_to_playlist(self, video_id, playlist_id):
        """Legacy boolean adapter around locked idempotent membership."""
        try:
            self.ensure_playlist_membership(video_id, playlist_id)
            self._log(config.SUCCESS_PLAYLIST_ADD.format(
                video_id=video_id, playlist_id=playlist_id
            ))
            return True
        except Exception as error:
            if self.upload_error_cls and isinstance(error, self.upload_error_cls):
                raise
            self._raise_upload_error(
                f"Error adding video {video_id} to playlist: {error}"
            )

    def _find_playlist_item_unlocked(self, video_id, playlist_id):
        response = self.youtube.playlistItems().list(
            part='id,contentDetails',
            playlistId=playlist_id,
            videoId=video_id,
            maxResults=50,
        ).execute()
        for item in response.get('items', []):
            if item.get('contentDetails', {}).get('videoId') == video_id:
                return item.get('id') or 'existing-membership'
        return None

    def find_playlist_item(self, video_id, playlist_id):
        with self.playlist_mutation(playlist_id):
            return self._find_playlist_item_unlocked(video_id, playlist_id)

    def ensure_playlist_membership(self, video_id, playlist_id):
        """Idempotently inserts membership under the playlist mutation lock."""
        with self.playlist_mutation(playlist_id):
            existing = self._find_playlist_item_unlocked(video_id, playlist_id)
            if existing:
                return existing
            try:
                response = self.youtube.playlistItems().insert(
                    part='snippet',
                    body={
                        'snippet': {
                            'playlistId': playlist_id,
                            'resourceId': {
                                'kind': 'youtube#video',
                                'videoId': video_id,
                            },
                        }
                    },
                ).execute()
            except Exception:
                existing = self._find_playlist_item_unlocked(video_id, playlist_id)
                if existing:
                    return existing
                raise

            playlist_item_id = response.get('id') if isinstance(response, dict) else None
            if playlist_item_id:
                return playlist_item_id
            existing = self._find_playlist_item_unlocked(video_id, playlist_id)
            if existing:
                return existing
            raise RuntimeError(
                'Playlist insertion returned no item ID and membership could not be verified'
            )

    def _fetch_playlist_snapshot(self, playlist_id, progress_callback=None):
        items = []
        next_page_token = None
        page_count = 0
        while True:
            response = self.youtube.playlistItems().list(
                part='snippet,contentDetails',
                playlistId=playlist_id,
                maxResults=50,
                pageToken=next_page_token,
                fields=(
                    'nextPageToken,items(id,snippet(title,position),'
                    'contentDetails(videoId))'
                ),
            ).execute()
            page_count += 1
            for raw_item in response.get('items', []):
                snippet = raw_item.get('snippet') or {}
                details = raw_item.get('contentDetails') or {}
                playlist_item_id = raw_item.get('id')
                video_id = details.get('videoId')
                position = snippet.get('position')
                if not playlist_item_id or not video_id or not isinstance(position, int):
                    raise ValueError(
                        'Playlist snapshot contains incomplete item identity or position'
                    )
                items.append(PlaylistItemSnapshot(
                    playlist_item_id=playlist_item_id,
                    video_id=video_id,
                    title=snippet.get('title') or '',
                    position=position,
                ))
            if progress_callback:
                progress_callback(
                    len(items), 0, f'Fetched playlist page {page_count}'
                )
            next_page_token = response.get('nextPageToken')
            if not next_page_token:
                break

        items.sort(key=lambda item: item.position)
        positions = [item.position for item in items]
        if positions != list(range(len(items))):
            raise ValueError('Playlist changed while its paginated snapshot was read')
        return tuple(items), page_count

    @staticmethod
    def _error_reasons(error):
        reasons = set()
        content = getattr(error, 'content', None)
        if isinstance(content, bytes):
            content = content.decode('utf-8', errors='replace')
        if content:
            try:
                payload = json.loads(content)
                for detail in payload.get('error', {}).get('errors') or []:
                    if detail.get('reason'):
                        reasons.add(detail['reason'])
            except Exception:
                pass
        return reasons

    @classmethod
    def _classify_limit_error(cls, error):
        reasons = cls._error_reasons(error)
        status = getattr(getattr(error, 'resp', None), 'status', None)
        daily_reasons = {
            'quotaExceeded', 'dailyLimitExceeded', 'dailyLimitExceededUnreg',
            'variableTermExpiredDailyExceeded', 'uploadLimitExceeded',
        }
        rate_reasons = {
            'rateLimitExceeded', 'rateLimitExceededUnreg',
            'userRateLimitExceeded', 'userRateLimitExceededUnreg',
            'servingLimitExceeded', 'limitExceeded', 'variableTermLimitExceeded',
        }
        if reasons & daily_reasons:
            return 'daily_quota', sorted(reasons)[0]
        if status == 429 or reasons & rate_reasons:
            return 'rate_limit', sorted(reasons)[0] if reasons else 'http_429'
        return None, sorted(reasons)[0] if reasons else None

    def _save_sort_marker(
        self,
        playlist_id,
        playlist_title,
        status,
        reason,
        started_at,
        planned_updates,
        accepted_updates,
        last_error=None,
    ):
        self.state_manager.save_playlist_sort_marker(
            playlist_id=playlist_id,
            playlist_title=playlist_title,
            status=status,
            reason=reason,
            started_at=started_at,
            planned_updates=planned_updates,
            accepted_updates=accepted_updates,
            last_error=last_error,
        )

    def _save_sort_marker_best_effort(
        self,
        playlist_id,
        playlist_title,
        status,
        reason,
        started_at,
        planned_updates,
        accepted_updates,
        last_error=None,
    ):
        """Persists post-start diagnostics without replacing the primary result."""
        try:
            self._save_sort_marker(
                playlist_id,
                playlist_title,
                status,
                reason,
                started_at,
                planned_updates,
                accepted_updates,
                last_error=last_error,
            )
        except Exception as error:
            self._log(
                'Warning: could not persist playlist sort diagnostics '
                f'(playlist={playlist_id}, reason={reason}, '
                f'accepted={accepted_updates}/{planned_updates}): {error}'
            )

    def _clear_sort_marker(self, playlist_id):
        self.state_manager.clear_playlist_sort_marker(playlist_id)

    @staticmethod
    def _result(status, message, item_count, planned, applied, verified=False):
        return PlaylistSortResult(
            status=status,
            message=message,
            item_count=item_count,
            planned_updates=planned,
            applied_updates=applied,
            verified=verified,
        )

    @staticmethod
    def _wait_interruptibly(seconds, should_stop):
        deadline = time.monotonic() + max(0, seconds)
        while time.monotonic() < deadline:
            if should_stop and should_stop():
                return False
            time.sleep(min(0.1, deadline - time.monotonic()))
        return not (should_stop and should_stop())

    def sort_playlist_alphabetically(
        self,
        playlist_id,
        progress_callback=None,
    ):
        """Compatibility adapter for the documented playlist-sort API."""
        result = self.sort_playlist_with_verification(
            playlist_id,
            progress_callback=progress_callback,
        )
        items_sorted = (
            result.item_count if result.success else result.applied_updates
        )
        return result.success, result.message, items_sorted

    def sort_playlist_with_verification(
        self,
        playlist_id,
        playlist_title=None,
        confirm_callback=None,
        progress_callback=None,
        should_stop=None,
    ):
        """Freshly scans, minimally reorders, and remotely verifies a playlist."""
        playlist_title = playlist_title or playlist_id
        started_at = datetime.now().isoformat()
        applied = 0
        analysis = None

        with self.playlist_mutation(playlist_id):
            try:
                items, scan_requests = self._fetch_playlist_snapshot(
                    playlist_id, progress_callback
                )
                analysis = build_sort_analysis(
                    playlist_id, items, scan_request_count=scan_requests
                )
            except Exception as error:
                message = f'Could not analyze playlist safely: {error}'
                self._log(message)
                return self._result(
                    PlaylistSortStatus.FAILED, message, 0, 0, 0
                )

            if not analysis.moves:
                try:
                    self._clear_sort_marker(playlist_id)
                except Exception as error:
                    self._log(f'Warning: could not clear playlist sort marker: {error}')
                message = 'Playlist is already sorted; no position updates were needed.'
                self._log(message)
                return self._result(
                    PlaylistSortStatus.ALREADY_SORTED,
                    message,
                    analysis.item_count,
                    0,
                    0,
                    verified=True,
                )

            if should_stop and should_stop():
                return self._result(
                    PlaylistSortStatus.CANCELLED,
                    'Playlist sort cancelled before any position update.',
                    analysis.item_count,
                    analysis.planned_updates,
                    0,
                )
            if confirm_callback and not confirm_callback(analysis):
                return self._result(
                    PlaylistSortStatus.CANCELLED,
                    'Playlist sort cancelled before any position update.',
                    analysis.item_count,
                    analysis.planned_updates,
                    0,
                )

            try:
                self._save_sort_marker(
                    playlist_id, playlist_title, 'in_progress', 'sorting',
                    started_at, analysis.planned_updates, 0,
                )
            except Exception as error:
                message = f'Could not persist sort diagnostics; no updates were sent: {error}'
                self._log(message)
                return self._result(
                    PlaylistSortStatus.FAILED,
                    message,
                    analysis.item_count,
                    analysis.planned_updates,
                    0,
                )

            for move in analysis.moves:
                if should_stop and should_stop():
                    self._save_sort_marker_best_effort(
                        playlist_id, playlist_title, 'interrupted', 'user_stop',
                        started_at, analysis.planned_updates, applied,
                    )
                    return self._result(
                        PlaylistSortStatus.CANCELLED,
                        'Playlist sort stopped safely. The next attempt will rescan.',
                        analysis.item_count,
                        analysis.planned_updates,
                        applied,
                    )

                if progress_callback:
                    progress_callback(
                        applied,
                        analysis.planned_updates,
                        f"Moving '{move.title[:50]}' to position {move.to_position}",
                    )
                try:
                    response = self.youtube.playlistItems().update(
                        part='snippet',
                        body={
                            'id': move.playlist_item_id,
                            'snippet': {
                                'playlistId': playlist_id,
                                'resourceId': {
                                    'kind': 'youtube#video',
                                    'videoId': move.video_id,
                                },
                                'position': move.to_position,
                            },
                        },
                    ).execute()
                except HttpError as error:
                    limit_type, reason = self._classify_limit_error(error)
                    if limit_type == 'daily_quota' and self.quota_recorder:
                        try:
                            self.quota_recorder()
                        except Exception as record_error:
                            self._log(f'Could not record quota cooldown: {record_error}')
                    marker_reason = limit_type or 'api_error'
                    self._save_sort_marker_best_effort(
                        playlist_id, playlist_title, 'interrupted', marker_reason,
                        started_at, analysis.planned_updates, applied,
                        last_error=str(error),
                    )
                    status = (
                        PlaylistSortStatus.LIMITED
                        if limit_type else PlaylistSortStatus.FAILED
                    )
                    message = (
                        f'Playlist sort stopped after {applied} accepted update(s): '
                        f'{reason or error}'
                    )
                    self._log(message)
                    return self._result(
                        status, message, analysis.item_count,
                        analysis.planned_updates, applied,
                    )
                except Exception as error:
                    self._save_sort_marker_best_effort(
                        playlist_id, playlist_title, 'interrupted', 'api_error',
                        started_at, analysis.planned_updates, applied,
                        last_error=str(error),
                    )
                    message = (
                        f'Playlist sort stopped after {applied} accepted update(s): {error}'
                    )
                    self._log(message)
                    return self._result(
                        PlaylistSortStatus.FAILED, message, analysis.item_count,
                        analysis.planned_updates, applied,
                    )

                returned_id = response.get('id') if isinstance(response, dict) else None
                returned_position = (
                    response.get('snippet', {}).get('position')
                    if isinstance(response, dict) else None
                )
                if (
                    returned_id != move.playlist_item_id
                    or returned_position != move.to_position
                ):
                    message = 'YouTube did not positively confirm the requested position.'
                    self._save_sort_marker_best_effort(
                        playlist_id, playlist_title, 'interrupted',
                        'update_unverified', started_at,
                        analysis.planned_updates, applied, last_error=message,
                    )
                    self._log(message)
                    return self._result(
                        PlaylistSortStatus.UNVERIFIED, message,
                        analysis.item_count, analysis.planned_updates, applied,
                    )

                applied += 1
                self._save_sort_marker_best_effort(
                    playlist_id, playlist_title, 'in_progress', 'sorting',
                    started_at, analysis.planned_updates, applied,
                )
                if progress_callback:
                    progress_callback(
                        applied, analysis.planned_updates,
                        f'Accepted {applied}/{analysis.planned_updates} position updates',
                    )
                if should_stop and should_stop():
                    self._save_sort_marker_best_effort(
                        playlist_id, playlist_title, 'interrupted', 'user_stop',
                        started_at, analysis.planned_updates, applied,
                    )
                    return self._result(
                        PlaylistSortStatus.CANCELLED,
                        'Playlist sort stopped safely. The next attempt will rescan.',
                        analysis.item_count, analysis.planned_updates, applied,
                    )
                if applied < analysis.planned_updates and not self._wait_interruptibly(
                    config.PLAYLIST_SORT_UPDATE_INTERVAL_SECONDS, should_stop
                ):
                    self._save_sort_marker_best_effort(
                        playlist_id, playlist_title, 'interrupted', 'user_stop',
                        started_at, analysis.planned_updates, applied,
                    )
                    return self._result(
                        PlaylistSortStatus.CANCELLED,
                        'Playlist sort stopped safely. The next attempt will rescan.',
                        analysis.item_count, analysis.planned_updates, applied,
                    )

            try:
                verified_items, _ = self._fetch_playlist_snapshot(
                    playlist_id, progress_callback
                )
                verification = build_sort_analysis(playlist_id, verified_items)
            except Exception as error:
                message = f'Position updates completed but final verification failed: {error}'
                self._save_sort_marker_best_effort(
                    playlist_id, playlist_title, 'interrupted',
                    'verification_failed', started_at,
                    analysis.planned_updates, applied, last_error=str(error),
                )
                self._log(message)
                return self._result(
                    PlaylistSortStatus.UNVERIFIED, message,
                    analysis.item_count, analysis.planned_updates, applied,
                )

            if verification.moves:
                message = (
                    'Playlist changed or remained unsorted during final verification; '
                    'run Sort Playlist again to create a fresh plan.'
                )
                self._save_sort_marker_best_effort(
                    playlist_id, playlist_title, 'interrupted', 'remote_changed',
                    started_at, analysis.planned_updates, applied,
                    last_error=message,
                )
                self._log(message)
                return self._result(
                    PlaylistSortStatus.REMOTE_CHANGED, message,
                    verification.item_count, analysis.planned_updates, applied,
                )

            try:
                self._clear_sort_marker(playlist_id)
            except Exception as error:
                self._log(f'Warning: could not clear playlist sort marker: {error}')
            message = (
                f'Playlist sorted and verified with {applied} position update(s).'
            )
            self._log(message)
            return self._result(
                PlaylistSortStatus.COMPLETED, message,
                verification.item_count, analysis.planned_updates, applied,
                verified=True,
            )
