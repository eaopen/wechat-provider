import json
import os
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from threading import Thread
from pathlib import Path
import tempfile
import sqlite3
import socket
from wechat_provider.local_ipc import handle, receive, send
from wechat_provider.service import Service
from wechat_provider.store import Store
from unittest.mock import patch

from wechat_provider.vault import invoke


class AgentChatTest(unittest.TestCase):
    def setUp(self):
        self.routes = {}
        self.calls = []
        test = self

        class Fixture(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                test.calls.append(self.path)
                status, body = test.routes.get(self.path, (404, {}))
                self.send_response(status)
                self.end_headers()
                self.wfile.write(json.dumps(body).encode())

        server = HTTPServer(("127.0.0.1", 0), Fixture)
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        env_patch = patch.dict(os.environ, {
            "WECHAT_PROVIDER_CHAT_ACCOUNT": "example", "WECHAT_PROVIDER_CHAT_THREAD": "group",
            "WECHAT_PROVIDER_CHAT_URL": f"http://127.0.0.1:{server.server_port}",
            "WECHAT_PROVIDER_CHAT_TOKEN": "fixture"}, clear=True)
        env_patch.start()
        self.addCleanup(env_patch.stop)
        self.msg = dict(id="m", threadId="group", accountId="example", type=1,
                        body="fixture", createdAt="2020-01-01T00:00:00Z")
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.service = Service(Store(Path(tmp.name) / "synthetic.db"), None, "example", reader=object())

    def route(self, path, body, status=200):
        self.routes["/v1/accounts/example/" + path] = status, body

    def read(self, mode, **kw):
        return invoke(self.service, "agent_wechat", mode=mode, chat_id="group", **kw)

    def test_history_and_scope(self):
        page = dict(sourceGeneration="g", asOfEventCursor="7", coverage={"partial": True},
                    nextCursor="older", items=[self.msg, dict(self.msg, id="photo", type=3),
                    dict(id="gone", deleted=True), dict(self.msg,id="empty",body="")])
        self.route("threads/group/messages?limit=50", page)
        result = self.read("get_messages")
        self.assertEqual([m["state"] for m in result["messages"]], ["text","non_text","tombstone","empty_body"])
        self.assertTrue(result["upstream_partial"])
        self.assertEqual(result["asOfEventCursor"], "7")
        self.route("threads/group/messages?limit=50&cursor=older", dict(page, nextCursor=None, items=[]))
        self.assertTrue(self.read("get_messages",cursor="older")["visible_end"])
        self.route("threads?limit=50",dict(page,items=[dict(accountId="example",id="group"),dict(id="else")]))
        self.assertEqual(len(self.read("list_chats")["chats"]),1)
        for fields in ({"accountId":"other"},{"threadId":"other"},{"id":"other"}):
            self.route("messages/m?",dict(self.msg,**fields))
            with self.assertRaises(ValueError):
                self.read("get_message",message_id="m")
        count = len(self.calls)
        self.service.account_key = "other"
        with self.assertRaises(ValueError):
            self.read("get_messages")
        self.assertEqual(len(self.calls),count)

    def test_desktop_restart_rollback_and_replay(self):
        def desktop(mode, **kwargs):
            return invoke(self.service, "desktop_agent_wechat", mode=mode, chat_id="group", **kwargs)

        path = self.service.store.path
        page = dict(sourceGeneration="g", asOfEventCursor="7", nextCursor=None, items=[self.msg])
        self.route("threads/group/messages?limit=50", page)
        self.assertEqual(desktop("get_messages")["resumeEventCursor"], "7")

        def event(cursor):
            return dict(cursor=cursor, kind="message.committed",
                        data=dict(threadId="group", messageId="new"))

        self.route("events?limit=50&after=7", dict(items=[event("8")], nextCursor="8"))
        self.route("messages/new?", dict(self.msg, id="new"))
        with sqlite3.connect(path) as db:
            db.execute("CREATE TRIGGER reject_cursor BEFORE UPDATE ON import_cursors "
                       "BEGIN SELECT RAISE(ABORT, 'injected failure'); END")
        with self.assertRaises(sqlite3.IntegrityError):
            desktop("events", after="7")
        with sqlite3.connect(path) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM messages").fetchone()[0], 1)
            self.assertEqual(json.loads(db.execute("SELECT cursor FROM import_cursors").fetchone()[0])["cursor"], "7")
            db.execute("DROP TRIGGER reject_cursor")
        self.assertEqual(desktop("events", after="7")["resumeEventCursor"], "8")
        self.service = Service(Store(path), None, "example", reader=object())
        self.route("threads/group/messages?limit=50", dict(page, asOfEventCursor="99"))
        self.assertEqual(desktop("get_messages")["resumeEventCursor"], "8")
        with self.assertRaises(ValueError):
            desktop("events", after="7")
        self.route("events?limit=50&after=8", dict(items=[event("9")], nextCursor="9"))
        self.assertEqual(desktop("events", after="8")["resumeEventCursor"], "9")
        with sqlite3.connect(path) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM messages").fetchone()[0], 2)

    def test_events(self):
        def event(cursor, thread, key):
            return dict(cursor=cursor,kind="message.committed",data=dict(threadId=thread,messageId=key))
        path = "events?limit=50&after=7"
        self.route(path,dict(items=[event("8","other","foreign"),event("9","group","m"),
                                    event("10","group","m")],nextCursor="10"))
        with self.assertRaises(ValueError):
            self.read("events",after="7")
        self.route("messages/m?",self.msg)
        first = self.read("events",after="7")
        self.assertEqual(first,self.read("events",after="7"))
        self.assertEqual((first["nextEventCursor"],len(first["messages"])),("10",1))
        self.assertTrue(first["earliest_seen"].startswith("2020"))
        self.assertFalse(any("foreign" in p for p in self.calls))
        self.route(path,dict(error=dict(code="event_cursor_expired")),410)
        gap = self.read("events",after="7")
        self.assertEqual((gap["state"],gap["after"]),("gap","7"))
        self.assertNotIn("nextEventCursor",gap)

    def test_mcp_and_local_rpc_share_result(self):
        from wechat_provider import mcp_server
        self.route("messages/m?", self.msg)
        with patch.object(mcp_server, "service", return_value=self.service):
            expected = mcp_server.wechat_agent_chat("get_message", "group", "m")
        client, server = socket.socketpair()
        with client, server:
            send(client, dict(version=1, method="vault", kwargs=dict(action="agent_wechat",
                 mode="get_message", chat_id="group", message_id="m")))
            handle(server, self.service)
            self.assertEqual(receive(client), dict(ok=True, result=expected))

    def test_no_grant_or_wrong_thread_never_contacts_upstream(self):
        with self.assertRaises(ValueError):
            self.service.get_messages("else", source="agent_wechat")
        del os.environ["WECHAT_PROVIDER_CHAT_THREAD"]
        os.environ["WECHAT_PROVIDER_MOMENTS_TOKEN"] = "fixture"
        with self.assertRaises(ValueError):
            self.service.list_chats(source="agent_wechat")
        self.assertEqual(self.calls, [])

    def test_cursor_progress_and_identity_conflict(self):
        path = "events?limit=50&after=7"
        for page in ({"items":[],"nextCursor":"9"}, {"items":[]},
                     {"items":[{"cursor":"6"}],"nextCursor":"6"},
                     {"items":[{"cursor":"8","accountId":"else"}],"nextCursor":"8"}):
            self.route(path,page)
            with self.assertRaises(ValueError):
                self.read("events",after="7")
        self.route(path,{"items":[],"nextCursor":"7"})
        self.assertEqual(self.read("events",after="7")["nextEventCursor"],"7")
        self.route("threads/group/messages?limit=50",
                   dict(items=[self.msg,dict(self.msg,body="conflict")], nextCursor=None,
                        coverage={},sourceGeneration="g",asOfEventCursor="7"))
        with self.assertRaises(ValueError):
            self.read("get_messages")

    def test_late_message_after_snapshot(self):
        self.route("threads/group/messages?limit=50",dict(items=[dict(self.msg,id="recent",
                   createdAt="2022-02-02T00:00:00Z")],nextCursor=None,
                   coverage={"partial":True},sourceGeneration="g",asOfEventCursor="500"))
        snapshot = self.read("get_messages")
        self.route("events?limit=50&after=500",dict(items=[dict(cursor="501",kind="message.committed",
                   data=dict(messageId="m",threadId="group"))],nextCursor="501"))
        self.route("messages/m?",self.msg)
        update = self.read("events",after=snapshot["asOfEventCursor"])
        self.assertLess(update["latest_seen"],snapshot["earliest_seen"])
        self.assertEqual(update["nextEventCursor"],"501")
