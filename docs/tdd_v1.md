# ReTranslator — Technical Design Document (TDD)

**Status:** Design agreed through Q69. Calibration and implementation remain unverified.  
**Target Environment:** `omp` (`oh-my-pi`) on Windows (`win32 x64`), Python 3.12+ with `uv` and standard-library `sqlite3`  
**Project Root:** `C:\projects\_llm\ReTranslator`  
**Reference Runtime Source (Read-Only):** `C:\projects\_llm\oh-my-pi`  
**Methodology:** `skill-creator` + `grill-with-docs` (`grilling` + `domain-modeling`, closing with `grilling/spec-review.md` and ADR/glossary gates)

---

## 1. Scope and evidence

The design covers preparation, translation, optional proofreading and recovery. The runtime findings in §9 come from source inspection. The fixture below is available for the experiments in §12. The skill and runner have yet to be implemented.

### 1.1 Verified workspace assets
| Artifact | Details |
| :--- | :--- |
| Original test novel | `tmp/б╢╖┼┐к─╟╕Ў┼о╬╫б╖ги╨г╢╘░ц╚л▒╛гй╫ў╒▀г║╢■─┐.txt` (6.8 MB, GB18030/GBK-compatible; untouched) |
| Novel metadata & structure | Title: `放开那个女巫` (*Release That Witch*), Author: `二目`; 1,498 chapters matching `(?m)^第([0-9]+)章[^\r\n]*` (`第0001章 从今天开始做王子` … `第1498章 崭新的道路`); top website ad banner + `内容简介：` synopsis; `\r\n\u3000\u3000` paragraph format |
| Extracted UTF-8 fixture | `tmp/chapters-0001-0003.txt` — Chapters 1–3 verbatim UTF-8 (`7,855` chars: Ch1 `2,930`, Ch2 `2,562`, Ch3 `2,363`); key terms verified (`罗兰`: 35, `罗兰·温布顿`: 1, `温布顿`: 4, `安娜`, `程岩`, `边陲镇`, `灰堡`, `殿下`) |

---

## 2. Problem Statement, Goals & Non-Goals

### 2.1 Core Goal
Build a reusable `omp` skill and `/retranslator` slash command backed by local Python scripts to translate long-form fantasy novels (thousands of chapters) unattended via the user's configured `omp` providers/subscriptions, while preserving literary prose quality, characterization, terminology consistency, and narrative continuity across stateless LLM calls.

### 2.2 Explicit Goals
- **Primary optimization:** Chinese → Russian literary fantasy translation; also supports English → Russian and arbitrary language pairs via auto-detected source language and `--to` override (default `ru`).
- **Unattended, resumable execution.** Process chapters sequentially. Resume unfinished work without repeating committed translations or completed proofreading.
- **Strict `omp`-only inference:** Local Python scripts handle deterministic splitting, budgeting, matching, validation, and SQLite state; Python **never** calls an LLM API directly—every inference call runs through `omp`.
- **Natural literary prose:** Preserve meaning, character voice, humor, atmosphere, and all details; forbid summarization, invented facts, silent omissions, or unnecessary censorship.
- **Incremental reading:** Maintain an up-to-date readable UTF-8 TXT book as chapters complete.
- **Continuation support:** Accept pre-existing translated chapters or glossaries when starting a book (e.g., continuing abandoned fan translations).

### 2.3 Explicit Non-Goals (Current Scope)
- **No EPUB generation** (kept out of scope / independent).
- **No `omp` TypeScript extension initially** (pure skill + file slash command + Python runner; can migrate orchestration later while reusing prompts/helpers).
- **No parallel chapter translation initially** (sequential only to preserve glossary/memory continuity).
- **No manual paragraph repair UX** (user does not necessarily read the source language; repair is automated only, with human overrides handled via glossary/style or future tooling if ever needed).
- **No `FTS5` or `sqlite-vec` initially** (deferred unless empirical long-novel testing proves a gap).
- **No silent fallback to paid API keys or alternate models** on rate limit or error.

---

## 3. High-Level Architecture

### 3.1 Chosen Architecture: Two-Tier Skill + Persistent Python Runner
Rejected alternatives:
1. *Pure `SKILL.md`*: Unreliable deterministic file splitting, token budgeting, and bookkeeping across 1,500 chapters.
2. *Interactive Main LLM spawning 1,500 subagents*: Context bloats over long runs; harder deterministic restart and process management.
3. *Full `omp` TypeScript extension*: Higher coupling and upfront complexity without clear benefit given `omp -p --mode json` and persistent `omp` services already exist.

```mermaid
flowchart TD
    U["/retranslator book.txt [options]"] --> M["Manager checks workspace and live runner"]
    M -->|New book| P["Prepare source and import any seed"]
    M -->|Running| S["Report progress"]
    M -->|Resume| R["Runner selects next unfinished stage"]
    P --> R
    R -->|Untranslated pack| T["Translate and check coverage"]
    T -->|Invalid| E["Retry, split or halt under §9.3"]
    T -->|Valid| C["Extract memory, repair flagged passages, commit pack"]
    C -->|More parts| R
    C -->|Chapter translated| D{"Proofreading due?"}
    R -->|Translated, review pending| V["Proofread and checkpoint each remaining pack"]
    D -->|Yes| V
    D -->|No| A["Publish finished chapter"]
    V --> A
    A -->|Sample needs approval| W["Present bundle and wait"]
    W -->|Approved| R
    A -->|More work| R
    A -->|Range complete| S
```

### 3.2 Division of Responsibility
| Layer | Responsibilities |
| :--- | :--- |
| **Manager LLM** (interactive `/retranslator` session) | Inspect TXT structure and distinguish story text from commentary and conversion artifacts (§5.1). Use bundled helpers or write a book-specific `prepare.py`. Manage the sample check, inspect or start the persistent runner, and diagnose unexpected failures on resume. |
| **Python runner** (`python -m retranslator`) | Select pending work from `book.db`, coordinate preparation, translation, validation, repair and optional proofreading, checkpoint progress and publish readable output. |
| **Worker LLMs** (fresh `omp -p` calls) | Translator writes literary prose. Memory Manager extracts terms, facts, summaries and issues. The repair model handles targeted corrections and the optional full proofreading pass. |

### 3.3 Skill and command layout
```tree
.omp/
  commands/
    retranslator.md        # File slash command /retranslator using $ARGUMENTS
  skills/
    retranslator/
      SKILL.md
      pyproject.toml
      uv.lock
      src/retranslator/
        __init__.py
        __main__.py        # Parse arguments and launch the requested operation
        runner.py          # Coordinate stages, pause and resume
        prepare.py         # Decode, clean and identify chapters and paragraphs
        seed.py            # Align existing translations and bootstrap memory
        packing.py         # Estimate tokens, budget context and split chapters
        glossary.py        # Match names, apply user edits and resolve conflicts
        memory.py          # Select history, recall and merge summaries
        translation.py     # Compose a pack request and check coverage
        review.py          # Targeted repair and full proofreading
        omp_client.py      # Launch omp and interpret events and failures
        store.py           # Own SQLite transactions and work selection
        export.py          # Publish the book and sample bundle
        constants.py       # Tunable thresholds
        prompts/           # Translation, memory, summary merge, repair, proofreading
        contracts.py       # Typed memory, repair and proofreading results
        config/overlay.yml # Pin omp retry, fallback and redaction settings
      tests/
        fixtures/
        test_prepare.py
        test_resume.py
        test_translation.py
        test_review.py
        test_context.py
        test_omp.py
```

The skill ships one installable package. Resolve resources from the package and book paths from the invocation. The Manager can then launch the same runner from any book directory. Generated book-specific `prepare.py` files stay in the book workspace. Add modules as their first behavior needs them.

### 3.4 Test-driven development
For each behavior, write one failing test at an agreed seam below, observe the intended failure, implement the smallest change that passes, then run the affected tests. Keep SQLite and filesystem operations real in a temporary directory. Substitute recorded events at the external `omp` process seam for deterministic tests. Use live models separately for calibration. When an interface changes, update its callers and behavior tests in the same change. Remove obsolete assertions when retiring the old behavior.

- **Preparation and seeding** — retained text, stable order, correct chapter alignment and a clear stop on an ambiguous import.
- **Run, status and export** — reopen a disk workspace after interruption, resume at the correct pack (including mid-pack `draft` stages without re-running Call 1), and recover the readable book without duplicate text or lost glossary edits.
- **Translation and proofreading** — preserve complete coverage, reject missing paragraphs, retain approved samples and skip finished reviews.
- **Context selection** — fit the budget, honor user terms, prevent future information and avoid overlapping summaries.
- **Worker invocation** — distinguish complete prose, accepted structured results, truncation, rate limits and unexpected failures.

### 3.5 Python dependencies
- **Setup.** Use `requires-python = ">=3.12,<3.15"` with `.python-version 3.13` on Windows x64, `pyproject.toml`, `uv_build` and a committed `uv.lock`. The upper bound keeps prebuilt `pydantic-core` Windows wheels available. At setup or after a dependency change run `uv sync --locked --no-dev` from the skill directory (`--frozen --offline` once the lockfile and cache exist); the first sync may need network access. Launch via an absolute interpreter path without `cd`-ing (e.g. `.venv\Scripts\python.exe -m retranslator`), so caller-relative book paths resolve correctly. No dependency resolution occurs during translation. See [uv sync](https://docs.astral.sh/uv/concepts/projects/sync/) and [virtual environments](https://docs.python.org/3/library/venv.html).
- **Worker contracts.** Use [Pydantic v2](https://docs.pydantic.dev/latest/concepts/json_schema/) for memory, repair and proofread results (`MemoryOut`, `RepairOut`, `ProofreadOut`). Generate each JSON Schema once per runner session from its Python model, reuse the file for `--output-schema` and validate the assembled result locally with [strict typing](https://docs.pydantic.dev/latest/concepts/strict_mode/) and `extra='forbid'` throughout. `omp` rewrites schemas per provider (Google strips `$ref`/`$defs`/`additionalProperties`/`min`/`max`/`pattern`/`format`; OpenAI-strict forces closed, all-required-nullable shapes and can fail open to non-strict), so never trust provider-side enforcement — local Pydantic validation is mandatory. Keep `Field(description=...)` terse to avoid `title`/`$defs` token bloat across 1,500 packs. Separately verify paragraph membership, glossary references and allowed changes against the current pack. Test nested schemas with the configured providers during calibration.
- **Text.** Use Python [codecs](https://docs.python.org/3/library/codecs.html) for decoding. Probe in order: BOM → `utf-8-sig` → strict `utf-8` → `gb18030` (decode GBK-family bytes as GB18030 per WHATWG, never `gbk` first) → single-byte Cyrillic candidates scored by Russian-word/`Глава` plausibility (single-byte codecs never raise decode errors, so errors alone cannot disambiguate). Use [charset-normalizer](https://charset-normalizer.readthedocs.io/en/latest/api.html) only when probes tie; log candidates plus margin in `book_meta` and allow manual override. Decode the entire file strictly before import. Keep exact name matching and numeric chapter alignment. A fuzzy title score cannot establish that chapters in different languages match.
- **Rejected / deferred.** `SQLAlchemy` and `APSW` add no durability over stdlib `sqlite3` here; `RapidFuzz` is unreliable for 2-char Chinese names and cross-language alignment; `pyahocorasick` waits for a measured glossary-matching bottleneck; `regex` adds unneeded fuzzy-CJK risk over stdlib `re`; `tiktoken` is model-specific and wrong for arbitrary `omp` providers; `Typer`/`Click`, `Tenacity` and `Jinja2` are unnecessary for the current CLI/retry/prompt surface. Revisit only with a measured failure.
- **Development.** Use [pytest](https://docs.pytest.org/en/stable/explanation/goodpractices.html), [Ruff](https://docs.astral.sh/ruff/installation/) and [Hypothesis](https://hypothesis.readthedocs.io/) in the development group. Exercise Unicode cleanup, ordered coverage and budget limits with generated inputs. Keep argument parsing, file handling, process control, token estimates and SQLite in the standard library.

---

## 4. Workspace & Storage Architecture

### 4.1 Per-Book Portable Workspace
Each book gets a sibling `.retranslator/` workspace alongside its source TXT file (original file never modified):
```tree
books/
  witch.txt
  witch.retranslator/
    book.db             # Canonical SQLite database (single source of truth)
    style.md            # Book-specific style preferences & user instructions
    prepare.py          # Generated ONLY if book requires custom preprocessing
    glossary.tsv        # Generated full glossary
    glossary-overrides.tsv  # User-owned terminology corrections
    backups/            # Three latest completed SQLite backups
    sample/             # Portable review bundle for the selected chapters
      original.txt
      translation.txt
      glossary.tsv
    logs/               # Runner service stdout/stderr & failure diagnostics
  witch.ru.txt          # Assembled readable UTF-8 translation (updated incrementally)
```
The readable book sits beside the original. Its suffix follows the saved target language.

### 4.2 SQLite as Single Source of Truth (`Q35`)
- **Why SQLite:** Thousands of glossary entries, alias mappings, chapter-stamped character facts, paragraph-level automated repairs with revision history, multi-level summaries, entity-to-chapter links, review queue, and atomic crash recovery make SQLite far cleaner than thousands of small files.
- The runner can rebuild the readable TXT, full glossary and current sample from committed data. Edit `glossary-overrides.tsv` and `style.md` for persistent preferences (§10.3). Exports never write to either input.

### 4.3 Core Relational Schema Blueprint
1. `book_meta` holds book identity, title, author, source path, languages, pinned models, budgets, observed ratios and preparation metadata. Save the active range, `--review` and `--auto` choices, sample chapter IDs and approval state, current stage, pause reason and any quota reset time. Keep the number of newly completed chapters since the last scheduled backup.
2. `chapters` uses `chapter_num` as the unique book-local source position. Keep the original heading, nullable `volume_heading` (distinguishes repeated chapter numbers across volumes, §5.2), translated heading, section kind (`chapter` | `prologue` | `epilogue` | `extra` | `logical_section`), origin (`seed` | `generated`), translation and proofreading status, pack counts, last published revision and `seeded_text` (full imported chapter prose; used only when paragraph alignment is unavailable, otherwise NULL). Build `<previous_translation>` from trailing `translations` rows when present; fall back to the tail of the previous chapter's `seeded_text`, split on blank lines, and label it as chapter-level seed context.
3. `paragraphs`: `para_id` (PK, e.g. `C0255_P042`), `chapter_num`, `seq_in_chapter`, `source_text`, `pack_id`, `status` (`pending` | `translated` | `flagged` | `repaired`).
4. `translations`: `para_id` (FK), `mapped_range_end` (nullable, supports explicit merged paragraphs), `translated_text`, `revision` (integer), `is_current` (boolean), `model_used`, `created_at` — preserves pre-repair versions for inspection/undo.
5. `packs` holds `pack_id`, chapter, paragraph range, display part numbers, translation status (`pending` | `draft` | `committed` | `failed`), `draft_stage` (nullable: `awaiting_memory` | `awaiting_repair`), `draft_payload` (nullable JSON: accepted Call 1 prose, input hashes, attempts; also caches the accepted `MemoryOut` and completed repair decisions when `awaiting_repair` so interruption between Call 2 and Call 3 never re-runs `--cheap-model`), current prose revision, nullable reviewed revision, `sample_batch_id` (nullable), usage, retries and last error. A `draft` pack holds validated-but-uncommitted prose; it never touches `translations.is_current` until Call 2/3 pass. A pack is reviewed when the two revisions match. A split replaces only the uncommitted range. Keep committed IDs stable if display part numbers change.
6. `glossary`: `entity_id` (PK), `type` (closed set, §7.1), `source` (unique normalized), `target` (effective target), `base_target` (underlying automatic/seeded target; NULL when entry exists only via override), `base_notes`, `base_origin` (`auto` | `seed` | NULL), `notes` (effective notes), `gender`, `speech`, `address_rules`, `first_seen_chapter`, `last_seen_chapter`, `occurrences`, `origin` (`auto` | `seed` | `override`), `origin_chapter_num` (nullable), `origin_pack_id` (nullable), `sample_batch_id` (nullable), `locked` (boolean), `pinned` (boolean). The effective `target` equals the override when one exists; removing the override restores `base_target` and `base_origin`. New override-only terms default to `type=other` unless the TSV supplies an explicit closed-set type.
7. `glossary_aliases`: `alias_id`, `entity_id` (FK), `source_alias` (unique), `target_alias`, `base_target_alias` (nullable), `base_origin` (nullable), `origin`, `origin_chapter_num` (nullable), `origin_pack_id` (nullable), `sample_batch_id` (nullable), `locked` (boolean).
8. `character_facts`: `fact_id`, `entity_id` (FK), `chapter_num`, `fact_text`, `origin` (`auto` | `seed`), `origin_pack_id` (nullable), `sample_batch_id` (nullable), `created_at`.
9. `glossary_conflicts`: `conflict_id`, `pack_id`, `chapter_num`, `entity_id` (nullable), `source_term`, `expected_target`, `observed_target`, `reason`, `sample_batch_id` (nullable), `status` (`open` | `resolved`).
10. `summaries`: `summary_id`, `level` (`-1` temp part summary | `0` chapter | `1+` compressed), `start_chapter`, `end_chapter`, `summary_text`, `token_count`, `is_active_head` (boolean), `origin_pack_id` (nullable), `sample_batch_id` (nullable), `parent_summary_id` (nullable). All rows are retained; sample rejection deletes only rows bearing the rejected `sample_batch_id`.
11. `chapter_entities`: `(chapter_num, entity_id)` indexed join table populated by the memory manager for relational historical lookup.
12. `review_queue`: `issue_id`, `pack_id`, `para_id`, `issue_type`, `severity` (`blocking` | `advisory`), `source_stage` (`structural` | `statistical` | `semantic` | `repair_escalated`), `reason`, `sample_batch_id` (nullable), `status` (`open` | `resolved`).

A pack-level issue can omit `para_id`. Classify issues as blocking when coverage, completion or validation fails, and advisory when valid prose has a quality or terminology concern. The queue records issues independently of full proofreading progress. Keep one current revision per translated span. Every source paragraph belongs to exactly one current span after translation. A merged span cannot cross a pack boundary.

### 4.4 Search Strategy & Deferral of `FTS5` / `sqlite-vec` (`Q28`)
- **Glossary lookup in current source:** Python loads known `source` terms and `source_alias` values into memory and matches directly (Aho–Corasick if ever needed, plain longest-match first initially):
  - **Chinese:** Direct substring matching sorted **longest-first** so `罗兰·温布顿` does not trigger redundant partial hits for `罗兰` when overlapping.
  - **English:** Case-aware boundary matching handling possessives (`'s`, `s'`) and common plural forms.
- **Why `FTS5` was rejected/deferred:** Checked against SQLite docs (`https://www.sqlite.org/fts5.html`): default `unicode61` tokenizer lacks Chinese word segmentation, and `trigram` tokenizer explicitly returns **no matches for queries shorter than 3 Unicode characters**, failing on critical 2-character Chinese names (`罗兰`, `安娜`, `程岩`, `灰堡`).
- **Why `sqlite-vec` was deferred:** Requires extension loading + embedding model management; indexed `chapter_entities` handles returning-character historical lookups natively in vanilla SQLite. Both remain deferred until testing demonstrates concrete recall failures.

### 4.5 Durability and restart
- Each book has one writer. Keep its database and journal together on a local disk. Use [SQLite rollback journaling](https://sqlite.org/pragma.html#pragma_journal_mode) with `journal_mode=DELETE`, [`synchronous=EXTRA`](https://sqlite.org/pragma.html#pragma_synchronous) and `foreign_keys=ON` on each writer connection. This favors durable commits over write throughput. Power-loss protection depends on the filesystem and storage device honoring flushes.
- Keep model calls and file exports outside write transactions. Open the writer with `sqlite3.connect(..., autocommit=True)`, set `journal_mode=DELETE`, `synchronous=EXTRA`, `foreign_keys=ON`, `busy_timeout=5000`, and assert each PRAGMA result at open (SQLite silently ignores PRAGMA typos; `synchronous`/`foreign_keys` are per-connection and not persisted). Use explicit `BEGIN IMMEDIATE` / `COMMIT` / `ROLLBACK`; never rely on legacy implicit `BEGIN` or `executescript()` implicit commits. When Call 1 prose passes structural validation, save it as a `draft` pack (`draft_payload` + `draft_stage`) in its own short transaction without touching `translations.is_current`. Retry Call 2/Call 3 from the draft after interruption without re-paying Call 1. In one short explicit commit transaction, promote the draft to translation revisions plus glossary changes, conflicts, issues, facts, summaries, entity links and pack progress, then clear the draft fields. Mark the chapter complete in the same commit as its final pack. A later summary merge replaces its active heads in one transaction. On a write error roll back, report the failure and halt without advancing.
- After a reboot, let SQLite [recover its journal](https://sqlite.org/atomiccommit.html) on open. Resume from committed state. A model call that finished before a lost commit can repeat. A committed result must never apply twice. Test reopening a real file after killing a writer before commit and after commit but before export. Process termination tests exercise recovery logic and cannot simulate a disk losing power.
- Publish generated files through temporary files in the destination directory. Flush, sync, close and [replace](https://docs.python.org/3/library/os.html#os.replace) each target. After replacement, record publication in SQLite. If interrupted or locked, preserve committed work, report the affected path and finish the export on resume or explicit export without inference. Keep the previous public text of a chapter available until its replacement passes §8.3.

### 4.6 Rotating backups
Use [`sqlite3.Connection.backup()`](https://docs.python.org/3/library/sqlite3.html#sqlite3.Connection.backup) after each 50 newly completed chapters and before importing an existing translation, importing a bulk glossary or regenerating previously translated prose. Count each chapter once, including seeds. Retries, re-exports, replacement samples and proofreading never increment the count. A one-off backup leaves the scheduled count intact. Importing 200 seeded chapters takes one pre-import backup and resets the post-import counter to `0`. Run `PRAGMA integrity_check` and `PRAGMA foreign_key_check` on each backup copy before renaming it into `backups/` and pruning.

Write a uniquely named snapshot under `backups/` through a temporary database. Close and publish it before pruning older snapshots. Retain the latest three successful backups across all triggers. If a backup fails, preserve earlier copies, report the error and pause before continuing the affected operation. A local snapshot covers the database only. Preserve the original TXT, user overrides and style file separately.

---

## 5. Book Preparation, Splitting & Budgeting

### 5.1 Hybrid Book Preparation (`Q43`–`Q44`)
1. The Manager checks the encoding, samples the beginning, middle and end, and identifies chapter boundaries and paragraph formatting. The original TXT stays unchanged.
2. **Translate only narration and dialogue.** Include story text in prologues, epilogues and side stories. Preserve scene breaks and chapter headings as structure. Keep the book title and author as metadata in `book_meta`.
3. Remove author and translator commentary, including notes inside a chapter. Keep the surrounding story text. Exclude promotional synopses, ads, generated tables of contents, navigation links and download notices. A character reading a letter or a narrator addressing the reader can still be part of the story.
4. Use `retranslator.prepare` for regular layouts. Generate `<book>.retranslator/prepare.py` only when the book needs custom rules, such as joining hard-wrapped lines.
5. Report excluded lines or sections and verify that `chapters` and `paragraphs` in `book.db` preserve all retained text in source order. Assign paragraph IDs after cleanup. Coverage checks, glossary extraction and story memory use the cleaned source.
6. Proceed without a setup questionnaire. If inspection cannot settle a decision that could remove story text, show a short translated example and ask the user. With `--auto`, retain ambiguous passages and report them.

### 5.1.1 Existing translations and sample approval
- `--seed existing.ru.txt` imports existing translations. Align chapters by number, order and heading. If alignment remains uncertain, pause for the user even with `--auto`. Preserve imported prose and mark it as seeded. Extract terms and summaries through the cheap model in source order. Checkpoint each import with its memory. Include these chapters in the readable book and skip translation, repair, regeneration and proofreading for them.
- Save the first up to three untranslated chapter IDs in the selected range before the first sample call. Snapshot `book.db` to `sample/presample.db` via `Connection.backup()` at the same time. A restart uses that same selection. Run the normal pipeline including any requested proofreading. If all chapters are seeded, omit the sample.
- Export three matching UTF-8 files under `sample/`. `original.txt` contains cleaned source prose, `translation.txt` contains readable target prose and `glossary.tsv` contains relevant terms and aliases. Use matching chapter numbers. Keep temporary worker markers out of both texts.
- The Manager always presents the bundle paths, a target-language excerpt, term choices, usage and a copyable evaluation prompt in the target language. Use this prompt shape: compare `original.txt` against `translation.txt` with `glossary.tsv` chapter by chapter; quote the original passage, explain its meaning, quote the current translation and propose a correction; separate factual errors from stylistic preferences; finish with reusable glossary/`style.md` corrections; **do not rewrite the entire sample**. The user controls external sharing and pastes any external critique back into `omp`; the Manager converts accepted items into `glossary-overrides.tsv` + `style.md` updates and regenerates the sample under Q66. No extra model call or upload is required.
- When more chapters remain, wait for approval unless `--auto` is active. Reuse approved chapters. If the sample completes the range, present the bundle and finish. A pending approval survives restart.
- On rejection, take the §4.6 backup, then clone `sample/presample.db` plus current overrides and `style.md` into `sample/staging.db`. Regenerate the whole saved sample there with a fresh `sample_batch_id`; live `UNIQUE` constraints in `book.db` are never touched mid-regeneration, and a crash leaves the active Batch 1 intact. When all replacement chapters and bundle files validate, swap in one `BEGIN IMMEDIATE` transaction on `book.db`: delete Batch 1 rows by `sample_batch_id` where present (glossary, aliases, facts, conflicts, summaries, packs, review queue); replace `translations` and `chapter_entities` rows by `chapter_num IN sample_chapters` (these tables carry no `sample_batch_id`); reconcile pre-sample entity counters and `last_seen_chapter` from staging (Batch 1 may have advanced them); insert the staged Batch 2 rows, then publish the matching bundle. If interrupted during publication, rebuild all three files from the active sample before returning their paths. Delete `sample/staging.db` after a successful swap; on resume, delete any stale `sample/staging.db` left by an interrupted regeneration before starting fresh. Delete `sample/presample.db` once the sample is approved.

### 5.2 Immutable Paragraph & Chapter Identity
- Assign IDs in source order after cleanup. Use stable book-local section and paragraph positions (`C0255_P042`). Preserve printed chapter numbers and volume headings separately. Repeated headings in different volumes remain distinct. Resolve ranges against the prepared chapter list and show the corresponding headings when numbering is ambiguous. Splitting or regenerating a pack never renumbers its paragraphs.
- **Chapter independence (`Q45`):** Use one pack per chapter by default. Split oversized chapters and keep short chapters separate. This keeps L0 summaries, `chapter_entities`, repair ranges and progress scoped to one chapter.

### 5.3 Working Token Budgets & Adaptive Sizing (`Q19`)
- Default translator working budgets: `--input 16k`, `--output 16k` (independent of model max context like 1M, keeping context focused).
- Estimate tokens offline with separate weights for CJK, Cyrillic and Latin text. Include prompt formatting in the estimate. Calibrate against observed usage by model where available. Keep estimates distinct from reported usage. No model tokenizer is required.
- **Budget distribution target (50–70% context / remainder source):**
  | Component | Illustrative 16k Allocation | Notes |
  | :--- | :---: | :--- |
  | Translation instructions + `<style>` | ~1,000 | Fixed/compact |
  | `<glossary>` + character info | ~2,000 | Relevant entries only |
  | `<history>` + `<historical_recall>` | ~3,000 | Geometric allocation + <=500 recall cap |
  | `<previous_translation>` (verbatim tail) | ~3,000 | Last chapter or trailing paragraphs |
  | **Total Non-Source Context** | **~9,000 (56%)** | Unused budget may shift dynamically |
  | **Current `<source>` text** | **~7,000 (44%)** | Bounded by input & output limits |
- **Role-specific budgets:**
  - Translator (`--translation-model`): `--input` (default `16k`), `--output` (default `16k`).
  - Memory Manager (`--cheap-model`): higher working input (e.g., `32k`) to hold source + translation + relevant glossary together.
  - Summary Compression: sized for 3 adjacent summaries + prompt.
  - Targeted Repair (`--repair-model`): focused ~4–8k window.
  - Output budgets must preserve headroom for reasoning models whose providers count reasoning tokens against max output tokens.

### 5.4 Adaptive Source Capacity & Balanced Oversized Splitting
- Learn empirical token expansion ratio from accepted packs:
  $$r = \frac{\text{translated tokens}}{\text{source tokens}}$$
- Available source tokens per pack:
  $$B_{\text{source}} = \min\!\left(B_{\text{input}} - B_{\text{context}},\ \frac{0.85 \times B_{\text{output}}}{r}\right)$$
  *(Initial `0.85` output safety factor to be calibrated empirically on fixture chapters.)*
- **Oversized chapters:** If a chapter exceeds $B_{\text{source}}$ (e.g., 17k source vs 7k budget), split **evenly/balanced** across paragraph boundaries (~5.7k × 3 rather than greedy 7k + 7k + 3k), snapping to nearby scene breaks when available. Prompt informs translator: `Chapter: 0255 | Part: 2/3`.

---

## 6. Translation Pipeline & Prompt Architecture

### 6.1 Sequential Two-Call (+ Conditional Repair) Pipeline (`Q20`)
1. **Call 1 — Primary Translator (`--translation-model`):**
   - Receives stable Markdown system prompt (`prompts/translate.md`) + dynamic stdin XML/Markdown user message.
   - Outputs literary prose with temporary paragraph markers (`[C0255_P042]`). Compare with unmarked prose in the Q24 fixture experiment. Exclude commentary, JSON and glossary generation from this call.
2. **Deterministic Python Validation:**
   - Verify `omp` JSON stream completion invariants (Section 9.2).
   - Verify structural paragraph ID coverage (missing, duplicate, out-of-order, empty; explicit merged ranges allowed) and compute non-whitespace char ratio.
   - On structural failure or `stopReason == "length"`: retry or split smaller pack automatically.
3. **Call 2 — Memory Manager** (`--cheap-model` with `--output-schema` for the memory result)
   - Combines summary generation + glossary extraction + semantic issue flagging in **one** call (saves reading source + translation twice).
   - Inputs: source pack, accepted translation, relevant existing glossary, instructions (`prompts/memory.md`).
   - Returns structured JSON: `new_terms`, `new_aliases`, `character_updates`, `conflicts`, `summary` (L0 or temporary part summary), `active_entity_ids`, `issues` (`paragraph`, `type`, `severity`, `reason`).
4. **Call 3 (Conditional) — Targeted Auto-Repair** (`--repair-model` with `--output-schema` for the repair result)
   - Trigger only after structural validation succeeds and statistical or semantic checks flag a passage. Batch adjacent issues within the repair budget. The cap is `MAX_REPAIR_CALLS_PER_PACK = 3`.
   - Returns `KEEP` / `REPLACE` (+ corrected prose) / `ESCALATE`.
   - If `REPLACE` alters meaning or terms, refresh affected memory proposal before committing transaction to `book.db`.
5. **Commit and publish.** Commit each translation pack with its derived data (§4.5). After the last pack, finish any required proofreading (§8.3), compress history if needed, then publish the chapter and generated glossary. Only then advance to the next chapter or wait for sample approval.

### 6.1.1 Russian literary defaults
Restore plausible Western spellings for Western fantasy names and use Palladius transcription for Chinese names. Never automatically Westernize genuinely Chinese names or settings to fit a Western-fantasy template. Follow Russian dialogue punctuation with em dashes, «…» and nested „…“. Use ё consistently. Choose titles, honorifics and ты/вы according to relationship, status and voice. Render thoughts naturally, use familiar metric equivalents where appropriate, and preserve idiomatic meaning, imagery, profanity and deliberate repetition. Smooth awkward syntax without deleting detail. Put these defaults in the Russian translation instructions and book-specific exceptions in `style.md`.

### 6.2 Prompt Structure (`1 System + 1 User Message`, Markdown + XML)
- **System prompt (`--system-prompt prompts/<role>.md`):** Static Markdown rules for role, literary objectives, glossary/declension rules, context interpretation (summaries/previous prose are reference only; translate *only* `<source>`), and output contract.
- **User message (stdin UTF-8 bytes):** Structured XML blocks containing Markdown/text payloads, with `<previous_translation>` immediately preceding `<source>` at the bottom so narrative transitions stay adjacent:
  ```xml
  <book>
  Title: 放开那个女巫
  Source language: Chinese
  Target language: Russian
  Chapter: 0255
  Part: 2/3
  </book>

  <style>
  <!-- Contents of workspace style.md -->
  </style>

  <glossary>
  罗兰 → Роланд [муж.; принц; прагматичная речь]
  安娜 → Анна [жен.; ведьма]
  灰堡 → Грейкасл [королевство]
  </glossary>

  <history>
  <summary chapters="001-243" level="5">...</summary>
  <summary chapters="244-252" level="2">...</summary>
  <summary chapters="253" level="0">...</summary>
  <summary chapters="254" level="0">...</summary>
  </history>

  <historical_recall>
  <!-- Optional up to 500 tokens for returning non-protagonist characters -->
  </historical_recall>

  <previous_translation>
  <!-- Full previous translated chapter or trailing paragraphs -->
  </previous_translation>

  <source>
  [C0255_P042] ...
  [C0255_P043] ...
  </source>
  ```

---

## 7. Glossary & Hierarchical Memory Design

### 7.1 Glossary Entry Model & Mutation Policy (`Q12`–`Q15`, `Q22`, `Q29`)
- Discover terms incrementally during translation. Use only earlier chapters and committed earlier parts of the current chapter for narrative context. Exclude future facts, summaries and aliases when filling a gap or reviewing earlier chapters. User overrides apply throughout the book.
- Resolve exact user mappings before automatic terms. Match the longest overlapping source form first. Resolve equal spans by the existing canonical or alias mapping. If another entity claims the same normalized form, preserve the current mapping and record a conflict. Use distinct entity IDs for different people. Assign IDs to new entities before linking facts and chapter appearances in the same commit.
- **Closed set of entry types:** `character`, `place`, `organization`, `title`, `ability`, `item`, `concept`, `other`. Character profiles are attributes (`gender`, `speech`, `address_rules`, chapter-stamped `facts`) on `character` entries—not a separate system.
- **Distinct alias targets:** `罗兰·温布顿 → Роланд Уимблдон` stores `罗兰 → Роланд` as its own canonical alias mapping so short mentions are not artificially expanded.
- **Russian inflection rule:** Glossary stores canonical forms (nominative/lemma); translator prompt explicitly permits grammatical declension and agreement (`Роланд`, `Роланда`, `в Грейкасле`).
- **Additive-only automatic policy (Python-enforced):**
  | Operation | Automated by Memory Manager + Python? |
  | :--- | :--- |
  | Add new term / unambiguous alias | **Yes** |
  | Append chapter-stamped character fact | **Yes** |
  | Increment `occurrences`, update `first_seen`/`last_seen` | **Yes (Python)** |
  | Overwrite existing `target`, delete entry, merge characters, alter `locked` entry | **No (Forbidden)** |
  | Log terminology conflict for review | **Yes** |
- **Injection precedence & budget degradation:**
  1. User-pinned / global terms
  2. Exact matches in current `<source>`
  3. Characters active in recent chapters
  4. Other recurring relevant terms  
  *(If budget is tight, drop verbose `notes`/character profile details before dropping matched `source → target` pairs.)*

### 7.2 Hierarchical Story Memory & 3:1 Compression (`Q23`, `Q31`, `Q40`)
- **Purpose:** Internal LLM working memory (never shown to human readers). Focus on changes in relationships, knowledge, motivations, causes/consequences, unresolved promises/mysteries, active dialogue context, and location/allegiance shifts. **Must omit** static glossary definitions and decorative prose.
- **Multi-part chapters:** Compress temporary part summaries into one **L0** summary upon chapter completion.
- **3:1 Compression Trigger:**
  - Always protect the **`RECENT_SUMMARIES_PROTECTED = 4`** most recent **L0** summaries from compression.
  - Whenever active summary history exceeds budget, select the oldest **`SUMMARY_MERGE_COUNT = 3`** eligible adjacent summaries at the lowest available level $L_k$ and compress via `--cheap-model` into one $L_{k+1}$ summary.
  - Target one third of input tokens. For L0 use 20–50% with a 350-token target and a 500-token ceiling. The ceiling takes precedence when the minimum would exceed it. For L1+ use a flexible ratio and a 600-token ceiling. If no eligible triple exists, stop merging and select whole summaries within the budget. Never merge across gaps in chapter coverage.
  - **Lossless storage:** Original L0..Ln summaries remain permanently in `book.db`; compression only updates active head selection.
- **Prompt Selection & Soft Geometric Allocation:**
  - Soft geometric priority shares across active unmerged heads (e.g., ~50% L0, ~25% L1, ~12.5% L2, ~6.25% L3, ~6.25% L4+), redistributing unused space and preferring complete summaries.
  - **Tree consistency invariant:** Never include both a parent summary and any of its descendants in ordinary `<history>`.
  - **Returning character historical recall:** Using `chapter_entities`, retrieve up to ~2 historical summaries for characters absent from recent chapters (skipping ubiquitous protagonists), capped strictly at **`HISTORICAL_RECALL_MAX_TOKENS = 500`** total so returning minor characters never crowd out recent history or source text.

### 7.3 Centralized Tunable Constants (`src/retranslator/constants.py`)
All thresholds live in a single configuration module for calibration during testing:
```python
DEFAULT_INPUT_BUDGET_TOKENS = 16_000
DEFAULT_OUTPUT_BUDGET_TOKENS = 16_000
MEMORY_MODEL_INPUT_BUDGET_TOKENS = 32_000
REPAIR_MODEL_INPUT_BUDGET_TOKENS = 8_000
OUTPUT_HEADROOM_RATIO = 0.85

RECENT_SUMMARIES_PROTECTED = 4
SUMMARY_MERGE_COUNT = 3
SUMMARY_TARGET_RATIO = 0.33
SUMMARY_L0_TARGET_TOKENS = 350
SUMMARY_L0_MAX_TOKENS = 500
SUMMARY_LN_MAX_TOKENS = 600
HISTORICAL_RECALL_MAX_TOKENS = 500
HISTORICAL_RECALL_MAX_ITEMS = 2

CHAR_RATIO_WARN_LOW = 0.65
CHAR_RATIO_WARN_HIGH = 1.50

REPAIR_CONTEXT_PARAGRAPHS = 2
MAX_REPAIR_CALLS_PER_PACK = 3
MAX_TRANSIENT_RETRIES = 5
MAX_STRUCTURAL_RETRIES = 2
MAX_SCHEMA_RETRIES = 2
PACK_WALL_TIMEOUT_SECONDS = 600  # --max-time 10m; subprocess timeout adds 60s grace (660s)

BACKUP_INTERVAL_CHAPTERS = 50
BACKUP_RETENTION_COUNT = 3
```

---

## 8. Validation, Omission Detection & Automated Repair

### 8.1 Three Complementary Validation Layers (`Q16`, `Q25`)
1. **Structural Coverage (Python):** Verify every assigned input paragraph ID (`[C0255_P042]`) appears once in order (allowing explicit merged-range markers), non-empty, with no duplicates. Structural failures trigger **automatic retry / smaller split**.
2. **Statistical length baseline.** Divide each pack's target-to-source non-whitespace character ratio by the rolling median for earlier accepted packs. Flag relative values outside `[0.65, 1.50]`. With no history, collect the first observation and rely on structural and semantic checks. Calibrate the band on the fixture. A pack-wide warning with no localized passage goes to the review queue.
3. **Semantic Coverage (`--cheap-model`):** Report missing info, untranslated passages, accidental summarization, invented paragraphs, abrupt truncation, and recurring name mismatches.

### 8.2 Automated Targeted Repair (`Q32`–`Q34`, Revised)
- **Automated only:** Manual user repair by paragraph ID was explicitly dropped.
- **Window:** Flagged paragraph(s) + **`REPAIR_CONTEXT_PARAGRAPHS = 2`** neighboring paragraphs before and after (plus full merged span if applicable). Adjacent flagged paragraphs are grouped into one repair request.
- **Cap:** Maximum **`MAX_REPAIR_CALLS_PER_PACK = 3`**. If widespread issues exceed 3 calls, escalate the pack to `review_queue` without exhausting quota.
- **Decisions & Severity:**
  - `KEEP` → accept current prose.
  - `REPLACE` → save new revision in `translations`, keep prior revision for audit/rollback, refresh memory/glossary proposals if altered.
  - `ESCALATE` → record in `review_queue` and continue (`Q34`: unresolved *semantic* warnings escalate & proceed; unresolved *structural* failures stop execution).

### 8.3 Optional full proofreading (`--review`)
After translating a chapter, proofread its generated packs in order before publishing it or translating the next chapter. Use `--repair-model` via structured output: `proofread.md` system prompt plus `--output-schema` for a `ProofreadOut` result (`contracts.py`). The model returns either unchanged prose (marked reviewed) or `REPLACE` spans **only for changed paragraphs** — never re-emit unchanged paragraphs, or a full-pack echo risks `stopReason: "length"` under `--output 16k` — plus `memory_updates` (new/changed terms, facts, conflicts, summary patch). Never return bare prose on this pass; an output without a valid structured result is a schema failure retried under `MAX_SCHEMA_RETRIES`. Use a full pack budget for this pass. The three-call cap applies only to targeted repairs. Sample approval and targeted repair leave proofreading status unchanged.

- Select translated packs whose reviewed revision differs from their current revision or is absent. Skip seeded chapters. `--review` on an already translated range performs the remaining proofreading even if translation is complete.
- Validate paragraph coverage on any `REPLACE` text, then apply its `memory_updates` through the same additive-only glossary rules as Call 2 (§7.1). In one transaction save revisions, any memory changes and the reviewed revision of the **resulting** prose. An unchanged pack also counts as reviewed. A failed attempt leaves the marker unchanged.
- A chapter is reviewed when every generated pack is current. Resume unfinished proofreading before selecting a later chapter. During standalone review, keep previously published prose visible until the whole chapter passes. Use the polished ending for subsequent translation.
- Explicit regeneration creates a fresh revision for the affected packs. Later glossary or style edits alone leave completed reviews intact.

---

## 9. `oh-my-pi` Runtime Findings & Error Policy (Verified in Source)

*(All paths below verified read-only against `C:\projects\_llm\oh-my-pi` during this session.)*

### 9.1 Persistent Background Service Lifetime (`ServiceLife`)
- **Problem with plain `&` / `nohup`:** Interactive `omp` kills unregistered leftovers on session end (`packages/coding-agent/src/session/leftover-processes.ts:94-104`, `exec/session-processes.ts:194-196`) and disposes plain bash jobs (`session/agent-session.ts:8262-8268`).
- **Solution — Named Service in `persist` Mode:**
  - Manager starts `python -m retranslator` with the skill environment's interpreter via `bash` tool with `name: "retranslator-<slug>"` (1–48 chars `[A-Za-z0-9][A-Za-z0-9._-]`, `tools/bash.ts:549-570`, `launch/services.ts:462-465`).
  - Switch hold mode to `persist` before closing interactive `omp` (via `launch.persist: true`, `write proc://<name>/mode` with `"persist"`, or `omp ps mode <name> persist`). Switching to `persist` flips policy **without restarting** (`daemon/units.ts:738-743`).
  - `persist` keeps the `omp` daemon alive after the last interactive session closes (`units.ts:593-601`, `daemon/server.ts:498-517`) and survives in-place daemon re-exec. (Conversely, `detached` mode survives a daemon crash by re-adopting PID, *but* converting to `detached` restarts the process and removes PTY/stdin: `units.ts:723-737, 859-861, 1502`.)
  - **Idempotency requirement:** `restart: "no"` (`services.ts:465`) and reusing a live service name **stops and replaces** the running service (`services.ts:477`). Manager must inspect `read proc://` / `omp ps` before launching, and `runner.py` must rely on SQLite checkpoints.
  - **Later inspection:** `read proc://<name>`, `omp ps`, `omp ps info <name>`, `omp ps logs <name> --follow`, `omp ps stop|kill|send --json` (`commands/ps.ts:36-70`, `cli/ps-cli.ts:219-288`).
  - **CRITICAL Windows Caveat (Must Test):** Daemon spawns with `CREATE_BREAKAWAY_FROM_JOB | DETACHED_PROCESS` (`daemon/client.ts:213-232`, `crates/natives/src/rawproc.rs:182-218`), falling back to inside the terminal's job object if breakaway is disallowed (`rawproc.rs:215-218`). Child services inherit daemon job membership (`pty/conpty.rs:270-285`, `rawproc.rs:131-139`). If the user's Windows Terminal / host forbids breakaway, closing the **terminal window itself** (unlike exiting `omp` inside it) could terminate the daemon and runner.
  - Runner's own child `omp -p` calls run in non-interactive mode (`main.ts:1980-1981, 2232`), avoiding interactive leftover reap.

### 9.2 Subprocess Invocation & Completion Verification (`PrintOutcome` & `PromptShape`)
- **Recommended invocation:**
  ```python
  argv = [
      omp_exe, "-p", "--mode", "json",
      "--no-tools", "--no-session", "--no-rules",
      "--no-context-files", "--no-skills",
      "--append-system-prompt", "",
      "--system-prompt", system_prompt_path,
      "--config", overlay_yml_path,
      "--cwd", isolated_empty_dir,
      "--max-time", "10m",
      "--model", pinned_model_id,
      # plus "--output-schema", schema_path ONLY for memory/repair/proofread JSON calls
      # (summary_merge returns plain prose, no --output-schema)
  ]
  subprocess.run(argv, input=user_prompt.encode("utf-8"), capture_output=True, shell=False, timeout=660)
  ```
- **CRITICAL Bug Trap — Exit Code `0` ≠ Success:**
  - `print-mode.ts:748-756` only fails non-zero on `stopReason: "error" | "aborted"`. Output truncated at max tokens (`stopReason: "length"`) can be kept as the final answer (`session-maintenance.ts:4349-4383`) and **still exit `0`**.
  - `omp` defaults to `retry.enabled=true` (`maxRetries=10`) and `retry.modelFallback=true` (`session/settings.ts:850-909`, `main.ts:2229`). Disable internal retry/fallback in `--config overlay.yml` so Python owns retries and guarantees model pinning.
- **Required Success Predicate (all 6 must hold):**
  1. Process exit code `== 0`.
  2. Terminal `agent_end` (`isTerminal: true`, `loop-end-wire.ts:15-30`) seen in NDJSON stream.
  3. No assistant message with `stopReason` in `{"length", "error", "aborted"}`.
  4. Prose calls require a nonempty final answer. Structured calls require an accepted `yield` result matching the schema. With `--mode json`, consume successful `yield` tool events for the final run, including section assembly if used. The CLI prints the assembled JSON value directly only in text mode. Reject missing, superseded or invalid results. `--output-schema` selects strict mode by default and requires `yield` (`main.ts:1763–1767`, `modes/print-mode.ts:454–503,758–831,889–891`).
  5. Served `assistant.provider` and `assistant.model` match requested model (`ai/src/types.ts:1695-1756`).
  6. No `retry_fallback_*` or `model_changed` events (`agent-session-events.ts:78-110`).
- **5 Verified Prompt/CLI Hazards Avoided by This Invocation:**
  1. **No positional args / `@file`:** Stdin + positional merge (`cli/initial-message.ts:31-44`); whitespace-only stdin silently exits `0` without calling model (`main.ts:377-379`) → runner asserts non-empty stdin.
  2. **Slash-command hijack:** Positional messages starting with `/compact`, `/skill:...` dispatch locally (`print-mode.ts:373-411`); stdin is immune (`initial-message.ts:47-49`).
  3. **`--system-prompt` file hijack:** Newline-free string is checked as a file path (`system-prompt.ts:312-336`) → pass real file path (`prompts/*.md`) + `--append-system-prompt ""` to block `APPEND_SYSTEM.md`.
  4. **Flag errors:** Never combine `--no-tools` with `-e`/`--extension`/`--hook` (`cli/args.ts:302-304`); keep argv list explicit (`args.ts:224-235`).
  5. **Secrets redaction:** `secrets.enabled` defaults to `auto` (`secrets/settings.ts:16-37`), which could mask token-shaped strings in prose → set `secrets.enabled: off` in `overlay.yml`.
- **Residual context note:** `omp` always appends a small `<project-context>` (`<workstation>` + non-subagent `<critical>` block, `system-prompt.ts:1223-1229`). Using `--cwd <empty dir>` keeps this minimal and static for prompt caching. (`NULL_PROMPT=true` strips all system text, left unchosen unless needed.)

### 9.3 Failure and restart rules
The runner works on one stage at a time. Reject incomplete or invalid worker output before considering quality warnings. A saved pause, failure or pending approval takes precedence over new work. Resume the saved stage once its cause clears. Keep retry limits in `constants.py` and preserve attempts for the current stage across restarts.

| Condition | Action | Exhaustion or next step |
| --- | --- | --- |
| Authentication, model mismatch, fallback, unknown provider or CLI failure | Save diagnostics and halt | Manager inspects the failure before restart |
| Quota or rate limit | With a reliable future reset time, save it and wait. Otherwise pause | Retry the same stage after reset or explicit resume. Never change model or billing source |
| Network timeout or transient 5xx | Retry the failed call within the transient retry limit | Halt and preserve diagnostics when exhausted |
| Truncated translation | Split the uncommitted pack at a paragraph boundary | Halt if a single paragraph cannot fit |
| Missing, repeated, empty or reordered paragraphs | Retry the translation within its structural retry limit, then split | Halt if no smaller valid pack exists |
| Missing or invalid structured result, failed summary or invalid proofreading output | Retry only that stage from the saved draft/input | Halt on exhausted retries. Leave the draft, previous prose, summary heads and review markers intact for resume |
| Valid prose with localized quality issues | Group adjacent passages and attempt targeted repair | Keep or replace validated text. Queue escalations and any passages remaining after three repair calls, then continue |
| Terminology conflict | Keep the authoritative mapping and record the conflict | Continue with valid prose |
| Database write, backup or publication failure | Follow §4.5–4.6. Stop at the failed operation | Resume from durable state, including pending exports |
| User pause | Finish the current pack, or pause immediately between packs | Resume the same range and unfinished stage |

A new non-quota failure after a cooldown follows its own row. A cooldown never clears a prior failure or retry count. An intentional pause cancels automatic wakeup. Persist inputs needed for a retry that must survive exit. Never mark unvalidated work committed.

### 9.4 Progress and diagnostics
The runner writes a line to its service log on each stage transition, retry, commit, warning, pause, failure and completion. Include book, range, chapter, pack, stage, outcome and the applicable reason, attempt or reset time. Include the output path on publication. Keep raw failed worker streams under `logs/` and save the last error with the work item when SQLite is writable. If SQLite itself fails, use the service error stream. The Manager reads these diagnostics and checkpoint counts for interactive status, sample approval and restart.

---

## 10. Model Selection & CLI Interface

### 10.1 Exact Model Identifiers (From User's `models.yml`)
Pass exact `omp` selectors (including optional `:effort[:speed]` suffixes); **no generic `--model` flag and no named model profiles (`Q27`, `Q30`, `Q42`)**:
- Known user models: `xingchi-1/gpt-6.1-sol` (1M/16k), `xingchi-1/gpt-6.3-astra` (1M/16k), `opencode-go/deepseek-v4.1-flash` (1M/32k), `opencode-go/muse-ember-1.1-free` (1M/32k), `z0/glm-5.3-flash` (300k/32k).
- **Model flags (`Q42`):**
  - `--translation-model <id>` — required when initializing a new book; persisted in `book.db`.
  - `--cheap-model <id>` — memory extraction, summaries, compression, semantic issue scan (defaults to `--translation-model`).
  - `--repair-model <id>` — targeted auto-repair and proofreading (defaults to `--translation-model`).
- **Translation options** include `--to <lang>` (default `ru`), `--input <budget>` (default `16k`), `--output <budget>` (default `16k`), `--chapters <range>`, `--seed <file>` (chapter prose, §5.1.1), `--seed-glossary <file>` (starting TSV: `source`, `target`, optional closed-set `type` defaulting to `other`, optional `notes`; populates the `seed` base layer, never copied into `glossary-overrides.tsv`), `--auto` (skip sample approval) and `--review` (§8.3). Both seed inputs are validated before any import; failures pause with file/row diagnostics and leave prior state intact.

### 10.2 Chapter Selection and Resume (`Q2`, `Q38`, `Q39`, `Q46`)
- `/retranslator witch.txt` initializes a new book with the required translation model or resumes an existing book with its saved settings. No `--resume` flag is needed. Check for a live service first and report its progress without replacing it. Inspect saved failures before restarting a halted run. If sample approval is pending, present the saved bundle again.
- `--chapters 101-150` selects chapters 101 through 150 inclusive. Warn when starting mid-book without prior memory. Preserve chapter and paragraph IDs. An explicit range replaces the saved selection. Skip committed translations while still checking for pending proofreading and publication.
- Resume the earliest unfinished stage in the saved range with its saved options. A completed range followed by a bare invocation continues with the remaining book in source order. For a standalone `--review` without a range on a completed book, select all eligible generated chapters. Report completion and the output path when no work remains. Never repeat preparation or committed packs on normal resume.
- `/retranslator status witch.txt` reports progress, model choices, usage, warnings and any reason for waiting.
- `/retranslator pause witch.txt` writes an atomic `pause.request` sentinel file in the workspace (Manager-owned; runner never writes it). The runner polls the sentinel **between packs** and during quota-cooldown sleeps — never mid-pack — so an in-flight pack always finishes its commit before the runner exits paused and records `pause` in `book_meta`. On resume the Manager verifies no live runner process is still exiting (via `proc://`/service status) before deleting the sentinel. The Manager never writes `book.db` while the runner is live, so the single-writer invariant (§4.5) holds.
- `/retranslator export witch.txt` rebuilds the readable book and full glossary from committed, publishable revisions. Route publication through the active runner if it is live.

### 10.3 User edits and glossary ownership
- `glossary.tsv` is a generated view of all effective mappings. `sample/glossary.tsv` covers the sample only. Both can be replaced on export.
- `glossary-overrides.tsv` and `style.md` belong to the user. The Manager can edit them at the user's direction. Load both before the first pack and between packs. Overrides format (UTF-8 TSV): `source`, `target`, optional closed-set `type` (defaults to `other` for new terms), optional `notes`; same columns as `--seed-glossary`, which instead populates the `seed` base layer.
- Apply valid overrides together as a locked layer above discovered and seeded mappings. Retain the underlying entries so removing an override reveals the previous mapping. For conflicting duplicate keys or invalid rows, report the file and row and pause with the prior valid mappings intact. Apply corrections after reload. Removing an override-only term (`base_origin IS NULL`) that already has `chapter_entities` or `character_facts` links must not raw-delete under `foreign_keys=ON`; mark it inactive/unlocked instead, preserving history while excluding it from future matching and exports.
- Explicit terminology wins over general style guidance. Book style takes precedence over language defaults. Changes apply to future work and preserve existing prose and completed reviews.

---

## 11. Decision Ledger (Rounds 1–7, Q1–Q69)

| ID | Topic | Status | Final Position |
| :--- | :--- | :--- | :--- |
| **Arch** | Delivery form | **Settled** | `omp` skill + `/retranslator` file slash command + local Python helpers/runner (no TypeScript extension initially) |
| **Q1** | Language pair | **Settled** | Optimize for ZH → RU fantasy; auto-detect source (incl. EN → RU); default `--to ru` |
| **Q2** | Unattended resume | **Settled** | Unattended long-running execution with deterministic resume from checkpoint |
| **Q3** | Literary quality | **Settled** | Natural literary prose; restructure freely; forbid omission, summarization, invention, censorship |
| **Q4** | Glossary ownership | **Settled** | Auto-discover terms during translation; user manual corrections are authoritative |
| **Q5** | Quality vs speed | **Settled** | 1 primary translation pass + automated validation by default; optional `--review` proofreading pass |
| **Q6** | Python boundary | **Settled** | Local Python scripts allowed; zero direct LLM API calls; all inference via `omp` |
| **Q7** | Output format | **Settled** | Clean UTF-8 TXT initially; EPUB independent/out of scope |
| **Q8** | Seeding | **Settled** | Accept existing translated chapters (§5.1.1) or a user glossary (§10.3) as starting reference |
| **Q9** | Loop driver | **Settled** | Python + `omp` CLI subprocess controls sequential loop (not 1,500 subagents in main LLM) |
| **Q10** | Context isolation | **Settled** | Fresh stateless `omp` process/context per pack |
| **Q11** | Concurrency | **Settled** | Sequential only for now |
| **Q12** | Glossary init | **Settled** | Lazy incremental discovery default; open to trying optional Hybrid pre-scan |
| **Q13** | Character profiles | **Settled** | Lightweight attributes inside `character`-type glossary entries (`gender`, `speech`, `address`, `facts`) |
| **Q14** | Story memory | **Settled** | Hierarchical `L0`/`L1`/`L2`… summary tree + verbatim tail; ~50–70% prompt context, rest source |
| **Q15** | Glossary conflicts | **Settled** | Additive-only automated updates; canonical terms locked against overwrite; log conflicts |
| **Q16** | Omission checks | **Settled** | ID coverage + adaptive non-whitespace char ratio + cheap-model semantic check + JSON stream invariants |
| **Q17** | Rate limits | **Settled** | Pause cleanly (auto-resume only on reliable reset info); never silently switch to paid API |
| **Q18** | Multi-model | **Revised → Q42** | Role-named exact `omp` model flags (`--translation-model`, `--cheap-model`, `--repair-model`) |
| **Q19** | Token budgets | **Settled** | `--input` and `--output` (default `16k`/`16k`); adaptive output headroom; balanced chapter splitting |
| **Q20** | Pipeline calls | **Settled** | Call 1 strong prose translator; Call 2 cheap structured memory manager (combines summary + glossary + issues) |
| **Q21** | Storage | **Revised → Q35, Q67** | `book.db` is canonical. Exports and user-owned inputs are separate (§10.3) |
| **Q22** | Update rules | **Settled** | Additive auto-updates; closed entry types; distinct alias targets; Russian declension permitted |
| **Q23** | Summary tree | **Settled** | 3-to-1 merge; protect 4 recent L0s; target 33% (20–50% range for L0, looser L1+, 600 max); preserve all rows in DB |
| **Q24** | Marker A/B test | **Settled** | Empirically test `[Cxxxx_Pxxx]` markers vs raw prose on sample chapters before locking default |
| **Q25** | Failure handling | **Settled** | Auto-retry structural failures; flag/repair statistical or semantic anomalies |
| **Q26** | Incremental read | **Settled** | Regenerate readable UTF-8 TXT continuously as chapters finish |
| **Q27** | Model profiles | **Rejected** | No profile presets; use exact `omp` model identifiers directly |
| **Q28** | SQLite search | **Settled** | Plain `sqlite3` + Python longest-match source scan + `chapter_entities`; defer `FTS5` & `sqlite-vec` |
| **Q29** | Historical recall | **Settled** | Retrieve up to ~2 summaries for returning characters via `chapter_entities`; cap recall block at 500 tokens |
| **Q30** | `--model` flag | **Revised → Q42** | Replaced generic `--model` with `--translation-model`, `--cheap-model`, `--repair-model`; persist per book |
| **Q31** | Compression caps | **Settled** | Strict 20–50% / 500-tok guardrail on L0; looser ratio on L1+ (600-tok max); all configurable in constants module |
| **Q32** | Targeted repair | **Revised** | **Automatic repair only** (`KEEP`/`REPLACE`/`ESCALATE`, ±2 paragraphs, save history); manual repair dropped |
| **Q33** | Repair cap | **Settled** | Max 3 repair calls per pack; batch adjacent issues; escalate pack if widespread |
| **Q34** | Unresolved issues | **Settled** | Semantic warnings escalate to `review_queue` & continue; structural failures halt/retry |
| **Q35** | Canonical store | **Settled** | `book.db` is authoritative; TXT is generated |
| **Q36** | Workspace dir | **Settled** | `<book>.retranslator/` sibling directory per book (§4.1) |
| **Q37** | Background run | **Superseded by Q49–Q51** | Named `persist` service; resume/pause/status/export via §10.2 |
| **Q38** | Persistent execution | **Settled** | Launch runner as named `persist` service; user may close interactive `omp` |
| **Q39** | Unexpected errors | **Settled** | Automate known retries/pauses; halt on unknown errors with diagnostics for next Manager run |
| **Q40** | Context allocation | **Settled** | Soft geometric memory priority; 4 protected L0s; 500-tok recall cap; no parent+descendant overlap; central constants |
| **Q41** | Prompt format | **Settled** | Static Markdown system prompt + dynamic XML/Markdown stdin per role |
| **Q42** | Model CLI args | **Settled** | `--translation-model` (required for new books), `--cheap-model`, `--repair-model` (default to translation model) |
| **Q43** | Hybrid preparation | **Settled** | Manager inspects each TXT; bundled helpers or book-specific `prepare.py` |
| **Q44** | Source cleanup | **Settled** | Strip ads/TOC/nav/synopsis; keep narration+dialogue; drop author/translator commentary |
| **Q45** | Chapter independence | **Settled** | One pack per chapter by default; split oversized only; never merge short chapters |
| **Q46** | Chapter range | **Settled** | `--chapters 1-10`; starting mid-book warns; IDs stable |
| **Q47** | Sample approval | **Settled** | Translate ≤3 chapters, present 3-file bundle (§5.1.1); wait unless `--auto` |
| **Q48** | Preparation autonomy | **Settled** | No setup questionnaire; ask only on consequential ambiguity; `--auto` retains ambiguous passages |
| **Q49** | Resume by default | **Settled** | Bare invocation resumes saved range/stage; no `--resume` flag |
| **Q50** | Resume + ranges | **Settled** | Preserve original range until complete; then continue with remaining book |
| **Q51** | Runtime commands | **Settled** | `status`/`pause`/`export` + range selection (§10.2) |
| **Q52** | Output location | **Settled** | Readable `.ru.txt` beside the original |
| **Q53** | Russian defaults | **Settled** | Opinionated literary conventions (§6.1.1); no auto-Westernization of Chinese names/settings |
| **Q54** | Existing seeding | **Settled** | `--seed` aligns chapters, preserves prose, bootstraps memory (§5.1.1) |
| **Q55** | User edits | **Revised → Q67** | Live `glossary.tsv`/`style.md` edits → split ownership (§10.3) |
| **Q56** | Proofreading pass | **Settled** | Optional `--review` distinct from targeted repair (§8.3) |
| **Q57** | Token estimation | **Settled** | Offline heuristic + empirical calibration; no mandatory tokenizer dep |
| **Q58** | Python management | **Settled** | Python `>=3.12,<3.15`, `.python-version 3.13`, `uv` + `src/` layout + `uv.lock` |
| **Q59** | Runtime deps | **Settled** | Pydantic v2 + charset-normalizer; stdlib otherwise |
| **Q60** | Dev tools | **Settled** | pytest + Ruff + Hypothesis |
| **Q61** | TDD + seams | **Settled** | Agreed seams in §3.4; red-green per behavior; real SQLite/tmp dirs |
| **Q62** | SQLite durability | **Settled** | `DELETE` + `EXTRA`, one writer, short explicit transactions (§4.5) |
| **Q63** | Backups | **Settled** | Rotating `Connection.backup()` snapshots (§4.6) |
| **Q64** | Review checkpoints | **Settled** | Once per translation revision; per-pack checkpoint (§8.3) |
| **Q65** | Review order | **Settled** | Proofread each chapter before publishing/next chapter |
| **Q66** | Sample regen | **Settled** | Regenerate whole saved sample on rejection (§5.1.1) |
| **Q67** | Glossary sync | **Settled** | `glossary.tsv` generated; `glossary-overrides.tsv` user-owned (§10.3) |
| **Q68** | Seeded proofreading | **Settled** | Seeded chapters excluded from proofreading/regeneration |
| **Q69** | External eval | **Settled** | Always include copyable target-language prompt with bundle (§5.1.1) |

---

## 12. Empirical validation and implementation roadmap
1. **Windows Service Test:** Verify whether closing `omp` *and* closing the terminal keeps a `persist` Python service alive under the user's Windows terminal job-object policy.
2. **`omp -p --mode json` smoke check.** Confirm overlay settings and model identity. Capture successful prose, truncation, structured `yield` events with nested references, section assembly and rejection without a valid final result. Test with the selected `xingchi-1/*`, `opencode-go/*` and `z0/*` models.
3. **3-Chapter Fixture Experiments (`tmp/chapters-0001-0003.txt`):**
   - Run `Q24` A/B test (`[Cxxxx_Pxxx]` markers vs unmarked prose) to evaluate prose quality vs alignment reliability.
   - Measure actual ZH → RU character and token expansion ratios, memory-JSON output quality, startup latency per `omp` call, and glossary growth rate to calibrate `constants.py`.
4. **Python package via TDD (§3.4):** Build the agreed seams with red-green cycles, real temp SQLite/filesystem fixtures, recorded `omp` streams, and the §4.5 killed-writer crash-recovery test plus `DELETE+EXTRA` PRAGMA assertions.
5. **Optional Q12 pre-scan comparison:** A/B lazy incremental extraction against a 5–10 chapter hybrid pre-scan on glossary quality and continuity, only if the fixture runs suggest a gap.
6. **Skill Creation & Eval Loop (`skill-creator`):** Draft `.omp/commands/retranslator.md`, `.omp/skills/retranslator/`, save `evals/evals.json`, run parallel with-skill vs baseline test prompts, grade/benchmark (`aggregate_benchmark`), review via `generate_review.py`, iterate, and optimize `SKILL.md` description triggering.
