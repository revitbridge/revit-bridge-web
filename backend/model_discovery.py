"""Fetch the model catalogue without retaining credentials or provider diagnostics."""
import asyncio
import json
import logging
from typing import Literal

import httpx
from pydantic import BaseModel, Field

from backend.api.errors import ApiError
from revit_harness.embed import clean_surrogates

TIMEOUT = 10.0
MAX_BYTES = 2 * 1024 * 1024
MAX_MODELS = 500
MAX_CREATED = 253_402_300_799  # Last Unix second in year 9999.
_log = logging.getLogger(__name__)

FailureReason = Literal["unauthorized", "not_found", "timeout", "unreachable", "invalid_reply", "too_large", "redirect"]


class ModelsUnavailable(BaseModel):
    error: Literal["models_unavailable"]
    reason: FailureReason


class DiscoveredModel(BaseModel):
    id: str = Field(max_length=200)
    created: int | None
    owned_by: str | None = Field(max_length=100)


class ModelList(BaseModel):
    models: list[DiscoveredModel] = Field(max_length=MAX_MODELS)
    truncated: bool


class _Unavailable(Exception):
    def __init__(self, reason: FailureReason):
        super().__init__(reason)
        self.reason = reason


async def _check_status(response: httpx.Response):
    # Run before httpx even parses a redirect's Location.
    if response.headers.get("Content-Encoding", "identity").strip().lower() != "identity":
        raise _Unavailable("invalid_reply")
    if response.is_redirect:
        raise _Unavailable("redirect")
    if response.status_code in (401, 403):
        raise _Unavailable("unauthorized")
    if response.status_code in (404, 405):
        raise _Unavailable("not_found")
    if not response.is_success:
        raise _Unavailable("invalid_reply")


def _parse(body: bytearray, key: str) -> ModelList:
    payload = json.loads(body)
    id_field = "id"
    rows = payload
    if isinstance(payload, dict):
        rows = payload.get("data")
        if not isinstance(rows, list):
            rows = payload.get("models")
            id_field = "name"
    if not isinstance(rows, list):
        raise _Unavailable("invalid_reply")

    found = {}
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get(id_field), str):
            continue
        name = clean_surrogates(row[id_field]).strip()
        if id_field == "name":
            name = name.removeprefix("models/").strip()
        if not name or len(name) > 200 or name in found or (key and key in name):
            continue
        owner = row.get("owned_by")
        owner = clean_surrogates(owner)[:100] if isinstance(owner, str) and not (key and key in owner) else None
        created = row.get("created")
        if type(created) is not int or not 0 <= created <= MAX_CREATED or (key and key in str(created)):
            created = None
        found[name] = DiscoveredModel(id=name, created=created, owned_by=owner)

    models = sorted(found.values(), key=lambda m: (m.created is None, -(m.created or 0), m.id.casefold()))
    return ModelList(models=models[:MAX_MODELS], truncated=len(models) > MAX_MODELS)


async def discover(base_url: str, key: str) -> ModelList:
    url = httpx.URL(base_url).copy_with(query=None, fragment=None)
    headers = {"Accept-Encoding": "identity"}
    if key:
        headers["Authorization"] = f"Bearer {key}"
    try:
        async with asyncio.timeout(TIMEOUT), httpx.AsyncClient(
            timeout=TIMEOUT, follow_redirects=False, event_hooks={"response": [_check_status]},
        ) as client:
            async with client.stream("GET", str(url).rstrip("/") + "/models", headers=headers) as response:
                body = bytearray()
                async for chunk in response.aiter_raw():
                    if len(body) + len(chunk) > MAX_BYTES:
                        raise _Unavailable("too_large")
                    body.extend(chunk)
        return _parse(body, key)
    except _Unavailable as exc:
        reason = exc.reason
    except (TimeoutError, httpx.TimeoutException):
        reason = "timeout"
    except (httpx.DecodingError, ValueError, RecursionError):
        reason = "invalid_reply"
    except (httpx.RequestError, httpx.InvalidURL, OSError):
        reason = "unreachable"
    # Outside the handler: the API exception has no provider exception chain.
    host = url.raw_host.decode("ascii")
    _log.warning("Model discovery %s for %s", reason, "<redacted>" if key and key in host else host)
    raise ApiError(502, "models_unavailable", reason=reason)
