"""Correlation identity and log redaction at the MS1 HTTP boundary."""

from __future__ import annotations

import asyncio
import hashlib
import logging
import re
import uuid
from collections.abc import Mapping
from contextvars import ContextVar, Token


_VALID_ID = re.compile(r"[A-Za-z0-9._:-]{1,128}\Z", re.ASCII)
_CORRELATION_ID: ContextVar[str | None] = ContextVar(
    "ms1_correlation_id", default=None
)
_REJECTED_VALUES: ContextVar[tuple[str, ...]] = ContextVar(
    "ms1_rejected_correlation_values", default=()
)
_logger = logging.getLogger(__name__)
_TRUSTED_LOG_FIELDS = frozenset(
    {
        "timestamp",
        "level",
        "service",
        "logger",
        "event",
        "correlation_id_hash",
        "correlation_reason",
        "correlation_source",
        "document_id",
        "processing_cycle_id",
        "worker_id",
        "http_method",
        "http_route",
        "http_status",
        "outcome",
        "error_code",
        "duration_ms",
        "upstream_correlation_header_count",
    }
)
_CORRELATION_TOKEN_CHARS = r"A-Za-z0-9._:-"


def get_correlation_id() -> str | None:
    return _CORRELATION_ID.get()


def correlation_id_hash(value: str | None = None) -> str | None:
    effective = get_correlation_id() if value is None else value
    if effective is None:
        return None
    return hashlib.sha256(effective.encode("ascii")).hexdigest()


def resolve_correlation_id(
    values: list[bytes] | tuple[bytes, ...],
) -> tuple[str, str | None]:
    """Normalize one header value or create UUIDv4 for missing/bad input."""
    if not values:
        return str(uuid.uuid4()), "missing"
    if len(values) != 1:
        return str(uuid.uuid4()), "repeated"
    try:
        value = values[0].decode("ascii").strip(" \t")
    except UnicodeDecodeError:
        return str(uuid.uuid4()), "invalid"
    if not _VALID_ID.fullmatch(value):
        return str(uuid.uuid4()), "invalid"
    return value, None


def _redact_text(value: str, *, exact: bool = False) -> str:
    correlation_id = get_correlation_id()
    if correlation_id:
        if exact:
            value = value.replace(correlation_id, "[CORRELATION REDACTED]")
        else:
            pattern = re.compile(
                rf"(?<![{_CORRELATION_TOKEN_CHARS}]){re.escape(correlation_id)}"
                rf"(?![{_CORRELATION_TOKEN_CHARS}])"
            )
            value = pattern.sub("[CORRELATION REDACTED]", value)
    for rejected in _REJECTED_VALUES.get():
        if not rejected:
            continue
        if exact:
            value = value.replace(rejected, "[HEADER REDACTED]")
        else:
            pattern = re.compile(
                rf"(?<![{_CORRELATION_TOKEN_CHARS}]){re.escape(rejected)}"
                rf"(?![{_CORRELATION_TOKEN_CHARS}])"
            )
            value = pattern.sub("[HEADER REDACTED]", value)
    return value


def redact_request_values(
    value, *, field_name: str | None = None, exact: bool = False
):
    """Remove effective and rejected IDs recursively from a JSON log payload."""
    if field_name in _TRUSTED_LOG_FIELDS:
        return value
    exact = exact or field_name in {"exception", "stack"}
    if isinstance(value, str):
        return _redact_text(value, exact=exact)
    if isinstance(value, (bytes, bytearray, memoryview)):
        return _redact_text(bytes(value).decode("latin-1"), exact=exact)
    if isinstance(value, Mapping):
        return {
            (
                key
                if not isinstance(key, str) or key in _TRUSTED_LOG_FIELDS
                else _redact_text(key)
            ): redact_request_values(
                item,
                field_name=key if isinstance(key, str) else None,
                exact=exact,
            )
            for key, item in value.items()
        }
    if isinstance(value, (list, tuple, set, frozenset)):
        return [redact_request_values(item, exact=exact) for item in value]
    return value


def _sanitize_exception_for_outer_logging(error: BaseException) -> None:
    """Scrub exception chains before re-raising beyond the request ContextVar."""
    pending = [error]
    seen: set[int] = set()
    while pending:
        current = pending.pop()
        if id(current) in seen:
            continue
        seen.add(id(current))
        try:
            current.args = tuple(
                redact_request_values(arg, exact=True) for arg in current.args
            )
        except (AttributeError, TypeError):
            pass
        notes = getattr(current, "__notes__", None)
        if notes:
            current.__notes__ = [_redact_text(note, exact=True) for note in notes]
        pending.extend(
            chained
            for chained in (current.__cause__, current.__context__)
            if chained is not None
        )


def _rejected_redaction_values(values: list[bytes]) -> tuple[str, ...]:
    candidates: set[str] = set()
    for raw in values:
        if not raw:
            continue
        candidates.add(raw.decode("latin-1"))
        candidates.add(repr(raw))
        try:
            decoded = raw.decode("utf-8")
        except UnicodeDecodeError:
            continue
        if decoded:
            candidates.add(decoded)
            trimmed = decoded.strip(" \t")
            if trimmed:
                candidates.add(trimmed)
    return tuple(sorted(candidates, key=len, reverse=True))


class CorrelationHashFilter(logging.Filter):
    """Attach a request's SHA-256 ID fingerprint, never its original value."""

    def filter(self, record: logging.LogRecord) -> bool:
        digest = correlation_id_hash()
        if digest is not None:
            record.correlation_id_hash = digest
        return True


class CorrelationContextMiddleware:
    """Outermost ASGI wrapper for request IDs, response headers, and cleanup."""

    def __init__(self, app):
        self.app = app

    def __getattr__(self, name):
        # Preserve FastAPI's public app attributes for integrations and tests.
        return getattr(self.app, name)

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return

        raw_values = [
            value
            for name, value in scope.get("headers", ())
            if name.lower() == b"x-correlation-id"
        ]
        effective_id, reason = resolve_correlation_id(raw_values)
        id_token: Token = _CORRELATION_ID.set(effective_id)
        rejected_token = _REJECTED_VALUES.set(
            _rejected_redaction_values(raw_values)
            if reason in {"invalid", "repeated"}
            else ()
        )
        response_started = False
        method = scope.get("method")

        if reason is not None:
            _logger.info(
                "Correlation identifier resolved at gateway boundary",
                extra={
                    "event": "http.request.correlation_resolved",
                    "correlation_id_hash": correlation_id_hash(effective_id),
                    "correlation_reason": reason,
                    "http_method": method,
                },
            )

        async def send_with_correlation(message):
            nonlocal response_started
            if message.get("type") == "http.response.start":
                headers = [
                    (name, value)
                    for name, value in message.get("headers", [])
                    if name.lower() != b"x-correlation-id"
                ]
                headers.append(
                    (b"X-Correlation-ID", effective_id.encode("ascii"))
                )
                message = {**message, "headers": headers}
                response_started = True
                route = scope.get("route")
                route_path = getattr(route, "path", None)
                _logger.info(
                    "Gateway response sent",
                    extra={
                        "event": "http.response.completed",
                        "correlation_id_hash": correlation_id_hash(effective_id),
                        "http_method": method,
                        "http_route": route_path,
                        "http_status": message.get("status"),
                    },
                )
            await send(message)

        try:
            await self.app(scope, receive, send_with_correlation)
        except BaseException as error:
            if isinstance(error, (KeyboardInterrupt, SystemExit)):
                raise
            _sanitize_exception_for_outer_logging(error)
            _logger.error(
                "Gateway request failed",
                extra={
                    "event": "http.request.failed",
                    "correlation_id_hash": correlation_id_hash(effective_id),
                    "http_method": method,
                    "error_code": type(error).__name__,
                },
            )
            if not response_started and not isinstance(
                error, asyncio.CancelledError
            ):
                from starlette.responses import PlainTextResponse

                response = PlainTextResponse(
                    "Internal Server Error", status_code=500
                )
                await response(scope, receive, send_with_correlation)
            raise
        finally:
            _REJECTED_VALUES.reset(rejected_token)
            _CORRELATION_ID.reset(id_token)
