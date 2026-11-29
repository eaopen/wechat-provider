# macOS WeChat 4.2.1 (270604) read acceptance

On 2026-11-29 the local account matched the configured source binding. The
structured Provider returned a conversation and one message with a stable ID.
The installed Vault history view displayed a 50-message page. Its final message
matched a one-message Provider query for the same conversation.

Six of seven required databases verified with existing credentials. The missing
database was message/message_2.db. Contacts, sessions and two message shards
were readable. The bounded query reports partial shard coverage. Messages
stored exclusively in the missing shard are outside this result.

## P03 bounded paging and replay

One readable conversation on the bound live source was selected on 2026-11-29.
The Provider served three pages of three messages. A first client committed the
first page and its cursor in one transaction using Store.import_messages, then
exited. A new client opened the same temporary store, loaded the checkpoint
and fetched pages two and three. The nine stable message IDs were distinct and
matched the ordered IDs from a single nine-message control read after aligning
the newest-first pages with their oldest-first display order.

The three pages were read again from the initial position. All IDs and
continuation cursors matched. Under the text indexing rule, eight rows counted
as duplicates, one row was excluded by the non-text/truncation filter, and zero
rows were inserted. The saved checkpoint stayed at page three. The test used a
private temporary index that was removed after verification. This checks client
restart with the Provider still running and covers the authorized shards only.

## Current activity and a single-conversation inbox

A selected technical group had a session timestamp eight days later than the
latest message visible to the verified shards. A first-page messages.list
request returned session_head_newer as well as partial_message_shards. A
private pilot stored a checkpoint, scanned 12 historical messages locally,
and produced five review candidates. All five stable references resolved.
A second invocation inserted zero candidates. This measures replay and
source resolution; it does not establish precision or complete new-message
coverage.

A public article was forwarded from native mobile WeChat to the account's
File Transfer Assistant. The receiver displayed the article card and publisher;
the already authorized Mac session record changed and matched the article title.
A second delivery used the public URL copied from the article menu. The Mac
session summary matched the complete URL, and replaying the card URL and link
through a local URL-unique trial table created one article in total. The full
message reader still reported partial coverage at that time.
