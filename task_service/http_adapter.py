"""Bounded, read-only HTTP integration for the http.get operation."""
import asyncio
from dataclasses import dataclass
from urllib.parse import urlsplit

import httpx

from .tools import ToolResult


@dataclass(frozen=True)
class RetryPolicy:
    attempt_timeout: float = 1.0
    total_timeout: float = 3.0
    max_attempts: int = 3
    backoff: float = 0.1


class HTTPAdapter:
    RETRY_STATUSES = frozenset({502, 503, 504})

    def __init__(self, base_url: str, policy: RetryPolicy | None = None):
        parts = urlsplit(base_url)
        if (parts.scheme not in ('http', 'https') or not parts.hostname
                or parts.username is not None or parts.query or parts.fragment):
            raise ValueError('Provider base URL must be an HTTP(S) URL without credentials, query or fragment')
        self.base_url = base_url.rstrip('/') + '/'
        self.policy = policy or RetryPolicy()

    def get(self, resource: str) -> ToolResult:
        # The existing synchronous Job worker executes this in a worker thread.
        return asyncio.run(self._bounded_get(resource))

    async def _bounded_get(self, resource: str) -> ToolResult:
        try:
            return await asyncio.wait_for(self._get(resource), self.policy.total_timeout)
        except asyncio.TimeoutError:
            return ToolResult.failure('PROVIDER_TIMEOUT', 'Provider operation deadline exceeded')

    async def _get(self, resource: str) -> ToolResult:
        policy = self.policy
        deadline = asyncio.get_running_loop().time() + policy.total_timeout
        # No implicit transport retries, proxy environment or redirects.
        async with httpx.AsyncClient(transport=httpx.AsyncHTTPTransport(retries=0, trust_env=False),
                                     trust_env=False, follow_redirects=False) as client:
            for attempt in range(policy.max_attempts):
                remaining = deadline - asyncio.get_running_loop().time()
                if remaining <= 0:
                    return ToolResult.failure('PROVIDER_TIMEOUT', 'Provider operation deadline exceeded')
                try:
                    response = await asyncio.wait_for(
                        client.get(self.base_url + resource, headers={'Accept': 'application/json'}, timeout=None),
                        min(policy.attempt_timeout, remaining),
                    )
                except (asyncio.TimeoutError, httpx.TimeoutException):
                    failure = ToolResult.failure('PROVIDER_TIMEOUT', 'Provider attempt timed out')
                except (httpx.NetworkError, httpx.RemoteProtocolError):
                    failure = ToolResult.failure('PROVIDER_REQUEST_FAILED', 'Provider connection failed')
                except httpx.RequestError:
                    return ToolResult.failure('PROVIDER_REQUEST_FAILED', 'Provider request failed')
                else:
                    if response.status_code == 200:
                        return self._decode(response)
                    failure = ToolResult.failure('PROVIDER_REQUEST_FAILED', f'Provider HTTP {response.status_code}')
                    if response.status_code not in self.RETRY_STATUSES:
                        return failure
                if attempt + 1 == policy.max_attempts:
                    return failure
                delay = policy.backoff * 2 ** attempt
                if delay >= deadline - asyncio.get_running_loop().time():
                    return ToolResult.failure('PROVIDER_TIMEOUT', 'No time left for retry')
                await asyncio.sleep(delay)
        raise AssertionError('Retry policy must allow at least one attempt')

    @staticmethod
    def _decode(response: httpx.Response) -> ToolResult:
        media_type = response.headers.get('Content-Type', '').split(';', 1)[0].strip().lower()
        if media_type != 'application/json':
            return ToolResult.failure('PROVIDER_BAD_RESPONSE', 'Expected application/json')
        try:
            data = response.json()
        except (ValueError, UnicodeError):
            return ToolResult.failure('PROVIDER_BAD_RESPONSE', 'Invalid JSON response')
        # P6 regression: verify the provider's domain payload, not just JSON syntax.
        if not isinstance(data, dict) or not isinstance(data.get('value'), str) or not data['value']:
            return ToolResult.failure('PROVIDER_BAD_RESPONSE', 'Expected a non-empty string value')
        return ToolResult.success(data['value'])
