"""Selected synthetic pages and local snapshots; no upstream or IPC access."""
import os
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from wechat_provider.moments import read
from wechat_provider.store import Store


class MomentsTest(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        tmp = stack.enter_context(tempfile.TemporaryDirectory())
        self.env = stack.enter_context(patch.dict(os.environ, {
            "WECHAT_PROVIDER_ACCOUNT": "example",
            "WECHAT_PROVIDER_MOMENTS_TOKEN": "synthetic",
            "WECHAT_PROVIDER_MOMENTS_URL": "http://127.0.0.1:1",
        }, clear=True))
        self.service = SimpleNamespace(account_key="example", store=Store(Path(tmp) / "test.db"))
        self.get = stack.enter_context(patch("wechat_provider.moments.Reader.get"))
        self.post = {"id": "1", "author": "fixture", "text": "sample", "createdAt": 1, "comments": [], "likes": []}
        self.get.return_value = self.post

    def call(self, mode, **kwargs):
        return read(self.service, mode, **kwargs)

    def test_missing_config_and_cross_account(self):
        snapshot = self.call("refresh", post_id="1")
        self.get.reset_mock()
        del self.env["WECHAT_PROVIDER_MOMENTS_TOKEN"]
        with self.assertRaises(ValueError):
            self.call("refresh", post_id="1")
        self.assertEqual(self.call("cached", post_id="1"), snapshot)
        self.service.account_key = "other"
        with self.assertRaises(ValueError):
            self.call("cached", post_id="1")
        self.env["WECHAT_PROVIDER_ACCOUNT"] = "other"
        self.assertIsNone(self.call("cached", post_id="1")["post"])
        self.get.assert_not_called()

    def test_conflict_and_invalid_response_keep_previous_observation(self):
        comment = {"id": "2", "user": "example", "text": "sample"}
        self.post["comments"] = [comment, comment]
        previous = self.call("refresh", post_id="1")
        self.assertEqual(previous["post"]["comments"], [comment])
        changed = dict(comment, text="changed")
        for patch_fields in ({"comments": [comment, changed]}, {"comments": [changed]},
                             {"author": "other"}, {"id": "2"}, {"likes": None},
                             {"text": "x" * 65537}, {"createdAt": False}):
            self.get.return_value = dict(self.post, **patch_fields)
            with self.assertRaises(ValueError):
                self.call("refresh", post_id="1")
            self.assertEqual(self.call("cached", post_id="1"), previous)
        self.get.return_value = dict(self.post, comments=[])
        latest = self.call("refresh", post_id="1")
        self.assertEqual(latest["coverage"], "last_visible_snapshot")
        self.assertEqual(latest["post"]["comments"], [])

    def test_old_response_cannot_overwrite_new_snapshot(self):
        with patch("wechat_provider.moments.time.time_ns", side_effect=[20, 10]):
            expected = self.call("refresh", post_id="1")
            self.post["comments"] = [{"id": "2", "user": "example", "text": "sample"}]
            self.assertEqual(self.call("refresh", post_id="1"), expected)

    def test_page_bounds_before_any_followup(self):
        notice = {"id": "1", "momentId": "1", "kind": "reply"}
        for page in ({"items": [notice] * 6, "next": None}, {"items": [notice]},
                     {"items": [notice], "next": "2"}, {"items": [notice], "next": "../1"},
                     {"items": [notice, dict(notice, momentId="3")], "next": None}):
            self.get.return_value = page
            self.get.reset_mock()
            with self.assertRaises(ValueError):
                self.call("sync_notices", before="2")
            self.get.assert_called_once()

    def test_partial_sync_retries_same_page(self):
        page = {"items": [{"id": i, "momentId": i, "kind": "reply"} for i in ("1", "2")], "next": "2"}
        second = dict(self.post, id="2")
        self.get.side_effect = [page, self.post, ValueError("moments_upstream_403")]
        with self.assertRaises(ValueError):
            self.call("sync_notices")
        self.assertIsNotNone(self.call("cached", post_id="1")["post"])
        self.assertIsNone(self.call("cached", post_id="2")["post"])
        self.get.side_effect = [page, self.post, second]
        result = self.call("sync_notices")
        self.assertEqual((result["reviewed"], result["next"]), (["1", "2"], "2"))
