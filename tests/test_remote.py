"""The connector self-check: what `phone-pilot start` / `check` report, without real network."""

import socket
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from phone_pilot import remote
from phone_pilot.controller import Controller, Settings
from phone_pilot.mcp_lite import make_http_server, run_http_in_background
from phone_pilot.server import build_server


@pytest.fixture
def server(fake):
    httpd = make_http_server(build_server(Controller(settings=Settings())), "127.0.0.1", 0, "/tok/mcp")
    run_http_in_background(httpd)
    yield httpd.server_address[1]
    httpd.shutdown()


def test_ok(server):
    result = remote.verify(f"http://127.0.0.1:{server}/tok/mcp", timeout=0)
    assert result.ok and not result.via_public_dns
    assert remote.explain(result) == "works end to end."


def test_wrong_secret_is_reported_as_out_of_date_url(server):
    result = remote.verify(f"http://127.0.0.1:{server}/old/mcp", timeout=5)  # no retrying a 404
    assert result.kind == "path" and "phone-pilot url" in remote.explain(result)


def test_nothing_listening(fake):
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    result = remote.verify(f"http://127.0.0.1:{port}/tok/mcp", timeout=0)
    assert result.kind == "refused"


def test_cloudflare_not_connected_yet():
    class Edge(BaseHTTPRequestHandler):
        def do_POST(self):
            self.send_response(530)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, *args):
            pass

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Edge)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    try:
        result = remote.verify(f"http://127.0.0.1:{httpd.server_address[1]}/tok/mcp", timeout=0)
    finally:
        httpd.shutdown()
    assert result.kind == "edge" and "Cloudflare" in remote.explain(result)


def test_stale_phone_dns_is_bypassed_with_public_dns(server, monkeypatch):
    """The phone cached 'no such name' for the new tunnel address; Claude isn't affected."""
    looked_up = []
    monkeypatch.setattr(remote, "public_dns_lookup", lambda host: looked_up.append(host) or ["127.0.0.1"])
    result = remote.verify(f"http://quiet-river-1234.invalid:{server}/tok/mcp", timeout=0)
    assert looked_up == ["quiet-river-1234.invalid"]
    assert result.ok and result.via_public_dns
    assert "doesn't affect Claude" in remote.explain(result)


def test_name_missing_everywhere(monkeypatch):
    monkeypatch.setattr(remote, "public_dns_lookup", lambda host: [])
    result = remote.verify("http://quiet-river-1234.invalid/tok/mcp", timeout=0)
    assert result.kind == "dns" and "public DNS doesn't have it yet" in result.detail


def test_tunnel_reports_registration(tmp_path, monkeypatch):
    stub = tmp_path / "cloudflared"
    stub.write_text(
        "#!/bin/sh\n"
        "echo 'INF |  https://quiet-river-1234.trycloudflare.com  |' >&2\n"
        "sleep 0.3\n"
        "echo 'INF Registered tunnel connection connIndex=0 location=lhr01 protocol=http2' >&2\n"
        "exec sleep 30\n"
    )
    stub.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}:/usr/bin:/bin")
    tunnel = remote.Tunnel(8765)
    try:
        assert tunnel.start(timeout=10) == "https://quiet-river-1234.trycloudflare.com"
        assert tunnel.wait_registered(10) and tunnel.protocol == "http2"
    finally:
        tunnel.stop()


def test_https_bypass_checks_the_certificate_for_the_real_name(server, tmp_path, monkeypatch):
    """Connect to an IP from public DNS, but verify TLS for the tunnel's hostname (SNI)."""
    import shutil
    import ssl
    import subprocess

    if not shutil.which("openssl"):
        pytest.skip("needs the openssl command")
    cert, key = tmp_path / "cert.pem", tmp_path / "key.pem"
    subprocess.run(
        ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1", "-subj", "/CN=quiet-river.test",
         "-addext", "subjectAltName=DNS:quiet-river.test", "-keyout", str(key), "-out", str(cert)],
        check=True, capture_output=True,
    )

    class Proxy(BaseHTTPRequestHandler):  # TLS front end, like Cloudflare's edge, forwarding to the server
        def do_POST(self):
            import urllib.request

            body = self.rfile.read(int(self.headers["Content-Length"]))
            request = urllib.request.Request(f"http://127.0.0.1:{server}{self.path}", data=body, method="POST",
                                             headers={"Content-Type": "application/json"})
            try:
                with urllib.request.urlopen(request, timeout=10) as r:
                    status, data = r.status, r.read()
            except urllib.error.HTTPError as e:
                status, data = e.code, e.read()
            self.send_response(status)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *args):
            pass

    import urllib.error

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Proxy)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(cert, key)
    httpd.socket = context.wrap_socket(httpd.socket, server_side=True)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    port = httpd.server_address[1]
    monkeypatch.setenv("SSL_CERT_FILE", str(cert))  # trust our test certificate
    monkeypatch.setattr(remote, "public_dns_lookup", lambda host: ["127.0.0.1"])
    try:
        result = remote.verify(f"https://quiet-river.test:{port}/tok/mcp", timeout=0)
        assert result.ok and result.via_public_dns, result
        # A certificate for a different name must be rejected, not silently accepted.
        wrong = remote.verify(f"https://other-name.test:{port}/tok/mcp", timeout=0)
        assert wrong.kind == "tls"
    finally:
        httpd.shutdown()


def test_tunnel_retries_while_cloudflare_is_busy(tmp_path, monkeypatch):
    """`quick tunnel provisioning failed with status 429` twice, then a tunnel."""
    count = tmp_path / "attempts"
    count.write_text("0")
    stub = tmp_path / "cloudflared"
    stub.write_text(
        "#!/bin/sh\n"
        f"n=$(cat {count}); n=$((n+1)); echo $n > {count}\n"
        "if [ $n -le 2 ]; then\n"
        "  echo 'INF Requesting new quick Tunnel on trycloudflare.com...' >&2\n"
        "  echo 'quick tunnel provisioning failed with status 429: [10000] Tunnelstore request failed' >&2\n"
        "  exit 1\n"
        "fi\n"
        "echo 'INF |  https://calm-lake-42.trycloudflare.com  |' >&2\n"
        "exec sleep 30\n"
    )
    stub.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}:/usr/bin:/bin")
    monkeypatch.setenv("PHONE_PILOT_TUNNEL_RETRY_DELAYS", "0.1,0.1,0.1")
    waits = []
    tunnel = remote.Tunnel(8765)
    try:
        assert tunnel.start(timeout=10, on_wait=lambda s, r: waits.append(r)) == "https://calm-lake-42.trycloudflare.com"
    finally:
        tunnel.stop()
    assert len(waits) == 2 and "429" in waits[0]


def test_tunnel_gives_up_with_a_clear_message(tmp_path, monkeypatch):
    stub = tmp_path / "cloudflared"
    stub.write_text("#!/bin/sh\necho 'quick tunnel provisioning failed with status 429' >&2\nexit 1\n")
    stub.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}:/usr/bin:/bin")
    monkeypatch.setenv("PHONE_PILOT_TUNNEL_RETRY_DELAYS", "0.05")
    with pytest.raises(remote.PhoneError, match="rate-limits"):
        remote.Tunnel(8765).start(timeout=5)
