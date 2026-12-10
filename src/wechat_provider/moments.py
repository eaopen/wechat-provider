"""Read a bound account's visible Moments through agent-wechat v4.2.0."""
import http.client
import json
import os
import re
import time
from urllib.parse import quote, urlencode, urlsplit


def identifier(value):
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]{1,20}", value):
        raise ValueError("invalid_moment_id")
    return value


def require(condition):
    if not condition:
        raise ValueError("invalid_moments_response")


def string(value, limit, empty=False):
    require(isinstance(value, str) and (empty or value) and len(value) <= limit)
    value.encode("utf-8")
    return value


def records(value, limit):
    require(isinstance(value, list) and len(value) <= limit)
    require(all(isinstance(row, dict) for row in value))
    return value


def unique(rows, key):
    indexed = {}
    for row in rows:
        identity = key(row)
        if identity in indexed and indexed[identity] != row:
            raise ValueError("moment_identity_conflict")
        indexed[identity] = row
    return list(indexed.values())


def interactions(post):
    comments = records(post.get("comments"), 1000)
    likes = records(post.get("likes"), 1000)
    for row in comments + likes:
        string(row.get("user"), 256)
        if row.get("name") is not None:
            string(row["name"], 256, empty=True)
    for row in comments:
        string(row.get("text"), 16384, empty=True)
    return unique(comments, lambda c: identifier(c.get("id"))), unique(likes, lambda c: c["user"])


def page_items(page, limit, before):
    require("next" in page)
    cursor = page["next"]
    if cursor is not None:
        require(identifier(cursor) != before and page.get("items"))
    return unique(records(page.get("items"), limit), lambda row: identifier(row.get("id")))


def json_object(pairs):
    obj = {}
    for key, value in pairs:
        require(key not in obj)
        obj[key] = value
    return obj


class Reader:
    def __init__(self, account, namespace="MOMENTS"):
        self.namespace = namespace
        try:
            url = urlsplit(os.environ.get(f"WECHAT_PROVIDER_{namespace}_URL", ""))
            self.host, self.port = url.hostname, url.port
        except ValueError:
            raise ValueError(self.namespace.lower() + "_endpoint_unconfigured") from None
        if (url.scheme != "http" or url.hostname not in {"127.0.0.1", "::1"}
                or url.username is not None or url.password is not None or url.path not in {"", "/"} or url.query or url.fragment):
            raise ValueError(self.namespace.lower() + "_endpoint_unconfigured")
        self.token = os.environ.get(f"WECHAT_PROVIDER_{namespace}_TOKEN")
        if not self.token or not re.fullmatch(r"[!-~]{1,4096}", self.token):
            raise ValueError(self.namespace.lower() + "_token_unconfigured")
        self.prefix = "/v1/accounts/" + quote(account, safe="") + "/"

    def get(self, route, params):
        conn = http.client.HTTPConnection(self.host, self.port, timeout=5)
        try:
            conn.request("GET", self.prefix + route + "?" + urlencode(params),
                         headers={"Authorization": "Bearer " + self.token, "Accept": "application/json"})
            resp = conn.getresponse()
            if resp.status != 200:
                if self.namespace == "CHAT":
                    raw = resp.read(8193)
                    if len(raw) <= 8192:
                        try:
                            code = json.loads(raw)["error"]["code"]
                        except (ValueError, KeyError, TypeError):
                            code = None
                        if code == "event_cursor_expired":
                            raise ValueError("event_cursor_expired")
                raise ValueError(self.namespace.lower() + "_upstream_" + str(resp.status))
            length = resp.getheader("Content-Length")
            if length is not None:
                require(re.fullmatch(r"[0-9]{1,6}", length) and int(length) <= 512000)
            raw = resp.read(512001)
            require(length is None or len(raw) == int(length))
            if len(raw) > 512000:
                raise ValueError(self.namespace.lower() + "_page_too_large")
            data = json.loads(raw, object_pairs_hook=json_object)
            require(isinstance(data, dict))
            return data
        except (OSError, http.client.HTTPException, UnicodeError, json.JSONDecodeError, RecursionError):
            raise ValueError(self.namespace.lower() + "_upstream_invalid_or_unavailable") from None
        finally:
            conn.close()


def read(service, action_mode, post_id=None, before=None):
    action = action_mode
    account = service.account_key
    if (not isinstance(account, str) or not re.fullmatch(r"[A-Za-z0-9_@.-]{1,128}", account)
            or account in {".", ".."} or account != os.environ.get("WECHAT_PROVIDER_ACCOUNT")):
        raise ValueError("invalid_account")
    if action not in {"refresh", "cached"} and post_id not in (None, ""):
        identifier(post_id)  # Older desktop clients also send the selected ID on list calls.
    if action == "feed":
        params = {"limit": 10}
        if before is not None:
            params["before"] = identifier(before)
        page = Reader(account).get("moments", params)
        items = []
        for post in page_items(page, 10, before):
            comments, likes = interactions(post)
            items.append({"post_id": post["id"], "kind": string(post.get("kind"), 64),
                          "author": string(post.get("authorName") or post.get("author"), 256),
                          "comments": len(comments), "likes": len(likes)})
        return {"account": account, "items": items, "next": page["next"]}
    if action in {"notices", "sync_notices"}:
        params = {"limit": 5 if action == "sync_notices" else 20}
        if before is not None:
            params["before"] = identifier(before)
        page = Reader(account).get("moment-notices", params)
        notices = [{"id": n["id"], "post_id": identifier(n.get("momentId")),
                    "kind": string(n.get("kind"), 64)}
                   for n in page_items(page, params["limit"], before)]
        if action == "sync_notices":
            ids = dict.fromkeys(n["post_id"] for n in notices)
            for target in ids:
                read(service, "refresh", target)
            return {"account": account, "reviewed": list(ids), "next": page["next"]}
        return {"account": account, "items": notices, "next": page["next"]}
    if action == "review":
        Reader(account)  # Validate configuration even for an empty review page.
        # Keyset pagination is stable while snapshots are refreshed in place.
        with service.store._connect() as db:
            rows = db.execute("""SELECT post_id FROM moments_cache
                WHERE account=? AND post_id>? ORDER BY post_id LIMIT 6""",
                              (account, identifier(before) if before is not None else "")).fetchall()
        ids = [row["post_id"] for row in rows[:5]]
        for item in ids:
            read(service, "refresh", item)
        return {"account": account, "reviewed": ids, "next": ids[-1] if len(rows) > 5 else None}
    if action not in {"refresh", "cached"} or before is not None:
        raise ValueError("invalid_moments_action")
    key = (account, identifier(post_id))
    if action == "refresh":
        started = time.time_ns()
        post = Reader(account).get("moments/" + post_id, {"refresh": "true"})
        if post.get("id") != post_id:
            raise ValueError("moment_identity_mismatch")
        comments, likes = interactions(post)
        created = post.get("createdAt")
        require(type(created) is int and 0 <= created < 2**63)
        visible = {"id": post_id, "author": string(post.get("author"), 256),
                   "text": string(post.get("text"), 65536, empty=True),
                   "createdAt": created, "comments": comments, "likes": likes}
        body = json.dumps(visible, allow_nan=False)
        require(len(body) <= 500000)
    with service.store._connect() as db:
        if action == "refresh":
            db.execute("BEGIN IMMEDIATE")
            previous = db.execute("SELECT body,observed FROM moments_cache WHERE account=? AND post_id=?", key).fetchone()
            if previous and started > previous["observed"]:
                old = json.loads(previous["body"])
                if any(old[k] != visible[k] for k in ("author", "text", "createdAt")):
                    raise ValueError("moment_identity_conflict")
                unique(old["comments"] + comments, lambda c: c["id"])
                unique(old["likes"] + likes, lambda like: like["user"])
            db.execute("""INSERT INTO moments_cache VALUES(?,?,?,?)
                ON CONFLICT(account,post_id) DO UPDATE SET observed=excluded.observed,body=excluded.body
                WHERE excluded.observed > moments_cache.observed""",
                       (*key, started, body))
        row = db.execute("SELECT body,observed FROM moments_cache WHERE account=? AND post_id=?", key).fetchone()
    return {"account": account, "post": json.loads(row["body"]) if row else None,
            "observed_ns": str(row["observed"]) if row else None, "coverage": "last_visible_snapshot",
            "source": "agent_wechat", "snapshot_version": 1}
