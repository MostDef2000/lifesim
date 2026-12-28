# PR-2B implementation plan

1. Keep the existing submission latches and wire payloads. Retain body keys on
   fenced commands; otherwise use a UUID `Idempotency-Key` header. Reserve
   legacy sequential suffixes in localStorage to preserve their format across tabs
   sharing an epoch.
2. Before dispatch, synchronously store each command's metadata under a
   world/owner/character-prefixed localStorage key. This avoids IndexedDB's
   asynchronous transaction delay without dispatching before persistence.
   Degrade visibly to memory if storage is denied or scope is not known.
   Never write submitted text, drafts, payloads, or receipts to that store.
   Tabs do not overwrite a shared journal object; the server deduplicates
   commands and keeps return checkpoints monotonic.
3. Use a single-flight recovery run on authenticated entry, foreground, online,
   or WS reconnect. Resolve uncertain keys by GET; missing receipts remain
   uncertain and are not resent. If the receipt lookup itself is unavailable,
   an explicit same-page retry may send the original key and the exact original
   payload. Nothing automatically resends. Keep the feed and clock lanes unchanged.
4. Reuse the non-modal return panel. In OFF mode, traverse at most four summary
   pages pinned to one boundary; acknowledge only after a complete render in
   the same account, character, and navigation generation. In ON mode only
   command recovery runs outside presence.
