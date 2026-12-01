import asyncio
import hashlib
import io
import json
import logging
import re

import pytest

from src.core.request_correlation import (
    CorrelationContextMiddleware,
    correlation_id_hash,
    get_correlation_id,
    resolve_correlation_id,
)


def test_correlation_header_uses_only_outer_sp_htab_and_ascii_grammar():
    assert resolve_correlation_id([b" \tId-A.z_9:-\t "]) == ("Id-A.z_9:-", None)
    assert resolve_correlation_id([b"a" * 128]) == ("a" * 128, None)


@pytest.mark.parametrize(
    ("values", "reason"),
    [
        ([], "missing"),
        ([b""], "invalid"),
        ([b" \t "], "invalid"),
        ([b"a" * 129], "invalid"),
        ([b"id with space"], "invalid"),
        ([b"id\tinside"], "invalid"),
        ([b"comma,id"], "invalid"),
        ([b"\xff"], "invalid"),
        ([b"id-1", b"id-2"], "repeated"),
    ],
)
def test_missing_invalid_and_repeated_values_generate_uuid4(values, reason):
    effective, actual_reason = resolve_correlation_id(values)
    assert actual_reason == reason
    assert re.fullmatch(
        r"[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}",
        effective,
    )
    assert all(
        not value
        or not value.decode("ascii", errors="ignore")
        or value.decode("ascii", errors="ignore") not in effective
        for value in values
    )


def test_context_hash_is_sha256_hex_of_only_the_effective_id():
    effective, reason = resolve_correlation_id([b"opaque-id"])
    assert reason is None
    assert correlation_id_hash(effective) == hashlib.sha256(
        b"opaque-id"
    ).hexdigest()


@pytest.mark.asyncio
async def test_middleware_overwrites_upstream_response_id_and_isolates_concurrency():
    observed = []

    async def app(scope, receive, send):
        observed.append(get_correlation_id())
        await asyncio.sleep(0)
        await send(
            {
                "type": "http.response.start",
                "status": 200,
                "headers": [
                    (b"x-correlation-id", b"upstream-value"),
                    (b"X-Correlation-ID", b"also-upstream"),
                ],
            }
        )
        await send({"type": "http.response.body", "body": b"ok"})

    middleware = CorrelationContextMiddleware(app)

    async def invoke(request_id):
        messages = []

        async def send(message):
            messages.append(message)

        await middleware(
            {
                "type": "http",
                "method": "GET",
                "path": "/",
                "headers": [(b"x-correlation-id", request_id.encode())],
            },
            None,
            send,
        )
        return messages[0]["headers"]

    headers_a, headers_b = await asyncio.gather(
        invoke("request-a"), invoke("request-b")
    )
    assert observed == ["request-a", "request-b"]
    assert dict(headers_a)[b"X-Correlation-ID"] == b"request-a"
    assert dict(headers_b)[b"X-Correlation-ID"] == b"request-b"
    assert sum(name.lower() == b"x-correlation-id" for name, _ in headers_a) == 1
    assert get_correlation_id() is None


@pytest.mark.asyncio
async def test_middleware_cleans_context_after_exceptions_and_cancellation():
    async def raising_app(scope, receive, send):
        assert get_correlation_id() == "request-error"
        raise RuntimeError("diagnostic")

    messages = []

    async def send(message):
        messages.append(message)

    with pytest.raises(RuntimeError, match="diagnostic"):
        await CorrelationContextMiddleware(raising_app)(
            {
                "type": "http",
                "method": "GET",
                "path": "/",
                "headers": [(b"x-correlation-id", b"request-error")],
            },
            None,
            send,
        )
    assert get_correlation_id() is None
    assert messages and messages[0]["status"] == 500
    assert (b"X-Correlation-ID", b"request-error") in messages[0]["headers"]

    async def cancelling_app(scope, receive, send):
        raise asyncio.CancelledError()

    with pytest.raises(asyncio.CancelledError):
        await CorrelationContextMiddleware(cancelling_app)(
            {
                "type": "http",
                "method": "GET",
                "path": "/",
                "headers": [(b"x-correlation-id", b"request-cancel")],
            },
            None,
            send,
        )
    assert get_correlation_id() is None


@pytest.mark.parametrize("correlation_id", ["A", "a", "0", ".", "_", ":", "-"])
def test_one_character_id_preserves_hash_json_keys_and_trusted_metadata(
    correlation_id
):
    from fastapi.testclient import TestClient

    from src.core.logging_config import JsonFormatter
    from src.main import app

    logger = logging.getLogger("src.core.request_correlation")
    previous_level = logger.level
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(JsonFormatter("ms1-gateway"))
    logger.setLevel(logging.INFO)
    logger.addHandler(handler)
    try:
        with TestClient(app) as client:
            response = client.get(
                "/health", headers={"X-Correlation-ID": correlation_id}
            )
        log_output = stream.getvalue()
    finally:
        logger.removeHandler(handler)
        handler.close()
        logger.setLevel(previous_level)

    assert response.headers.get_list("x-correlation-id") == [correlation_id]
    records = [
        json.loads(line)
        for line in log_output.splitlines()
        if line.startswith("{")
    ]
    response_log = next(
        item
        for item in records
        if item.get("event") == "http.response.completed"
    )
    assert response_log["correlation_id_hash"] == hashlib.sha256(
        correlation_id.encode("ascii")
    ).hexdigest()
    assert response_log["event"] == "http.response.completed"
    assert response_log["service"] == "ms1-gateway"
    assert response_log["message"] == "Gateway response sent"
    assert "correlation_id_hash" in response_log


@pytest.mark.asyncio
async def test_json_logging_redacts_effective_rejected_ids_and_traceback():
    from src.core.logging_config import JsonFormatter
    from src.core.request_correlation import CorrelationHashFilter

    logger = logging.getLogger("test.gateway.correlation.redaction")
    old_level = logger.level
    old_propagate = logger.propagate
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(JsonFormatter("ms1-gateway"))
    handler.addFilter(CorrelationHashFilter())
    logger.setLevel(logging.ERROR)
    logger.propagate = False
    logger.addHandler(handler)
    rejected = ("rejected-secret-one", "rejected-secret-two")
    sent = []

    async def app(scope, receive, send):
        effective = get_correlation_id()
        try:
            raise RuntimeError(
                f"safe diagnostic; effective={effective}; "
                f"rejected={rejected[0]}:{rejected[1]}"
            )
        except RuntimeError:
            logger.exception(
                "Processing failed for %s and %s",
                effective,
                rejected[0],
                extra={"rejected_value": rejected[1]},
            )
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})

    async def send(message):
        sent.append(message)

    try:
        await CorrelationContextMiddleware(app)(
            {
                "type": "http",
                "method": "GET",
                "path": "/",
                "headers": [
                    (b"x-correlation-id", rejected[0].encode()),
                    (b"X-Correlation-ID", rejected[1].encode()),
                ],
            },
            None,
            send,
        )
        output = stream.getvalue()
    finally:
        logger.removeHandler(handler)
        handler.close()
        logger.setLevel(old_level)
        logger.propagate = old_propagate

    effective_id = dict(sent[0]["headers"])[b"X-Correlation-ID"].decode("ascii")
    record = json.loads(output)
    assert "RuntimeError" in record["exception"]
    assert "safe diagnostic" in record["exception"]
    assert effective_id not in output
    assert all(value not in output for value in rejected)
    assert record["correlation_id_hash"] == hashlib.sha256(
        effective_id.encode("ascii")
    ).hexdigest()


@pytest.mark.asyncio
async def test_reraised_exception_is_sanitized_before_outer_server_logging():
    rejected = ("rejected-private-one", "rejected-private-two")
    messages = []

    async def app(scope, receive, send):
        effective = get_correlation_id()
        raise RuntimeError(
            f"safe diagnosis effective=prefix{effective}suffix; "
            f"headers=prefix{rejected[0]}suffix|prefix{rejected[1]}suffix"
        )

    async def send(message):
        messages.append(message)

    with pytest.raises(RuntimeError) as raised:
        await CorrelationContextMiddleware(app)(
            {
                "type": "http",
                "method": "GET",
                "path": "/",
                "headers": [
                    (b"x-correlation-id", rejected[0].encode()),
                    (b"X-Correlation-ID", rejected[1].encode()),
                ],
            },
            None,
            send,
        )

    escaped_exception = str(raised.value)
    assert "safe diagnosis" in escaped_exception
    assert all(value not in escaped_exception for value in rejected)
    effective_id = dict(messages[0]["headers"])[b"X-Correlation-ID"].decode()
    assert effective_id not in escaped_exception
