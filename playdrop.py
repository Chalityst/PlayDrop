"""Self-hosted LAN file transfer: PC <-> iPhone, no size limit.

Run:  python playdrop.py [folder] [port]
Open the printed URL in Safari on the iPhone (same Wi-Fi).
"""
import html, json, os, shutil, socket, sys, threading, time, urllib.parse, zipfile
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler

ROOT = os.path.abspath(sys.argv[1] if len(sys.argv) > 1 else os.path.join(os.path.dirname(__file__), "shared"))
PORT = int(sys.argv[2]) if len(sys.argv) > 2 else 8765
CHUNK = 4 * 1024 * 1024  # disk/socket I/O block
HERE = os.path.dirname(os.path.abspath(__file__))
os.makedirs(ROOT, exist_ok=True)
PEERS, HOST_INBOX, LOCK = {}, [], threading.Lock()  # id -> {name, type, seen, local, inbox}

HOST = socket.gethostname()
PAGE_HEAD, _, PAGE_TAIL = (open(os.path.join(HERE, "page.html"), encoding="utf-8").read()
                           .replace("{{HOST}}", html.escape(HOST)).partition("{{ROWS}}"))
TLS = threading.local()  # one reusable I/O buffer per connection thread


def io_buf():
    b = getattr(TLS, "buf", None)
    if b is None: b = TLS.buf = memoryview(bytearray(CHUNK))
    return b


def human(n):
    for u in "B KB MB GB TB".split():
        if n < 1024: return f"{n:.1f} {u}"
        n /= 1024


def list_files():
    """(name, size) of shared files. scandir gets type and size from the directory listing itself
    (no per-file stat on Windows), which matters because every device polls this every 2.5 s."""
    with os.scandir(ROOT) as it:
        return sorted((e.name, e.stat().st_size) for e in it if not e.name.endswith(".part") and e.is_file())


def count_files():
    with os.scandir(ROOT) as it:
        return sum(1 for e in it if not e.name.endswith(".part") and e.is_file())


def file_rows():
    return "".join(
        f'<a href="/{urllib.parse.quote(n)}" download><span class=ic2>{html.escape(os.path.splitext(n)[1][1:5].upper() or "FILE")}</span>'
        f'<span class=nm>{html.escape(n)}<br><span class=sz>{human(sz)}</span></span><span class=dl>↓</span></a>'
        for n, sz in list_files()) or "<div class=empty>Drop files into the shared folder on your PC</div>"


def safe_path(name):
    p = os.path.abspath(os.path.join(ROOT, name))
    if os.path.commonpath([p, ROOT]) != ROOT: raise PermissionError
    return p


class H(BaseHTTPRequestHandler):
    timeout = 60  # drop idle/stalled connections
    protocol_version = "HTTP/1.1"  # keep-alive: pieces and heartbeats reuse one TCP connection instead of a new one each
    disable_nagle_algorithm = True  # headers and body go out as separate writes; don't let Nagle hold the second back

    def send_error(self, *a, **k):
        self.close_connection = True  # the request body may be unread: never reuse this connection
        super().send_error(*a, **k)

    def do_GET(self):
        if self.path == "/favicon.ico":
            self.send_response(204); self.send_header("Content-Length", 0); self.end_headers(); return
        path = urllib.parse.unquote(self.path.split("?")[0]).lstrip("/")
        if not path:
            body = (PAGE_HEAD + file_rows() + PAGE_TAIL).encode()
            return self.reply(body, "text/html; charset=utf-8")
        if path == "list":
            return self.reply(file_rows().encode(), "text/html; charset=utf-8")
        if path == "zip":
            qs = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
            try: fps = [safe_path(os.path.basename(n)) for n in qs.get("n", [])]
            except PermissionError: return self.send_error(403)
            fps = list(dict.fromkeys(p for p in fps if os.path.isfile(p)))
            if not fps: return self.send_error(404)
            return self.send_zip(fps, os.path.basename(qs.get("z", ["PlayDrop.zip"])[0]) or "PlayDrop.zip")
        try: fp = safe_path(path)
        except PermissionError: return self.send_error(403)
        if not os.path.isfile(fp): return self.send_error(404)
        size = os.path.getsize(fp); start, end = 0, size - 1
        rng = self.headers.get("Range")
        if rng and rng.startswith("bytes="):  # resume / streaming support
            a, _, b = rng[6:].partition("-")
            try: start = int(a) if a else max(0, size - int(b)); end = min(int(b), size - 1) if a and b else size - 1
            except ValueError: return self.send_error(400)
            if start > end:  # a wrong Content-Length would desync a kept-alive connection
                self.send_response(416); self.send_header("Content-Range", f"bytes */{size}")
                self.send_header("Content-Length", 0); self.end_headers(); return
            self.send_response(206); self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        else:
            self.send_response(200)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Content-Disposition", "attachment; filename*=UTF-8''" + urllib.parse.quote(os.path.basename(fp)))
        self.send_header("Accept-Ranges", "bytes"); self.send_header("Content-Length", end - start + 1); self.end_headers()
        left = end - start + 1
        with open(fp, "rb") as f:
            try:
                if hasattr(os, "sendfile"):  # Linux/macOS: kernel copies file -> socket, no Python loop
                    left -= self.connection.sendfile(f, start, left)
                else:
                    f.seek(start); buf = io_buf()
                    while left > 0:
                        n = f.readinto(buf[:min(CHUNK, left)])
                        if not n: break
                        self.wfile.write(buf[:n]); left -= n
            except (ConnectionResetError, BrokenPipeError, ConnectionAbortedError): pass
        if left: self.close_connection = True  # file shrank or client left: the connection is out of step

    def send_zip(self, fps, name):
        """Stream files as one uncompressed ZIP: videos don't shrink, so storing starts instantly and needs no temp space."""
        self.send_response(200); self.send_header("Content-Type", "application/zip")
        self.send_header("Content-Disposition", "attachment; filename*=UTF-8''" + urllib.parse.quote(name))
        self.end_headers(); self.close_connection = True  # no Content-Length: the end of the connection ends the file
        try:
            with zipfile.ZipFile(self.wfile, "w", zipfile.ZIP_STORED, allowZip64=True) as zf:
                for fp in fps:
                    zi = zipfile.ZipInfo.from_file(fp, os.path.basename(fp))
                    with open(fp, "rb") as src, zf.open(zi, "w", force_zip64=True) as dst:
                        shutil.copyfileobj(src, dst, CHUNK)
        except (ConnectionResetError, BrokenPipeError, ConnectionAbortedError): pass

    def read_json(self):
        n = int(self.headers.get("Content-Length", 0))
        if not 0 <= n <= 65536: raise ValueError("body too large")  # send_error then drops the connection
        return json.loads(self.rfile.read(n))

    def post_offer(self):
        """Sender finished a batch: tell the receiver once, listing every file."""
        try: o = self.read_json(); names = [os.path.basename(safe_path(os.path.basename(str(n)))) for n in o["names"]][:500]
        except (ValueError, KeyError, TypeError, PermissionError): return self.send_error(400)
        names = [n for n in names if os.path.isfile(os.path.join(ROOT, n))]
        if not names: return self.send_error(404)
        offer = {"from": str(o.get("from", "?"))[:40], "names": names,
                 "size": human(sum(os.path.getsize(os.path.join(ROOT, n)) for n in names))}
        to = str(o.get("to", "host"))
        with LOCK:
            if to == "host": HOST_INBOX.append(offer); del HOST_INBOX[:-20]
            elif to in PEERS: PEERS[to]["inbox"].append(offer)
        self.reply(b"{}", "application/json")

    def reply(self, body, ctype):
        self.send_response(200); self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", len(body)); self.end_headers(); self.wfile.write(body)

    def is_local(self):
        return self.client_address[0] in LOCAL_IPS

    def do_POST(self):
        """Heartbeat: register this device, return the other devices and any files sent to it."""
        if self.path.startswith("/done/"): return self.finish_upload()
        if self.path == "/offer": return self.post_offer()
        if self.path != "/hello": return self.send_error(404)
        try: me = self.read_json()
        except ValueError: return self.send_error(400)
        now, local = time.time(), self.is_local()
        with LOCK:
            p = PEERS.setdefault(str(me.get("id"))[:64], {"inbox": []})
            p.update(name=str(me.get("name", "?"))[:40], type=str(me.get("type", "?"))[:20], seen=now, local=local)
            for k in [k for k, v in PEERS.items() if now - v["seen"] > 12]: del PEERS[k]
            # The PC's own browser tabs are represented by the single "host" peer.
            peers = [{"id": k, "name": v["name"], "type": v["type"]} for k, v in PEERS.items()
                     if k != me.get("id") and not v["local"]]
            if not local: peers.insert(0, {"id": "host", "name": HOST, "type": "PC"})
            inbox = HOST_INBOX if local else p["inbox"]
            out, inbox[:] = list(inbox), []
        self.reply(json.dumps({"peers": peers, "inbox": out, "count": count_files()}).encode(), "application/json")

    def upload_target(self, prefix):
        """Parse /<prefix>/<name>?id=..  ->  (final path, part path, query)."""
        u = urllib.parse.urlsplit(self.path); qs = urllib.parse.parse_qs(u.query)
        uid = "".join(ch for ch in qs.get("id", [""])[0] if ch.isalnum())[:40]
        fp = safe_path(os.path.basename(urllib.parse.unquote(u.path[len(prefix):])))
        if not uid or not os.path.basename(fp): raise PermissionError
        return fp, fp + "." + uid + ".part", qs

    def do_PUT(self):
        """One piece of a chunked upload, written at its offset. Pieces may arrive in parallel or be retried."""
        if not self.path.startswith("/upload/"): return self.send_error(404)
        try: fp, part, qs = self.upload_target("/upload/"); off = int(qs.get("off", ["0"])[0])
        except (PermissionError, ValueError): self.close_connection = True; return self.send_error(403)
        left = int(self.headers.get("Content-Length", 0))
        fd = os.open(part, os.O_RDWR | os.O_CREAT | getattr(os, "O_BINARY", 0))  # no truncate: other pieces share it
        buf = io_buf()
        try:
            os.lseek(fd, off, os.SEEK_SET)
            while left > 0:
                n = self.rfile.readinto(buf[:min(CHUNK, left)])
                if not n: break
                os.write(fd, buf[:n]); left -= n
        except OSError: pass
        finally: os.close(fd)
        if left: self.close_connection = True; return self.send_error(400, "Incomplete piece")
        self.send_response(200); self.send_header("Content-Length", 0); self.end_headers()

    def finish_upload(self):
        try: fp, part, qs = self.upload_target("/done/"); total = int(qs.get("total", ["-1"])[0])
        except (PermissionError, ValueError): return self.send_error(403)
        if not os.path.isfile(part) or os.path.getsize(part) != total: return self.send_error(409, "Size mismatch")
        base, ext = os.path.splitext(fp); i = 1
        with LOCK:
            while os.path.exists(fp): fp = f"{base} ({i}){ext}"; i += 1  # iPhones reuse IMG_xxxx names
            os.replace(part, fp)
        self.reply(json.dumps({"name": os.path.basename(fp)}).encode(), "application/json")


def lan_ip():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try: s.connect(("10.255.255.255", 1)); return s.getsockname()[0]
    except OSError: return "127.0.0.1"
    finally: s.close()


if __name__ == "__main__":
    for n in os.listdir(ROOT):  # leftovers from uploads abandoned over a day ago
        p = os.path.join(ROOT, n)
        if n.endswith(".part") and time.time() - os.path.getmtime(p) > 86400:
            try: os.remove(p)
            except OSError: pass
    ip = lan_ip()
    LOCAL_IPS = {"127.0.0.1", "::1", ip}

    class Server(ThreadingHTTPServer):
        daemon_threads = True
        allow_reuse_address = False  # on Windows reuse lets a 2nd copy silently share the port
        request_queue_size = 32

        def server_bind(self):
            for opt in (socket.SO_RCVBUF, socket.SO_SNDBUF):  # bigger TCP windows for Wi-Fi throughput
                try: self.socket.setsockopt(socket.SOL_SOCKET, opt, 4 * 1024 * 1024)
                except OSError: pass
            super().server_bind()

    srv = Server(("0.0.0.0", PORT), H)
    print(f"Sharing: {ROOT}\nOpen on iPhone: http://{ip}:{PORT}")
    srv.serve_forever()
