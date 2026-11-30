"""`phone-pilot start` with a stand-in cloudflared that only prints a tunnel URL (no network)."""

import json
import os
import subprocess
import sys
import time
import urllib.request


def test_start_serves_prints_url_and_logs_calls(fake, tmp_path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    stub = bin_dir / "cloudflared"
    stub.write_text(
        "#!/bin/sh\n"
        "echo '2026-11-30T00:00:00Z INF Requesting new quick Tunnel on trycloudflare.com...' >&2\n"
        "echo '2026-11-30T00:00:01Z INF |  https://quiet-river-1234.trycloudflare.com  |' >&2\n"
        "echo '2026-11-30T00:00:02Z INF Registered tunnel connection connIndex=0 protocol=quic' >&2\n"
        "exec sleep 600\n"
    )
    stub.chmod(0o755)
    env = {**os.environ, **fake.env, "PATH": f"{bin_dir}:{os.environ['PATH']}",
           "PHONE_PILOT_VERIFY_TIMEOUT": "0", "PHONE_PILOT_VERIFY_DELAY": "0", "PHONE_PILOT_NO_DOH": "1",
           "PYTHONUNBUFFERED": "1"}
    proc = subprocess.Popen(
        [sys.executable, "-m", "phone_pilot", "start", "--port", "18765"],
        env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
    )
    try:
        lines = []
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            line = proc.stdout.readline()
            lines.append(line)
            if line.startswith("Activity"):
                break
        output = "".join(lines)
        token = (tmp_path / "home" / "token").read_text().strip()
        url = f"https://quiet-river-1234.trycloudflare.com/{token}/mcp"
        assert url in output
        assert "connected to the phone (SM-S936B" in output
        assert "tunnel connected to Cloudflare (quic)" in output
        assert "self-check:" in output
        assert (tmp_path / "home" / "connector-url.txt").read_text().strip() == url

        body = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                "params": {"name": "phone_type_text", "arguments": {"text": "secret words", "screenshot": False}}}
        request = urllib.request.Request(f"http://127.0.0.1:18765/{token}/mcp", data=json.dumps(body).encode(),
                                         headers={"Content-Type": "application/json"}, method="POST")
        with urllib.request.urlopen(request, timeout=20) as response:
            assert json.loads(response.read())["result"]["isError"] is False
        logged = proc.stdout.readline()
        assert "phone_type_text text=<12 chars>" in logged and "secret" not in logged

        check = subprocess.run([sys.executable, "-m", "phone_pilot", "check", "--timeout", "0"],
                               env=env, capture_output=True, text=True, timeout=60)
        assert "[ok] phone-pilot is running on this phone (port 18765)" in check.stdout
        assert url in check.stdout
        assert "[!!] public URL failed" in check.stdout  # the stub tunnel goes nowhere
    finally:
        proc.terminate()
        proc.wait(10)
