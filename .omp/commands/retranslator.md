---
description: Run the ReTranslator Manager workflow for a novel translation book.
---

# /retranslator

Dispatch this slash command to the `retranslator` skill (`skill://retranslator`) and follow `.omp/skills/retranslator/SKILL.md` before acting.

Keep the caller's current working directory unchanged. Never `cd` into the skill directory or any other directory; resolve relative book paths against the caller's working directory.

Arguments: $ARGUMENTS

Route the arguments as follows:

- `status <book.txt>`: run the dual liveness check and read-only status report for the book. Never write `book.db`.
- `pause <book.txt>`: request a clean pause through the ReTranslator pause protocol.
- `export <book.txt>`: export the readable translation and glossary through the read-only export path.
- `<book.txt> [options]`: initialize a new book or resume an existing book through the full ReTranslator Manager workflow, including the dual liveness check, preparation/sample approval, and persistent launch handshake.
- Empty or unclear arguments: ask one concise question to identify the book path; never guess.
