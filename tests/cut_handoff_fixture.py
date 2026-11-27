"""Loopback request gates and a V1 control with the three-plate sample."""
import http.client
import json
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path

from finish.http import FinishHandler, FinishService
from workshop import open_workshop
from workshop_http import Problem, WorkshopHandler, WorkshopServer, exchange


class ExchangeGate:
    def __init__(self, matches, *, phase="after", drop_reply=False):
        if phase not in ("before", "after"):
            raise ValueError("phase must be before or after")
        self.matches = matches
        self.phase = phase
        self.drop_reply = drop_reply
        self.reached = threading.Event()
        self.release = threading.Event()
        self.observed = None
        self._lock = threading.Lock()
        self._taken = False

    def take(self, method, path, body):
        if not self.matches(method, path, body):
            return False
        with self._lock:
            if self._taken:
                return False
            self._taken = True
            return True

    def pause(self, observed):
        self.observed = observed
        self.reached.set()
        if not self.release.wait(5):
            raise TimeoutError("held exchange was not released")

    def wait(self):
        if not self.reached.wait(5):
            raise TimeoutError("exchange did not reach the gate")
        return self.observed


class RelayHandler(WorkshopHandler):
    def dispatch(self, method):
        upstream, gate = self.server.application
        try:
            body = self.read_body() if method == "POST" else None
            held = gate.take(method, self.path, body)
            if held and gate.phase == "before":
                gate.pause(None)
            reply = exchange(upstream, self.path, body)
            if held and gate.phase == "after":
                gate.pause(reply)
            if held and gate.drop_reply:
                self.close_connection = True
                return
            status, document = reply
        except Problem as error:
            status, document = error.status, error.payload()
        except (OSError, ValueError, http.client.HTTPException):
            status, document = 502, {"error": "relay_failed"}
        encoded = json.dumps(document, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(encoded)))
        self.end_headers()
        self.wfile.write(encoded)


@contextmanager
def listener(handler, application):
    with WorkshopServer(handler, application) as server:
        worker = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05})
        worker.start()
        try:
            yield server.url
        finally:
            server.shutdown()
            worker.join()


@contextmanager
def relay(upstream, gate):
    with listener(RelayHandler, (upstream, gate)) as url:
        try:
            yield url
        finally:
            gate.release.set()


def require(reply, status):
    observed, document = reply
    if observed != status:
        raise RuntimeError(f"expected {status}, got {observed}: {document}")
    return document


def sample_issue(proof):
    revision = require(exchange(proof, "/revisions", {
        "artwork_id": "three-plate",
        "target": [1, 2, 3, 4],
        "plates": [{"plate_id": "P", "regions": [1, 3]},
                   {"plate_id": "Q", "regions": [4]},
                   {"plate_id": "R", "regions": [2]}],
    }), 201)
    return require(exchange(proof, "/layouts", {"revision_id": revision["revision_id"]}), 201)["issue_id"]


def print_sample(press, issue_id, sheet_id, station_id, *, split=None):
    mount = {"station_id": station_id, "sheet_id": sheet_id, "issue_id": issue_id}
    if split is not None:
        mount["split"] = split
    require(exchange(press, "/mounts", mount), 201)
    return [require(exchange(press, "/impressions", {"sheet_id": sheet_id, "plate_id": plate}), 201)
            for plate in ("P", "Q", "R")]


def control(directory):
    finish_db = directory / "finish.sqlite3"
    with open_workshop(directory) as urls:
        issue = sample_issue(urls["proof"])
        printed = print_sample(urls["press"], issue, "P1", "S1")
        gate = ExchangeGate(lambda method, path, body: (method, path) == ("GET", "/sheets/P1"))
        with relay(urls["press"], gate) as press, listener(FinishHandler, FinishService(finish_db, press)) as desk:
            with ThreadPoolExecutor(max_workers=1) as pool:
                pending = pool.submit(exchange, desk, "/products", {"sheet_id": "P1"})
                try:
                    snapshot = require(gate.wait(), 200)
                    require(exchange(desk, "/products/1"), 404)
                finally:
                    gate.release.set()
                first = require(pending.result(timeout=8), 201)
        if snapshot["impressions"] != printed or first["impressions"] != printed:
            raise RuntimeError("the held snapshot and issued product must match the actual impressions")

        second_printed = print_sample(urls["press"], issue, "P2", "S2")
        lost = ExchangeGate(lambda method, path, body: (method, path) == ("POST", "/products"), drop_reply=True)
        lost.release.set()
        with relay(urls["finish"], lost) as desk:
            try:
                exchange(desk, "/products", {"sheet_id": "P2"})
            except http.client.RemoteDisconnected:
                second = require(lost.wait(), 201)
            else:
                raise RuntimeError("the client unexpectedly received the dropped reply")
        if second["impressions"] != second_printed:
            raise RuntimeError("the dropped reply must contain the actual impressions")

    with listener(FinishHandler, FinishService(finish_db, urls["press"])) as desk:
        for archived in (first, second):
            product_id = archived["product_id"]
            if require(exchange(desk, f"/products/{product_id}"), 200) != archived:
                raise RuntimeError("the archived product changed after reopen")
    return {"held_snapshot": snapshot, "released_product": first, "recovered_product": second}


def main():
    with tempfile.TemporaryDirectory(prefix="woodblock-handoff-") as temporary:
        print(json.dumps(control(Path(temporary)), ensure_ascii=False, sort_keys=True))


if __name__ == "__main__":
    main()
