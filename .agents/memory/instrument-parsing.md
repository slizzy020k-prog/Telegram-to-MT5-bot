---
name: Instrument-specific parsing must survive the handlers
description: Message handlers re-run price sanity separately from parse_message; test new instruments through the handlers.
---
Handlers parse with sanity off and validate afterwards, and the executor recomputes zone tiers and TP ladders.
**Why:** BTCXAU passed every parser test while live handling dropped its targets and rounded layers to 2 decimals.
**How to apply:** cover any new instrument or price format through the real handlers and watcher with the stateful fake broker in the tests folder.
