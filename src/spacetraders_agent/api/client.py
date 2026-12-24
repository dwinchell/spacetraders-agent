"""Thin HTTP transport. Only the scheduler calls this."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Mapping, Protocol

import httpx

from spacetraders_agent import __version__
from spacetraders_agent.api.errors import TransportError
from spacetraders_agent.sched.task import Task

DEFAULT_BASE_URL = "https://api.spacetraders.io/v2"


@dataclass
class ApiResponse:
    status: int
    headers: Mapping[str, str] = field(default_factory=dict)
    body: Any = None

    @property
    def data(self) -> Any:
        """The ``data`` envelope SpaceTraders wraps successful responses in."""
        if isinstance(self.body, dict) and "data" in self.body:
            return self.body["data"]
        return self.body


class Transport(Protocol):
    async def send(self, task: Task) -> ApiResponse: ...


class HttpTransport:
    def __init__(
        self,
        token: str,
        base_url: str = DEFAULT_BASE_URL,
        timeout: float = 30.0,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self._client = client or httpx.AsyncClient(
            base_url=base_url,
            timeout=timeout,
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/json",
                "User-Agent": f"spacetraders-agent/{__version__}",
            },
        )

    async def send(self, task: Task) -> ApiResponse:
        kwargs: dict[str, Any] = {}
        if task.body is not None:
            kwargs["json"] = task.body
        if task.params:
            kwargs["params"] = task.params
        try:
            response = await self._client.request(task.method, task.path, **kwargs)
        except httpx.TransportError as exc:  # includes timeouts
            raise TransportError(f"{task.method} {task.path}: {exc!r}") from exc
        body: Any = None
        if response.content:
            try:
                body = response.json()
            except ValueError:
                body = {"raw": response.text[:500]}
        return ApiResponse(response.status_code, response.headers, body)

    async def aclose(self) -> None:
        await self._client.aclose()
