"""Client for the private Pi agent service."""

from __future__ import annotations

import asyncio
import json
from uuid import uuid4

import httpx

from .services import MAX_CHAT_OUTPUT_CHARS, MAX_HTTP_RESPONSE_BYTES, MAX_TEXT_CHARS, ServiceError, _validate_timeout


class PiChat:
    def __init__(self, base_url: str, timeout: float, http_client: httpx.AsyncClient | None = None) -> None:
        self._url = base_url.rstrip('/') + '/turn'
        self._reset_url = base_url.rstrip('/') + '/reset'
        self._timeout = _validate_timeout(timeout)
        self._owns_client = http_client is None
        self._client = http_client or httpx.AsyncClient(timeout=self._timeout, follow_redirects=False)
        self._closed = False

    async def aclose(self) -> None:
        self._closed = True
        if self._owns_client:
            await self._client.aclose()

    async def _post(self, url: str, payload: dict[str, str], action: str) -> bytes:
        """POST `payload` and return a bounded response body, sanitizing failures."""
        try:
            async with asyncio.timeout(self._timeout):
                async with self._client.stream('POST', url, json=payload, follow_redirects=False) as response:
                    if response.status_code != 200:
                        raise ServiceError(f'{action} failed', stage='pi', status_code=response.status_code)
                    chunks = []
                    size = 0
                    async for chunk in response.aiter_bytes():
                        size += len(chunk)
                        if size > MAX_HTTP_RESPONSE_BYTES:
                            raise ServiceError('Pi response exceeded maximum size', stage='pi')
                        chunks.append(chunk)
                    return b''.join(chunks)
        except asyncio.CancelledError:
            raise
        except (TimeoutError, httpx.TimeoutException):
            raise ServiceError(f'{action} timed out', stage='pi') from None
        except httpx.HTTPError:
            raise ServiceError(f'{action} failed', stage='pi') from None

    async def complete(self, text: str, *, system: str | None = None) -> str:
        if not isinstance(text, str):
            raise TypeError('text must be a string')
        if not text.strip() or len(text) > MAX_TEXT_CHARS:
            raise ServiceError('Invalid Pi prompt text', stage='pi')
        if self._closed:
            raise ServiceError('Pi client is closed', stage='pi')
        payload = {'text': text.strip(), 'requestId': str(uuid4())}
        if system:
            payload['system'] = system
        body = await self._post(self._url, payload, 'Pi agent request')
        try:
            data = json.loads(body)
            result = data.get('text') if isinstance(data, dict) else None
        except (ValueError, UnicodeDecodeError):
            result = None
        if not isinstance(result, str) or not result.strip() or len(result) > MAX_CHAT_OUTPUT_CHARS:
            raise ServiceError('Pi agent returned an invalid response', stage='pi')
        return result.strip()

    async def reset(self) -> str:
        """Start a new agent conversation and return its session id."""
        if self._closed:
            raise ServiceError('Pi client is closed', stage='pi')
        body = await self._post(self._reset_url, {}, 'Pi agent reset')
        try:
            data = json.loads(body)
            result = data.get('id') if isinstance(data, dict) else None
        except (ValueError, UnicodeDecodeError):
            result = None
        if not isinstance(result, str) or not result.strip():
            raise ServiceError('Pi agent returned an invalid reset response', stage='pi')
        return result.strip()
