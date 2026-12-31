import logging

from app.log_filters import BridgeLogFilter, redact_sensitive_data


def make_record(name: str, message: str, *args) -> logging.LogRecord:
    return logging.LogRecord(
        name=name,
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        msg=message,
        args=args,
        exc_info=None,
    )


def test_query_secrets_are_redacted_before_formatting():
    record = make_record(
        "uvicorn.access",
        '%s - "WebSocket %s" [accepted]',
        "127.0.0.1:1234",
        "/api/ws?token=secret-value&channel=audio",
    )

    assert BridgeLogFilter().filter(record)
    message = record.getMessage()
    assert "secret-value" not in message
    assert "token=<redacted>&channel=audio" in message


def test_bearer_secrets_are_redacted():
    message = redact_sensitive_data("Authorization: Bearer secret-value")
    assert message == "Authorization: Bearer <redacted>"


def test_only_known_root_stream_noise_is_dropped():
    log_filter = BridgeLogFilter()
    assert not log_filter.filter(
        make_record("root", "ignoring byte stream with topic 'lk.agent.session', no callback attached")
    )
    assert not log_filter.filter(
        make_record("root", "ignoring text stream with topic 'lk.transcription', no callback attached")
    )
    assert log_filter.filter(make_record("root", "ignoring byte stream with topic 'other'"))
    assert log_filter.filter(make_record("livekit", "codec collision"))


def test_health_access_is_dropped_without_hiding_websocket_access():
    log_filter = BridgeLogFilter()
    assert not log_filter.filter(
        make_record("uvicorn.access", '127.0.0.1:1234 - "GET /health HTTP/1.1" 200 OK')
    )
    assert log_filter.filter(
        make_record("uvicorn.access", '127.0.0.1:1234 - "WebSocket /api/ws" [accepted]')
    )
