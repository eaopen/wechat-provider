"""Selected v4.2.0 chat reads and transactional desktop resume."""
from datetime import datetime, timezone
import hashlib
import json
import os
import re
from urllib.parse import quote

from .moments import Reader


def check(condition):
    if not condition:
        raise ValueError("invalid_chat_scope_or_response")


def stable(value):
    check(isinstance(value, str) and 0 < len(value) <= 512 and value not in {".", ".."}
          and all(c.isprintable() for c in value))
    return value


def decimal(value):
    check(isinstance(value, str) and re.fullmatch(r"[0-9]{1,20}", value) and int(value) < 2**64)
    return value


def message(row, account, thread, expected=None):
    check(isinstance(row, dict))
    key = stable(row.get("id"))
    check(expected is None or key == expected)
    if row.get("deleted") is True:
        # Only the thread-scoped list establishes scope for an unqualified tombstone.
        check(expected is None or (row.get("threadId") == thread and row.get("accountId") == account))
        check(row.get("threadId", thread) == thread and row.get("accountId", account) == account)
        return dict(chat_id=thread, message_id=key, state="tombstone")
    check(row.get("accountId") == account and row.get("threadId") == thread)
    kind, body = row.get("type"), row.get("body")
    state = "unknown"
    if type(kind) is int:
        state = "non_text" if kind != 1 else "empty_body" if body in (None, "") else "text"
    check(state != "text" or isinstance(body, str))
    stamp = row.get("createdAt")
    if stamp is not None:
        check(isinstance(stamp, str))
        dt = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
        check(dt.tzinfo is not None)
        stamp = dt.astimezone(timezone.utc).isoformat(timespec="microseconds")
    return dict(chat_id=thread, message_id=key, state=state, sent_at=stamp,
                text=body if state == "text" else None)


def read(service, mode, chat_id=None, message_id=None, cursor=None, after=None, limit=50):
    account = stable(service.account_key)
    thread = stable(os.environ.get("WECHAT_PROVIDER_CHAT_THREAD"))
    check(account == os.environ.get("WECHAT_PROVIDER_CHAT_ACCOUNT"))
    check(mode in {"list_chats", "get_messages", "get_message", "events"})
    check(chat_id == thread or (mode == "list_chats" and chat_id is None))
    check(type(limit) is int and 1 <= limit <= 50)
    check((message_id is not None) == (mode == "get_message"))
    check((after is not None) == (mode == "events"))
    params = {"limit": limit}
    if cursor is not None:
        check(mode in {"list_chats", "get_messages"} and isinstance(cursor, str) and 0 < len(cursor) <= 4096)
        params["cursor"] = cursor
    reader = Reader(account, "CHAT")
    result = dict(source="agent_wechat", account=account, chat_id=thread, coverage="partial")
    messages = {}
    payload_bytes = 0

    def add(row, expected=None):
        nonlocal payload_bytes
        item = message(row, account, thread, expected)
        key = item["message_id"]
        check(key not in messages or messages[key] == item)
        if key not in messages:
            payload_bytes += len(json.dumps(item, ensure_ascii=False).encode())
            check(payload_bytes <= 512000)
            messages[key] = item

    def lookup(key):
        add(reader.get("messages/" + quote(stable(key), safe=""), {}), key)

    if mode == "get_message":
        lookup(message_id)
    elif mode == "events":
        params["after"] = decimal(after)
        try:
            page = reader.get("events", params)
        except ValueError as exc:
            if str(exc) == "event_cursor_expired":
                return dict(result, state="gap", error="event_cursor_expired", after=after, messages=[])
            raise
        last = after
        unknown = 0
        items = page.get("items")
        check(isinstance(items, list) and len(items) <= limit)
        for event in items:
            check(isinstance(event, dict) and event.get("accountId", account) == account)
            current = decimal(event.get("cursor"))
            check(int(current) > int(last))
            last = current
            data = event.get("data")
            if not isinstance(data, dict) or not data.get("threadId"):
                unknown += 1
                continue
            check(data.get("accountId", account) == account)
            if data["threadId"] != thread:
                continue
            if event.get("kind") in {"message.committed", "message.updated"}:
                key = stable(data.get("messageId"))
                if key not in messages:
                    lookup(key)
            else:
                unknown += 1
        check("nextCursor" in page and (page["nextCursor"] == last or (not items and page["nextCursor"] is None)))
        result.update(after=after, nextEventCursor=last, unknown_events=unknown)
    else:
        listing = mode == "list_chats"
        path = "threads" if listing else "threads/" + quote(thread, safe="") + "/messages"
        page = reader.get(path, params)
        items = page.get("items")
        check(isinstance(items, list) and len(items) <= limit and all(isinstance(i, dict) for i in items))
        nxt = page["nextCursor"]
        check(nxt is None or (isinstance(nxt, str) and 0 < len(nxt) <= 4096 and nxt != cursor))
        anchor = page["asOfEventCursor"]
        partial = page.get("coverage")
        partial = partial.get("partial") if isinstance(partial, dict) else None
        result.update(next_cursor=nxt, has_more=nxt is not None, visible_end=nxt is None,
                      upstream_partial=partial if type(partial) is bool else None,
                      sourceGeneration=stable(page["sourceGeneration"]),
                      asOfEventCursor=None if anchor is None else decimal(anchor))
        if listing:
            chats = []
            for row in items:
                if stable(row.get("id")) == thread:
                    check(row.get("accountId", account if row.get("deleted") is True else None) == account)
                    chats.append(dict(chat_id=thread, title=thread, state="tombstone" if row.get("deleted") is True else "visible"))
            return dict(result, chats=chats)
        for row in items:
            add(row)
    times = [m["sent_at"] for m in messages.values() if m.get("sent_at")]
    return dict(result, messages=list(messages.values()), earliest_seen=min(times, default=None),
                latest_seen=max(times, default=None), state="visible" if messages else "empty")


def desktop_read(service, mode, chat_id=None, **kwargs):
    """Commit one selected chat page and its event position in the same transaction."""
    page = read(service, mode, chat_id=chat_id, **kwargs)
    if mode not in {"events", "get_messages"} or kwargs.get("cursor") is not None:
        return page

    account = page["account"]
    identity = hashlib.sha256(chat_id.encode()).hexdigest()
    stream = "agent_wechat:" + identity
    previous = service.store.get_import_cursor(account, stream)
    if mode == "get_messages":
        generation = page["sourceGeneration"]
        if previous:
            check(previous["generation"] == generation)
            return dict(page, resumeEventCursor=previous["cursor"])
        cursor = page["asOfEventCursor"]
        if cursor is None:
            return dict(page, resumeEventCursor=None)
    else:
        check(previous is not None and previous["cursor"] == page["after"])
        if page["state"] == "gap":
            return page
        generation = previous["generation"]
        cursor = page["nextEventCursor"]

    checkpoint = dict(chat_id=stream, generation=generation, cursor=cursor)
    rows = [dict(chat_id=stream, source_id=item["message_id"], text=item["text"],
                 sent_at=datetime.fromisoformat(item["sent_at"]).isoformat() if item["sent_at"] else None,
                 source="agent_wechat") for item in page["messages"] if item["state"] == "text"]
    conversation = dict(chat_id=stream, title=chat_id, source_namespace="agent_wechat",
                        source_identity=account, conversation_id=chat_id, owner_id=account)
    service.store.import_messages(account, rows, [conversation], checkpoint, previous)
    return dict(page, resumeEventCursor=cursor)
