from services.upload_workflow import UploadWorkflowService
import pytest


class Request:
    def __init__(self, response=None, error=None):
        self.response = response
        self.error = error

    def execute(self):
        if self.error:
            raise self.error
        return self.response


class Resource:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def list(self, **kwargs):
        self.calls.append(('list', kwargs))
        return Request(response=self.responses.pop(0))

    def insert(self, **kwargs):
        self.calls.append(('insert', kwargs))
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            return Request(error=response)
        return Request(response=response)


class YouTube:
    def __init__(self, video_responses=None, playlist_responses=None):
        self.video_resource = Resource(video_responses or [])
        self.playlist_resource = Resource(playlist_responses or [])

    def videos(self):
        return self.video_resource

    def playlistItems(self):
        return self.playlist_resource


def test_processing_requires_both_processed_and_succeeded():
    youtube = YouTube(video_responses=[{
        'items': [{
            'status': {'uploadStatus': 'processed'},
            'processingDetails': {'processingStatus': 'succeeded'},
        }]
    }])
    service = UploadWorkflowService(youtube, None)

    assert service.get_processing_state('video-id')[0] == 'succeeded'


def test_missing_or_incomplete_processing_status_is_unknown():
    youtube = YouTube(video_responses=[{'items': []}])
    service = UploadWorkflowService(youtube, None)

    assert service.get_processing_state('video-id')[0] == 'unknown'


@pytest.mark.parametrize('upload_status', ['failed', 'rejected', 'deleted'])
def test_terminal_upload_failure_states_are_never_success(upload_status):
    youtube = YouTube(video_responses=[{
        'items': [{
            'status': {'uploadStatus': upload_status},
            'processingDetails': {'processingStatus': 'processing'},
        }]
    }])

    assert UploadWorkflowService(youtube, None).get_processing_state('id')[0] == 'failed'


@pytest.mark.parametrize('processing_status', ['failed', 'terminated'])
def test_terminal_processing_states_are_failure(processing_status):
    terminal = YouTube(video_responses=[{
        'items': [{
            'status': {'uploadStatus': 'uploaded'},
            'processingDetails': {'processingStatus': processing_status},
        }]
    }])

    assert UploadWorkflowService(terminal, None).get_processing_state('id')[0] == 'failed'


def test_processing_state_is_pending():
    pending = YouTube(video_responses=[{
        'items': [{
            'status': {'uploadStatus': 'uploaded'},
            'processingDetails': {'processingStatus': 'processing'},
        }]
    }])

    assert UploadWorkflowService(pending, None).get_processing_state('id')[0] == 'pending'


def test_ambiguous_playlist_insert_is_reconciled_by_membership_lookup():
    youtube = YouTube(playlist_responses=[
        {'items': []},
        RuntimeError('response lost'),
        {'items': [{'id': 'item-id', 'contentDetails': {'videoId': 'video-id'}}]},
    ])
    service = UploadWorkflowService(youtube, None)

    assert service.ensure_playlist_membership('video-id', 'playlist-id') == 'item-id'


def test_playlist_insert_without_id_requires_verified_membership():
    youtube = YouTube(playlist_responses=[
        {'items': []},
        {},
        {'items': []},
    ])
    service = UploadWorkflowService(youtube, None)

    with pytest.raises(RuntimeError, match='membership could not be verified'):
        service.ensure_playlist_membership('video-id', 'playlist-id')


def test_playlist_insert_without_id_accepts_follow_up_membership_proof():
    youtube = YouTube(playlist_responses=[
        {'items': []},
        {},
        {'items': [{'id': 'verified-id', 'contentDetails': {'videoId': 'video-id'}}]},
    ])
    service = UploadWorkflowService(youtube, None)

    assert service.ensure_playlist_membership('video-id', 'playlist-id') == 'verified-id'
