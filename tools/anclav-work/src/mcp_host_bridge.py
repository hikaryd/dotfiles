#!/usr/bin/env python3
"""Host-side MCP gateway serving private 0600 Unix sockets for reverse-SSH tunneling into anclav."""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import json
import logging
import os
import pathlib
import pwd
import re
import signal
import socket
import stat
import sys
import time
from typing import Any
from urllib.parse import urlsplit

import httpx
import mcp.types as types
import uvicorn
from mcp.client.session import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client
from mcp.server.lowlevel import Server
from mcp.server.transport_security import TransportSecuritySettings
from mcp.shared.exceptions import MCPError
from starlette.applications import Starlette
from starlette.background import BackgroundTask
from starlette.requests import Request
from starlette.responses import JSONResponse, Response, StreamingResponse
from starlette.routing import Route

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
logger = logging.getLogger("mcp-host-bridge")

MAX_REQUEST_BODY_BYTES = 4 * 1024 * 1024
LOOPBACK_HOST_RE = re.compile(r"^(?:127\.0\.0\.1|localhost|\[::1\])(?::[0-9]{1,5})?$", re.I)


def expand_real(real_home: str, raw: str) -> pathlib.Path:
    if raw == "~":
        return pathlib.Path(real_home)
    if raw.startswith("~/"):
        return pathlib.Path(real_home) / raw[2:].lstrip("/")
    return pathlib.Path(raw)


def is_allowed_loopback_host(host: str | None) -> bool:
    return bool(host and LOOPBACK_HOST_RE.fullmatch(host.strip()))


def is_allowed_loopback_origin(origin: str | None) -> bool:
    if origin is None:
        return True
    parsed = urlsplit(origin.strip())
    return parsed.scheme == "http" and is_allowed_loopback_host(parsed.netloc)


def bind_private_unix_socket(path: pathlib.Path) -> tuple[socket.socket, tuple[int, int]]:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(path.parent, 0o700)
    if path.exists() or path.is_symlink():
        info = path.lstat()
        if not stat.S_ISSOCK(info.st_mode) or info.st_uid != os.getuid():
            raise RuntimeError(f"Refusing to overwrite non-owned socket: {path}")
        path.unlink()
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    old_umask = os.umask(0o077)
    try:
        sock.bind(str(path))
        os.chmod(path, 0o600)
        st = path.lstat()
        bound_id = (st.st_dev, st.st_ino)
    finally:
        os.umask(old_umask)
    sock.listen(64)
    sock.setblocking(False)
    return sock, bound_id


def unlink_if_same_inode(path: pathlib.Path, expected_dev_ino: tuple[int, int]) -> None:
    try:
        st = path.lstat()
    except FileNotFoundError:
        return
    if (st.st_dev, st.st_ino) == expected_dev_ino:
        path.unlink(missing_ok=True)


def _read_private_text(
    path: pathlib.Path,
    *,
    check_parent_private: bool = False,
    max_bytes: int = 256 * 1024,
) -> str:
    if check_parent_private:
        pinfo = path.parent.lstat()
        if not stat.S_ISDIR(pinfo.st_mode) or pinfo.st_uid != os.getuid() or pinfo.st_mode & 0o077:
            raise RuntimeError(f"Unsafe private directory permissions: {path.parent}")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    fd = os.open(path, flags)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise RuntimeError(f"Unsafe private file (must be owned regular 0600): {path}")
        with os.fdopen(fd, "rb") as stream:
            fd = -1
            raw = stream.read(max_bytes + 1)
    finally:
        if fd >= 0:
            os.close(fd)
    if len(raw) > max_bytes:
        raise RuntimeError(f"Private file too large: {path}")
    return raw.decode("utf-8")


def _validate_bearer_token(token: str, source: pathlib.Path) -> str:
    cleaned = token.strip()
    if not cleaned or any(ord(ch) < 0x21 or ord(ch) > 0x7E for ch in cleaned):
        raise RuntimeError(f"Invalid bearer token in {source} (must be single-line printable ASCII)")
    return cleaned


def read_corp_safe_token(
    real_home: str,
    token_file: str | None,
    fallback_claude_json: str | None = None,
) -> str:
    if token_file:
        tf = expand_real(real_home, token_file)
        try:
            tf.lstat()
        except FileNotFoundError:
            pass
        else:
            # Fail closed whenever token_file exists (including symlinks, FIFOs, bad perms, or empty files).
            return _validate_bearer_token(_read_private_text(tf, check_parent_private=True, max_bytes=4096), tf)
    if fallback_claude_json:
        p = expand_real(real_home, fallback_claude_json)
        try:
            p.lstat()
        except FileNotFoundError:
            pass
        else:
            data = json.loads(_read_private_text(p, check_parent_private=False, max_bytes=4 * 1024 * 1024))
            token = (
                data.get("mcpServers", {})
                .get("corp-safe", {})
                .get("env", {})
                .get("MCP_PROXY_TOKEN", "")
            )
            if not isinstance(token, str):
                raise RuntimeError(f"Invalid MCP_PROXY_TOKEN type in {p}")
            return _validate_bearer_token(token, p)
    raise RuntimeError("corp-safe MCP_PROXY_TOKEN not found in token_file or fallback token_source")


def build_minimal_child_env(real_home: str, extra: dict[str, str] | None = None) -> dict[str, str]:
    env: dict[str, str] = {
        "HOME": real_home,
        "PATH": "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin",
    }
    for key in ("USER", "LOGNAME", "LANG", "LC_ALL", "LC_CTYPE", "TMPDIR"):
        val = os.environ.get(key)
        if val:
            env[key] = val
    if extra:
        env.update(extra)
    return env


def build_http_passthrough_app(
    name: str,
    upstream_base: str,
    bearer_token: str,
) -> Starlette:
    upstream_base = upstream_base.rstrip("/")
    parsed = httpx.URL(upstream_base)
    upstream_host = f"{parsed.host}:{parsed.port}" if parsed.port else (parsed.host or "127.0.0.1")

    client = httpx.AsyncClient(
        timeout=httpx.Timeout(connect=10.0, read=300.0, write=30.0, pool=10.0),
        trust_env=False,
        follow_redirects=False,
    )

    async def bridge_ping(_request: Request) -> JSONResponse:
        return JSONResponse({"bridge": "ok", "server": name})

    async def healthz(_request: Request) -> JSONResponse:
        try:
            r = await client.get(
                f"{upstream_base}/healthz",
                headers={"Host": upstream_host, "Accept-Encoding": "identity"},
                timeout=5.0,
            )
            return JSONResponse(
                {"status": "ok" if r.status_code == 200 else "degraded", "server": name, "upstream_status": r.status_code},
                status_code=200 if r.status_code == 200 else 503,
            )
        except Exception as exc:
            return JSONResponse({"status": "down", "server": name, "error": type(exc).__name__}, status_code=503)

    async def proxy_mcp(request: Request) -> Response:
        if not is_allowed_loopback_host(request.headers.get("host")):
            return JSONResponse({"error": "Invalid Host header"}, status_code=421)
        if not is_allowed_loopback_origin(request.headers.get("origin")):
            return JSONResponse({"error": "Invalid Origin header"}, status_code=403)
        if request.method == "POST":
            ctype = (request.headers.get("content-type") or "").split(";", 1)[0].strip().lower()
            if ctype != "application/json":
                return JSONResponse({"error": "Content-Type must be application/json"}, status_code=415)

        chunks: list[bytes] = []
        total = 0
        async for chunk in request.stream():
            total += len(chunk)
            if total > MAX_REQUEST_BODY_BYTES:
                return JSONResponse({"error": "Request body too large"}, status_code=413)
            chunks.append(chunk)
        body = b"".join(chunks)

        fwd_headers: dict[str, str] = {
            "Host": upstream_host,
            "Authorization": f"Bearer {bearer_token}",
            "Accept-Encoding": "identity",
        }
        for key in ("content-type", "accept", "mcp-session-id", "mcp-protocol-version", "last-event-id"):
            val = request.headers.get(key)
            if val is not None:
                fwd_headers[key] = val

        target_url = f"{upstream_base}{request.url.path}"
        if request.url.query:
            target_url += f"?{request.url.query}"

        req = client.build_request(
            request.method,
            target_url,
            headers=fwd_headers,
            content=body if body else None,
        )
        try:
            upstream_resp = await client.send(req, stream=True)
        except Exception as exc:
            logger.warning("%s upstream error: %s", name, type(exc).__name__)
            return JSONResponse(
                {"error": f"upstream {name} unavailable ({type(exc).__name__})"},
                status_code=502,
            )

        resp_headers: dict[str, str] = {}
        for k, v in upstream_resp.headers.items():
            kl = k.lower()
            if kl in ("content-type", "mcp-session-id", "mcp-protocol-version", "cache-control"):
                resp_headers[k] = v

        async def body_iter():
            try:
                async for chunk in upstream_resp.aiter_raw():
                    yield chunk
            except (httpx.HTTPError, asyncio.CancelledError):
                return
            finally:
                await upstream_resp.aclose()

        return StreamingResponse(
            body_iter(),
            status_code=upstream_resp.status_code,
            headers=resp_headers,
            background=BackgroundTask(upstream_resp.aclose),
        )

    @asynccontextmanager
    async def lifespan(_app: Starlette):
        try:
            yield
        finally:
            await client.aclose()

    return Starlette(
        routes=[
            Route("/bridge-ping", bridge_ping, methods=["GET"]),
            Route("/healthz", healthz, methods=["GET"]),
            Route("/mcp", proxy_mcp, methods=["GET", "POST", "DELETE"]),
        ],
        lifespan=lifespan,
    )


PING_TIMEOUT_S = 10.0


class StdioUpstream:
    """Owns one stdio MCP child in a dedicated task so anyio cancel scopes stay affine."""

    def __init__(
        self,
        name: str,
        command: str,
        args: list[str],
        real_home: str,
        env: dict[str, str] | None = None,
        max_concurrency: int = 1,
    ):
        self.name = name
        self.command = command
        self.args = args
        self.real_home = real_home
        self.env = env
        self.max_concurrency = max_concurrency
        self._in_flight: dict[asyncio.Future[Any], tuple[float, float]] = {}
        self._last_reply = 0.0
        self._queue: asyncio.Queue[tuple[str, Any, float, asyncio.Future[Any]] | None] = asyncio.Queue()
        self._task: asyncio.Task[None] | None = None
        self._closed = False

    def _ensure_started(self) -> None:
        if self._closed:
            raise RuntimeError(f"Upstream {self.name} is closed")
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._worker(), name=f"stdio-{self.name}")

    async def _worker(self) -> None:
        while not self._closed:
            first = await self._queue.get()
            if first is None:
                return
            pending = [first]
            try:
                params = StdioServerParameters(
                    command=self.command,
                    args=self.args,
                    env=build_minimal_child_env(self.real_home, self.env),
                )
                async with stdio_client(params) as (read_stream, write_stream):
                    async with ClientSession(read_stream, write_stream) as session:
                        await asyncio.wait_for(session.initialize(), timeout=30.0)
                        logger.info("Started stdio MCP upstream %s", self.name)
                        self._in_flight.clear()
                        consumers = [
                            asyncio.create_task(self._consume(session, pending.pop(0) if pending else None))
                            for _ in range(self.max_concurrency)
                        ]
                        try:
                            await asyncio.wait(consumers, return_when=asyncio.FIRST_COMPLETED)
                        finally:
                            for task in consumers:
                                task.cancel()
                            await asyncio.gather(*consumers, return_exceptions=True)
            except asyncio.CancelledError:
                for item in pending:
                    if not item[3].done():
                        item[3].cancel()
                return
            except Exception as exc:
                logger.warning("Stdio upstream %s failed: %s: %s", self.name, type(exc).__name__, exc)
                for item in pending:
                    if not item[3].done():
                        item[3].set_exception(exc)

    async def _consume(
        self,
        session: ClientSession,
        item: tuple[str, Any, float, asyncio.Future[Any]] | None,
    ) -> None:
        """Serves queued calls until the bridge closes or the child has to be respawned."""
        while True:
            if item is None:
                item = await self._queue.get()
            if item is None:
                return
            op, payload, timeout, fut = item
            item = None
            if fut.cancelled():
                continue
            self._in_flight[fut] = (time.monotonic(), timeout)
            try:
                result = await asyncio.wait_for(self._dispatch(session, op, payload), timeout=timeout)
                self._last_reply = time.monotonic()
                if not fut.done():
                    fut.set_result(result)
            except asyncio.CancelledError:
                if not fut.done():
                    fut.set_exception(ConnectionError(f"{self.name} was restarted"))
                raise
            except MCPError as exc:
                if not fut.done():
                    fut.set_exception(exc)
                if "closed" in str(exc).lower() or type(exc).__name__ == "ConnectionClosedError":
                    logger.warning("Respawning %s after %s", self.name, type(exc).__name__)
                    return
                self._last_reply = time.monotonic()
            except Exception as exc:
                if not fut.done():
                    fut.set_exception(exc)
                if len(self._in_flight) == 1 or (isinstance(exc, asyncio.TimeoutError) and await self._hung(session)):
                    logger.warning("Respawning %s after %s: %s", self.name, type(exc).__name__, exc)
                    return
                logger.warning("%s call failed with %s, child kept", self.name, type(exc).__name__)
            finally:
                self._in_flight.pop(fut, None)

    async def _hung(self, session: ClientSession) -> bool:
        """Overlapping calls: a child busy with a longer call is silent too, so wait out the longest limit, then ping."""
        calls = self._in_flight.values()
        silent_since = max(self._last_reply, min(started for started, _ in calls))
        if time.monotonic() - silent_since < max(timeout for _, timeout in calls):
            return False
        try:
            await asyncio.wait_for(session.send_ping(), timeout=PING_TIMEOUT_S)
        except Exception:
            return self._last_reply <= silent_since
        self._last_reply = time.monotonic()
        return False

    async def _dispatch(self, session: ClientSession, op: str, payload: Any) -> Any:
        if op == "list_tools":
            return await session.list_tools()
        if op == "call_tool":
            name, arguments = payload
            return await session.call_tool(name, arguments=arguments)
        if op == "list_resources":
            return await session.list_resources()
        if op == "read_resource":
            return await session.read_resource(payload)
        if op == "list_prompts":
            return await session.list_prompts()
        if op == "get_prompt":
            name, arguments = payload
            return await session.get_prompt(name, arguments=arguments)
        raise ValueError(f"Unsupported op: {op}")

    async def call(self, op: str, payload: Any = None, timeout: float = 180.0) -> Any:
        self._ensure_started()
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[Any] = loop.create_future()
        await self._queue.put((op, payload, timeout, fut))
        return await asyncio.wait_for(fut, timeout=timeout + 15.0)

    async def close(self) -> None:
        self._closed = True
        if self._task is not None and not self._task.done():
            await self._queue.put(None)
            try:
                await asyncio.wait_for(asyncio.shield(self._task), timeout=0.5)
            except asyncio.TimeoutError:
                self._task.cancel()
                await asyncio.gather(self._task, return_exceptions=True)


def build_stdio_bridge_app(name: str, upstream: StdioUpstream) -> Starlette:
    async def on_list_tools(
        _ctx: Any, _params: types.PaginatedRequestParams | None
    ) -> types.ListToolsResult:
        return await upstream.call("list_tools", timeout=60.0)

    async def on_call_tool(
        _ctx: Any, params: types.CallToolRequestParams
    ) -> types.CallToolResult:
        try:
            return await upstream.call(
                "call_tool",
                (params.name, dict(params.arguments or {})),
                timeout=180.0,
            )
        except Exception as exc:
            logger.warning("%s call_tool %s failed: %s", name, params.name, type(exc).__name__)
            return types.CallToolResult(
                is_error=True,
                content=[types.TextContent(type="text", text=f"BRIDGE_ERROR ({name}): {type(exc).__name__}")],
            )

    async def on_list_resources(
        _ctx: Any, _params: types.PaginatedRequestParams | None
    ) -> types.ListResourcesResult:
        try:
            return await upstream.call("list_resources", timeout=30.0)
        except Exception:
            return types.ListResourcesResult(resources=[])

    async def on_read_resource(
        _ctx: Any, params: types.ReadResourceRequestParams
    ) -> types.ReadResourceResult:
        return await upstream.call("read_resource", params.uri, timeout=60.0)

    async def on_list_prompts(
        _ctx: Any, _params: types.PaginatedRequestParams | None
    ) -> types.ListPromptsResult:
        try:
            return await upstream.call("list_prompts", timeout=30.0)
        except Exception:
            return types.ListPromptsResult(prompts=[])

    async def on_get_prompt(
        _ctx: Any, params: types.GetPromptRequestParams
    ) -> types.GetPromptResult:
        return await upstream.call(
            "get_prompt",
            (params.name, dict(params.arguments or {})),
            timeout=60.0,
        )

    server = Server(
        name,
        on_list_tools=on_list_tools,
        on_call_tool=on_call_tool,
        on_list_resources=on_list_resources,
        on_read_resource=on_read_resource,
        on_list_prompts=on_list_prompts,
        on_get_prompt=on_get_prompt,
    )

    security = TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=["127.0.0.1", "127.0.0.1:*", "localhost", "localhost:*", "[::1]", "[::1]:*"],
        allowed_origins=["http://127.0.0.1", "http://127.0.0.1:*", "http://localhost", "http://localhost:*", "http://[::1]", "http://[::1]:*"],
    )

    async def bridge_ping(_request: Request) -> JSONResponse:
        return JSONResponse({"bridge": "ok", "server": name})

    async def healthz(_request: Request) -> JSONResponse:
        return JSONResponse({"status": "ok", "server": name, "transport": "stdio-bridge"})

    return server.streamable_http_app(
        streamable_http_path="/mcp",
        stateless_http=True,
        max_request_body_size=MAX_REQUEST_BODY_BYTES,
        transport_security=security,
        host="127.0.0.1",
        custom_starlette_routes=[
            Route("/bridge-ping", bridge_ping, methods=["GET"]),
            Route("/healthz", healthz, methods=["GET"]),
        ],
    )


async def serve_all(config_path: str) -> None:
    cfg = json.loads(pathlib.Path(config_path).read_text(encoding="utf-8"))
    real_home = cfg.get("real_home") or pwd.getpwuid(os.getuid()).pw_dir
    run_dir = expand_real(real_home, cfg.get("run_dir") or "~/.local/share/anclav-work/run")
    run_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(run_dir, 0o700)

    servers: list[tuple[uvicorn.Server, socket.socket, pathlib.Path, tuple[int, int]]] = []
    upstreams: list[StdioUpstream] = []

    for entry in cfg.get("mcps", []):
        if not entry.get("enabled", True):
            continue
        name = entry["name"]
        sock_path = run_dir / f"mcp-{name}.sock"
        kind = entry["kind"]
        if kind == "http_corp_safe":
            token = read_corp_safe_token(real_home, entry.get("token_file"), entry.get("token_source"))
            app = build_http_passthrough_app(name, entry["upstream_url"], token)
        elif kind == "stdio":
            max_concurrency = entry.get("max_concurrency", 1)
            if type(max_concurrency) is not int or not 1 <= max_concurrency <= 32:
                raise ValueError(f"Invalid max_concurrency for MCP bridge {name}: must be an integer from 1 to 32")
            upstream = StdioUpstream(
                name=name,
                command=entry["command"],
                args=list(entry.get("args", [])),
                real_home=real_home,
                env=dict(entry.get("env", {})),
                max_concurrency=max_concurrency,
            )
            upstreams.append(upstream)
            app = build_stdio_bridge_app(name, upstream)
        else:
            raise ValueError(f"Unknown MCP bridge kind: {kind}")

        sock, bound_id = bind_private_unix_socket(sock_path)
        uconfig = uvicorn.Config(
            app,
            log_level="warning",
            access_log=False,
            timeout_graceful_shutdown=2,
        )
        server = uvicorn.Server(uconfig)
        servers.append((server, sock, sock_path, bound_id))
        logger.info("Bound MCP bridge %s on %s", name, sock_path)

    if not servers:
        raise RuntimeError("No enabled MCP bridges configured")

    loop = asyncio.get_running_loop()

    def trigger_stop() -> None:
        for srv, _, _, _ in servers:
            srv.should_exit = True

    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, trigger_stop)

    tasks = [asyncio.create_task(srv.serve(sockets=[sock])) for srv, sock, _, _ in servers]
    try:
        await asyncio.gather(*tasks)
    finally:
        if upstreams:
            await asyncio.gather(*(u.close() for u in upstreams), return_exceptions=True)
        for _, sock, sock_path, bound_id in servers:
            try:
                sock.close()
            except OSError:
                pass
            unlink_if_same_inode(sock_path, bound_id)


def main() -> int:
    os.umask(0o077)
    if len(sys.argv) != 2:
        print("Usage: mcp_host_bridge.py <config.json>", file=sys.stderr)
        return 2
    asyncio.run(serve_all(sys.argv[1]))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
