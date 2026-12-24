import io
import json
from importlib.metadata import version

import pytest
from googleapiclient.http import HttpRequest, MediaIoBaseUpload

import services.resumable_upload as resumable_module
from services.resumable_upload import (
    AmbiguousUploadError,
    ResumableUploadAdapter,
    ResumableUploadCompatibilityError,
)


class Response(dict):
    def __init__(self, status, **values):
        super().__init__(values)
        self.status = status


class Http:
    def __init__(self):
        self.calls = []

    def request(self, uri, method=None, body=None, headers=None):
        self.calls.append((uri, method, body, headers))
        return Response(200, location='session-uri'), b''


class Media:
    def __init__(self):
        self._fd = io.BytesIO(b'payload')

    def size(self):
        return 7

    def mimetype(self):
        return 'video/mp4'

    def stream(self):
        return self._fd


class Request:
    def __init__(self, persisted, media=None):
        self.headers = {}
        self.body_size = 2
        self.body = b'{}'
        self.http = Http()
        self.uri = 'init-uri'
        self.method = 'POST'
        self.resumable = media or Media()
        self.resumable_uri = None
        self._in_error_state = False
        self.persisted = persisted
        self.next_chunk_calls = 0

    def next_chunk(self, num_retries=0):
        self.next_chunk_calls += 1
        assert self.persisted == ['session-uri']
        assert self.resumable_uri == 'session-uri'
        return None, {'id': 'video-id'}


def test_session_uri_is_persisted_before_first_media_chunk(monkeypatch):
    persisted = []
    request = Request(persisted)
    adapter = ResumableUploadAdapter(object())
    monkeypatch.setattr(adapter, '_build_request', lambda filepath, body: (request, request.resumable))

    video_id = adapter.upload(
        'staged.mp4',
        {'snippet': {}, 'status': {}},
        None,
        persisted.append,
    )

    assert video_id == 'video-id'
    assert persisted == ['session-uri']
    assert len(request.http.calls) == 1
    assert request.next_chunk_calls == 1


def test_upload_logs_media_response_wait(monkeypatch):
    persisted = []
    request = Request(persisted)
    logs = []
    adapter = ResumableUploadAdapter(object(), logger=logs.append)
    monkeypatch.setattr(adapter, '_build_request', lambda filepath, body: (request, request.resumable))

    adapter.upload(
        'staged.mp4',
        {'snippet': {}, 'status': {}},
        None,
        persisted.append,
    )

    assert "Waiting for YouTube media response" in logs


def test_upload_logs_slow_media_response(monkeypatch):
    persisted = []
    request = Request(persisted)
    logs = []
    times = iter([10.0, 45.2])
    adapter = ResumableUploadAdapter(object(), logger=logs.append)
    monkeypatch.setattr(adapter, '_build_request', lambda filepath, body: (request, request.resumable))
    monkeypatch.setattr(resumable_module.time, "monotonic", lambda: next(times))

    adapter.upload(
        'staged.mp4',
        {'snippet': {}, 'status': {}},
        None,
        persisted.append,
    )

    assert "YouTube media response received after 35s" in logs


def test_existing_session_is_probed_without_creating_another(monkeypatch):
    persisted = ['session-uri']
    request = Request(persisted)
    adapter = ResumableUploadAdapter(object())
    monkeypatch.setattr(adapter, '_build_request', lambda filepath, body: (request, request.resumable))

    video_id = adapter.upload(
        'staged.mp4',
        {'snippet': {}, 'status': {}},
        'session-uri',
        lambda uri: (_ for _ in ()).throw(AssertionError('must not persist a new URI')),
    )

    assert video_id == 'video-id'
    assert request.http.calls == []
    assert request._in_error_state is True


def test_missing_private_resume_hook_fails_closed_and_closes_media(monkeypatch):
    request = Request([])
    del request._in_error_state
    adapter = ResumableUploadAdapter(object())
    monkeypatch.setattr(
        adapter,
        '_build_request',
        lambda filepath, body: (request, request.resumable),
    )

    with pytest.raises(ResumableUploadCompatibilityError, match="cannot be reconciled"):
        adapter.upload(
            'staged.mp4',
            {},
            'session-uri',
            lambda _uri: None,
        )

    assert request.next_chunk_calls == 0
    assert request.resumable.stream().closed


def test_missing_persisted_session_is_classified_as_ambiguous(monkeypatch):
    class FakeHttpError(Exception):
        def __init__(self):
            self.resp = Response(404)

    persisted = ['session-uri']
    request = Request(persisted)
    request.next_chunk = lambda num_retries=0: (_ for _ in ()).throw(FakeHttpError())
    adapter = ResumableUploadAdapter(object())
    monkeypatch.setattr(resumable_module, 'HttpError', FakeHttpError)
    monkeypatch.setattr(adapter, '_build_request', lambda filepath, body: (request, request.resumable))

    with pytest.raises(AmbiguousUploadError):
        adapter.upload(
            'staged.mp4',
            {'snippet': {}, 'status': {}},
            'session-uri',
            lambda uri: None,
        )


@pytest.mark.parametrize("upload_error", [None, RuntimeError("upload failed")])
def test_media_is_closed_through_public_stream_on_success_or_failure(
    monkeypatch,
    upload_error,
):
    class PublicStreamMedia:
        def __init__(self):
            self.handle = io.BytesIO(b'payload')

        def size(self):
            return 7

        def mimetype(self):
            return 'video/mp4'

        def stream(self):
            return self.handle

    media = PublicStreamMedia()
    persisted = []
    request = Request(persisted, media=media)
    if upload_error:
        request.next_chunk = lambda num_retries=0: (
            (_ for _ in ()).throw(upload_error)
        )
    adapter = ResumableUploadAdapter(object())
    monkeypatch.setattr(
        adapter,
        '_build_request',
        lambda filepath, body: (request, media),
    )

    if upload_error:
        with pytest.raises(RuntimeError, match="upload failed"):
            adapter.upload('staged.mp4', {}, None, persisted.append)
    else:
        assert adapter.upload('staged.mp4', {}, None, persisted.append) == 'video-id'

    assert media.handle.closed


def test_media_is_closed_when_request_construction_fails(monkeypatch):
    class PublicStreamMedia:
        def __init__(self):
            self.handle = io.BytesIO(b'payload')

        def stream(self):
            return self.handle

    class FailingVideos:
        def insert(self, **_kwargs):
            raise RuntimeError('request construction failed')

    media = PublicStreamMedia()
    youtube = type('Youtube', (), {'videos': lambda _self: FailingVideos()})()
    adapter = ResumableUploadAdapter(youtube)
    monkeypatch.setattr(
        resumable_module,
        'MediaFileUpload',
        lambda *_args, **_kwargs: media,
    )

    with pytest.raises(RuntimeError, match='request construction failed'):
        adapter.upload('staged.mp4', {}, None, lambda _uri: None)

    assert media.handle.closed


class SequenceHttp:
    def __init__(self, responses, before_response=None):
        self.responses = list(responses)
        self.before_response = before_response
        self.calls = []

    def request(self, uri, method=None, body=None, headers=None):
        self.calls.append((uri, method, body, headers))
        if self.before_response:
            self.before_response(len(self.calls), self.calls[-1])
        return self.responses.pop(0)


def build_real_request(http, media):
    return HttpRequest(
        http=http,
        postproc=lambda _response, content: json.loads(content.decode('utf-8')),
        uri='init-uri',
        method='POST',
        body=b'{}',
        headers={},
        resumable=media,
    )


def test_real_pinned_client_persists_session_before_first_media_put(monkeypatch):
    persisted = []

    def assert_persisted_before_media(call_number, _call):
        if call_number == 2:
            assert persisted == ['session-uri']

    http = SequenceHttp(
        [
            (Response(200, location='session-uri'), b''),
            (Response(200), b'{"id":"video-id"}'),
        ],
        before_response=assert_persisted_before_media,
    )
    media = MediaIoBaseUpload(
        io.BytesIO(b'payload'),
        mimetype='video/mp4',
        chunksize=7,
        resumable=True,
    )
    request = build_real_request(http, media)
    adapter = ResumableUploadAdapter(object())
    monkeypatch.setattr(
        adapter,
        '_build_request',
        lambda filepath, body: (request, media),
    )

    assert adapter.upload('staged.mp4', {}, None, persisted.append) == 'video-id'
    assert persisted == ['session-uri']
    assert [(call[0], call[1]) for call in http.calls] == [
        ('init-uri', 'POST'),
        ('session-uri', 'PUT'),
    ]
    assert http.calls[1][3]['Content-Range'] == 'bytes 0-6/7'


def test_real_pinned_client_probes_before_resuming_at_server_offset(monkeypatch):
    http = SequenceHttp(
        [
            (Response(308, range='bytes=0-2'), b''),
            (Response(200), b'{"id":"video-id"}'),
        ]
    )
    media = MediaIoBaseUpload(
        io.BytesIO(b'payload'),
        mimetype='video/mp4',
        chunksize=4,
        resumable=True,
    )
    request = build_real_request(http, media)
    adapter = ResumableUploadAdapter(object())
    monkeypatch.setattr(
        adapter,
        '_build_request',
        lambda filepath, body: (request, media),
    )

    assert adapter.upload(
        'staged.mp4',
        {},
        'session-uri',
        lambda _uri: (_ for _ in ()).throw(AssertionError('must not persist')),
    ) == 'video-id'

    assert len(http.calls) == 2
    probe = http.calls[0]
    resumed_chunk = http.calls[1]
    assert (probe[0], probe[1], probe[2]) == ('session-uri', 'PUT', None)
    assert probe[3] == {
        'Content-Range': 'bytes */7',
        'content-length': '0',
    }
    assert resumed_chunk[3]['Content-Range'] == 'bytes 3-6/7'


def test_google_api_client_pin_requires_coordinated_compatibility_review():
    assert version('google-api-python-client') == '2.202.0'
