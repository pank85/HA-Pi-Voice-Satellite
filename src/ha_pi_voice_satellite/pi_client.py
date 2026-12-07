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
        self._timeout = _validate_timeout(timeout)
        self._owns_client = http_client is None
        self._client = http_client or httpx.AsyncClient(timeout=self._timeout, follow_redirects=False)
        self._closed = False

    async def aclose(self) -> None:
        self._closed = True
        if self._owns_client:
            await self._client.aclose()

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
        try:
            async with asyncio.timeout(self._timeout):
                async with self._client.stream('POST', self._url, json=payload, follow_redirects=False) as response:
                    if response.status_code != 200:
                        raise ServiceError('Pi agent request failed', stage='pi', status_code=response.status_code)
                    chunks = []
                    size = 0
                    async for chunk in response.aiter_bytes():
                        size += len(chunk)
                        if size > MAX_HTTP_RESPONSE_BYTES:
                            raise ServiceError('Pi response exceeded maximum size', stage='pi')
                        chunks.append(chunk)
                    body = b''.join(chunks)
        except asyncio.CancelledError:
            raise
        except (TimeoutError, httpx.TimeoutException):
            raise ServiceError('Pi agent request timed out', stage='pi') from None
        except httpx.HTTPError:
            raise ServiceError('Pi agent request failed', stage='pi') from None
        try:
            data = json.loads(body)
            result = data.get('text') if isinstance(data, dict) else None
        except (ValueError, UnicodeDecodeError):
            result = None
        if not isinstance(result, str) or not result.strip() or len(result) > MAX_CHAT_OUTPUT_CHARS:
            raise ServiceError('Pi agent returned an invalid response', stage='pi')
        return result.strip()
