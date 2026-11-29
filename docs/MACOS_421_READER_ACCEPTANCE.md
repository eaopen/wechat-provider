# macOS WeChat 4.2.1 (270604) read acceptance

On 2026-11-29 the local account matched the configured source binding. The
structured Provider returned a conversation and one message with a stable ID.
The installed Vault history view displayed a 50-message page. Its final message
matched a one-message Provider query for the same conversation.

Six of seven required databases verified with existing credentials. The missing
database was message/message_2.db. Contacts, sessions and two message shards
were readable. The bounded query reports partial shard coverage. Messages
stored exclusively in the missing shard are outside this result.
