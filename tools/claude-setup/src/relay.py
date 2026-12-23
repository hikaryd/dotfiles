import base64
import fcntl
import hashlib
import hmac
import ipaddress
import json
import os
from pathlib import Path
import re
import resource
import signal
import socket
import stat
import sys
from urllib.parse import unquote

from guard import validate_proxy
from install_local import open_private


CODE_HASH = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
IDLE_TIMEOUT = 600
HALF_CLOSED_IDLE_TIMEOUT = 60


def raise_nofile(target=4096):
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    limit = target if hard == resource.RLIM_INFINITY else min(target, hard)
    if limit > soft:
        try:
            resource.setrlimit(resource.RLIMIT_NOFILE, (limit, hard))
            soft = resource.getrlimit(resource.RLIMIT_NOFILE)[0]
        except (OSError, ValueError):
            pass
    return soft


def unsafe_ip(ip):
    return (ip.is_loopback or ip.is_link_local or ip.is_unspecified or ip.is_multicast
            or ip.is_reserved or getattr(ip, "ipv4_mapped", None))


def validate_direct_hosts(value):
    if not isinstance(value, (list, tuple)) or len(value) > 32:
        raise ValueError("Invalid direct HTTPS hosts")
    hosts = []
    for host in value:
        if not isinstance(host, str) or len(host) > 261 or not host.isascii():
            raise ValueError("Invalid direct HTTPS hosts")
        match = re.fullmatch(r"(\[[0-9A-Fa-f:.]+\]|[A-Za-z0-9.-]+)(?::([0-9]{1,5}))?", host)
        if not match:
            raise ValueError("Invalid direct HTTPS hosts")
        host, port = match.groups()
        if port is not None and (str(int(port)) != port or not 1 <= int(port) <= 65535):
            raise ValueError("Invalid direct HTTPS hosts")
        host = host.lower()
        literal = host[1:-1] if host.startswith("[") else host
        try:
            ip = ipaddress.ip_address(literal)
        except ValueError:
            labels = host.split(".")
            if (len(host) > 253 or len(labels) < 2 or labels[-1].isdigit()
                    or any(not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label) for label in labels)):
                raise ValueError("Invalid direct HTTPS hosts") from None
        else:
            if str(ip) != literal or (ip.version == 6) != host.startswith("[") or unsafe_ip(ip):
                raise ValueError("Invalid direct HTTPS hosts")
        hosts.append(host + (":" + port if port and port != "443" else ""))
    return tuple(sorted(set(hosts)))


def fingerprint(url, direct_hosts=()):
    hosts = validate_direct_hosts(direct_hosts)
    data = json.dumps(["claude-guard-relay-v2", CODE_HASH, url, hosts], separators=(",", ":")).encode()
    return hashlib.sha256(data).hexdigest()


def parse_request(header, direct_hosts):
    lines = header[:-4].split(b"\r\n")
    first = re.fullmatch(rb"CONNECT ([!-~]+) HTTP/1\.[01]", lines[0]) if lines else None
    if not first:
        return None, {}
    try:
        host = validate_direct_hosts([first.group(1).decode("ascii")])[0]
    except ValueError:
        return None, {}
    if host not in direct_hosts:
        return None, {}
    _, target, version = lines[0].split(b" ")
    fields = {}
    for line in lines[1:]:
        if not re.fullmatch(rb"[!#$%&'*+.^_`|~0-9A-Za-z-]+:[\x09\x20-\x7e]*", line):
            raise ValueError("Invalid request")
        name, value = line.split(b":", 1)
        name = name.lower()
        if name in fields and name in (b"host", b"proxy-authorization", b"content-length", b"transfer-encoding"):
            raise ValueError("Invalid request")
        fields[name] = value.strip(b" \t")
    if not re.fullmatch(rb"([A-Za-z0-9.-]+|\[[0-9A-Fa-f:.]+\]):([0-9]{1,5})", target):
        raise ValueError("Invalid request")
    if ((version == b"HTTP/1.1" and b"host" not in fields)
            or (b"host" in fields and validate_direct_hosts([fields[b"host"].decode("ascii")])[0] != host) or b"transfer-encoding" in fields
            or fields.get(b"content-length", b"0") != b"0"):
        raise ValueError("Invalid request")
    return host, fields


async def direct_connection(endpoint):
    loop = asyncio.get_running_loop()
    match = re.fullmatch(r"(\[[^]]+\]|[^:]+)(?::([0-9]+))?", endpoint)
    host, port = match.group(1), int(match.group(2) or 443)
    host = host[1:-1] if host.startswith("[") else host
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        answers = await loop.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    else:
        answers = [(socket.AF_INET if ip.version == 4 else socket.AF_INET6, None, None, None, (host, port))]
    if not answers:
        raise OSError("No addresses")
    for family, _, _, _, address in answers:
        if family not in (socket.AF_INET, socket.AF_INET6):
            raise OSError("Unsafe address")
        ip = ipaddress.ip_address(address[0])
        if unsafe_ip(ip):
            raise OSError("Unsafe address")
    for family, _, _, _, address in answers:
        try:
            return await asyncio.open_connection(address[0], port, family=family, flags=socket.AI_NUMERICHOST)
        except OSError:
            continue
    raise OSError("Connection failed")


def bind_loopback():
    for _ in range(16):
        ipv4 = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        ipv6 = socket.socket(socket.AF_INET6, socket.SOCK_STREAM)
        try:
            ipv6.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
            ipv4.bind(("127.0.0.1", 0))
            port = ipv4.getsockname()[1]
            ipv6.bind(("::1", port))
            for listener in (ipv4, ipv6):
                listener.listen(128)
                listener.setblocking(False)
            return port, [ipv4, ipv6]
        except OSError:
            ipv4.close()
            ipv6.close()
    raise RuntimeError("Cannot reserve both loopback addresses for the proxy relay")


async def serve(url, state, direct_hosts=()):
    proxy = validate_proxy(url)
    direct_hosts = validate_direct_hosts(direct_hosts)
    state = Path(state)
    info = state.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise RuntimeError("Relay state must be an owned private directory")
    lock = open_private(state / "service.lock")
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    # macOS defaults RLIMIT_NOFILE to 256; each proxied connection holds two sockets.
    max_clients = min(256, max(16, (raise_nofile() - 64) // 2))
    port, listeners = bind_loopback()
    active = set()
    stopped = asyncio.Event()
    loop = asyncio.get_running_loop()
    tls = ssl.create_default_context() if proxy.scheme == "https" else None

    async def pump(reader, writer, incoming, upstream):
        last_activity = loop.time()
        idle_limit = IDLE_TIMEOUT
        # TLS transports cannot half-close, so there the first EOF ends the tunnel.
        half_close = upstream.can_write_eof()

        async def forward(source, sink):
            nonlocal last_activity, idle_limit
            while True:
                left = last_activity + idle_limit - loop.time()
                if left <= 0:
                    raise asyncio.TimeoutError()
                try:
                    # Wake up periodically: the peer direction may have half-closed and lowered the limit.
                    data = await asyncio.wait_for(source.read(65536), min(left, HALF_CLOSED_IDLE_TIMEOUT))
                except asyncio.TimeoutError:
                    continue
                last_activity = loop.time()
                if not data:
                    if half_close:
                        idle_limit = HALF_CLOSED_IDLE_TIMEOUT
                        sink.write_eof()
                    return
                sink.write(data)
                await asyncio.wait_for(sink.drain(), 30)
                last_activity = loop.time()

        tasks = [asyncio.create_task(forward(reader, upstream)),
                 asyncio.create_task(forward(incoming, writer))]
        try:
            await asyncio.wait(tasks, return_when=asyncio.FIRST_EXCEPTION if half_close else asyncio.FIRST_COMPLETED)
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    async def client(reader, writer):
        task = asyncio.current_task()
        if stopped.is_set() or len(active) >= max_clients:
            writer.close()
            return
        active.add(task)
        upstream = None
        try:
            header = b""
            host = None
            if direct_hosts:
                try:
                    header = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 10)
                    if len(header) > 16384:
                        raise ValueError("Invalid request")
                    host, fields = parse_request(header, direct_hosts)
                except (ValueError, asyncio.LimitOverrunError, asyncio.IncompleteReadError, asyncio.TimeoutError):
                    writer.write(b"HTTP/1.1 400 Bad Request\r\nConnection: close\r\n\r\n")
                    await writer.drain()
                    return
            if host in direct_hosts:
                if proxy.username is not None:
                    credentials = unquote(proxy.username) + ":" + unquote(proxy.password or "")
                    expected = b"Basic " + base64.b64encode(credentials.encode())
                    if not hmac.compare_digest(fields.get(b"proxy-authorization", b""), expected):
                        writer.write(b"HTTP/1.1 407 Proxy Authentication Required\r\nProxy-Authenticate: Basic realm=\"proxy\"\r\nConnection: close\r\n\r\n")
                        await writer.drain()
                        return
                try:
                    incoming, upstream = await asyncio.wait_for(direct_connection(host), 15)
                except (OSError, asyncio.TimeoutError):
                    writer.write(b"HTTP/1.1 502 Bad Gateway\r\nConnection: close\r\n\r\n")
                    await writer.drain()
                    return
                writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                await writer.drain()
            else:
                incoming, upstream = await asyncio.wait_for(
                    asyncio.open_connection(proxy.hostname, proxy.port, family=socket.AF_INET,
                                            ssl=tls, server_hostname=proxy.hostname if tls else None),
                    15,
                )
                if header:
                    upstream.write(header)
                    await upstream.drain()
            await pump(reader, writer, incoming, upstream)
        except (OSError, asyncio.TimeoutError, ssl.SSLError):
            pass
        finally:
            writer.close()
            if upstream:
                upstream.close()
            active.discard(task)

    async def control(reader, writer):
        try:
            command = await asyncio.wait_for(reader.readline(), 2)
            if command == b"status\n":
                response = {"port": port, "fingerprint": fingerprint(url, direct_hosts), "pid": os.getpid()}
                writer.write(json.dumps(response).encode() + b"\n")
                await writer.drain()
            elif command == b"stop\n":
                stopped.set()
        except (OSError, ValueError, asyncio.TimeoutError):
            pass
        finally:
            writer.close()

    control_path = state / "control.sock"
    if control_path.exists() or control_path.is_symlink():
        info = control_path.lstat()
        if not stat.S_ISSOCK(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise RuntimeError("Refusing foreign relay control path")
        control_path.unlink()
    servers = [await asyncio.start_server(client, sock=item, limit=16384) for item in listeners]
    servers.append(await asyncio.start_unix_server(control, path=str(control_path), limit=64))
    os.chmod(control_path, 0o600)
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stopped.set)
    try:
        await stopped.wait()
    finally:
        for server in servers:
            server.close()
        for task in list(active):
            task.cancel()
        await asyncio.gather(*list(active), return_exceptions=True)
        for server in servers:
            await server.wait_closed()
        control_path.unlink(missing_ok=True)
        lock.close()


if __name__ == "__main__":
    # The launcher imports this module on every start and needs neither of these.
    import asyncio
    import ssl

    os.umask(0o077)
    try:
        request = json.loads(sys.stdin.buffer.readline(32768))
        asyncio.run(serve(request["proxy_url"], sys.argv[1], request.get("direct_https_hosts", [])))
    except (OSError, ValueError, RuntimeError, KeyError):
        print("Proxy relay failed closed. Check proxy settings and relay ownership.", file=sys.stderr)
        sys.exit(1)
