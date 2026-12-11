"""Selected v4.2.0 chat reads and transactional desktop resume."""

import hashlib
import json
import os
import re
from datetime import datetime, timezone
from urllib.parse import quote

from .moments import Reader


def check(condition):
    if not condition:
        raise ValueError("invalid_chat_scope_or_response")


def stable(value):
    check(
        isinstance(value, str)
        and 0 < len(value) <= 512
        and value not in {".", ".."}
        and all(c.isprintable() for c in value)
    )
    return value


def decimal(value):
    check(isinstance(value, str) and re.fullmatch(r"[0-9]{1,20}", value) and int(value) < 2**64)
    return value


def message(row, account, thread, instance, expected=None):
    check(isinstance(row, dict))
    key = stable(row.get("id"))
    check(expected is None or key == expected)
    raw_sender = row.get("senderId")
    sender_id = (
        None
        if raw_sender is None
        else "agent_wechat:"
        + "/".join(quote(stable(part), safe="") for part in (instance, account, raw_sender))
    )
    evidence = {
        "source": "agent_wechat",
        "source_instance": instance,
        "account": account,
        "sender_id": sender_id,
        "sender": raw_sender,
        "version": row.get("version"),
        "recall": row.get("recall"),
    }
    if row.get("deleted") is True:
        # Only the thread-scoped list establishes scope for an unqualified tombstone.
        check(
            expected is None or (row.get("threadId") == thread and row.get("accountId") == account)
        )
        check(row.get("threadId", thread) == thread and row.get("accountId", account) == account)
        return dict(chat_id=thread, message_id=key, state="tombstone", **evidence)
    check(row.get("accountId") == account and row.get("threadId") == thread)
    kind, body = row.get("type"), row.get("body")
    state = "unknown"
    if type(kind) is int:
        state = "non_text" if kind != 1 else "empty_body" if body in (None, "") else "text"
    check(state != "text" or isinstance(body, str))
    if evidence["recall"] is not None:
        state = "recalled"
    stamp = row.get("createdAt")
    if stamp is not None:
        check(isinstance(stamp, str))
        dt = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
        check(dt.tzinfo is not None)
        stamp = dt.astimezone(timezone.utc).isoformat(timespec="microseconds")
    return dict(
        chat_id=thread,
        message_id=key,
        state=state,
        sent_at=stamp,
        text=body if state == "text" else None,
        **evidence,
    )


def read(service, mode, chat_id=None, message_id=None, cursor=None, after=None, limit=50):
    instance = stable(os.environ.get("WECHAT_PROVIDER_CHAT_INSTANCE"))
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
        check(
            mode in {"list_chats", "get_messages"}
            and isinstance(cursor, str)
            and 0 < len(cursor) <= 4096
        )
        params["cursor"] = cursor
    reader = Reader(account, "CHAT")
    result = {
        "source": "agent_wechat",
        "source_instance": instance,
        "account": account,
        "chat_id": thread,
        "coverage": "partial",
    }
    messages = {}
    payload_bytes = 0

    def add(row, expected=None):
        nonlocal payload_bytes
        item = message(row, account, thread, instance, expected)
        key = item["message_id"]
        if key in messages and messages[key] != item:
            raise ValueError("message_identity_conflict")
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
                return dict(
                    result, state="gap", error="event_cursor_expired", after=after, messages=[]
                )
            raise
        last = after
        unknown = 0
        changed = False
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
                changed |= event["kind"] == "message.updated"
                key = stable(data.get("messageId"))
                if key not in messages:
                    lookup(key)
            else:
                unknown += 1
        check(
            "nextCursor" in page
            and (page["nextCursor"] == last or (not items and page["nextCursor"] is None))
        )
        result.update(after=after, nextEventCursor=last, unknown_events=unknown, changed=changed)
    else:
        listing = mode == "list_chats"
        path = "threads" if listing else "threads/" + quote(thread, safe="") + "/messages"
        page = reader.get(path, params)
        items = page.get("items")
        check(
            isinstance(items, list)
            and len(items) <= limit
            and all(isinstance(i, dict) for i in items)
        )
        nxt = page["nextCursor"]
        check(nxt is None or (isinstance(nxt, str) and 0 < len(nxt) <= 4096 and nxt != cursor))
        anchor = page["asOfEventCursor"]
        partial = page.get("coverage")
        partial = partial.get("partial") if isinstance(partial, dict) else None
        result.update(
            next_cursor=nxt,
            has_more=nxt is not None,
            visible_end=nxt is None,
            upstream_partial=partial if type(partial) is bool else None,
            sourceGeneration=stable(page["sourceGeneration"]),
            asOfEventCursor=None if anchor is None else decimal(anchor),
        )
        if listing:
            chats = []
            for row in items:
                if stable(row.get("id")) == thread:
                    check(
                        row.get("accountId", account if row.get("deleted") is True else None)
                        == account
                    )
                    chats.append(
                        {
                            "chat_id": thread,
                            "title": row.get("displayName") or thread,
                            "state": "tombstone" if row.get("deleted") is True else "visible",
                        }
                    )
            return dict(result, chats=chats)
        for row in items:
            add(row)
    times = [m["sent_at"] for m in messages.values() if m.get("sent_at")]
    return dict(
        result,
        messages=list(messages.values()),
        earliest_seen=min(times, default=None),
        latest_seen=max(times, default=None),
        state="visible" if messages else "empty",
    )


def desktop_read(service, mode, chat_id=None, retain=False, **kwargs):
    """Commit one selected chat page and its event position in the same transaction."""
    account = stable(service.account_key)
    thread = stable(os.environ.get("WECHAT_PROVIDER_CHAT_THREAD"))
    instance = stable(os.environ.get("WECHAT_PROVIDER_CHAT_INSTANCE"))
    check(account == os.environ.get("WECHAT_PROVIDER_CHAT_ACCOUNT"))
    check(chat_id == thread or (chat_id is None and mode == "list_chats"))
    binding = [account, instance, thread]
    try:
        grant = json.loads(os.environ.get("WECHAT_PROVIDER_CHAT_RETAIN", "null"))
    except ValueError:
        grant = None
    configured = grant == binding
    enabled = retain is True and configured
    if mode != "events" and (
        not enabled or mode != "get_messages" or kwargs.get("cursor") is not None
    ):
        return dict(
            read(service, mode, chat_id=chat_id, **kwargs),
            retention_enabled=enabled,
            retention_configured=configured,
        )

    stream = "agent_wechat:" + hashlib.sha256(thread.encode()).hexdigest()
    previous = service.store.get_import_cursor(account, stream) if enabled else None
    saved = previous["cursor"] if previous else None
    page = {
        "source": "agent_wechat",
        "source_instance": instance,
        "account": account,
        "chat_id": thread,
        "coverage": "partial",
        "messages": [],
        "retention_enabled": enabled,
        "retention_configured": configured,
    }

    def blocked(reason):
        result = dict(page, state="blocked", error=reason, resumeEventCursor=saved)
        result.pop("nextEventCursor", None)
        return result

    if not enabled:
        return blocked("retention_disabled")
    endpoint = os.environ.get("WECHAT_PROVIDER_CHAT_URL", "").rstrip("/")
    if previous and (previous.get("binding") != binding or previous.get("endpoint") != endpoint):
        return blocked("source_replaced_or_unverified")
    if previous and previous.get("blocked"):
        return blocked(previous["blocked"])
    if mode == "events":
        check(previous is not None and saved == kwargs.get("after"))

    def freeze(reason):
        if previous:
            service.store.import_messages(account, [], [], dict(previous, blocked=reason), previous)
        return blocked(reason)

    try:
        page.update(read(service, mode, chat_id=chat_id, **kwargs))
    except ValueError as exc:
        if str(exc) == "message_identity_conflict":
            return freeze(str(exc))
        raise
    if (
        page.get("changed")
        or page.get("unknown_events")
        or any(item["state"] in {"recalled", "tombstone"} for item in page["messages"])
    ):
        return freeze("message_changed_or_unverified")
    if mode == "get_messages":
        generation = page["sourceGeneration"]
        anchor = page["asOfEventCursor"]
        if previous and (anchor is None or int(anchor) < int(saved)):
            return freeze("source_cursor_reset_or_unverified")
        cursor = saved if previous else anchor
        if cursor is None:
            return dict(page, resumeEventCursor=None)
    else:
        if page["state"] == "gap":
            return dict(page, resumeEventCursor=saved)
        generation = previous["generation"]
        cursor = page["nextEventCursor"]

    checkpoint = {
        "chat_id": stream,
        "binding": binding,
        "endpoint": endpoint,
        "generation": generation,
        "cursor": cursor,
    }
    rows = [
        {
            "chat_id": stream,
            "source_id": item["message_id"],
            "sender": item["sender_id"],
            "text": item["text"],
            "sent_at": datetime.fromisoformat(item["sent_at"]).isoformat()
            if item["sent_at"]
            else None,
            "source": "agent_wechat",
        }
        for item in page["messages"]
        if item["state"] == "text"
    ]
    conversation = {
        "chat_id": stream,
        "title": chat_id,
        "source_namespace": "agent_wechat",
        "source_identity": instance,
        "conversation_id": chat_id,
        "owner_id": account,
    }
    try:
        service.store.import_messages(account, rows, [conversation], checkpoint, previous)
    except ValueError as exc:
        if str(exc).startswith("message identity conflict;"):
            return freeze("message_identity_conflict")
        raise
    return dict(page, resumeEventCursor=cursor)
