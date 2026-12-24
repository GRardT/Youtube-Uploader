"""Remote processing and playlist completion checks."""

from services.playlist_service import PlaylistService


class RemoteVideoFailure(Exception):
    """YouTube reached a terminal unsuccessful video state."""


class UploadWorkflowService:
    def __init__(self, youtube, playlist_service, logger=None):
        self.youtube = youtube
        self.playlist_service = playlist_service or PlaylistService(
            youtube, state_manager=None, logger=logger
        )
        self.logger = logger

    def _log(self, message):
        if self.logger:
            self.logger(message)

    def get_processing_state(self, video_id):
        response = self.youtube.videos().list(
            part='status,processingDetails',
            id=video_id,
        ).execute()
        items = response.get('items', [])
        if not items:
            return 'unknown', 'Video is not visible through the authenticated API'

        item = items[0]
        upload_status = item.get('status', {}).get('uploadStatus')
        processing_status = item.get('processingDetails', {}).get('processingStatus')

        if upload_status == 'processed' and processing_status == 'succeeded':
            return 'succeeded', 'YouTube processing succeeded'
        if upload_status in {'failed', 'rejected', 'deleted'}:
            return 'failed', f'YouTube upload status is {upload_status}'
        if processing_status in {'failed', 'terminated'}:
            return 'failed', f'YouTube processing status is {processing_status}'
        if upload_status is None or processing_status is None:
            return 'unknown', (
                f'Incomplete status response: upload={upload_status!r}, '
                f'processing={processing_status!r}'
            )
        return 'pending', (
            f'YouTube status: upload={upload_status}, processing={processing_status}'
        )

    def find_playlist_item(self, video_id, playlist_id):
        if not self.playlist_service:
            raise RuntimeError('Playlist service is unavailable')
        return self.playlist_service.find_playlist_item(video_id, playlist_id)

    def ensure_playlist_membership(self, video_id, playlist_id):
        if not self.playlist_service:
            raise RuntimeError('Playlist service is unavailable')
        return self.playlist_service.ensure_playlist_membership(
            video_id, playlist_id
        )
