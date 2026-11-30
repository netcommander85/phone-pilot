"""`phone-pilot relay setup` against a fake Cloudflare API (request shapes and fallbacks)."""

import json
import re
import threading
from email.parser import BytesParser
from email.policy import default
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from phone_pilot import cli, relay


class FakeCloudflare:
    def __init__(self, reject_exports=False, has_subdomain=False):
        self.reject_exports = reject_exports
        self.subdomain = "existing-sub" if has_subdomain else None
        self.uploads = []
        self.enabled = None
        self.tokens_seen = set()
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def _reply(self, status, result=None, errors=None):
                body = json.dumps({"success": not errors, "errors": errors or [], "result": result}).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def _body(self):
                return self.rfile.read(int(self.headers.get("Content-Length") or 0))

            def do_GET(self):
                fake.tokens_seen.add(self.headers.get("Authorization"))
                if self.path.endswith("/accounts"):
                    return self._reply(200, [{"id": "acc123", "name": "Andrew's account"}])
                if self.path.endswith("/workers/subdomain"):
                    if fake.subdomain:
                        return self._reply(200, {"subdomain": fake.subdomain})
                    return self._reply(404, errors=[{"code": 10007, "message": "subdomain not found"}])
                self._reply(404, errors=[{"code": 7003, "message": "no route"}])

            def do_PUT(self):
                if self.path.endswith("/workers/subdomain"):
                    fake.subdomain = json.loads(self._body())["subdomain"]
                    return self._reply(200, {"subdomain": fake.subdomain})
                if re.search(r"/workers/scripts/phone-pilot$", self.path):
                    raw = self._body()
                    msg = BytesParser(policy=default).parsebytes(
                        f"Content-Type: {self.headers['Content-Type']}\r\n\r\n".encode() + raw)
                    parts = {p.get_param("name", header="content-disposition"): p for p in msg.iter_parts()}
                    meta = json.loads(parts["metadata"].get_content())
                    module = parts["relay.mjs"]
                    fake.uploads.append({"meta": meta, "module_type": module.get_content_type(),
                                         "module": module.get_payload(decode=True).decode()})
                    if fake.reject_exports and "exports" in meta:
                        return self._reply(400, errors=[{"code": 10021, "message": "Unknown field: exports"}])
                    return self._reply(200, {"id": "phone-pilot"})
                self._reply(404, errors=[{"code": 7003, "message": "no route"}])

            def do_POST(self):
                if self.path.endswith("/scripts/phone-pilot/subdomain"):
                    fake.enabled = json.loads(self._body())
                    return self._reply(200, fake.enabled)
                self._reply(404, errors=[{"code": 7003, "message": "no route"}])

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}/client/v4"


@pytest.fixture
def cloudflare(monkeypatch, fake):
    servers = []

    def make(**kw):
        server = FakeCloudflare(**kw)
        servers.append(server)
        monkeypatch.setenv("PHONE_PILOT_CF_API", server.url)
        return server

    yield make
    for server in servers:
        server.httpd.shutdown()


def run(*argv):
    with pytest.raises(SystemExit) as exit_info:
        cli.main(list(argv))
    return exit_info.value.code


def test_setup_deploys_creates_subdomain_and_saves(cloudflare, capsys):
    cf = cloudflare()
    assert run("relay", "setup", "--api-token", "cf-token-1", "--no-wait") == 0
    out = capsys.readouterr().out
    upload = cf.uploads[-1]
    meta = upload["meta"]
    assert meta["main_module"] == "relay.mjs" and meta["compatibility_date"] == relay.COMPATIBILITY_DATE
    assert meta["exports"] == {"PhoneRelay": {"type": "durable-object", "storage": "sqlite"}}
    bindings = {b["name"]: b for b in meta["bindings"]}
    assert bindings["RELAY"] == {"type": "durable_object_namespace", "name": "RELAY", "class_name": "PhoneRelay"}
    assert bindings["CONNECTOR_TOKEN"]["type"] == bindings["AGENT_TOKEN"]["type"] == "secret_text"
    assert upload["module_type"] == "application/javascript+module" and "class PhoneRelay" in upload["module"]
    assert cf.subdomain.startswith("phone-") and cf.enabled == {"enabled": True, "previews_enabled": False}
    assert cf.tokens_seen == {"Bearer cf-token-1"}

    cfg = relay.load_relay()
    assert cfg.base == f"https://phone-pilot.{cf.subdomain}.workers.dev"
    assert cfg.agent_token == bindings["AGENT_TOKEN"]["text"]
    assert cfg.connector_url().split("/")[3] == bindings["CONNECTOR_TOKEN"]["text"]
    assert cfg.connector_url() in out and "cf-token-1" not in out


def test_rerun_keeps_the_same_address_and_secrets(cloudflare):
    cf = cloudflare(has_subdomain=True)
    run("relay", "setup", "--api-token", "t", "--no-wait")
    first = relay.load_relay()
    url = first.connector_url()
    run("relay", "setup", "--api-token", "t", "--no-wait")
    assert relay.load_relay().connector_url() == url == f"https://phone-pilot.existing-sub.workers.dev/{url.split('/')[3]}/mcp"
    assert cf.uploads[0]["meta"]["bindings"] == cf.uploads[1]["meta"]["bindings"]
    run("relay", "setup", "--api-token", "t", "--no-wait", "--new-token")
    assert relay.load_relay().connector_url() != url


def test_falls_back_to_migrations_when_exports_unsupported(cloudflare, capsys):
    cf = cloudflare(reject_exports=True)
    assert run("relay", "setup", "--api-token", "t", "--no-wait") == 0
    assert "exports" in cf.uploads[0]["meta"]
    assert cf.uploads[1]["meta"]["migrations"] == {"new_tag": "v1", "new_sqlite_classes": ["PhoneRelay"]}
    assert "exports" not in cf.uploads[1]["meta"]


def test_bad_token_is_explained(cloudflare, monkeypatch, capsys):
    monkeypatch.setenv("PHONE_PILOT_CF_API", "http://127.0.0.1:9/client/v4")  # nothing listens there
    assert run("relay", "setup", "--api-token", "t", "--no-wait") == 1
    assert "Couldn't reach Cloudflare's API" in capsys.readouterr().out


def test_url_and_off(cloudflare, capsys):
    cloudflare()
    run("relay", "setup", "--api-token", "t", "--no-wait")
    capsys.readouterr()
    run("url")
    assert capsys.readouterr().out.strip() == relay.load_relay().connector_url()
    run("relay", "off")
    assert relay.load_relay() is None
