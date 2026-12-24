"""Resumable YouTube upload transport with durable session handoff."""

import copy
import time

from googleapiclient.errors import HttpError
from googleapiclient.http import MediaFileUpload

import config


class AmbiguousUploadError(Exception):
    """The server may have accepted media but no safe conclusion is available."""


class ResumableUploadCompatibilityError(AmbiguousUploadError):
    """The pinned Google client's safe resume hook is unavailable."""


class ResumableUploadAdapter:
    """Initiates, persists, resumes, and completes one YouTube upload session."""

    def __init__(self, youtube, logger=None):
        self.youtube = youtube
        self.logger = logger

    def _log(self, message):
        if self.logger:
            self.logger(message)

    def _build_request(self, filepath, body):
        media = MediaFileUpload(
            filepath,
            chunksize=config.UPLOAD_CHUNK_SIZE,
            resumable=True,
        )
        try:
            request = self.youtube.videos().insert(
                part=','.join(body.keys()),
                body=body,
                media_body=media,
            )
        except Exception:
            self._close_media(media)
            raise
        return request, media

    @staticmethod
    def _close_media(media):
        """Closes the documented media stream without private field access."""
        try:
            file_handle = media.stream()
            if file_handle:
                file_handle.close()
        except Exception:
            pass

    def _initiate_session(self, request, persist_session_uri):
        """Obtains and durably records the session URI before media transfer.

        The raw HttpRequest attributes used here match the pinned
        google-api-python-client initiation contract (see requirements.txt).
        """
        size = request.resumable.size()
        headers = copy.copy(request.headers)
        headers['X-Upload-Content-Type'] = request.resumable.mimetype()
        if size is not None:
            headers['X-Upload-Content-Length'] = str(size)
        headers['content-length'] = str(request.body_size)

        response, content = request.http.request(
            request.uri,
            method=request.method,
            body=request.body,
            headers=headers,
        )
        if response.status != 200 or 'location' not in response:
            raise HttpError(response, content, uri=request.uri)

        session_uri = response['location']
        persist_session_uri(session_uri)
        request.resumable_uri = session_uri
        self._log('Resumable upload session initialized and persisted')
        return session_uri

    @staticmethod
    def _restore_persisted_session(request, session_uri):
        """Restores the pinned client's private status-probe state safely."""
        if not hasattr(request, '_in_error_state'):
            raise ResumableUploadCompatibilityError(
                'Pinned Google API client resume internals are unavailable; '
                'the persisted session cannot be reconciled safely'
            )
        request.resumable_uri = session_uri
        request._in_error_state = True

    @staticmethod
    def _http_status(error):
        response = getattr(error, 'resp', None)
        return getattr(response, 'status', None)

    def upload(
        self,
        filepath,
        body,
        existing_session_uri,
        persist_session_uri,
        progress_callback=None,
        should_stop=None,
    ):
        request, media = self._build_request(filepath, body)
        try:
            if existing_session_uri:
                self._restore_persisted_session(request, existing_session_uri)
            else:
                self._initiate_session(request, persist_session_uri)

            response = None
            logged_waiting = False
            while response is None:
                if should_stop and should_stop():
                    raise InterruptedError('Upload paused for application shutdown')
                try:
                    if not logged_waiting:
                        self._log('Waiting for YouTube media response')
                        logged_waiting = True
                    chunk_started_at = time.monotonic()
                    status, response = request.next_chunk(num_retries=0)
                    elapsed = time.monotonic() - chunk_started_at
                    if elapsed >= 30:
                        self._log(
                            f"YouTube media response received after {int(elapsed)}s"
                        )
                except HttpError as error:
                    if self._http_status(error) in {404, 410} and request.resumable_uri:
                        raise AmbiguousUploadError(
                            'Persisted resumable session expired or disappeared; '
                            'remote acceptance cannot be proven'
                        ) from error
                    raise
                if status and progress_callback:
                    progress_callback(int(status.progress() * 100))

            if not isinstance(response, dict) or not response.get('id'):
                raise AmbiguousUploadError(
                    'YouTube completed the session without a usable video ID'
                )
            return response['id']
        finally:
            self._close_media(media)
