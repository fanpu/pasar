"""Other machines in the cluster: the last state read from each peer, and forwarding a request to
the machine that owns what it changes. See docs/cluster.md."""

import asyncio
import time
from dataclasses import dataclass
from urllib.parse import quote

import httpx
from fastapi import HTTPException, Request
from fastapi.responses import RedirectResponse, StreamingResponse

from pasar.config import ClusterConfig

POLL_EVERY = 2.0
POLL_TIMEOUT = 1.0


@dataclass
class Peer:
    url: str
    reachable: bool = False
    last_seen: float | None = None
    error: str | None = None
    snapshot: dict | None = None
    cpu: dict | None = None
    modal: dict | None = None


def _reason(exc: Exception) -> str:
    if isinstance(exc, (TimeoutError, httpx.TimeoutException)):
        return f"no answer within {POLL_TIMEOUT:g} s"
    if isinstance(exc, httpx.ConnectError):
        return "cannot connect"
    if isinstance(exc, httpx.HTTPStatusError):
        return f"HTTP {exc.response.status_code} from {exc.request.url.path}"
    if isinstance(exc, ValueError):
        return str(exc)
    return type(exc).__name__


async def _get(client: httpx.AsyncClient, url: str, key: str, *, missing_ok: bool = False):
    resp = await client.get(url)
    if missing_ok and resp.status_code == 404:
        return None
    resp.raise_for_status()
    try:
        body = resp.json()
    except ValueError:
        body = None
    if not isinstance(body, dict) or key not in body:
        raise ValueError(f"malformed reply from {resp.request.url.path}")
    return body


class Cluster:
    def __init__(self, cfg: ClusterConfig, *, transport: httpx.AsyncBaseTransport | None = None,
                 clock=time.time):
        self.name = cfg.name
        self.peers = {name: Peer(url=url.rstrip("/")) for name, url in cfg.peers.items()}
        self.clock = clock
        self._transport = transport  # tests swap in httpx.MockTransport

    def _client(self, timeout) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=self._transport, timeout=timeout)

    async def poll_once(self) -> None:
        async with self._client(POLL_TIMEOUT) as client:
            await asyncio.gather(*(self._poll(client, peer) for peer in self.peers.values()))

    async def _poll(self, client: httpx.AsyncClient, peer: Peer) -> None:
        try:
            async with asyncio.timeout(POLL_TIMEOUT):
                # A cpu-only peer serves no GPU snapshot, so its 404 is an answer, not a fault.
                reads = await asyncio.gather(
                    _get(client, f"{peer.url}/api/snapshot", "status", missing_ok=True),
                    _get(client, f"{peer.url}/api/cpu", "jobs"),
                    _get(client, f"{peer.url}/api/modal-queue", "accounts"),
                    return_exceptions=True)
            for read in reads:
                if isinstance(read, BaseException):
                    raise read
            snapshot, cpu, modal = reads
        except Exception as exc:  # noqa: BLE001 -- the poller outlives any one bad answer
            # Keep the last good read: the peer may well still be running those jobs.
            peer.reachable, peer.error = False, _reason(exc)
            return
        peer.snapshot, peer.cpu, peer.modal = snapshot, cpu, modal
        peer.reachable, peer.error, peer.last_seen = True, None, self.clock()

    async def run(self, stop: asyncio.Event) -> None:
        if not self.peers:
            return
        while not stop.is_set():
            await self.poll_once()
            try:
                await asyncio.wait_for(stop.wait(), timeout=POLL_EVERY)
            except TimeoutError:
                pass

    def view(self, own: dict) -> dict:
        """`own` holds this machine's snapshot, cpu and modal bodies, computed by the caller."""
        machines = [{"name": self.name, "self": True, "url": None, "reachable": True,
                     "last_seen": self.clock(), "error": None, **own}]
        for name, p in self.peers.items():
            machines.append({"name": name, "self": False, "url": p.url, "reachable": p.reachable,
                             "last_seen": p.last_seen, "error": p.error, "snapshot": p.snapshot,
                             "cpu": p.cpu, "modal": p.modal})
        return {"self": self.name, "machines": machines}

    async def forward(self, name: str, path: str, request: Request):
        """Send `request` to `/api/{path}` on machine `name` and pass its answer back, streaming,
        so a followed log keeps flowing."""
        segments = path.split("/")
        if any(s in ("", ".", "..") for s in segments) or ":" in path or "\\" in path:
            raise HTTPException(400, "path must stay under /api/")
        query = request.url.query
        if name == self.name:
            return RedirectResponse(f"/api/{quote(path)}" + (f"?{query}" if query else ""),
                                    status_code=307)
        peer = self.peers.get(name)
        if peer is None:
            raise HTTPException(404, f"no machine named {name!r} in this cluster")
        url = httpx.URL(f"{peer.url}/api/{quote(path)}").copy_with(query=query.encode() or None)
        headers = {k: v for k in ("content-type", "accept") if (v := request.headers.get(k))}
        # No read timeout: a followed log or a long pull is quiet for as long as it likes.
        client = self._client(httpx.Timeout(None, connect=POLL_TIMEOUT))
        upstream = client.build_request(request.method, url, headers=headers,
                                        content=await request.body())
        try:
            resp = await client.send(upstream, stream=True)
        except httpx.HTTPError as exc:
            await client.aclose()
            raise HTTPException(502, f"{name} is unreachable: {_reason(exc)}") from None

        async def body():
            try:
                async for chunk in resp.aiter_bytes():
                    yield chunk
            except httpx.HTTPError:
                pass
            finally:
                await resp.aclose()
                await client.aclose()

        passed = {k: resp.headers[k] for k in ("content-type", "cache-control") if k in resp.headers}
        return StreamingResponse(body(), status_code=resp.status_code, headers=passed)
