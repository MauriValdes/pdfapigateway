"""Router de proxy hacia MS3 (PDF CRUD Service).

Los endpoints de MS1 son transparentes: reciben solicitudes externas y las
derivan a MS3 sin transformar los DTO, sin validar el contenido del PDF,
sin calcular hashes y sin invocar directamente a MS2. Toda esa lógica
permanece en MS3.

Sigue el mismo patrón de enrutado que MS3:
- GET  /documents     → @router.get("")   (sin slash final)
- POST /documents/    → @router.post("/") (con slash final)

Starlette 1.10.0 no permite dos rutas independientes en el mismo path exacto
con métodos diferentes; al compilar el enrutador, solo uno de los métodos
sobrevive. Por ello se usan rutas con path distinto (con/sin slash final),
idéntico al enfoque de MS3.
"""

import logging

from fastapi import APIRouter, File, HTTPException, Request, UploadFile, status
from fastapi.responses import Response

from src.core.request_correlation import (
    correlation_id_hash,
    get_correlation_id,
)
from src.services.ms3_client import (
    MS3Client,
    MS3ClientError,
    MS3ConnectionError,
    MS3TimeoutError,
    get_ms3_client,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/documents", tags=["documents"])

# Cabeceras hop-by-hop que no se reenvían ni al cliente ni a MS3 (RFC 7230).
_HOP_BY_HOP_HEADERS = {
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailer",
    "transfer-encoding",
    "upgrade",
}

_RECEIPT_OPENAPI_SCHEMA = {
    "type": "object",
    "properties": {
        "document_id": {"type": "string"},
        "status": {
            "type": "string",
            "enum": ["uploading", "pending", "processing", "completed", "failed"],
        },
        "created_at": {"type": "string", "format": "date-time"},
        "status_url": {"type": "string"},
    },
    "required": ["document_id", "status", "created_at", "status_url"],
    "additionalProperties": False,
}


def _connection_header_tokens(
    headers: dict[str, str], connection_values: list[str] | None = None
) -> set[str]:
    """Obtiene los nombres de headers hop-by-hop anunciados por Connection."""
    tokens = {
        token.strip().lower()
        for key, value in headers.items()
        if key.lower() == "connection"
        for token in value.split(",")
        if token.strip()
    }
    tokens.update(
        token.strip().lower()
        for value in connection_values or []
        for token in value.split(",")
        if token.strip()
    )
    return tokens


def _clean_forward_headers(
    headers: dict[str, str], connection_values: list[str] | None = None
) -> dict[str, str]:
    """Elimina cabeceras de transporte y de host antes de reenviar a MS3."""
    connection_tokens = _connection_header_tokens(headers, connection_values)
    return {
        key: value
        for key, value in headers.items()
        if key.lower() not in _HOP_BY_HOP_HEADERS
        and key.lower() not in connection_tokens
        and key.lower() not in {"host", "content-length"}
    }


def _clean_response_headers(headers: dict[str, str]) -> dict[str, str]:
    """Elimina cabeceras de transporte antes de devolver al cliente."""
    connection_tokens = _connection_header_tokens(headers)
    return {
        key: value
        for key, value in headers.items()
        if key.lower() not in _HOP_BY_HOP_HEADERS
        and key.lower() not in connection_tokens
        and key.lower() != "content-length"
    }


def _forward_response(response) -> Response:
    """Construye una respuesta de FastAPI preservando código, cuerpo y Content-Type."""
    upstream_ids = response.headers.get_list("x-correlation-id")
    effective_id = get_correlation_id()
    if effective_id is not None and upstream_ids != [effective_id]:
        logger.warning(
            "MS3 correlation response differed from the gateway request",
            extra={
                "event": "ms3.protocol.correlation_mismatch",
                "correlation_id_hash": correlation_id_hash(effective_id),
                "http_status": response.status_code,
                "upstream_correlation_header_count": len(upstream_ids),
            },
        )
    return Response(
        content=response.content,
        status_code=response.status_code,
        headers=_clean_response_headers(dict(response.headers)),
        media_type=response.headers.get("content-type"),
    )


def _forward_request_headers(
    headers: dict[str, str] | None = None,
    connection_values: list[str] | None = None,
) -> dict[str, str]:
    """Forward clean headers with exactly the effective request correlation."""
    forwarded = _clean_forward_headers(headers or {}, connection_values)
    for key in tuple(forwarded):
        if key.lower() == "x-correlation-id":
            del forwarded[key]
    effective_id = get_correlation_id()
    if effective_id is not None:
        forwarded["X-Correlation-ID"] = effective_id
    return forwarded


def _raise_transport_error(exc: MS3ClientError) -> None:
    """Convierte errores de transporte en respuestas HTTP controladas del Gateway."""
    if isinstance(exc, MS3TimeoutError):
        raise HTTPException(
            status_code=status.HTTP_504_GATEWAY_TIMEOUT,
            detail="El servicio de documentos no respondió a tiempo",
        )
    if isinstance(exc, MS3ConnectionError):
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="No se pudo conectar con el servicio de documentos",
        )
    raise HTTPException(
        status_code=status.HTTP_502_BAD_GATEWAY,
        detail="Error al comunicarse con el servicio de documentos",
    )


# ---------------------------------------------------------------------------
# Endpoints proxy
# ---------------------------------------------------------------------------


@router.post(
    "/",
    status_code=status.HTTP_202_ACCEPTED,
    summary="Recibir un PDF para procesamiento asíncrono",
    description=(
        "Recibe un archivo PDF en multipart/form-data (campo 'file') y lo "
        "deriva a MS3. MS3 responde con un ticket de recepción; el resultado "
        "se consulta posteriormente mediante status_url."
    ),
    responses={
        status.HTTP_200_OK: {
            "description": "Checksum duplicado; se devuelve el ticket del documento existente.",
            "content": {
                "application/json": {"schema": _RECEIPT_OPENAPI_SCHEMA}
            },
            "headers": {
                "Location": {
                    "description": "Ruta relativa para consultar el documento.",
                    "schema": {"type": "string"},
                }
            },
        },
        status.HTTP_202_ACCEPTED: {
            "description": "Recepción nueva o recuperación exitosa.",
            "content": {
                "application/json": {"schema": _RECEIPT_OPENAPI_SCHEMA}
            },
            "headers": {
                "Location": {
                    "description": "Ruta relativa para consultar el documento.",
                    "schema": {"type": "string"},
                }
            },
        },
    },
)
async def upload_pdf(request: Request, file: UploadFile = File(...)):
    client: MS3Client = get_ms3_client()
    try:
        files = {
            "file": (
                file.filename or "document.pdf",
                file.file,
                file.content_type or "application/pdf",
            )
        }
        response = await client.proxy_request(
            "POST",
            "/documents/",
            headers=_forward_request_headers(
                dict(request.headers), request.headers.getlist("connection")
            ),
            files=files,
        )
    except MS3ClientError as exc:
        _raise_transport_error(exc)
    return _forward_response(response)

@router.get(
    "",
    summary="Listar documentos",
    description="Devuelve la lista de documentos registrados en MS3.",
)
async def list_documents():
    client: MS3Client = get_ms3_client()
    try:
        response = await client.proxy_request(
            "GET",
            "/documents",
            headers=_forward_request_headers(),
        )
    except MS3ClientError as exc:
        _raise_transport_error(exc)
    return _forward_response(response)


@router.get(
    "/{document_id}",
    summary="Obtener un documento por ID",
    description="Devuelve el documento identificado por document_id.",
)
async def get_document(document_id: str, request: Request):
    client: MS3Client = get_ms3_client()
    try:
        response = await client.proxy_request(
            "GET",
            f"/documents/{document_id}",
            headers=_forward_request_headers(
                dict(request.headers), request.headers.getlist("connection")
            ),
        )
    except MS3ClientError as exc:
        _raise_transport_error(exc)
    return _forward_response(response)
