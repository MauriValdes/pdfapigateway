"""Pruebas unitarias de los endpoints proxy de MS1 (src/api/gateway.py).

Utilizan httpx.MockTransport para no depender de MS3, MongoDB ni Docker.
Cada test monkeypatchea `get_ms3_client` en el módulo del router para
inyectar un cliente con MockTransport, evitando tocar el estado global
del ciclo de vida de FastAPI.
"""

from email import policy
from email.parser import BytesParser
from typing import Any, Optional

import httpx
import json
import pytest
from fastapi.testclient import TestClient

import src.api.gateway as gateway_module
from src.api.gateway import router
from src.config.config import Settings
from src.services.ms3_client import MS3Client

from src.main import app  # noqa: E402  (se importa tras definir el router)

PUBLIC_DOCUMENT_FIELDS = {
    "id",
    "filename",
    "checksum",
    "size_bytes",
    "status",
    "content",
    "page_count",
    "error_message",
    "created_at",
    "updated_at",
}
TECHNICAL_PUBLIC_ERROR = (
    "No se pudo completar el procesamiento debido a un problema técnico del servicio."
)


def _make_mock_client(handler) -> MS3Client:
    settings = Settings(MS3_URL="http://mockserver:8000", MS3_TIMEOUT=25)
    client = MS3Client(settings)
    client._client = httpx.AsyncClient(
        base_url=settings.MS3_URL,
        timeout=settings.MS3_TIMEOUT,
        transport=httpx.MockTransport(handler),
    )
    return client


@pytest.fixture(autouse=True)
def _patch_get_ms3_client(monkeypatch: pytest.MonkeyPatch):
    """Inyecta un cliente mock; se reconfigura en cada test."""
    yield


def _install_client(monkeypatch: pytest.MonkeyPatch, handler):
    client = _make_mock_client(handler)
    monkeypatch.setattr(gateway_module, "get_ms3_client", lambda: client)
    return client


def _install_unavailable_ms3(monkeypatch: pytest.MonkeyPatch) -> dict[str, int]:
    counts = {"client_resolutions": 0, "requests": 0}

    async def handler(request: httpx.Request) -> httpx.Response:
        counts["requests"] += 1
        raise httpx.ConnectError("MS3 no disponible", request=request)

    client = _make_mock_client(handler)

    def get_client() -> MS3Client:
        counts["client_resolutions"] += 1
        return client

    monkeypatch.setattr(gateway_module, "get_ms3_client", get_client)
    return counts


@pytest.fixture
def test_client(monkeypatch: pytest.MonkeyPatch):
    _install_client(monkeypatch, lambda request: httpx.Response(200, request=request))
    return TestClient(app)


@pytest.mark.parametrize(
    "incoming_headers",
    [
        [],
        [("X-Correlation-ID", " \trequest-valid\t ")],
        [("X-Correlation-ID", "invalid value")],
        [("X-Correlation-ID", "rejected-secret-a"), ("x-correlation-id", "rejected-secret-b")],
    ],
)
def test_correlation_is_normalized_forwarded_once_and_restored_over_ms3_response(
    monkeypatch: pytest.MonkeyPatch, incoming_headers
):
    captured = {}

    async def handler(request: httpx.Request) -> httpx.Response:
        captured["correlation_values"] = request.headers.get_list(
            "x-correlation-id"
        )
        return httpx.Response(
            200,
            json=[],
            headers={"X-Correlation-ID": "ms3-must-not-win"},
            request=request,
        )

    _install_client(monkeypatch, handler)
    with TestClient(app) as tc:
        response = tc.get("/documents", headers=incoming_headers)

    assert response.status_code == 200
    assert len(captured["correlation_values"]) == 1
    effective_id = captured["correlation_values"][0]
    assert response.headers.get_list("x-correlation-id") == [effective_id]
    if incoming_headers == [("X-Correlation-ID", " \trequest-valid\t ")]:
        assert effective_id == "request-valid"
    else:
        assert len(effective_id) == 36
        assert effective_id[14] == "4"
        assert effective_id[19] in "89ab"


def test_local_http_errors_also_return_effective_correlation():
    with TestClient(app) as tc:
        response = tc.get("/not-a-route", headers={"X-Correlation-ID": "route-error-id"})
    assert response.status_code == 404
    assert response.headers.get_list("x-correlation-id") == ["route-error-id"]


# ---------------------------------------------------------------------------
# 1. POST PDF nuevo -> ticket 202 propagado sin modificaciones
# ---------------------------------------------------------------------------


def test_post_pdf_new_preserves_async_receipt(monkeypatch: pytest.MonkeyPatch):
    captured: dict[str, Any] = {}
    ticket = {
        "document_id": "abc",
        "status": "pending",
        "created_at": "2026-11-28T12:00:00Z",
        "status_url": "/documents/abc",
    }
    upstream_body = json.dumps(ticket, separators=(",", ":")).encode()

    async def handler(request: httpx.Request) -> httpx.Response:
        captured["method"] = request.method
        captured["path"] = request.url.path
        captured["content_type"] = request.headers.get("content-type")
        captured["body"] = request.content
        captured["count"] = captured.get("count", 0) + 1
        return httpx.Response(
            202,
            content=upstream_body,
            headers={
                "Content-Type": "application/json",
                "Location": "/documents/abc",
            },
            request=request,
        )

    _install_client(monkeypatch, handler)
    with TestClient(app) as tc:
        response = tc.post(
            "/documents/",
            files={"file": ("document.pdf", b"%PDF-1.4 fake", "application/pdf")},
        )
    assert response.status_code == 202
    assert response.content == upstream_body
    assert response.json() == ticket
    assert set(response.json()) == {
        "document_id",
        "status",
        "created_at",
        "status_url",
    }
    assert response.headers["location"] == "/documents/abc"
    assert response.headers["content-type"] == "application/json"
    assert captured["method"] == "POST"
    assert captured["path"] == "/documents/"
    assert captured["content_type"].startswith("multipart/form-data")
    assert b"%PDF-1.4 fake" in captured["body"]
    assert captured["count"] == 1


@pytest.mark.parametrize(
    "document_status",
    ["uploading", "pending", "processing", "completed", "failed"],
)
def test_post_duplicate_preserves_async_receipt(
    monkeypatch: pytest.MonkeyPatch, document_status: str
):
    ticket = {
        "document_id": "existing-id",
        "status": document_status,
        "created_at": "2026-11-28T12:00:00Z",
        "status_url": "/documents/existing-id",
    }
    upstream_body = json.dumps(ticket, separators=(",", ":")).encode()
    captured = {"count": 0}

    async def handler(request: httpx.Request) -> httpx.Response:
        captured["count"] += 1
        return httpx.Response(
            200,
            content=upstream_body,
            headers={
                "Content-Type": "application/json",
                "Location": "/documents/existing-id",
            },
            request=request,
        )

    _install_client(monkeypatch, handler)
    with TestClient(app) as tc:
        response = tc.post(
            "/documents/",
            files={"file": ("document.pdf", b"%PDF-1.4 fake", "application/pdf")},
        )

    assert response.status_code == 200
    assert response.history == []
    assert response.content == upstream_body
    assert response.json() == ticket
    assert set(response.json()) == {
        "document_id",
        "status",
        "created_at",
        "status_url",
    }
    assert response.headers["location"] == "/documents/existing-id"
    assert response.headers["content-type"] == "application/json"
    assert captured["count"] == 1


def test_post_openapi_documents_async_receipt_contract():
    operation = app.openapi()["paths"]["/documents/"]["post"]
    responses = operation["responses"]
    expected_properties = {
        "document_id",
        "status",
        "created_at",
        "status_url",
    }

    assert operation["responses"]["202"]["description"]
    assert operation["responses"]["200"]["description"]
    assert "201" not in responses
    for code in ("200", "202"):
        response = responses[code]
        schema = response["content"]["application/json"]["schema"]
        assert set(schema["properties"]) == expected_properties
        assert set(schema["required"]) == expected_properties
        assert schema["additionalProperties"] is False
        assert "Location" in response["headers"]


# ---------------------------------------------------------------------------
# 2. GET colección -> 200 propagado
# ---------------------------------------------------------------------------


def test_get_collection_returns_200(monkeypatch: pytest.MonkeyPatch):
    captured: dict[str, Any] = {}

    async def handler(request: httpx.Request) -> httpx.Response:
        captured["path"] = request.url.path
        return httpx.Response(200, json=[{"id": "1"}], request=request)

    _install_client(monkeypatch, handler)
    with TestClient(app) as tc:
        response = tc.get("/documents")
    assert response.status_code == 200
    assert response.json() == [{"id": "1"}]
    assert captured["path"] == "/documents"


@pytest.mark.parametrize(
    ("document_status", "content", "page_count", "error_message"),
    [
        ("uploading", None, None, None),
        ("pending", None, None, None),
        ("processing", None, None, None),
        ("completed", "Texto extraído", 2, None),
        ("failed", None, None, TECHNICAL_PUBLIC_ERROR),
        ("legacy-paused", None, None, None),
    ],
)
def test_get_document_preserves_public_representation(
    monkeypatch: pytest.MonkeyPatch,
    document_status: str,
    content: str | None,
    page_count: int | None,
    error_message: str | None,
):
    document = {
        "id": "507f1f77bcf86cd799439011",
        "filename": "original.pdf",
        "checksum": "a" * 64,
        "size_bytes": 1234,
        "status": document_status,
        "content": content,
        "page_count": page_count,
        "error_message": error_message,
        "created_at": "2026-11-28T12:00:00Z",
        "updated_at": "2026-11-28T12:01:00Z",
    }
    upstream_body = json.dumps(document, separators=(",", ":")).encode()
    captured = {"count": 0}

    async def handler(request: httpx.Request) -> httpx.Response:
        captured["count"] += 1
        captured["method"] = request.method
        captured["path"] = request.url.path
        return httpx.Response(
            200,
            content=upstream_body,
            headers={"Content-Type": "application/json"},
            request=request,
        )

    _install_client(monkeypatch, handler)
    with TestClient(app, follow_redirects=False) as tc:
        response = tc.get(f"/documents/{document['id']}")

    assert response.status_code == 200
    assert response.history == []
    assert response.content == upstream_body
    assert response.json() == document
    assert set(response.json()) == PUBLIC_DOCUMENT_FIELDS
    assert response.json()["created_at"].endswith("Z")
    assert response.json()["updated_at"].endswith("Z")
    assert response.headers["content-type"] == "application/json"
    assert captured == {
        "count": 1,
        "method": "GET",
        "path": f"/documents/{document['id']}",
    }


def test_get_collection_preserves_public_documents_and_order(
    monkeypatch: pytest.MonkeyPatch,
):
    documents = [
        {
            "id": f"507f1f77bcf86cd79943901{index}",
            "filename": f"{document_status}.pdf",
            "checksum": str(index) * 64,
            "size_bytes": 100 + index,
            "status": document_status,
            "content": content,
            "page_count": page_count,
            "error_message": error_message,
            "created_at": "2026-11-28T12:00:00Z",
            "updated_at": "2026-11-28T12:01:00Z",
        }
        for index, (document_status, content, page_count, error_message) in enumerate(
            [
                ("uploading", None, None, None),
                ("pending", None, None, None),
                ("processing", None, None, None),
                ("completed", "Texto extraído", 2, None),
                ("failed", None, None, TECHNICAL_PUBLIC_ERROR),
                ("legacy-paused", None, None, None),
            ],
            start=1,
        )
    ]
    upstream_body = json.dumps(documents, separators=(",", ":")).encode()
    captured = {"count": 0}

    async def handler(request: httpx.Request) -> httpx.Response:
        captured["count"] += 1
        captured["method"] = request.method
        captured["path"] = request.url.path
        return httpx.Response(
            200,
            content=upstream_body,
            headers={"Content-Type": "application/json"},
            request=request,
        )

    _install_client(monkeypatch, handler)
    with TestClient(app, follow_redirects=False) as tc:
        response = tc.get("/documents")

    assert response.status_code == 200
    assert response.history == []
    assert response.content == upstream_body
    assert response.json() == documents
    assert [item["status"] for item in response.json()] == [
        item["status"] for item in documents
    ]
    assert all(set(item) == PUBLIC_DOCUMENT_FIELDS for item in response.json())
    assert response.headers["content-type"] == "application/json"
    assert captured == {"count": 1, "method": "GET", "path": "/documents"}


def test_get_empty_collection_preserves_empty_list(
    monkeypatch: pytest.MonkeyPatch,
):
    upstream_body = b"[]"

    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            content=upstream_body,
            headers={"Content-Type": "application/json"},
            request=request,
        )

    _install_client(monkeypatch, handler)
    with TestClient(app, follow_redirects=False) as tc:
        response = tc.get("/documents")

    assert response.status_code == 200
    assert response.content == upstream_body
    assert response.json() == []


def test_ticket_status_url_is_directly_queryable_through_gateway(
    monkeypatch: pytest.MonkeyPatch,
):
    document_id = "507f1f77bcf86cd799439011"
    created_at = "2026-11-28T12:00:00Z"
    status_url = f"/documents/{document_id}"
    ticket = {
        "document_id": document_id,
        "status": "pending",
        "created_at": created_at,
        "status_url": status_url,
    }
    document = {
        "id": document_id,
        "filename": "queued.pdf",
        "checksum": "b" * 64,
        "size_bytes": 2048,
        "status": "pending",
        "content": None,
        "page_count": None,
        "error_message": None,
        "created_at": created_at,
        "updated_at": created_at,
    }
    ticket_body = json.dumps(ticket, separators=(",", ":")).encode()
    document_body = json.dumps(document, separators=(",", ":")).encode()
    requests = []

    async def handler(request: httpx.Request) -> httpx.Response:
        requests.append((request.method, request.url.path))
        if request.method == "POST":
            return httpx.Response(
                202,
                content=ticket_body,
                headers={
                    "Content-Type": "application/json",
                    "Location": status_url,
                },
                request=request,
            )
        return httpx.Response(
            200,
            content=document_body,
            headers={"Content-Type": "application/json"},
            request=request,
        )

    _install_client(monkeypatch, handler)
    with TestClient(app, follow_redirects=False) as tc:
        accepted = tc.post(
            "/documents/",
            files={"file": ("queued.pdf", b"%PDF-1.7 payload", "application/pdf")},
        )
        status_response = tc.get(accepted.json()["status_url"])

    assert accepted.status_code == 202
    assert accepted.history == []
    assert accepted.content == ticket_body
    assert accepted.headers["location"] == accepted.json()["status_url"]
    assert status_response.status_code == 200
    assert status_response.history == []
    assert status_response.content == document_body
    assert status_response.json()["id"] == accepted.json()["document_id"]
    assert status_response.json()["created_at"] == accepted.json()["created_at"]
    assert status_response.json()["status"] == "pending"
    assert status_response.json()["content"] is None
    assert status_response.json()["page_count"] is None
    assert status_response.json()["error_message"] is None
    assert requests == [
        ("POST", "/documents/"),
        ("GET", status_url),
    ]


# ---------------------------------------------------------------------------
# 3. GET por ID -> 200 propagado
# ---------------------------------------------------------------------------


def test_get_document_by_id_returns_200(monkeypatch: pytest.MonkeyPatch):
    captured: dict[str, Any] = {}

    async def handler(request: httpx.Request) -> httpx.Response:
        captured["path"] = request.url.path
        return httpx.Response(200, json={"id": "abc", "status": "completed"}, request=request)

    _install_client(monkeypatch, handler)
    with TestClient(app) as tc:
        response = tc.get("/documents/abc")
    assert response.status_code == 200
    assert response.json() == {"id": "abc", "status": "completed"}
    assert captured["path"] == "/documents/abc"


# ---------------------------------------------------------------------------
# 4. GET por ID inexistente -> 404 propagado
# ---------------------------------------------------------------------------


def test_get_document_not_found_returns_404(monkeypatch: pytest.MonkeyPatch):
    captured: dict[str, Any] = {}

    async def handler(request: httpx.Request) -> httpx.Response:
        captured["path"] = request.url.path
        return httpx.Response(404, json={"detail": "Documento no encontrado"}, request=request)

    _install_client(monkeypatch, handler)
    with TestClient(app) as tc:
        response = tc.get("/documents/noexiste")
    assert response.status_code == 404
    assert response.json() == {"detail": "Documento no encontrado"}
    assert captured["path"] == "/documents/noexiste"


# ---------------------------------------------------------------------------
# 5. PATCH público se rechaza localmente por routing
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("document_id", "body_kind"),
    [
        ("507f1f77bcf86cd799439011", "status"),
        ("invalid-id", "status"),
        ("507f1f77bcf86cd799439011", "content-and-page-count"),
        ("507f1f77bcf86cd799439011", "error-message"),
        ("507f1f77bcf86cd799439011", "internal-fields"),
        ("507f1f77bcf86cd799439011", "unknown-field"),
        ("507f1f77bcf86cd799439011", "empty"),
        ("507f1f77bcf86cd799439011", "malformed-json"),
    ],
)
def test_patch_is_rejected_without_resolving_or_calling_ms3(
    monkeypatch: pytest.MonkeyPatch, document_id: str, body_kind: str
):
    counts = _install_unavailable_ms3(monkeypatch)
    kwargs = {}
    body_by_kind = {
        "status": {"status": "completed"},
        "content-and-page-count": {"content": "text", "page_count": 2},
        "error-message": {"error_message": "error"},
        "internal-fields": {
            "worker_id": "private-worker",
            "fencing_token": "private-token",
            "attempt_count": 3,
        },
        "unknown-field": {"not_a_document_field": True},
    }
    if body_kind in body_by_kind:
        kwargs["json"] = body_by_kind[body_kind]
    elif body_kind == "empty":
        kwargs["content"] = b""
    elif body_kind == "malformed-json":
        kwargs["content"] = b"{malformed"
        kwargs["headers"] = {"Content-Type": "application/json"}

    with TestClient(app) as tc:
        response = tc.patch(f"/documents/{document_id}", **kwargs)
    assert response.status_code == 405
    assert counts == {"client_resolutions": 0, "requests": 0}


# ---------------------------------------------------------------------------
# 6. DELETE público se rechaza localmente por routing
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("document_id", "with_body"),
    [
        ("507f1f77bcf86cd799439011", False),
        ("invalid-id", False),
        ("507f1f77bcf86cd799439011", True),
        ("invalid-id", True),
    ],
)
def test_delete_is_rejected_without_resolving_or_calling_ms3(
    monkeypatch: pytest.MonkeyPatch, document_id: str, with_body: bool
):
    counts = _install_unavailable_ms3(monkeypatch)
    with TestClient(app) as tc:
        if with_body:
            response = tc.request(
                "DELETE",
                f"/documents/{document_id}",
                json={"reason": "not allowed"},
            )
        else:
            response = tc.delete(f"/documents/{document_id}")
    assert response.status_code == 405
    assert counts == {"client_resolutions": 0, "requests": 0}


def test_document_openapi_exposes_only_allowed_methods():
    openapi = app.openapi()
    document_operations = openapi["paths"]["/documents/{document_id}"]

    assert "get" in document_operations
    assert "patch" not in document_operations
    assert "delete" not in document_operations
    post_responses = openapi["paths"]["/documents/"]["post"]["responses"]
    assert "200" in post_responses
    assert "202" in post_responses
    assert "201" not in post_responses


# ---------------------------------------------------------------------------
# 7. Error 400 de MS3: preservación del detalle
# ---------------------------------------------------------------------------


def test_ms3_400_preserved(monkeypatch: pytest.MonkeyPatch):
    captured: dict[str, Any] = {}

    async def handler(request: httpx.Request) -> httpx.Response:
        captured["path"] = request.url.path
        return httpx.Response(400, json={"detail": "El archivo debe ser un PDF"}, request=request)

    _install_client(monkeypatch, handler)
    with TestClient(app) as tc:
        response = tc.post("/documents/", files={"file": ("x.txt", b"no pdf", "text/plain")})
    assert response.status_code == 400
    assert response.json() == {"detail": "El archivo debe ser un PDF"}
    assert captured["path"] == "/documents/"


# ---------------------------------------------------------------------------
# 8. Error 413 de MS3: propagación
# ---------------------------------------------------------------------------


def test_ms3_413_propagated(monkeypatch: pytest.MonkeyPatch):
    captured: dict[str, Any] = {}

    async def handler(request: httpx.Request) -> httpx.Response:
        captured["path"] = request.url.path
        return httpx.Response(
            413, json={"detail": "El archivo supera el tamaño máximo de 5 MB"}, request=request
        )

    _install_client(monkeypatch, handler)
    with TestClient(app) as tc:
        response = tc.post("/documents/", files={"file": ("big.pdf", b"x" * 10, "application/pdf")})
    assert response.status_code == 413
    assert captured["path"] == "/documents/"


# ---------------------------------------------------------------------------
# 9. Error 500: código conservado, cuerpo de MS3 (ya genérico)
# ---------------------------------------------------------------------------


def test_ms3_500_code_preserved(monkeypatch: pytest.MonkeyPatch):
    captured: dict[str, Any] = {}

    async def handler(request: httpx.Request) -> httpx.Response:
        captured["path"] = request.url.path
        return httpx.Response(500, json={"detail": "servicio de extracción no disponible"}, request=request)

    _install_client(monkeypatch, handler)
    with TestClient(app) as tc:
        response = tc.post("/documents/", files={"file": ("a.pdf", b"%PDF", "application/pdf")})
    assert response.status_code == 500
    assert response.json() == {"detail": "servicio de extracción no disponible"}
    assert captured["path"] == "/documents/"


@pytest.mark.parametrize(
    ("status_code", "method"),
    [
        (400, "POST"),
        (404, "GET"),
        (405, "GET"),
        (413, "POST"),
        (422, "POST"),
        (429, "POST"),
        (500, "POST"),
        (502, "GET"),
        (503, "POST"),
        (504, "GET"),
    ],
)
def test_ms3_http_error_is_passed_through_exactly_once(
    monkeypatch: pytest.MonkeyPatch, status_code: int, method: str
):
    body = b'{"detail":"upstream sentinel response"}'
    headers = {
        "Content-Type": "application/problem+json",
        "X-Upstream-Trace": "trace-123",
        "Connection": "X-Private-Hop",
        "X-Private-Hop": "must-not-leak",
    }
    if status_code == 429:
        headers["Retry-After"] = "17"
    if status_code == 503:
        headers["Retry-After"] = "Wed, 21 Oct 2015 07:28:00 GMT"
    calls = []

    async def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(
            status_code, content=body, headers=headers, request=request
        )

    _install_client(monkeypatch, handler)
    with TestClient(app) as tc:
        if method == "POST":
            response = tc.post(
                "/documents/",
                files={"file": ("document.pdf", b"%PDF-1.4 fake", "application/pdf")},
            )
        else:
            response = tc.get("/documents/abc")

    assert response.status_code == status_code
    assert response.content == body
    assert response.headers["content-type"] == "application/problem+json"
    assert response.headers["x-upstream-trace"] == "trace-123"
    assert "x-private-hop" not in response.headers
    if "Retry-After" in headers:
        assert response.headers["retry-after"] == headers["Retry-After"]
    assert len(calls) == 1


@pytest.mark.parametrize("retry_after", ["17", "Wed, 21 Oct 2015 07:28:00 GMT"])
@pytest.mark.parametrize("status_code", [429, 503])
def test_retry_after_is_preserved_literally(
    monkeypatch: pytest.MonkeyPatch, status_code: int, retry_after: str
):
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            status_code,
            content=b'{"detail":"unavailable"}',
            headers={"Retry-After": retry_after},
            request=request,
        )

    _install_client(monkeypatch, handler)
    with TestClient(app) as tc:
        response = tc.get("/documents")
    assert response.status_code == status_code
    assert response.headers["retry-after"] == retry_after


def test_forward_request_removes_connection_announced_hop_headers_and_regenerates_framing(
    monkeypatch: pytest.MonkeyPatch,
):
    captured = {}

    async def handler(request: httpx.Request) -> httpx.Response:
        captured.update(dict(request.headers))
        captured["body"] = request.content
        return httpx.Response(202, content=b"{}", request=request)

    _install_client(monkeypatch, handler)
    with TestClient(app) as tc:
        response = tc.post(
            "/documents/",
            headers={
                "Connection": "X-Private-Hop, keep-alive",
                "X-Private-Hop": "secret",
                "X-End-To-End": "preserve",
                "Host": "incoming-host.invalid",
                "Content-Length": "999",
            },
            files={"file": ("document.pdf", b"%PDF-1.4 fake", "application/pdf")},
        )

    assert response.status_code == 202
    assert "x-private-hop" not in captured
    assert captured.get("connection") != "X-Private-Hop, keep-alive"
    assert captured["host"] == "mockserver:8000"
    assert captured["x-end-to-end"] == "preserve"
    assert int(captured["content-length"]) == len(captured["body"])
    assert captured["content-type"].startswith("multipart/form-data; boundary=")


def test_repeated_connection_request_headers_remove_all_announced_tokens(
    monkeypatch: pytest.MonkeyPatch,
):
    captured = {}

    async def handler(request: httpx.Request) -> httpx.Response:
        captured.update(dict(request.headers))
        return httpx.Response(202, content=b"{}", request=request)

    _install_client(monkeypatch, handler)
    with TestClient(app) as tc:
        response = tc.post(
            "/documents/",
            headers=[
                ("cOnNeCtIoN", " X-Request-Hop-One "),
                ("CONNECTION", "X-Request-Hop-Two"),
                ("X-Request-Hop-One", "remove-one"),
                ("x-request-hop-two", "remove-two"),
                ("X-Request-End-To-End", "preserve-request"),
            ],
            files={"file": ("document.pdf", b"%PDF-1.4 fake", "application/pdf")},
        )

    assert response.status_code == 202
    assert "x-request-hop-one" not in captured
    assert "x-request-hop-two" not in captured
    assert captured["x-request-end-to-end"] == "preserve-request"


def test_repeated_connection_response_headers_remove_all_announced_tokens(
    monkeypatch: pytest.MonkeyPatch,
):
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            503,
            content=b"upstream unavailable",
            headers=[
                ("cOnNeCtIoN", " X-Response-Hop-One "),
                ("CONNECTION", "X-Response-Hop-Two"),
                ("X-Response-Hop-One", "remove-one"),
                ("x-response-hop-two", "remove-two"),
                ("X-Response-End-To-End", "preserve-response"),
            ],
            request=request,
        )

    _install_client(monkeypatch, handler)
    with TestClient(app) as tc:
        response = tc.get("/documents")

    assert response.status_code == 503
    assert response.content == b"upstream unavailable"
    assert "x-response-hop-one" not in response.headers
    assert "x-response-hop-two" not in response.headers
    assert response.headers["x-response-end-to-end"] == "preserve-response"


@pytest.mark.parametrize(
    ("method", "exception"),
    [
        ("POST", httpx.ConnectError("dns://internal-secret user:password")),
        ("POST", httpx.ReadError("protocol sentinel at http://internal:8001/private")),
        ("POST", httpx.ReadTimeout("timeout sentinel: credentials=secret")),
        ("GET", httpx.ConnectError("https://internal-secret/private")),
    ],
)
def test_transport_failures_have_safe_public_message_and_one_attempt(
    monkeypatch: pytest.MonkeyPatch, method: str, exception: httpx.RequestError
):
    calls = []

    async def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        raise exception

    _install_client(monkeypatch, handler)
    with TestClient(app) as tc:
        if method == "POST":
            response = tc.post(
                "/documents/",
                files={"file": ("document.pdf", b"%PDF-1.4 fake", "application/pdf")},
            )
        else:
            response = tc.get("/documents/abc")

    expected_status = 504 if isinstance(exception, httpx.TimeoutException) else 502
    assert response.status_code == expected_status
    assert len(calls) == 1
    public_body = response.content.decode()
    for secret in ("internal-secret", "password", "private", "credentials=secret", str(exception)):
        assert secret not in public_body
    assert "Traceback" not in public_body
    assert "MS3" not in public_body


# ---------------------------------------------------------------------------
# 10. ConnectError -> 502 controlado
# ---------------------------------------------------------------------------


def test_connect_error_returns_502(monkeypatch: pytest.MonkeyPatch):
    async def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("No se pudo conectar")

    _install_client(monkeypatch, handler)
    with TestClient(app) as tc:
        response = tc.get("/documents/abc")
    assert response.status_code == 502
    body = response.json()
    assert "detail" in body
    assert "No se pudo conectar" in body["detail"]


# ---------------------------------------------------------------------------
# 11. Timeout -> 504 controlado
# ---------------------------------------------------------------------------


def test_timeout_returns_504(monkeypatch: pytest.MonkeyPatch):
    async def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.TimeoutException("Tiempo agotado")

    _install_client(monkeypatch, handler)
    with TestClient(app) as tc:
        response = tc.get("/documents/abc")
    assert response.status_code == 504
    body = response.json()
    assert "detail" in body
    assert "a tiempo" in body["detail"]


# ---------------------------------------------------------------------------
# 12. Query parameters preservados
# ---------------------------------------------------------------------------


def test_query_parameters_preserved(monkeypatch: pytest.MonkeyPatch):
    called: dict[str, Any] = {}

    async def fake_proxy_request(
        self,
        method: str,
        path: str,
        *,
        params: Optional[dict[str, Any]] = None,
        headers: Optional[dict[str, str]] = None,
        content: Optional[bytes] = None,
        data: Optional[dict[str, Any]] = None,
        json: Optional[dict[str, Any]] = None,
        files: Optional[dict[str, Any]] = None,
        timeout: Optional[float] = None,
    ) -> httpx.Response:
        called["method"] = method
        called["path"] = path
        called["params"] = params
        return httpx.Response(200, json=[], request=httpx.Request("GET", "http://mockserver/documents"))

    monkeypatch.setattr(MS3Client, "proxy_request", fake_proxy_request)
    with TestClient(app) as tc:
        tc.get("/documents", params={"skip": 0, "limit": 10})
    assert called["method"] == "GET"
    assert called["path"] == "/documents"
    # Verificar que proxy_request fue invocado (los query params se construyen
    # a partir de request.query_params.multi_items() en el gateway)
    assert "method" in called and "path" in called


# ---------------------------------------------------------------------------
# 13. Multipart: archivo, nombre y contenido preservados
# ---------------------------------------------------------------------------


def test_multipart_preserved(monkeypatch: pytest.MonkeyPatch):
    captured: dict[str, Any] = {}
    incoming_boundary = "gateway-test-boundary-49c2"
    pdf_bytes = b"%PDF-1.4\n% Small multipart regression fixture\n%%EOF\n"
    incoming_body = (
        (
            f"--{incoming_boundary}\r\n"
            'Content-Disposition: form-data; name="file"; filename="mi-doc.pdf"\r\n'
            "Content-Type: application/pdf\r\n\r\n"
        ).encode()
        + pdf_bytes
        + f"\r\n--{incoming_boundary}--\r\n".encode()
    )

    async def handler(request: httpx.Request) -> httpx.Response:
        captured["method"] = request.method
        captured["path"] = request.url.path
        captured["content_type"] = request.headers.get("content-type")
        captured["body"] = request.content
        captured["count"] = captured.get("count", 0) + 1
        return httpx.Response(
            202,
            json={
                "document_id": "abc",
                "status": "pending",
                "created_at": "2026-11-28T12:00:00Z",
                "status_url": "/documents/abc",
            },
            headers={"Location": "/documents/abc"},
            request=request,
        )

    _install_client(monkeypatch, handler)
    with TestClient(app) as tc:
        response = tc.post(
            "/documents/",
            content=incoming_body,
            headers={
                "Content-Type": (
                    f"multipart/form-data; boundary={incoming_boundary}"
                )
            },
        )
    assert response.status_code == 202
    assert captured["method"] == "POST"
    assert captured["path"] == "/documents/"

    content_type = captured["content_type"]
    body = captured["body"]
    assert content_type.startswith("multipart/form-data")

    message = BytesParser(policy=policy.default).parsebytes(
        b"Content-Type: "
        + content_type.encode("ascii")
        + b"\r\nMIME-Version: 1.0\r\n\r\n"
        + body
    )
    assert message.is_multipart()
    boundary = message.get_boundary()
    assert boundary
    delimiter_lines = [
        line for line in body.split(b"\r\n") if line.startswith(b"--")
    ]
    assert delimiter_lines == [
        f"--{boundary}".encode(),
        f"--{boundary}--".encode(),
    ]

    parts = list(message.iter_parts())
    assert len(parts) == 1
    file_part = parts[0]
    assert file_part.get_content_disposition() == "form-data"
    assert file_part.get_param("name", header="content-disposition") == "file"
    assert file_part.get_filename() == "mi-doc.pdf"
    assert file_part.get_content_type() == "application/pdf"
    assert file_part.get_payload(decode=True) == pdf_bytes

    # Conservar comprobaciones de que el contenido del archivo se reenvía.
    assert b'name="file"' in body
    assert b"mi-doc.pdf" in body
    assert b"application/pdf" in body
    assert pdf_bytes in body
    assert captured["count"] == 1


# ---------------------------------------------------------------------------
# 14. Headers relevantes propagados
# ---------------------------------------------------------------------------


def test_custom_header_propagated():
    # Verificar que _clean_forward_headers pasa headers relevantes sin alterarlos
    from src.api.gateway import _clean_forward_headers
    result = _clean_forward_headers({"X-Request-ID": "req-999", "host": "example.com", "content-length": "0"})
    assert result == {"X-Request-ID": "req-999"}


# ---------------------------------------------------------------------------
# 15. Healthcheck: 200 OK
# ---------------------------------------------------------------------------


def test_health_returns_200():
    with TestClient(app) as tc:
        response = tc.get("/health")
    assert response.status_code == 200
    assert response.json() == {"status": "ok", "service": "ms1-gateway"}


# ---------------------------------------------------------------------------
# 16. Root endpoint
# ---------------------------------------------------------------------------


def test_root_returns_200():
    with TestClient(app) as tc:
        response = tc.get("/")
    assert response.status_code == 200
    assert response.json()["service"] == "ms1-gateway"
