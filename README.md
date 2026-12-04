# MS1 — PDF API Gateway

MS1 is the public HTTP entry point. It proxies document requests to MS3 and does not access MongoDB/GridFS or call MS2 directly. In the integrated Compose deployment, Traefik public is the only host-published application endpoint (`127.0.0.1:8080` by default).

## Contract

| Method | Path | Behavior |
|---|---|---|
| GET | `/health` | MS1 liveness |
| POST | `/documents/` | Proxy PDF upload to MS3 |
| GET | `/documents` | List documents |
| GET | `/documents/{document_id}` | Query document/status |

New durable receipt returns `202` and a ticket with `document_id`, `status_url` and `Location`; duplicate checksum returns `200` and the existing identity. Extraction is asynchronous and the caller polls the status endpoint. `PATCH`/`DELETE` are not supported. MS1 preserves upstream business status/body and maps connection failures to `502`, timeouts to `504`. Correlation ID handling is documented in the integration contract; logs do not expose raw IDs.

## Local development

Python 3.12+ and `uv` are required. Clone `pdfapigateway` beside `pdfinfraestructure`; prepare the central local `.env` from `pdfinfraestructure/.env.example` without committing it.

```sh
uv sync --locked
uv run --env-file ../pdfinfraestructure/.env uvicorn src.main:app --host 0.0.0.0 --port 8000
uv run --locked pytest -q
```

Local MS1 defaults to `MS3_URL=http://localhost:8001`; the integrated Compose injects `http://crud-service:8000`. Do not add secrets to this repository. For the supported integrated stack, follow the [Infrastructure README](https://github.com/MauriValdes/pdfinfraestructure/blob/integration/stage6-final/README.md).

## Limits

MS1 does not retry POSTs; a timeout leaves receipt outcome uncertain. The client can retry the same file and MS3 idempotency handles duplicate checksum. A `502` indicates transport failure to the upstream, not an HTTP 503 returned by MS3. Health checks only MS1 process liveness, not downstream readiness.
