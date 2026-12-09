"""Synthetic v4.2.0 fixture; use the optional Vault test binary to verify both callers."""
import asyncio
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client


class Fixture(BaseHTTPRequestHandler):
    comments = []
    routes = []
    status = 200
    raw = None

    def log_message(self, *args):
        pass

    def do_GET(self):
        assert self.headers["Authorization"] == "Bearer synthetic"
        self.routes.append(self.path)
        if self.status != 200:
            self.send_error(self.status)
            return
        if self.path == "/v1/accounts/example/moment-notices?limit=5":
            data = {"items": [{"id": "1", "momentId": "100", "kind": "reply",
                               "commentId": "11"}], "next": None}
        elif self.path == "/v1/accounts/example/moments/100?refresh=true":
            data = {"id": "100", "author": "friend", "text": "example", "createdAt": 100,
                    "likes": [], "comments": self.comments}
        else:
            self.send_error(404)
            return
        self.send_response(200)
        self.end_headers()
        self.wfile.write(json.dumps(data).encode() if self.raw is None else self.raw)


def comment(i):
    return {"id": str(i), "user": "friend", "text": "sample", "at": i,
            "replyTo": {"id": "10", "user": "example"}, "imageCount": 0, "stickers": []}


async def check(root, port):
    sock = root / "p.sock"
    env = dict(HOME=str(root), TMPDIR=str(root), PATH=os.defpath, PYTHONDONTWRITEBYTECODE="1",
               PYTHONPATH=str(Path(__file__).resolve().parents[1] / "src"),
               WECHAT_PROVIDER_ACCOUNT="example", WECHAT_PROVIDER_DB=str(root/"test.db"),
               WECHAT_PROVIDER_MOMENTS_URL=f"http://127.0.0.1:{port}",
               WECHAT_PROVIDER_MOMENTS_TOKEN="synthetic", WECHAT_VAULT_SOCKET=str(sock))
    cmd = [sys.executable, "-m", "wechat_provider.cli"]
    daemon = subprocess.Popen([*cmd, "daemon", "--socket", str(sock)], env=env)
    try:
        for _ in range(100):
            if sock.exists():
                break
            await asyncio.sleep(.05)
        params = StdioServerParameters(command=cmd[0], args=[*cmd[1:], "proxy", "--socket", str(sock)], env=env)
        async with stdio_client(params) as streams, ClientSession(*streams) as session:
            await session.initialize()

            async def call(mode, **kwargs):
                result = await session.call_tool("wechat_moments", {"mode": mode, **kwargs})
                assert not result.isError, result.content
                return json.loads(result.content[0].text)

            Fixture.comments = [comment(11)]
            notices = await call("sync_notices")
            post_id = notices["reviewed"][0]
            await call("review")
            first = await call("cached", post_id=post_id)
            assert [c["id"] for c in first["post"]["comments"]] == ["11"]
            Fixture.comments.append(comment(12))  # no notice for this interaction
            await call("review")
            final = await call("cached", post_id=post_id)
            assert [c["id"] for c in final["post"]["comments"]] == ["11", "12"]
            assert len(Fixture.routes) == 4
            print("MCP: notice + reread = 1 reply; no-notice reread = 2 distinct replies", flush=True)
            for status in (401, 403, 404, 500):
                Fixture.status = status
                failed = await session.call_tool("wechat_moments", {"mode":"refresh", "post_id":post_id})
                assert failed.isError
                assert await call("cached", post_id=post_id) == final
            Fixture.status = 200
            for raw in (b"not-json", b"[]", b'{"id":"1","id":"100"}', b" " * 512001):
                Fixture.raw = raw
                failed = await session.call_tool("wechat_moments", {"mode":"refresh", "post_id":post_id})
                assert failed.isError
                assert await call("cached", post_id=post_id) == final
            Fixture.raw = None
            if len(sys.argv) > 1:
                expected = root / "expected.json"
                expected.write_text(json.dumps(final))
                subprocess.run([sys.argv[1], "desktop_matches_mcp_snapshot", "--ignored"],
                               env=dict(env, MOMENTS_EXPECTED_JSON=str(expected)), check=True)
    finally:
        daemon.terminate()
        daemon.wait(timeout=10)


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(dir="/private/tmp" if sys.platform == "darwin" else None) as tmp:
        with ThreadingHTTPServer(("127.0.0.1", 0), Fixture) as server:
            threading.Thread(target=server.serve_forever, daemon=True).start()
            try:
                asyncio.run(check(Path(tmp), server.server_port))
            finally:
                server.shutdown()
