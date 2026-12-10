"""What the HTTP service took over from http.server when it moved to FastAPI + uvicorn: the
behaviour of the connection itself, which no route test sees."""
import json
import socket
import threading
import time

import pytest

from test_http_service import build_service_state, request_json, serve_http_module  # noqa: F401
from test_multi_vault import make_registry

HOST = b"Host: 127.0.0.1\r\n"


class Served:
    def __init__(self, module, server):
        self.module = module
        self.server = server
        self.port = server.server_port
        self.thread = None

    def start(self, **kwargs):
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs=kwargs, daemon=True)
        self.thread.start()

    def stop(self):
        self.server.shutdown()
        self.thread.join(timeout=5)
        assert not self.thread.is_alive()

    def exchange(self, data: bytes, *, half_close=False, wait=5.0):
        """Send bytes, return (head, body, seconds until the server closed the connection)."""
        with socket.create_connection(("127.0.0.1", self.port), timeout=wait) as sock:
            if data:
                sock.sendall(data)
            if half_close:
                sock.shutdown(socket.SHUT_WR)
            started = time.monotonic()
            received = b""
            while True:
                chunk = sock.recv(65536)
                if not chunk:
                    break
                received += chunk
        head, _, body = received.partition(b"\r\n\r\n")
        return head.decode("latin-1"), body, time.monotonic() - started

    def get(self, path: str, **kwargs):
        return self.exchange(b"GET " + path.encode() + b" HTTP/1.1\r\n" + HOST + b"\r\n", **kwargs)


def headers_of(head: str) -> dict:
    return {name.strip().lower(): value.strip() for name, value in
            (line.split(":", 1) for line in head.split("\r\n")[1:])}


@pytest.fixture
def served(serve_http_module, tmp_path):
    vault = tmp_path / "vault"
    vault.mkdir()
    (vault / "guide.md").write_text("# Guide\n\nThe alpha procedure is described in this note.\n", encoding="utf-8")
    state = build_service_state(serve_http_module, vault, tmp_path / "source.db")
    state.rebuild_and_reload()
    service = Served(serve_http_module, serve_http_module.make_server(state, port=0))
    service.state = state
    service.start()
    try:
        yield service
    finally:
        if service.thread is not None and service.thread.is_alive():
            service.stop()
        service.server.server_close()
        state.close()


def test_every_answer_closes_the_connection_and_names_the_service(served):
    head, body, _ = served.exchange(b"GET /health HTTP/1.1\r\n" + HOST + b"Connection: keep-alive\r\n\r\n")
    headers = headers_of(head)
    assert head.startswith("HTTP/1.1 200")
    assert headers["connection"] == "close"
    assert headers["server"].startswith("SourceHTTP/0.1")
    assert headers["content-type"] == "application/json"
    assert int(headers["content-length"]) == len(body)
    assert json.loads(body)["instance"] == "source"


def test_two_requests_on_one_connection_get_one_answer(served):
    one = b"GET /health HTTP/1.1\r\n" + HOST + b"\r\n"
    _head, body, _ = served.exchange(one + one)
    assert body.count(b'"instance"') == 1 and b"HTTP/1.1" not in body


@pytest.mark.parametrize("method", ["PUT", "DELETE", "PATCH", "OPTIONS", "HEAD", "TRACE"])
def test_only_get_and_post_exist_even_for_a_foreign_host(served, method):
    head, body, _ = served.exchange(f"{method} /ingest HTTP/1.1\r\nHost: attacker.example\r\n"
                                    f"Origin: https://attacker.example\r\n"
                                    f"Access-Control-Request-Method: POST\r\n\r\n".encode())
    assert head.startswith("HTTP/1.1 501")
    assert "access-control-allow-origin" not in headers_of(head)       # no preflight is answered
    if method == "HEAD":
        assert body == b""
    else:
        assert json.loads(body) == {"error": f"Unsupported method ('{method}')"}


@pytest.mark.parametrize("path", ["/docs", "/redoc", "/openapi.json", "/docs/oauth2-redirect", "/health/", "/"])
def test_the_framework_adds_no_route_of_its_own(served, path):
    head, body, _ = served.get(path)
    assert head.startswith("HTTP/1.1 404")
    assert json.loads(body) == {"error": "not found"}


def test_the_path_is_routed_as_it_was_sent(served):
    assert served.get("/%68ealth")[0].startswith("HTTP/1.1 404")           # not percent-decoded
    head, body, _ = served.get("/assets/pay%2Dapi")
    assert head.startswith("HTTP/1.1 400") and json.loads(body) == {"error": "invalid asset slug"}
    assert served.get("/health;x?y=1")[0].startswith("HTTP/1.1 200")       # urlparse(), as before
    head, body, _ = served.get("/search?q=alpha&q=zzz&k=1")                # the first value wins
    assert head.startswith("HTTP/1.1 200") and json.loads(body)["results"]


def test_a_silent_connection_is_closed_after_the_idle_timeout(served, monkeypatch):
    monkeypatch.setattr(served.module, "IDLE_CONNECTION_TIMEOUT_SECONDS", 0.2)
    for sent in (b"", b"GET /health HTTP/1.1\r\nHo"):
        head, body, waited = served.exchange(sent)
        assert (head, body) == ("", b"")                                   # closed without a word
        assert 0.1 < waited < 2


def test_a_client_that_sends_its_headers_slowly_is_still_served(served, monkeypatch):
    monkeypatch.setattr(served.module, "IDLE_CONNECTION_TIMEOUT_SECONDS", 0.3)
    with socket.create_connection(("127.0.0.1", served.port), timeout=5) as sock:
        for part in (b"GET /hea", b"lth HTTP/1.1\r\n", HOST, b"\r\n"):     # 0.45 s in all
            sock.sendall(part)
            time.sleep(0.15)
        assert sock.recv(65536).startswith(b"HTTP/1.1 200")


def test_a_client_that_half_closes_still_gets_its_answer(served):
    head, body, _ = served.get("/health", half_close=True)
    assert head.startswith("HTTP/1.1 200") and json.loads(body)["instance"] == "source"
    # a body cut short by the half-close is all there is, as with rfile.read()
    head, body, _ = served.exchange(b"POST /ingest HTTP/1.1\r\n" + HOST + b"Content-Type: application/json\r\n"
                                    b"Content-Length: 50\r\n\r\n{\"no", half_close=True)
    assert head.startswith("HTTP/1.1 400") and json.loads(body) == {"error": "malformed JSON"}


def test_a_request_the_parser_refuses_is_answered_in_json(served):
    head, body, _ = served.exchange(b"POST /reindex HTTP/1.1\r\n" + HOST + b"Content-Length: abc\r\n\r\n")
    assert head.startswith("HTTP/1.1 400") and json.loads(body) == {"error": "invalid Content-Length"}
    head, body, _ = served.exchange(b"\x16\x03\x01 not http\r\n\r\n")
    assert head.startswith("HTTP/1.1 400") and set(json.loads(body)) == {"error"}


def test_a_client_that_never_reads_its_answer_does_not_hold_up_shutdown(served, monkeypatch):
    monkeypatch.setattr(served.module, "REQUEST_TIMEOUT_SECONDS", 0.5)
    status = served.state.status_payload
    monkeypatch.setattr(served.state, "status_payload", lambda: dict(status(), blob="x" * 16_000_000))
    with socket.create_connection(("127.0.0.1", served.port)) as deaf:
        deaf.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
        deaf.sendall(b"GET /health HTTP/1.1\r\n" + HOST + b"\r\n")
        time.sleep(0.3)
        started = time.monotonic()
        served.stop()
        assert time.monotonic() - started < 4


def test_requests_and_ticks_share_one_thread_in_single_mode(served, monkeypatch):
    names = set()
    status = served.state.status_payload
    tick = served.state.scheduler.tick

    def seen_status():
        names.add(threading.current_thread().name)
        return status()

    def seen_tick(refresh):
        names.add(threading.current_thread().name)
        return tick(refresh)

    monkeypatch.setattr(served.state, "status_payload", seen_status)
    monkeypatch.setattr(served.state.scheduler, "tick", seen_tick)
    for path in ("/health", "/list", "/health"):
        assert served.get(path)[0].startswith("HTTP/1.1 200")
    deadline = time.monotonic() + 3
    while len(names) < 1 and time.monotonic() < deadline:
        time.sleep(0.01)
    assert len(names) == 1 and next(iter(names)).startswith("source-http")
    assert threading.current_thread().name not in names


def test_an_ingest_finishes_after_its_client_has_gone(served, monkeypatch):
    rebuild = served.state.rebuild_and_reload

    def slow_rebuild():
        time.sleep(0.5)
        return rebuild()

    monkeypatch.setattr(served.state, "rebuild_and_reload", slow_rebuild)
    payload = json.dumps({"notes": [{"id": "gone", "title": "Gone", "text": "the client left early"}]}).encode()
    with socket.create_connection(("127.0.0.1", served.port)) as sock:
        sock.sendall(b"POST /ingest HTTP/1.1\r\n" + HOST + b"Content-Type: application/json\r\n"
                     + f"Content-Length: {len(payload)}\r\n\r\n".encode() + payload)
        time.sleep(0.1)
    _status, body = request_json(f"http://127.0.0.1:{served.port}/search?q=client+left&mode=keyword")
    assert (served.state.vault / "gone.md").is_file()
    assert [hit["path"] for hit in body["results"]] == ["gone.md"]


def test_a_request_waits_in_the_backlog_until_the_server_serves(serve_http_module, tmp_path):
    vault = tmp_path / "vault"
    vault.mkdir()
    state = build_service_state(serve_http_module, vault, tmp_path / "source.db")
    service = Served(serve_http_module, serve_http_module.make_server(state, port=0))
    try:
        with socket.create_connection(("127.0.0.1", service.port), timeout=5) as early:
            early.sendall(b"GET /health HTTP/1.1\r\n" + HOST + b"\r\n")
            service.start()
            assert early.recv(65536).startswith(b"HTTP/1.1 200")
        service.stop()
        # the port stays bound between shutdown() and server_close(); the object serves again
        service.start(poll_interval=0.01)
        assert service.get("/health")[0].startswith("HTTP/1.1 200")
        service.stop()
    finally:
        service.server.server_close()
        service.server.server_close()
        state.close()
    with pytest.raises(OSError):
        socket.create_connection(("127.0.0.1", service.port), timeout=1).close()
    assert [t.name for t in threading.enumerate() if t.name.startswith("source-http")] == []


def test_shutdown_may_come_before_the_server_has_started_serving(serve_http_module, tmp_path):
    vault = tmp_path / "vault"
    vault.mkdir()
    state = build_service_state(serve_http_module, vault, tmp_path / "source.db")
    service = Served(serve_http_module, serve_http_module.make_server(state, port=0))
    try:
        for _ in range(5):
            service.start()
            service.stop()
    finally:
        service.server.server_close()
        state.close()


def test_a_failing_tick_ends_serve_forever_as_it_always_did(serve_http_module, tmp_path, monkeypatch):
    vault = tmp_path / "vault"
    vault.mkdir()
    state = build_service_state(serve_http_module, vault, tmp_path / "source.db")
    server = serve_http_module.make_server(state, port=0)

    def broken(refresh):
        raise RuntimeError("tick broke")

    monkeypatch.setattr(state.scheduler, "tick", broken)
    try:
        with pytest.raises(RuntimeError, match="tick broke"):
            server.serve_forever(poll_interval=0.01)
    finally:
        server.server_close()
        state.close()


def test_multi_mode_keeps_registry_ticks_off_the_request_threads(serve_http_module, tmp_path):
    root = tmp_path / "vaults"
    (root / "alpha").mkdir(parents=True)
    (root / "alpha" / "note.md").write_text("# Note\n\nA note in the alpha namespace.\n", encoding="utf-8")
    registry = make_registry(serve_http_module, root)
    names = {"tick": set(), "request": set()}
    tick, health = registry.tick, registry.health

    def seen_tick():
        names["tick"].add(threading.current_thread().name)
        return tick()

    def seen_health():
        names["request"].add(threading.current_thread().name)
        return health()

    registry.tick, registry.health = seen_tick, seen_health
    service = Served(serve_http_module, serve_http_module.make_server(registry=registry, port=0))
    service.start(poll_interval=0.01)
    try:
        for _ in range(3):
            assert service.get("/health")[0].startswith("HTTP/1.1 200")
        head, body, _ = service.get("/v/alph%61/health")
        assert head.startswith("HTTP/1.1 404") and json.loads(body) == {"error": "no such namespace"}
        head, body, _ = service.exchange(b"POST /assets/x HTTP/1.1\r\n" + HOST + b"Content-Length: 0\r\n\r\n")
        assert head.startswith("HTTP/1.1 404") and json.loads(body) == {"error": "not found"}
        head, body, _ = service.get("/assets/x")
        assert head.startswith("HTTP/1.1 400") and "/v/<namespace>/\\u2026" in body.decode()
    finally:
        service.stop()
        service.server.server_close()
        registry.close()
    assert names["tick"] and names["request"]
    assert len(names["tick"]) == 1 and not names["tick"] & names["request"]


@pytest.mark.parametrize("error", [RuntimeError("boom"), SystemExit("stop")])
def test_a_handler_that_raises_is_a_500_and_the_service_goes_on(served, monkeypatch, error):
    status = served.state.status_payload

    def broken():
        raise error

    monkeypatch.setattr(served.state, "status_payload", broken)
    head, body, _ = served.get("/health")
    assert head.startswith("HTTP/1.1 500") and json.loads(body) == {"error": "internal error"}
    monkeypatch.setattr(served.state, "status_payload", status)
    assert served.get("/health")[0].startswith("HTTP/1.1 200")


# ---- found in review of the port

def test_leading_slashes_are_collapsed_as_http_server_did(served):
    for path in ("//health", "///health", "//search?q=alpha&mode=keyword", "http://127.0.0.1/health"):
        assert served.get(path)[0].startswith("HTTP/1.1 200"), path
    # "//x/..." is a path, not a host followed by a path
    for path in ("//x/health", "//evil.example/health", "//x/assets/payments-api", "//[/health", "//[::1/x"):
        head, body, _ = served.get(path)
        assert head.startswith("HTTP/1.1 404") and json.loads(body) == {"error": "not found"}, path
    head, body, _ = served.exchange(b"POST //anything/reindex HTTP/1.1\r\n" + HOST + b"Content-Length: 0\r\n\r\n")
    assert head.startswith("HTTP/1.1 404")
    head, body, _ = served.exchange(b"POST //ingest HTTP/1.1\r\n" + HOST + b"Content-Length: 0\r\n\r\n")
    assert head.startswith("HTTP/1.1 415")                                 # routed to /ingest


def test_a_target_that_is_no_url_is_a_400_not_a_500(served, capfd):
    head, body, _ = served.get("http://[/health")
    assert head.startswith("HTTP/1.1 400") and json.loads(body) == {"error": "bad request"}
    assert served.get("/health")[0].startswith("HTTP/1.1 200")
    assert "Traceback" not in capfd.readouterr().err


def post_json(service, path: str, body: bytes):
    return service.exchange(b"POST " + path.encode() + b" HTTP/1.1\r\n" + HOST + b"Content-Type: application/json\r\n"
                            + f"Content-Length: {len(body)}\r\n\r\n".encode() + body)


def test_a_number_json_cannot_load_is_a_400_with_its_reason(served, capfd):
    head, body, _ = post_json(served, "/ingest", b'{"notes": ' + b"9" * 5000 + b"}")
    assert head.startswith("HTTP/1.1 400")
    assert "integer string conversion" in json.loads(body)["error"]
    head, body, _ = post_json(served, "/ingest", b'{"notes": ')              # a decode error stays what it was
    assert head.startswith("HTTP/1.1 400") and json.loads(body) == {"error": "malformed JSON"}
    assert "Traceback" not in capfd.readouterr().err


def test_a_client_that_trickles_its_body_does_not_hold_up_shutdown(served):
    with socket.create_connection(("127.0.0.1", served.port)) as slow:
        slow.sendall(b"POST /ingest HTTP/1.1\r\n" + HOST + b"Content-Type: application/json\r\n"
                     b"Content-Length: 100000\r\n\r\n{")
        stop = threading.Event()

        def trickle():
            while not stop.wait(0.1):                   # well inside every per-read timeout
                try:
                    slow.sendall(b" ")
                except OSError:
                    return

        sender = threading.Thread(target=trickle, daemon=True)
        sender.start()
        time.sleep(0.3)
        stopper = threading.Thread(target=served.server.shutdown, daemon=True)
        stopper.start()
        try:
            stopper.join(timeout=3)
            assert not stopper.is_alive()
        finally:
            stop.set()
            sender.join(timeout=2)
            slow.close()                                # lets a server that did wait stop after all
            stopper.join(timeout=5)


def test_shutdown_still_waits_for_a_request_that_was_sent_whole(served, monkeypatch):
    rebuild = served.state.rebuild_and_reload

    def slow_rebuild():
        time.sleep(0.6)
        return rebuild()

    monkeypatch.setattr(served.state, "rebuild_and_reload", slow_rebuild)
    with socket.create_connection(("127.0.0.1", served.port), timeout=5) as sock:
        sock.sendall(b"POST /reindex HTTP/1.1\r\n" + HOST + b"Content-Length: 0\r\n\r\n")
        time.sleep(0.2)
        served.stop()
        assert sock.recv(65536).startswith(b"HTTP/1.1 200")


def test_the_port_is_released_when_shutdown_beats_the_start(serve_http_module, tmp_path):
    vault = tmp_path / "vault"
    vault.mkdir()
    state = build_service_state(serve_http_module, vault, tmp_path / "source.db")
    try:
        for _ in range(5):
            service = Served(serve_http_module, serve_http_module.make_server(state, port=0))
            try:
                service.start()
                service.stop()
            finally:
                service.server.server_close()
            with pytest.raises(OSError):
                socket.create_connection(("127.0.0.1", service.port), timeout=1).close()
    finally:
        state.close()


@pytest.fixture
def served_registry(serve_http_module, tmp_path):
    root = tmp_path / "vaults"
    for name in ("alpha", "beta"):
        (root / name).mkdir(parents=True)
        (root / name / "note.md").write_text(f"# Note\n\nA note in the {name} namespace.\n", encoding="utf-8")
    registry = make_registry(serve_http_module, root)
    service = Served(serve_http_module, serve_http_module.make_server(registry=registry, port=0))
    service.registry = registry
    service.start(poll_interval=0.01)
    try:
        yield service
    finally:
        if service.thread.is_alive():
            service.stop()
        service.server.server_close()
        registry.close()


def test_multi_mode_routes_the_same_targets(served_registry):
    assert served_registry.get("//v/alpha/health")[0].startswith("HTTP/1.1 200")
    assert served_registry.get("//x/v/alpha/list")[0].startswith("HTTP/1.1 404")
    head, body, _ = post_json(served_registry, "/v", b'{"name": ' + b"9" * 5000 + b"}")
    assert head.startswith("HTTP/1.1 400") and "integer string conversion" in json.loads(body)["error"]


def test_one_namespace_waiting_for_its_rebuild_does_not_take_every_request_thread(served_registry):
    module, registry = served_registry.module, served_registry.registry
    alpha = registry.get("alpha")
    held, release = threading.Event(), threading.Event()

    def hold_the_build_lock():                          # stands for a rebuild of alpha in progress
        with alpha._build_lock:
            held.set()
            release.wait(30)

    holder = threading.Thread(target=hold_the_build_lock, daemon=True)
    holder.start()
    assert held.wait(5)
    try:
        # what any web page can send, and abandon: more of them than there are request threads
        for _ in range(module.MULTI_REQUEST_THREADS + 16):
            with socket.create_connection(("127.0.0.1", served_registry.port), timeout=5) as sock:
                sock.sendall(b"GET /v/alpha/assets HTTP/1.1\r\n" + HOST + b"Origin: http://evil.example\r\n"
                             b"Sec-Fetch-Site: cross-site\r\n\r\n")
        with socket.create_connection(("127.0.0.1", served_registry.port), timeout=10) as waiting:
            waiting.sendall(b"GET /v/alpha/assets HTTP/1.1\r\n" + HOST + b"\r\n")
            time.sleep(0.3)
            for path in ("/health", "/v", "/v/beta/health", "/v/beta/assets", "/v/alpha/health",
                         "/v/alpha/search?q=note&mode=keyword", "/v/nope/health"):
                head, _body, waited = served_registry.get(path, wait=2.0)
                assert head.startswith("HTTP/1.1 404" if "nope" in path else "HTTP/1.1 200"), path
                assert waited < 2, path
            release.set()
            holder.join(timeout=5)
            # the one client that stayed gets its answer; the abandoned requests are not run
            assert waiting.recv(65536).startswith(b"HTTP/1.1 200")
        assert served_registry.get("/v/alpha/assets")[0].startswith("HTTP/1.1 200")
    finally:
        release.set()
