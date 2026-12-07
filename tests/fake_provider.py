"""Scripted real HTTP fake on an ephemeral loopback port; no external credentials."""
from collections import deque
from contextlib import contextmanager
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread, Lock
import time


@dataclass(frozen=True)
class Reply:
    status: int = 200
    content_type: str | None = 'application/json'
    body: bytes = b'{"value":"ready"}'
    delay: float = 0
    disconnect: bool = False


@contextmanager
def fake_provider(*replies: Reply):
    scripted = deque(replies)
    calls = []
    lock = Lock()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            with lock:
                calls.append((self.path, self.headers.get('Accept')))
                reply = scripted.popleft() if scripted else Reply(500)
            if reply.disconnect:
                self.close_connection = True
                return
            if reply.delay:
                time.sleep(reply.delay)
            try:
                self.send_response(reply.status)
                if reply.content_type is not None:
                    self.send_header('Content-Type', reply.content_type)
                self.send_header('Content-Length', str(len(reply.body)))
                self.end_headers()
                self.wfile.write(reply.body)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                pass  # The client correctly stopped waiting.

    server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    thread = Thread(target=server.serve_forever, kwargs={'poll_interval': 0.01}, daemon=True)
    thread.start()
    try:
        yield f'http://127.0.0.1:{server.server_port}', calls
    finally:
        server.shutdown()
        server.server_close()
        thread.join()
