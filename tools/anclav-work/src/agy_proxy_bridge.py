#!/usr/bin/env python3
"""Host-side authenticating SOCKS5 / HTTP CONNECT bridge for agy profiles in anclav VM.

Reads private upstream proxy URLs on the host (~/.config/agy/<profile>.proxy) and exposes
local unauthenticated 0600 Unix sockets for SSH -R forwarding into the guest. Upstream proxy
credentials and IPs never enter the VM, and SOCKS5 replies zero out BND.ADDR/BND.PORT.
"""
from __future__ import annotations

import asyncio
import base64
import dataclasses
import errno
import ipaddress
import json
import os
import pathlib
import pwd
import re
import signal
import socket
import stat
import struct
import sys
import urllib.parse

PROFILE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,31}$")
RESERVED_PROFILES = {"agy", "agy-profile", "agy-copy-auth", "lagy1", "lagy2"}
ALLOWED_UPSTREAM_SCHEMES = {"socks5", "socks5h", "http"}
HOSTNAME_RE = re.compile(
    r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)*$"
)
HTTP_STATUS_RE = re.compile(rb"^HTTP/1\.[01] ([0-9]{3})(?:[ \t].*)?$")

ATYP_IPV4 = 0x01
ATYP_DOMAIN = 0x03
ATYP_IPV6 = 0x04

HANDSHAKE_TIMEOUT_S = 15.0
MAX_CONNS_PER_PROFILE = 256
MAX_HTTP_HDR_BYTES = 8192
MAX_UPSTREAM_HTTP_HDR_BYTES = 16384
RELAY_CHUNK_BYTES = 65536

_IPV4_THIS_NET = ipaddress.ip_network("0.0.0.0/8")
_IPV4_CGNAT = ipaddress.ip_network("100.64.0.0/10")
_IPV6_NAT64 = ipaddress.ip_network("64:ff9b::/96")
_IPV6_NAT64_LOCAL = ipaddress.ip_network("64:ff9b:1::/48")
_BLOCKED_DOMAIN_SUFFIXES = (".localhost", ".local", ".localdomain", ".internal", ".home.arpa")


@dataclasses.dataclass(frozen=True)
class UpstreamProxy:
    scheme: str
    host: str
    port: int
    username: str | None
    password: str | None


def _real_home(cfg: dict) -> pathlib.Path:
    raw = cfg.get("real_home") or pwd.getpwuid(os.getuid()).pw_dir
    return pathlib.Path(raw)


def _expand(real_home: pathlib.Path, raw: str) -> pathlib.Path:
    if raw == "~":
        return real_home
    if raw.startswith("~/"):
        return real_home / raw[2:].lstrip("/")
    return pathlib.Path(raw)


def load_upstream_proxy(proxy_path: pathlib.Path, profile: str) -> UpstreamProxy:
    parent = proxy_path.parent
    try:
        pinfo = parent.lstat()
    except FileNotFoundError:
        raise RuntimeError(f"{profile}: missing proxy directory {parent}") from None
    if stat.S_ISLNK(pinfo.st_mode) or not stat.S_ISDIR(pinfo.st_mode) or pinfo.st_uid != os.getuid():
        raise RuntimeError(f"{profile}: unsafe proxy directory {parent}")
    if pinfo.st_mode & 0o077:
        raise RuntimeError(f"{profile}: proxy directory permissions too open (need 0700): {parent}")

    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(proxy_path, flags)
    except FileNotFoundError:
        raise RuntimeError(f"{profile}: missing proxy file {proxy_path}") from None
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise RuntimeError(f"{profile}: refusing symlink proxy file {proxy_path}") from None
        raise RuntimeError(f"{profile}: cannot open proxy file {proxy_path}") from None

    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
            raise RuntimeError(f"{profile}: unsafe proxy file {proxy_path}")
        if info.st_mode & 0o077:
            raise RuntimeError(f"{profile}: proxy file permissions too open (need 0600): {proxy_path}")
        if info.st_size > 4096:
            raise RuntimeError(f"{profile}: proxy file too large: {proxy_path}")
        with os.fdopen(fd, "rb") as stream:
            fd = -1
            data = stream.read(4097)
    finally:
        if fd >= 0:
            os.close(fd)

    if len(data) > 4096:
        raise RuntimeError(f"{profile}: proxy file too large: {proxy_path}")
    try:
        raw = data.decode("utf-8").strip()
    except UnicodeDecodeError:
        raise RuntimeError(f"{profile}: invalid UTF-8 in proxy file") from None
    if not raw or any(ch.isspace() or ord(ch) < 32 for ch in raw):
        raise RuntimeError(f"{profile}: invalid proxy URL format")
    try:
        parsed = urllib.parse.urlsplit(raw)
        port = parsed.port
    except ValueError:
        raise RuntimeError(f"{profile}: invalid proxy URL format") from None
    if (
        parsed.scheme not in ALLOWED_UPSTREAM_SCHEMES
        or not parsed.hostname
        or port is None
        or not (1 <= port <= 65535)
        or parsed.path not in ("", "/")
        or parsed.query
        or parsed.fragment
    ):
        raise RuntimeError(f"{profile}: unsupported or invalid proxy URL")

    user = urllib.parse.unquote(parsed.username) if parsed.username is not None else None
    pw = urllib.parse.unquote(parsed.password) if parsed.password is not None else None
    if parsed.scheme in ("socks5", "socks5h"):
        if user is not None and not (1 <= len(user.encode("utf-8")) <= 255):
            raise RuntimeError(f"{profile}: SOCKS5 username length out of RFC 1929 range")
        if pw is not None and len(pw.encode("utf-8")) > 255:
            raise RuntimeError(f"{profile}: SOCKS5 password length out of RFC 1929 range")
    return UpstreamProxy(
        scheme=parsed.scheme,
        host=parsed.hostname,
        port=port,
        username=user,
        password=pw,
    )


def _is_allowed_public_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.is_site_local or ip in _IPV6_NAT64_LOCAL:
            return False
        if ip.ipv4_mapped is not None:
            return _is_allowed_public_ip(ip.ipv4_mapped)
        if ip.sixtofour is not None:
            return _is_allowed_public_ip(ip.sixtofour)
        if ip.teredo is not None:
            return _is_allowed_public_ip(ip.teredo[0]) and _is_allowed_public_ip(ip.teredo[1])
        if ip in _IPV6_NAT64:
            embedded = ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
            return _is_allowed_public_ip(embedded)
    elif ip in _IPV4_THIS_NET or ip in _IPV4_CGNAT:
        return False
    if not ip.is_global:
        return False
    return not (
        ip.is_private
        or ip.is_loopback
        or ip.is_unspecified
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
    )


def _is_allowed_target(atyp: int, host: str, port: int) -> bool:
    if not (1 <= port <= 65535) or not host or "%" in host:
        return False
    if atyp in (ATYP_IPV4, ATYP_IPV6):
        try:
            ip = ipaddress.ip_address(host)
        except ValueError:
            return False
        return _is_allowed_public_ip(ip)
    if atyp == ATYP_DOMAIN:
        clean = host.rstrip(".")
        if not clean or len(clean) > 253 or any(ord(ch) < 33 or ord(ch) > 126 for ch in clean):
            return False
        try:
            ip = ipaddress.ip_address(clean)
            return _is_allowed_public_ip(ip)
        except ValueError:
            pass
        # Reject shorthand/hex/octal numeric IPv4 literals (e.g. 127.1, 0x7f000001).
        try:
            socket.inet_aton(clean)
            return False
        except OSError:
            pass
        # Require a multi-label public domain (blocks single-label hosts like localhost, ip6-localhost, metadata).
        if "." not in clean:
            return False
        low = clean.lower()
        if low == "home.arpa" or low.endswith(_BLOCKED_DOMAIN_SUFFIXES):
            return False
        if not HOSTNAME_RE.match(clean):
            return False
        labels = low.split(".")
        if labels[-1].isdigit() or labels[-1].startswith("0x"):
            return False
        return True
    return False


def _socks5_reply(code: int) -> bytes:
    return bytes([0x05, code & 0xFF, 0x00, ATYP_IPV4, 0, 0, 0, 0, 0, 0])


def _configure_tcp_socket(writer: asyncio.StreamWriter) -> None:
    sock = writer.get_extra_info("socket")
    if sock is None:
        return
    try:
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    except OSError:
        pass
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
    except OSError:
        pass


async def _connect_upstream_socks5(
    upstream: UpstreamProxy,
    atyp: int,
    raw_addr: bytes,
    port: int,
) -> tuple[asyncio.StreamReader, asyncio.StreamWriter, int]:
    up_r, up_w = await asyncio.open_connection(upstream.host, upstream.port)
    _configure_tcp_socket(up_w)
    try:
        has_auth = upstream.username is not None or upstream.password is not None
        if has_auth:
            up_w.write(b"\x05\x01\x02")
            await up_w.drain()
            ver, method = await up_r.readexactly(2)
            if ver != 0x05 or method != 0x02:
                raise RuntimeError("upstream SOCKS5 rejected username/password auth")
            u_b = (upstream.username or "").encode("utf-8")
            p_b = (upstream.password or "").encode("utf-8")
            up_w.write(bytes([0x01, len(u_b)]) + u_b + bytes([len(p_b)]) + p_b)
            await up_w.drain()
            aver, astat = await up_r.readexactly(2)
            if aver != 0x01 or astat != 0x00:
                raise RuntimeError("upstream SOCKS5 authentication failed")
        else:
            up_w.write(b"\x05\x01\x00")
            await up_w.drain()
            ver, method = await up_r.readexactly(2)
            if ver != 0x05 or method != 0x00:
                raise RuntimeError("upstream SOCKS5 rejected no-auth")

        req = bytes([0x05, 0x01, 0x00, atyp]) + raw_addr + struct.pack("!H", port)
        up_w.write(req)
        await up_w.drain()

        rver, rep, _rrsv, ratyp = await up_r.readexactly(4)
        if rver != 0x05:
            raise RuntimeError("invalid upstream SOCKS5 reply version")
        # Consume and discard upstream BND.ADDR + BND.PORT so upstream IP is never leaked to guest.
        if ratyp == ATYP_IPV4:
            await up_r.readexactly(6)
        elif ratyp == ATYP_IPV6:
            await up_r.readexactly(18)
        elif ratyp == ATYP_DOMAIN:
            (dlen,) = await up_r.readexactly(1)
            await up_r.readexactly(dlen + 2)
        else:
            raise RuntimeError("invalid upstream SOCKS5 reply atyp")
        return up_r, up_w, rep
    except BaseException:
        up_w.close()
        try:
            await up_w.wait_closed()
        except OSError:
            pass
        raise


async def _read_http_header_block(reader: asyncio.StreamReader, max_bytes: int) -> bytes:
    """Reads an HTTP header block ending with \\r\\n\\r\\n line-by-line without consuming trailing body bytes."""
    buf = bytearray()
    while True:
        remaining = max_bytes - len(buf)
        if remaining <= 0:
            raise RuntimeError("HTTP header block too large")
        try:
            line = await reader.readuntil(b"\n")
        except asyncio.LimitOverrunError:
            raise RuntimeError("HTTP header line too long") from None
        if len(buf) + len(line) > max_bytes:
            raise RuntimeError("HTTP header block too large")
        buf.extend(line)
        if line == b"\r\n":
            return bytes(buf[:-4]) if buf.endswith(b"\r\n\r\n") else bytes(buf)
        if not line.endswith(b"\r\n"):
            raise RuntimeError("HTTP header line missing CRLF")


async def _connect_upstream_http(
    upstream: UpstreamProxy,
    atyp: int,
    host: str,
    port: int,
) -> tuple[asyncio.StreamReader, asyncio.StreamWriter, int]:
    up_r, up_w = await asyncio.open_connection(upstream.host, upstream.port)
    _configure_tcp_socket(up_w)
    try:
        authority = f"[{host}]:{port}" if ":" in host else f"{host}:{port}"
        lines = [
            f"CONNECT {authority} HTTP/1.1",
            f"Host: {authority}",
        ]
        if upstream.username is not None or upstream.password is not None:
            creds = f"{upstream.username or ''}:{upstream.password or ''}".encode("utf-8")
            token = base64.b64encode(creds).decode("ascii")
            lines.append(f"Proxy-Authorization: Basic {token}")
        req = ("\r\n".join(lines) + "\r\n\r\n").encode("ascii")
        up_w.write(req)
        await up_w.drain()

        hdr_block = await _read_http_header_block(up_r, MAX_UPSTREAM_HTTP_HDR_BYTES)
        status_line = hdr_block.split(b"\r\n", 1)[0]
        m = HTTP_STATUS_RE.match(status_line)
        if not m:
            raise RuntimeError("malformed upstream HTTP proxy status line")
        code = int(m.group(1))
        if code == 200:
            return up_r, up_w, 0x00
        if code in (403, 407, 451):
            return up_r, up_w, 0x02
        return up_r, up_w, 0x05
    except BaseException:
        up_w.close()
        try:
            await up_w.wait_closed()
        except OSError:
            pass
        raise


async def _connect_upstream(
    upstream: UpstreamProxy,
    atyp: int,
    host: str,
    raw_addr: bytes,
    port: int,
) -> tuple[asyncio.StreamReader, asyncio.StreamWriter, int]:
    if upstream.scheme in ("socks5", "socks5h"):
        return await _connect_upstream_socks5(upstream, atyp, raw_addr, port)
    return await _connect_upstream_http(upstream, atyp, host, port)


async def _pipe(src: asyncio.StreamReader, dst: asyncio.StreamWriter) -> None:
    while True:
        data = await src.read(RELAY_CHUNK_BYTES)
        if not data:
            break
        dst.write(data)
        await dst.drain()
    try:
        if dst.can_write_eof() and not dst.is_closing():
            dst.write_eof()
    except OSError:
        pass


async def _relay_bidirectional(
    guest_r: asyncio.StreamReader,
    guest_w: asyncio.StreamWriter,
    up_r: asyncio.StreamReader,
    up_w: asyncio.StreamWriter,
) -> None:
    t1 = asyncio.create_task(_pipe(guest_r, up_w))
    t2 = asyncio.create_task(_pipe(up_r, guest_w))
    pending: set[asyncio.Task] = {t1, t2}
    try:
        while pending:
            done, pending = await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
            failed = False
            for task in done:
                if task.cancelled():
                    failed = True
                elif task.exception() is not None:
                    failed = True
            if failed:
                # Abort the peer direction immediately on TCP RST / OSError instead of deadlocking.
                for task in pending:
                    task.cancel()
                if pending:
                    await asyncio.gather(*pending, return_exceptions=True)
                return
    except asyncio.CancelledError:
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        raise


def _parse_http_authority(authority: str) -> tuple[int, str, bytes, int] | None:
    if authority.startswith("["):
        end = authority.find("]")
        if end == -1 or end + 2 >= len(authority) or authority[end + 1] != ":":
            return None
        host = authority[1:end]
        port_s = authority[end + 2 :]
        try:
            ip = ipaddress.IPv6Address(host)
            port = int(port_s)
        except ValueError:
            return None
        return ATYP_IPV6, str(ip), ip.packed, port

    if authority.count(":") != 1:
        return None
    host, port_s = authority.split(":", 1)
    if not port_s.isdigit():
        return None
    port = int(port_s)
    try:
        ip4 = ipaddress.IPv4Address(host)
        return ATYP_IPV4, str(ip4), ip4.packed, port
    except ValueError:
        pass
    try:
        host_b = host.encode("ascii")
    except UnicodeEncodeError:
        return None
    if not (1 <= len(host_b) <= 253):
        return None
    return ATYP_DOMAIN, host, bytes([len(host_b)]) + host_b, port


class ProfileProxyServer:
    def __init__(self, name: str, sock_path: pathlib.Path, upstream: UpstreamProxy) -> None:
        self.name = name
        self.sock_path = sock_path
        self.upstream = upstream
        self.server: asyncio.AbstractServer | None = None
        self.bound_dev_ino: tuple[int, int] | None = None
        self._active_tasks: set[asyncio.Task] = set()

    async def start(self) -> None:
        self.sock_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(self.sock_path.parent, 0o700)
        if self.sock_path.exists() or self.sock_path.is_symlink():
            info = self.sock_path.lstat()
            if not stat.S_ISSOCK(info.st_mode) or info.st_uid != os.getuid():
                raise RuntimeError(f"Refusing to remove non-owned non-socket path: {self.sock_path}")
            self.sock_path.unlink()

        old_umask = os.umask(0o177)
        try:
            self.server = await asyncio.start_unix_server(self._on_client, path=str(self.sock_path))
        finally:
            os.umask(old_umask)
        os.chmod(self.sock_path, 0o600)
        st = self.sock_path.lstat()
        self.bound_dev_ino = (st.st_dev, st.st_ino)

    def _on_client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        if len(self._active_tasks) >= MAX_CONNS_PER_PROFILE:
            writer.close()
            return
        task = asyncio.create_task(self._handle_client(reader, writer))
        self._active_tasks.add(task)
        task.add_done_callback(self._active_tasks.discard)

    async def _handle_socks5(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> tuple[asyncio.StreamReader, asyncio.StreamWriter] | None:
        (nmethods,) = await reader.readexactly(1)
        if nmethods < 1:
            return None
        methods = await reader.readexactly(nmethods)
        if 0x00 not in methods:
            writer.write(b"\x05\xff")
            await writer.drain()
            return None
        writer.write(b"\x05\x00")
        await writer.drain()

        try:
            ver, cmd, rsv, atyp = await reader.readexactly(4)
        except asyncio.IncompleteReadError as exc:
            if not exc.partial:
                return None  # Clean disconnect after greeting (e.g. readiness health probe).
            raise

        if ver != 0x05 or rsv != 0x00:
            writer.write(_socks5_reply(0x01))
            await writer.drain()
            return None
        if cmd != 0x01:
            writer.write(_socks5_reply(0x07))
            await writer.drain()
            return None

        if atyp == ATYP_IPV4:
            raw_addr = await reader.readexactly(4)
            host = str(ipaddress.IPv4Address(raw_addr))
        elif atyp == ATYP_IPV6:
            raw_addr = await reader.readexactly(16)
            host = str(ipaddress.IPv6Address(raw_addr))
        elif atyp == ATYP_DOMAIN:
            (dlen,) = await reader.readexactly(1)
            if not (1 <= dlen <= 253):
                writer.write(_socks5_reply(0x01))
                await writer.drain()
                return None
            domain_b = await reader.readexactly(dlen)
            try:
                host = domain_b.decode("ascii")
            except UnicodeDecodeError:
                writer.write(_socks5_reply(0x01))
                await writer.drain()
                return None
            raw_addr = bytes([dlen]) + domain_b
        else:
            writer.write(_socks5_reply(0x08))
            await writer.drain()
            return None

        (port,) = struct.unpack("!H", await reader.readexactly(2))
        if not _is_allowed_target(atyp, host, port):
            writer.write(_socks5_reply(0x02))
            await writer.drain()
            return None
        if atyp == ATYP_DOMAIN:
            try:
                host = str(ipaddress.ip_address(host.rstrip(".")))
            except ValueError:
                pass

        try:
            up_r, up_w, rep = await _connect_upstream(self.upstream, atyp, host, raw_addr, port)
        except (OSError, RuntimeError):
            writer.write(_socks5_reply(0x05))
            await writer.drain()
            return None

        if rep != 0x00:
            up_w.close()
            try:
                await up_w.wait_closed()
            except OSError:
                pass
            writer.write(_socks5_reply(rep))
            await writer.drain()
            return None

        try:
            writer.write(_socks5_reply(0x00))
            await writer.drain()
        except BaseException:
            up_w.close()
            try:
                await asyncio.wait_for(up_w.wait_closed(), timeout=1.0)
            except (OSError, asyncio.TimeoutError):
                pass
            raise
        return up_r, up_w

    async def _handle_http_connect(
        self,
        first_byte: bytes,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> tuple[asyncio.StreamReader, asyncio.StreamWriter] | None:
        try:
            rest = await _read_http_header_block(reader, MAX_HTTP_HDR_BYTES - 1)
        except RuntimeError:
            writer.write(b"HTTP/1.1 400 Bad Request\r\n\r\n")
            await writer.drain()
            return None
        req_line_b = (first_byte + rest).split(b"\r\n", 1)[0]
        try:
            req_line = req_line_b.decode("ascii")
        except UnicodeDecodeError:
            writer.write(b"HTTP/1.1 400 Bad Request\r\n\r\n")
            await writer.drain()
            return None
        parts = req_line.split(" ")
        if len(parts) != 3 or parts[0] != "CONNECT" or parts[2] not in ("HTTP/1.0", "HTTP/1.1"):
            writer.write(b"HTTP/1.1 405 Method Not Allowed\r\n\r\n")
            await writer.drain()
            return None

        parsed = _parse_http_authority(parts[1])
        if parsed is None:
            writer.write(b"HTTP/1.1 400 Bad Request\r\n\r\n")
            await writer.drain()
            return None
        atyp, host, raw_addr, port = parsed
        if not _is_allowed_target(atyp, host, port):
            writer.write(b"HTTP/1.1 403 Forbidden\r\n\r\n")
            await writer.drain()
            return None

        try:
            up_r, up_w, rep = await _connect_upstream(self.upstream, atyp, host, raw_addr, port)
        except (OSError, RuntimeError):
            writer.write(b"HTTP/1.1 502 Bad Gateway\r\n\r\n")
            await writer.drain()
            return None
        if rep != 0x00:
            up_w.close()
            try:
                await up_w.wait_closed()
            except OSError:
                pass
            status = b"403 Forbidden" if rep == 0x02 else b"502 Bad Gateway"
            writer.write(b"HTTP/1.1 " + status + b"\r\n\r\n")
            await writer.drain()
            return None

        try:
            writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
            await writer.drain()
        except BaseException:
            up_w.close()
            try:
                await asyncio.wait_for(up_w.wait_closed(), timeout=1.0)
            except (OSError, asyncio.TimeoutError):
                pass
            raise
        return up_r, up_w

    async def _handle_client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        up_w: asyncio.StreamWriter | None = None
        try:
            async def handshake() -> tuple[asyncio.StreamReader, asyncio.StreamWriter] | None:
                first = await reader.readexactly(1)
                if first == b"\x05":
                    return await self._handle_socks5(reader, writer)
                if first == b"C":
                    return await self._handle_http_connect(first, reader, writer)
                return None

            connected = await asyncio.wait_for(handshake(), timeout=HANDSHAKE_TIMEOUT_S)
            if connected is None:
                return
            up_r, up_w = connected
            await _relay_bidirectional(reader, writer, up_r, up_w)
        except (asyncio.IncompleteReadError, asyncio.TimeoutError, OSError, RuntimeError):
            pass
        finally:
            for w in (up_w, writer):
                if w is not None:
                    try:
                        w.close()
                        await asyncio.wait_for(w.wait_closed(), timeout=1.0)
                    except (OSError, asyncio.TimeoutError):
                        pass

    async def stop(self) -> None:
        if self.server is not None:
            self.server.close()
        for task in list(self._active_tasks):
            task.cancel()
        if self._active_tasks:
            try:
                await asyncio.wait_for(
                    asyncio.gather(*list(self._active_tasks), return_exceptions=True),
                    timeout=2.0,
                )
            except asyncio.TimeoutError:
                pass
        if self.server is not None:
            try:
                await asyncio.wait_for(self.server.wait_closed(), timeout=1.0)
            except (OSError, asyncio.TimeoutError):
                pass
        if self.bound_dev_ino is not None:
            try:
                cur = self.sock_path.lstat()
                if (
                    stat.S_ISSOCK(cur.st_mode)
                    and cur.st_uid == os.getuid()
                    and (cur.st_dev, cur.st_ino) == self.bound_dev_ino
                ):
                    self.sock_path.unlink(missing_ok=True)
            except OSError:
                pass


def load_profile_specs(cfg_path: pathlib.Path) -> tuple[pathlib.Path, list[tuple[str, UpstreamProxy]]]:
    cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
    real_home = _real_home(cfg)
    run_dir = _expand(real_home, cfg.get("run_dir") or "~/.local/share/anclav-work/run")
    specs: list[tuple[str, UpstreamProxy]] = []
    seen: set[str] = set()
    for entry in cfg.get("agy_profiles", []):
        if not isinstance(entry, dict) or not entry.get("enabled", True):
            continue
        name = str(entry.get("name", "")).strip()
        if not name or name in RESERVED_PROFILES or not PROFILE_NAME_RE.fullmatch(name):
            raise RuntimeError(f"Invalid agy profile name: {name!r}")
        if name in seen:
            raise RuntimeError(f"Duplicate agy profile name: {name!r}")
        seen.add(name)
        raw_pfile = str(entry.get("proxy_file") or f"~/.config/agy/{name}.proxy")
        proxy_path = _expand(real_home, raw_pfile)
        upstream = load_upstream_proxy(proxy_path, name)
        specs.append((name, upstream))
    return run_dir, specs


async def serve_all(cfg_path: pathlib.Path) -> int:
    run_dir, specs = load_profile_specs(cfg_path)
    if not specs:
        print("agy_proxy_bridge: no enabled agy_profiles", file=sys.stderr)
        return 1

    servers: list[ProfileProxyServer] = []
    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stop_event.set)

    try:
        for name, upstream in specs:
            srv = ProfileProxyServer(name, run_dir / f"agy-proxy-{name}.sock", upstream)
            await srv.start()
            servers.append(srv)
            print(f"agy_proxy_bridge: listening for {name} (scheme={upstream.scheme})", flush=True)
        await stop_event.wait()
    finally:
        if servers:
            await asyncio.gather(*(srv.stop() for srv in servers), return_exceptions=True)
    return 0


def main() -> int:
    if len(sys.argv) != 2:
        print("Usage: agy_proxy_bridge.py <config.json>", file=sys.stderr)
        return 2
    try:
        return asyncio.run(serve_all(pathlib.Path(sys.argv[1])))
    except RuntimeError as exc:
        print(f"agy_proxy_bridge: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
