#!/usr/bin/env python3
"""Read-only, image-only macOS NSPasteboard bridge over a Unix socket for anclav VM.

Only exposes in-memory clipboard image data (converted to PNG). Never reads or exposes
plain text, URLs, passwords, or file-URL paths from disk.
"""
from __future__ import annotations

import base64
import errno
import os
import pathlib
import selectors
import signal
import socket
import socketserver
import stat
import subprocess
import sys
import threading
import time

MAX_REQ_BYTES = 64
MAX_PNG_BYTES = 20 * 1024 * 1024
MAX_JXA_STDOUT_BYTES = 32 * 1024 * 1024
PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
JXA_TIMEOUT_S = 10.0
MIN_QUERY_INTERVAL_S = 0.05
REQ_READ_DEADLINE_S = 2.0
RESP_WRITE_DEADLINE_S = 10.0
IO_POLL_SLICE_S = 0.25
MAX_CONCURRENT_CONNS = 8

_JXA_TARGETS = r"""
ObjC.import('AppKit');
var pb = $.NSPasteboard.generalPasteboard;
var cc = Number(pb.changeCount);
var types = ObjC.unwrap(pb.types) || [];
var hasImg = false;
for (var i = 0; i < types.length; i++) {
  var t = ObjC.unwrap(types[i]);
  if (t === 'public.png' || t === 'public.tiff' || t === 'public.jpeg' || t === 'com.compuserve.gif' || t === 'org.webmproject.webp') {
    hasImg = true;
    break;
  }
}
String(cc) + ":" + (hasImg ? "1" : "0");
"""

_JXA_PNG = r"""
ObjC.import('AppKit');
var pb = $.NSPasteboard.generalPasteboard;
var cc = Number(pb.changeCount);
var pngData = pb.dataForType('public.png');
if (!pngData || pngData.isNil()) {
  var types = ['public.tiff', 'public.jpeg', 'com.compuserve.gif', 'org.webmproject.webp'];
  for (var i = 0; i < types.length; i++) {
    var src = pb.dataForType(types[i]);
    if (src && !src.isNil()) {
      var rep = $.NSBitmapImageRep.imageRepWithData(src);
      if (rep && !rep.isNil()) {
        // NSBitmapImageFileTypePNG = 4
        pngData = rep.representationUsingTypeProperties(4, $({}));
        if (pngData && !pngData.isNil()) break;
      }
    }
  }
}
if (pngData && !pngData.isNil() && Number(pngData.length) <= 20971520) {
  String(cc) + ":" + ObjC.unwrap(pngData.base64EncodedStringWithOptions(0));
} else {
  String(cc) + ":";
}
"""


def _pgrp_alive(pgid: int) -> bool:
    try:
        os.killpg(pgid, 0)
        return True
    except OSError as exc:
        return exc.errno != errno.ESRCH


def _kill_proc_group(proc: subprocess.Popen) -> None:
    pgid = proc.pid
    try:
        os.killpg(pgid, signal.SIGTERM)
    except OSError:
        try:
            proc.terminate()
        except OSError:
            pass
    try:
        proc.wait(timeout=0.5)
    except subprocess.TimeoutExpired:
        pass
    # Escalate to SIGKILL if leader or any descendant in the process group survived SIGTERM.
    if proc.poll() is None or _pgrp_alive(pgid):
        try:
            os.killpg(pgid, signal.SIGKILL)
        except OSError:
            try:
                proc.kill()
            except OSError:
                pass
        try:
            proc.wait(timeout=1.0)
        except subprocess.TimeoutExpired:
            pass


class PasteboardCache:
    def __init__(self, stop_event: threading.Event) -> None:
        self._stop = stop_event
        self._lock = threading.Lock()
        self._proc_lock = threading.Lock()
        self._active_proc: subprocess.Popen | None = None
        self._last_query = 0.0
        self._cached_cc: int | None = None
        self._cached_png_cc: int | None = None
        self._cached_png: bytes | None = None

    def cancel_active(self) -> None:
        with self._proc_lock:
            proc = self._active_proc
            if proc is not None and (proc.poll() is None or _pgrp_alive(proc.pid)):
                _kill_proc_group(proc)

    def _run_jxa(self, script: str) -> str | None:
        if self._stop.is_set():
            return None
        now = time.monotonic()
        wait = MIN_QUERY_INTERVAL_S - (now - self._last_query)
        if wait > 0 and self._stop.wait(wait):
            return None
        self._last_query = time.monotonic()

        with self._proc_lock:
            if self._stop.is_set():
                return None
            try:
                proc = subprocess.Popen(
                    ["/usr/bin/osascript", "-l", "JavaScript", "-e", script],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                    start_new_session=True,
                    close_fds=True,
                )
            except OSError:
                return None
            self._active_proc = proc

        assert proc.stdout is not None
        sel = selectors.DefaultSelector()
        buf = bytearray()
        deadline = time.monotonic() + JXA_TIMEOUT_S
        aborted = False
        try:
            os.set_blocking(proc.stdout.fileno(), False)
            sel.register(proc.stdout, selectors.EVENT_READ)
            while sel.get_map():
                if self._stop.is_set():
                    aborted = True
                    break
                left = deadline - time.monotonic()
                if left <= 0:
                    aborted = True
                    break
                events = sel.select(timeout=min(left, 0.1))
                for key, _ in events:
                    try:
                        chunk = os.read(key.fd, 65536)
                    except BlockingIOError:
                        continue
                    if not chunk:
                        sel.unregister(key.fileobj)
                        break
                    if len(buf) + len(chunk) > MAX_JXA_STDOUT_BYTES:
                        aborted = True
                        break
                    buf.extend(chunk)
                if aborted:
                    break

            if aborted:
                with self._proc_lock:
                    _kill_proc_group(proc)
                return None

            left = max(0.1, deadline - time.monotonic())
            try:
                rc = proc.wait(timeout=left)
            except subprocess.TimeoutExpired:
                with self._proc_lock:
                    _kill_proc_group(proc)
                return None
            if rc != 0:
                return None
            try:
                return buf.decode("ascii").strip()
            except UnicodeDecodeError:
                return None
        finally:
            try:
                sel.close()
            except OSError:
                pass
            try:
                proc.stdout.close()
            except OSError:
                pass
            with self._proc_lock:
                if proc.poll() is None or _pgrp_alive(proc.pid):
                    _kill_proc_group(proc)
                if self._active_proc is proc:
                    self._active_proc = None

    def has_image(self) -> bool:
        with self._lock:
            out = self._run_jxa(_JXA_TARGETS)
            if not out or ":" not in out:
                return False
            cc_s, flag = out.split(":", 1)
            try:
                cc = int(cc_s)
            except ValueError:
                return False
            has_img = flag == "1"
            if cc != self._cached_cc:
                self._cached_cc = cc
                self._cached_png_cc = None
                self._cached_png = None
            if not has_img:
                return False
            if self._cached_png_cc == cc and self._cached_png is None:
                return False
            return True

    def get_png(self) -> bytes | None:
        with self._lock:
            cc = self._cached_cc
            # _JXA_PNG reports the change count itself; pre-check only when a cached result could be reused.
            if self._cached_png_cc is not None:
                out_t = self._run_jxa(_JXA_TARGETS)
                if not out_t or ":" not in out_t:
                    return None
                cc_s, flag = out_t.split(":", 1)
                try:
                    cc = int(cc_s)
                except ValueError:
                    return None
                if cc != self._cached_cc:
                    self._cached_cc = cc
                    self._cached_png_cc = None
                    self._cached_png = None
                if flag != "1":
                    self._cached_png_cc = cc
                    self._cached_png = None
                    return None
                if self._cached_png_cc == cc:
                    return self._cached_png

            out = self._run_jxa(_JXA_PNG)
            if not out or ":" not in out:
                if not self._stop.is_set():
                    self._cached_png_cc = cc
                    self._cached_png = None
                return None
            cc2_s, b64 = out.split(":", 1)
            try:
                cc2 = int(cc2_s)
            except ValueError:
                if not self._stop.is_set():
                    self._cached_png_cc = cc
                    self._cached_png = None
                return None
            self._cached_cc = cc2
            self._cached_png_cc = cc2
            if not b64:
                self._cached_png = None
                return None
            try:
                raw = base64.b64decode(b64, validate=True)
            except ValueError:
                self._cached_png = None
                return None
            if not raw.startswith(PNG_MAGIC) or len(raw) > MAX_PNG_BYTES:
                self._cached_png = None
                return None
            self._cached_png = raw
            return raw


def _recv_line_bounded(
    sock: socket.socket,
    max_bytes: int,
    deadline: float,
    stop_event: threading.Event,
) -> bytes | None:
    buf = bytearray()
    while len(buf) < max_bytes:
        if stop_event.is_set():
            return None
        left = deadline - time.monotonic()
        if left <= 0:
            return None
        sock.settimeout(min(left, IO_POLL_SLICE_S))
        try:
            chunk = sock.recv(max_bytes - len(buf))
        except socket.timeout:
            continue
        if not chunk:
            return None
        nl = chunk.find(b"\n")
        if nl != -1:
            buf.extend(chunk[:nl])
            return bytes(buf)
        buf.extend(chunk)
    return None


def _send_chunks_bounded(
    sock: socket.socket,
    chunks: tuple[bytes, ...],
    deadline: float,
    stop_event: threading.Event,
) -> None:
    for chunk in chunks:
        view = memoryview(chunk)
        sent = 0
        total = len(view)
        while sent < total:
            if stop_event.is_set():
                raise TimeoutError("bridge shutting down")
            left = deadline - time.monotonic()
            if left <= 0:
                raise TimeoutError("response write deadline exceeded")
            sock.settimeout(min(left, IO_POLL_SLICE_S))
            try:
                n = sock.send(view[sent:])
            except socket.timeout:
                continue
            if n <= 0:
                raise BrokenPipeError("peer closed during write")
            sent += n


class ClipboardServer(socketserver.ThreadingUnixStreamServer):
    allow_reuse_address = True
    daemon_threads = False
    block_on_close = True

    def __init__(self, sock_path: str, handler_cls, stop_event: threading.Event):
        self.stop_event = stop_event
        self.cache = PasteboardCache(stop_event)
        self._conn_sem = threading.BoundedSemaphore(MAX_CONCURRENT_CONNS)
        super().__init__(sock_path, handler_cls)

    def process_request(self, request, client_address) -> None:
        # Acquire slot before spawning any thread so slowloris/flood clients cannot spawn unbounded threads.
        if self.stop_event.is_set() or not self._conn_sem.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self._conn_sem.release()
            self.shutdown_request(request)
            raise

    def process_request_thread(self, request, client_address) -> None:
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._conn_sem.release()


class ClipboardHandler(socketserver.BaseRequestHandler):
    def handle(self) -> None:
        server: ClipboardServer = self.server  # type: ignore[assignment]
        stop = server.stop_event
        try:
            line = _recv_line_bounded(self.request, MAX_REQ_BYTES, time.monotonic() + REQ_READ_DEADLINE_S, stop)
            if line is None:
                return
            cmd = line.strip()
            if cmd == b"PING":
                chunks: tuple[bytes, ...] = (b"OK 4\npong",)
            elif cmd == b"TARGETS":
                if server.cache.has_image():
                    payload = b"image/png\n"
                    chunks = (f"OK {len(payload)}\n".encode("ascii"), payload)
                else:
                    chunks = (b"EMPTY\n",)
            elif cmd == b"PNG":
                png = server.cache.get_png()
                if png is not None:
                    chunks = (f"OK {len(png)}\n".encode("ascii"), png)
                else:
                    chunks = (b"EMPTY\n",)
            else:
                chunks = (b"ERR\n",)
            write_deadline = time.monotonic() + RESP_WRITE_DEADLINE_S
            _send_chunks_bounded(self.request, chunks, write_deadline, stop)
        except (OSError, TimeoutError):
            pass


def main() -> int:
    if len(sys.argv) != 2:
        print("Usage: clipboard_image_bridge.py <listen_sock>", file=sys.stderr)
        return 2
    sock_path = pathlib.Path(sys.argv[1])
    sock_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(sock_path.parent, 0o700)
    if sock_path.exists() or sock_path.is_symlink():
        info = sock_path.lstat()
        if not stat.S_ISSOCK(info.st_mode) or info.st_uid != os.getuid():
            raise RuntimeError(f"Refusing to remove non-owned non-socket path: {sock_path}")
        sock_path.unlink()

    stop_event = threading.Event()
    old_umask = os.umask(0o177)
    try:
        server = ClipboardServer(str(sock_path), ClipboardHandler, stop_event)
    finally:
        os.umask(old_umask)
    os.chmod(sock_path, 0o600)
    bound_st = sock_path.lstat()
    bound_dev_ino = (bound_st.st_dev, bound_st.st_ino)

    def _stop(_signum, _frame):
        stop_event.set()
        threading.Thread(target=server.cache.cancel_active, daemon=True).start()
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)

    try:
        server.serve_forever(poll_interval=2.0)
    finally:
        stop_event.set()
        server.cache.cancel_active()
        server.server_close()
        try:
            cur = sock_path.lstat()
            if (
                stat.S_ISSOCK(cur.st_mode)
                and cur.st_uid == os.getuid()
                and (cur.st_dev, cur.st_ino) == bound_dev_ino
            ):
                sock_path.unlink(missing_ok=True)
        except OSError:
            pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
