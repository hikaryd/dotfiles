#!/usr/bin/env python3
"""Allowlisting SSH agent proxy: exposes only read/sign operations from an upstream agent."""
from __future__ import annotations

import asyncio
import base64
import hashlib
import os
import pathlib
import signal
import stat
import struct
import sys

SSH_AGENT_FAILURE = 5
SSH_AGENTC_REQUEST_IDENTITIES = 11
SSH_AGENT_IDENTITIES_ANSWER = 12
SSH_AGENTC_SIGN_REQUEST = 13
MAX_MESSAGE_BYTES = 256 * 1024
MAX_CONCURRENT_CLIENTS = 32
IDLE_READ_TIMEOUT = 300.0
BODY_READ_TIMEOUT = 15.0
UPSTREAM_TIMEOUT = 60.0


def key_fingerprint(blob: bytes) -> str:
    digest = hashlib.sha256(blob).digest()
    return "SHA256:" + base64.b64encode(digest).decode("ascii").rstrip("=")


def read_ssh_string(buf: bytes, offset: int) -> tuple[bytes, int]:
    if offset + 4 > len(buf):
        raise ValueError("truncated ssh string length")
    (length,) = struct.unpack(">I", buf[offset : offset + 4])
    end = offset + 4 + length
    if end > len(buf):
        raise ValueError("truncated ssh string body")
    return buf[offset + 4 : end], end


def pack_ssh_string(data: bytes) -> bytes:
    return struct.pack(">I", len(data)) + data


def pack_message(msg_type: int, payload: bytes = b"") -> bytes:
    body = bytes([msg_type]) + payload
    return struct.pack(">I", len(body)) + body


async def read_message(
    reader: asyncio.StreamReader,
    *,
    header_timeout: float = IDLE_READ_TIMEOUT,
    body_timeout: float = BODY_READ_TIMEOUT,
) -> tuple[int, bytes] | None:
    try:
        header = await asyncio.wait_for(reader.readexactly(4), timeout=header_timeout)
    except asyncio.IncompleteReadError as exc:
        if exc.partial == b"":
            return None
        raise ValueError("truncated ssh-agent message header") from None
    (length,) = struct.unpack(">I", header)
    if length < 1 or length > MAX_MESSAGE_BYTES:
        raise ValueError(f"invalid ssh-agent message length: {length}")
    try:
        body = await asyncio.wait_for(reader.readexactly(length), timeout=body_timeout)
    except asyncio.IncompleteReadError:
        raise ValueError("truncated ssh-agent message body") from None
    return body[0], body[1:]


async def upstream_roundtrip(upstream_sock: str, msg_type: int, payload: bytes) -> tuple[int, bytes]:
    reader, writer = await asyncio.wait_for(
        asyncio.open_unix_connection(upstream_sock),
        timeout=10.0,
    )
    try:
        writer.write(pack_message(msg_type, payload))
        await asyncio.wait_for(writer.drain(), timeout=10.0)
        reply = await read_message(
            reader,
            header_timeout=UPSTREAM_TIMEOUT,
            body_timeout=BODY_READ_TIMEOUT,
        )
        if reply is None:
            return SSH_AGENT_FAILURE, b""
        return reply
    finally:
        writer.close()
        try:
            await asyncio.wait_for(writer.wait_closed(), timeout=2.0)
        except (OSError, asyncio.TimeoutError):
            pass


def filter_identities(payload: bytes, allowed: set[str] | None) -> bytes:
    if allowed is None:
        return payload
    if len(payload) < 4:
        raise ValueError("truncated identities payload")
    (count,) = struct.unpack(">I", payload[:4])
    offset = 4
    kept: list[tuple[bytes, bytes]] = []
    for _ in range(count):
        blob, offset = read_ssh_string(payload, offset)
        comment, offset = read_ssh_string(payload, offset)
        if key_fingerprint(blob) in allowed:
            kept.append((blob, comment))
    out = [struct.pack(">I", len(kept))]
    for blob, comment in kept:
        out.append(pack_ssh_string(blob))
        out.append(pack_ssh_string(comment))
    return b"".join(out)


async def handle_client(
    reader: asyncio.StreamReader,
    writer: asyncio.StreamWriter,
    upstream_sock: str,
    allowed: set[str] | None,
    active: set[asyncio.StreamWriter],
) -> None:
    if len(active) >= MAX_CONCURRENT_CLIENTS:
        writer.close()
        return
    active.add(writer)
    try:
        while True:
            msg = await read_message(reader)
            if msg is None:
                return
            msg_type, payload = msg
            if msg_type == SSH_AGENTC_REQUEST_IDENTITIES:
                try:
                    rtype, rpayload = await upstream_roundtrip(upstream_sock, msg_type, b"")
                    if rtype == SSH_AGENT_IDENTITIES_ANSWER:
                        filtered = filter_identities(rpayload, allowed)
                        writer.write(pack_message(SSH_AGENT_IDENTITIES_ANSWER, filtered))
                    else:
                        writer.write(pack_message(SSH_AGENT_FAILURE))
                except (OSError, ValueError, EOFError, asyncio.TimeoutError):
                    writer.write(pack_message(SSH_AGENT_FAILURE))
            elif msg_type == SSH_AGENTC_SIGN_REQUEST:
                try:
                    blob, _ = read_ssh_string(payload, 0)
                    if allowed is not None and key_fingerprint(blob) not in allowed:
                        writer.write(pack_message(SSH_AGENT_FAILURE))
                    else:
                        rtype, rpayload = await upstream_roundtrip(upstream_sock, msg_type, payload)
                        writer.write(pack_message(rtype, rpayload))
                except (OSError, ValueError, EOFError, asyncio.TimeoutError):
                    writer.write(pack_message(SSH_AGENT_FAILURE))
            else:
                writer.write(pack_message(SSH_AGENT_FAILURE))
            await asyncio.wait_for(writer.drain(), timeout=15.0)
    except (OSError, ValueError, EOFError, asyncio.TimeoutError, asyncio.CancelledError):
        pass
    finally:
        active.discard(writer)
        writer.close()
        try:
            await asyncio.wait_for(writer.wait_closed(), timeout=2.0)
        except (OSError, asyncio.TimeoutError):
            pass


def unlink_if_same_inode(path: pathlib.Path, expected_dev_ino: tuple[int, int]) -> None:
    try:
        st = path.lstat()
    except FileNotFoundError:
        return
    if (st.st_dev, st.st_ino) == expected_dev_ino:
        path.unlink(missing_ok=True)


async def serve(listen_sock: str, upstream_sock: str, allowed: set[str] | None) -> None:
    path = pathlib.Path(listen_sock)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(path.parent, 0o700)
    if path.exists() or path.is_symlink():
        info = path.lstat()
        if not stat.S_ISSOCK(info.st_mode) or info.st_uid != os.getuid():
            raise RuntimeError(f"Refusing to overwrite non-owned socket path: {path}")
        path.unlink()

    active: set[asyncio.StreamWriter] = set()
    server = await asyncio.start_unix_server(
        lambda r, w: handle_client(r, w, upstream_sock, allowed, active),
        path=str(path),
    )
    os.chmod(path, 0o600)
    st = path.lstat()
    bound_id = (st.st_dev, st.st_ino)

    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stop.set)

    try:
        await stop.wait()
    finally:
        server.close()
        for w in list(active):
            w.close()
        try:
            await asyncio.wait_for(server.wait_closed(), timeout=2.0)
        except asyncio.TimeoutError:
            pass
        unlink_if_same_inode(path, bound_id)


def main() -> int:
    os.umask(0o077)
    if len(sys.argv) < 4:
        print(
            "Usage: ssh_agent_filter.py <listen.sock> <upstream.sock> (--allow-all | --allow-none | -- <SHA256:fp1> ...)",
            file=sys.stderr,
        )
        return 2
    listen_sock, upstream_sock = sys.argv[1], sys.argv[2]
    mode_args = sys.argv[3:]
    if mode_args == ["--allow-all"]:
        allowed: set[str] | None = None
    elif mode_args == ["--allow-none"]:
        allowed = set()
    else:
        fps = mode_args[1:] if mode_args[0] == "--" else mode_args
        allowed = set(fps)
        if not allowed or any(not fp.startswith("SHA256:") for fp in allowed):
            print("All allowlisted entries must be SHA256:<base64> fingerprints (or --allow-all / --allow-none)", file=sys.stderr)
            return 2
    asyncio.run(serve(listen_sock, upstream_sock, allowed))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
