"""Local Seahub check-access contract for the SQLite v7 HTTP replay."""

from base64 import urlsafe_b64decode
from contextlib import contextmanager
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from threading import Thread
import time


def decode_segment(segment):
    return urlsafe_b64decode(segment + "=" * (-len(segment) % 4))


def internal_token(header, secret):
    try:
        scheme, value = header.split()
        meta, claims, signature = value.split(".")
        actual = hmac.digest(secret.encode(), f"{meta}.{claims}".encode(), "sha256")
        if scheme != "Token" or not hmac.compare_digest(actual, decode_segment(signature)):
            return False
        claims = json.loads(decode_segment(claims))
        return (
            json.loads(decode_segment(meta))["alg"] == "HS256"
            and claims["is_internal"] is True
            and time.time() < claims["exp"]
        )
    except (KeyError, TypeError, ValueError):
        return False


@contextmanager
def serve_check_access(routes, secret):
    rules = []
    for route in routes:
        request = route["request"].copy()
        if "repo" in request:
            repo = request.pop("repo")
            request["path"] = f"/api/v2.1/internal/repos/{repo}/check-access/"
        else:
            request["path"] = "/api/v2.1/internal/check-share-link-access/?type=file"
        rules.append((request, route["status"], route["response"]))

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            request = {
                "path": self.path,
                "token": data.get("token"),
                "cookie": self.headers.get("Cookie"),
            }
            if "path" in data:
                request["file"] = data["path"]
                request["op"] = data["op"]
            if not internal_token(self.headers.get("Authorization", ""), secret):
                status, response = 401, {"error_msg": "Invalid internal authorization"}
            else:
                status, response = next(
                    ((status, response) for expected, status, response in rules if expected == request),
                    (403, {"error_msg": "Access denied"}),
                )
            body = json.dumps(response).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, _format, *_args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 8000), Handler) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield
        finally:
            server.shutdown()
            thread.join()
