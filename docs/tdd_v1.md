# ReTranslator — Technical Design Document (TDD)

**Status:** Draft (Grilling in Progress — Rounds 1–4 settled; Round 5 Q38–Q47 & Round 6 topics pending confirmation)  
**Target Environment:** `omp` (`oh-my-pi`) on Windows (`win32 x64`), Python 3.x (`sqlite3` stdlib)  
**Project Root:** `C:\projects\_llm\ReTranslator`  
**Reference Runtime Source (Read-Only):** `C:\projects\_llm\oh-my-pi`  
**Methodology:** `skill-creator` + `grill-with-docs` (`grilling` + `domain-modeling`, closing with `grilling/spec-review.md` and ADR/glossary gates)

---

## 1. Handoff Summary & Current State

### 1.1 Where the Design Stands
- **Completed:** Rounds 1–4 (`Q1`–`Q37`, including user revisions on model flags, hierarchical summary constraints, FTS5/sqlite-vec deferral, SQLite source-of-truth, and removal of manual paragraph repair), plus deep read-only verification of `oh-my-pi` internals (`ServiceLife`, `PrintOutcome`, `PromptShape`) and inspection of the target novel.
- **No implementation code or skill files exist yet.** Only the sample UTF-8 test fixture (`tmp/chapters-0001-0003.txt`) has been created.
- **Resume Point:** Confirm or amend **Round 5 (`Q38`–`Q47`)**, settle **Round 6** remaining topics (literary rules, seeding existing translations, token estimation, exact CLI UX), pass `grilling/spec-review.md` + `domain-modeling` ADR/glossary gates, run empirical calibration experiments on the 3-chapter fixture, and build/evaluate the skill via `skill-creator`.

### 1.2 Verified Existing Workspace Assets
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
- **Unattended, resumable execution:** Process hundreds/thousands of chapters sequentially, checkpointing every unit to disk so interrupted or rate-limited runs resume cleanly without rework.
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
    U["/retranslator book.txt [options]"] --> M["Tier 1: Manager LLM (Interactive omp Session)"]
    M -->|"Inspect encoding, structure, noise"| P["Preparation (Bundled Helpers or book-specific prepare.py)"]
    P --> DB["Initialize book.db + style.md"]
    M -->|"Launch named omp service (persist mode)"| R["Tier 2: Python Runner (scripts/runner.py)"]
    M -.->|"Returns control; user may close omp"| U

    subgraph Sequential Loop per Pack
        R --> S["Load next pack + select glossary, memory, verbatim tail"]
        S --> T["Call 1: omp -p --mode json (translation-model) -> Literary Prose"]
        T --> V["Python Structural & Statistical Checks"]
        V -->|"Structural failure"| T2["Retry / Split Smaller Pack"]
        V -->|"Structural pass"| MM["Call 2: omp -p --mode json --output-schema (cheap-model)"]
        MM -->|"Issues flagged?"| RP{"Targeted Auto-Repair?"}
        RP -->|"Yes (<= 3 calls/pack)"| RA["Call 3: repair-model -> KEEP / REPLACE / ESCALATE"]
        RA -->|"REPLACE: refresh memory"| CM["Commit to book.db + Export TXT"]
        RP -->|"No"| CM
        RA -->|"KEEP / ESCALATE"| CM
    end

    R -->|"Unknown / persistent error"| STOP["Save diagnostics & halt cleanly"]
    STOP -.->|"Next /retranslator run"| M
```

### 3.2 Division of Responsibility
| Layer | Responsibilities |
| :--- | :--- |
| **Manager LLM** (interactive `/retranslator` session) | Inspect arbitrary TXT books (encoding, start/middle/end samples, chapter/volume markers, conversion ads vs author notes), author or run custom `prepare.py` when format is irregular, run sample quality check, start/inspect persistent runner service, diagnose unrecoverable/unknown errors on resume. |
| **Python Runner** (`scripts/runner.py`) | Load `book.db`, compute adaptive pack sizes, inject prompts, execute `omp -p --mode json` subprocesses, verify JSON completion invariants, match glossary terms, enforce additive-only glossary rules, trigger 3:1 summary merges, run structural/statistical checks, orchestrate bounded auto-repair, handle known transient/limit failures, regenerate UTF-8 TXT. |
| **Worker LLMs** (fresh stateless `omp -p` calls) | **Translator** (`--translation-model`): literary prose only.<br>**Memory Manager** (`--cheap-model`): structured JSON for new terms/aliases/facts, conflicts, L0 summary, active entity IDs, semantic issues.<br>**Repair Reviewer** (`--repair-model`): `KEEP` / `REPLACE` / `ESCALATE` on flagged paragraphs. |

### 3.3 Proposed Skill & Command Layout
```tree
.omp/
  commands/
    retranslator.md        # File slash command /retranslator using $ARGUMENTS
  skills/
    retranslator/
      SKILL.md             # Manager workflow & decision instructions (<500 lines)
      prompts/
        translate.md       # Stable system prompt for literary translator
        memory.md          # Stable system prompt for cheap memory manager
        summary_merge.md   # Stable system prompt for L(k) -> L(k+1) compression
        repair.md          # Stable system prompt for targeted repair reviewer
      schemas/
        memory.schema.json # JSON schema passed to omp --output-schema
        repair.schema.json # JSON schema for repair KEEP/REPLACE/ESCALATE
      config/
        overlay.yml        # omp --config overlay (disables internal retry/fallback/secrets redaction)
      scripts/
        constants.py       # Single module holding all tunable thresholds/constants
        prep_helpers.py    # Shared encoding, paragraph ID, packing, token-estimation helpers
        db.py              # SQLite schema & transactional CRUD / glossary export-import
        glossary.py        # Longest-match / English token matching, budget ranking, additive merge
        memory.py          # Hierarchical summary selection, 3:1 compression scheduler, recall lookup
        validate.py        # Structural paragraph-ID checks & rolling char-ratio statistics
        omp_client.py      # Subprocess wrapper for omp -p --mode json + completion invariants
        runner.py          # Main sequential orchestrator & resume/error state machine
        assemble.py        # Export clean UTF-8 translated book + TSV/JSON glossary sync
```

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
    glossary.tsv        # Human-editable glossary export / import artifact
    logs/               # Runner service stdout/stderr & failure diagnostics
  witch.ru.txt          # Assembled readable UTF-8 translation (updated incrementally)
```
*(Note: Confirm in Round 6 whether assembled TXT sits next to the original `books/witch.ru.txt` or inside `books/witch.retranslator/witch.ru.txt`.)*

### 4.2 SQLite as Single Source of Truth (`Q35`)
- **Why SQLite:** Thousands of glossary entries, alias mappings, chapter-stamped character facts, paragraph-level automated repairs with revision history, multi-level summaries, entity-to-chapter links, review queue, and atomic crash recovery make SQLite far cleaner than thousands of small files.
- **Consequence:** `witch.ru.txt` is a generated artifact overwritten whenever chapters commit or repair; persistent manual edits to prose must not be made directly in the exported TXT. Human vocabulary overrides are supported via `glossary.tsv` / `style.md` sync.

### 4.3 Core Relational Schema Blueprint
1. `book_meta`: `book_id`, `title`, `author`, `source_path`, `source_lang`, `target_lang`, `translation_model`, `cheap_model`, `repair_model`, `input_budget`, `output_budget`, `observed_token_ratio`, `observed_char_ratio`, `prep_metadata_json`, `status`.
2. `chapters`: `chapter_num` (PK), `source_title`, `translated_title`, `section_kind` (`chapter` | `prologue` | `epilogue` | `author_note` | `extra` | `logical_section`), `status` (`pending` | `in_progress` | `completed`), `packs_total`, `packs_done`.
3. `paragraphs`: `para_id` (PK, e.g. `C0255_P042`), `chapter_num`, `seq_in_chapter`, `source_text`, `pack_id`, `status` (`pending` | `translated` | `flagged` | `repaired`).
4. `translations`: `para_id` (FK), `mapped_range_end` (nullable, supports explicit merged paragraphs), `translated_text`, `revision` (integer), `is_current` (boolean), `model_used`, `created_at` — preserves pre-repair versions for inspection/undo.
5. `packs`: `pack_id`, `chapter_num`, `part_index`, `parts_total`, `start_seq`, `end_seq`, `status` (`pending` | `translated` | `validated` | `repaired` | `committed` | `failed`), `source_chars`, `target_chars`, `input_tokens`, `output_tokens`, `retries`, `last_error`.
6. `glossary`: `entity_id` (PK), `type` (closed set: `character` | `place` | `organization` | `title` | `ability` | `item` | `concept` | `other`), `source` (unique normalized), `target`, `notes`, `gender`, `speech`, `address_rules`, `first_seen_chapter`, `last_seen_chapter`, `occurrences`, `locked` (boolean), `pinned` (boolean).
7. `glossary_aliases`: `alias_id`, `entity_id` (FK), `source_alias` (unique), `target_alias`, `locked` (boolean).
8. `character_facts`: `fact_id`, `entity_id` (FK), `chapter_num`, `fact_text`, `created_at` (append-only chapter-stamped timeline, e.g., Ch 1: *Fourth prince*, Ch 350: *Crowned king*).
9. `glossary_conflicts`: `conflict_id`, `pack_id`, `chapter_num`, `entity_id` (nullable), `source_term`, `expected_target`, `observed_target`, `reason`, `status` (`open` | `resolved`).
10. `summaries`: `summary_id`, `level` (`-1` temp part summary | `0` chapter | `1+` compressed), `start_chapter`, `end_chapter`, `summary_text`, `token_count`, `is_active_head` (boolean — whether currently unmerged at top of tree; **all** historical summaries remain permanently stored in SQLite), `parent_summary_id` (nullable).
11. `chapter_entities`: `(chapter_num, entity_id)` indexed join table populated by the memory manager for relational historical lookup.
12. `review_queue`: `issue_id`, `pack_id`, `para_id`, `issue_type`, `severity`, `source_stage` (`structural` | `statistical` | `semantic` | `repair_escalated`), `reason`, `status` (`open` | `resolved`).

### 4.4 Search Strategy & Deferral of `FTS5` / `sqlite-vec` (`Q28`)
- **Glossary lookup in current source:** Python loads known `source` terms and `source_alias` values into memory and matches directly (Aho–Corasick if ever needed, plain longest-match first initially):
  - **Chinese:** Direct substring matching sorted **longest-first** so `罗兰·温布顿` does not trigger redundant partial hits for `罗兰` when overlapping.
  - **English:** Case-aware boundary matching handling possessives (`'s`, `s'`) and common plural forms.
- **Why `FTS5` was rejected/deferred:** Checked against SQLite docs (`https://www.sqlite.org/fts5.html`): default `unicode61` tokenizer lacks Chinese word segmentation, and `trigram` tokenizer explicitly returns **no matches for queries shorter than 3 Unicode characters**, failing on critical 2-character Chinese names (`罗兰`, `安娜`, `程岩`, `灰堡`).
- **Why `sqlite-vec` was deferred:** Requires extension loading + embedding model management; indexed `chapter_entities` handles returning-character historical lookups natively in vanilla SQLite. Both remain deferred until testing demonstrates concrete recall failures.

---

## 5. Book Preparation, Splitting & Budgeting

### 5.1 Hybrid Book Preparation (`Q43`–`Q44` Proposed)
Every TXT file is unique (raw web novel, Calibre EPUB→TXT, hard-wrapped text, unstructured prose). Rather than maintaining a brittle universal parser:
1. Manager inspects encoding (e.g., UTF-8, UTF-8-SIG, GB18030/GBK) and samples beginning, middle, and end of the file.
2. Manager distinguishes genuine content (chapters, volumes, prologues, epilogues, side stories, author notes, book synopsis/metadata) from conversion garbage (website ads/banners, repeated download links, generated TOC blocks, navigation footers).
3. Manager uses bundled `prep_helpers.py` (when standard pattern rules suffice) or generates a book-specific `<book>.retranslator/prepare.py` (when custom normalization/unwrapping is needed).
4. **Verification invariant:** Preparation reports excluded lines/sections and verifies all intended source content is loaded in exact original order into `chapters` + `paragraphs` in `book.db`.

### 5.2 Immutable Paragraph & Chapter Identity
- Every source paragraph receives an immutable ID independent of pack boundaries: `C0255_P042` (or sequential logical section IDs when a book has no chapter headings).
- **Chapter independence (`Q45` proposed):** Do **not** merge multiple short chapters into a single translation pack by default; keep 1 chapter = 1 pack unless oversized. This keeps L0 summaries, `chapter_entities`, repair ranges, and progress clean and atomic.

### 5.3 Working Token Budgets & Adaptive Sizing (`Q19`)
- Default translator working budgets: `--input 16k`, `--output 16k` (independent of model max context like 1M, keeping context focused).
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
   - Outputs **unrestricted literary prose** (no JSON, no XML glossary generation, no commentary) with temporary paragraph markers (`[C0255_P042]`) — subject to Round 6 / empirical A/B check (`Q24`) verifying markers do not degrade prose quality.
2. **Deterministic Python Validation:**
   - Verify `omp` JSON stream completion invariants (Section 9.2).
   - Verify structural paragraph ID coverage (missing, duplicate, out-of-order, empty; explicit merged ranges allowed) and compute non-whitespace char ratio.
   - On structural failure or `stopReason == "length"`: retry or split smaller pack automatically.
3. **Call 2 — Memory Manager (`--cheap-model` with `--output-schema schemas/memory.schema.json`):**
   - Combines summary generation + glossary extraction + semantic issue flagging in **one** call (saves reading source + translation twice).
   - Inputs: source pack, accepted translation, relevant existing glossary, instructions (`prompts/memory.md`).
   - Returns structured JSON: `new_terms`, `new_aliases`, `character_updates`, `conflicts`, `summary` (L0 or temporary part summary), `active_entity_ids`, `issues` (`paragraph`, `type`, `severity`, `reason`).
4. **Call 3 (Conditional) — Targeted Auto-Repair (`--repair-model` with `--output-schema schemas/repair.schema.json`):**
   - Triggered only when structural/statistical/semantic issues warrant review (capped at `MAX_REPAIR_CALLS_PER_PACK = 3`; adjacent issues batched).
   - Returns `KEEP` / `REPLACE` (+ corrected prose) / `ESCALATE`.
   - If `REPLACE` alters meaning or terms, refresh affected memory proposal before committing transaction to `book.db`.
5. **Commit & Export:** Write paragraphs/translations/glossary additions/conflicts/summary/entity-links atomically to `book.db`, run 3:1 summary compression if over threshold, regenerate `<book>.ru.txt` and `glossary.tsv` if updated.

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
- **Discovery mode:** Lazy incremental extraction during translation by default (`Q12`); optional hybrid 5–10 chapter pre-scan kept open for evaluation.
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
  - **Compression guardrails:** Target **`0.33` (accepted ~20–50% range)** for L0 creation and compression; **less rigid lower/ratio guardrails for L1+** (already compressed), while enforcing **`SUMMARY_MAX_TOKENS = 600`** (`500` max / `350` target for L0) so levels do not bloat geometrically.
  - **Lossless storage:** Original L0..Ln summaries remain permanently in `book.db`; compression only updates active head selection.
- **Prompt Selection & Soft Geometric Allocation:**
  - Soft geometric priority shares across active unmerged heads (e.g., ~50% L0, ~25% L1, ~12.5% L2, ~6.25% L3, ~6.25% L4+), redistributing unused space and preferring complete summaries.
  - **Tree consistency invariant:** Never include both a parent summary and any of its descendants in ordinary `<history>`.
  - **Returning character historical recall:** Using `chapter_entities`, retrieve up to ~2 historical summaries for characters absent from recent chapters (skipping ubiquitous protagonists), capped strictly at **`HISTORICAL_RECALL_MAX_TOKENS = 500`** total so returning minor characters never crowd out recent history or source text.

### 7.3 Centralized Tunable Constants (`scripts/constants.py`)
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
```

---

## 8. Validation, Omission Detection & Automated Repair

### 8.1 Three Complementary Validation Layers (`Q16`, `Q25`)
1. **Structural Coverage (Python):** Verify every assigned input paragraph ID (`[C0255_P042]`) appears once in order (allowing explicit merged-range markers), non-empty, with no duplicates. Structural failures trigger **automatic retry / smaller split**.
2. **Statistical Length Baseline (Python):** Track non-whitespace character ratio $r_i = \text{target\_chars}_i / \text{source\_chars}_i$ via rolling median over accepted packs. Flag pack-level outliers outside `[0.65, 1.50]` (band to calibrate in testing; do not alert on individual short dialogue lines).
3. **Semantic Coverage (`--cheap-model`):** Report missing info, untranslated passages, accidental summarization, invented paragraphs, abrupt truncation, and recurring name mismatches.

### 8.2 Automated Targeted Repair (`Q32`–`Q34`, Revised)
- **Automated only:** Manual user repair by paragraph ID was explicitly dropped.
- **Window:** Flagged paragraph(s) + **`REPAIR_CONTEXT_PARAGRAPHS = 2`** neighboring paragraphs before and after (plus full merged span if applicable). Adjacent flagged paragraphs are grouped into one repair request.
- **Cap:** Maximum **`MAX_REPAIR_CALLS_PER_PACK = 3`**. If widespread issues exceed 3 calls, escalate the pack to `review_queue` without exhausting quota.
- **Decisions & Severity:**
  - `KEEP` → accept current prose.
  - `REPLACE` → save new revision in `translations`, keep prior revision for audit/rollback, refresh memory/glossary proposals if altered.
  - `ESCALATE` → record in `review_queue` and continue (`Q34`: unresolved *semantic* warnings escalate & proceed; unresolved *structural* failures stop execution).

---

## 9. `oh-my-pi` Runtime Findings & Error Policy (Verified in Source)

*(All paths below verified read-only against `C:\projects\_llm\oh-my-pi` during this session.)*

### 9.1 Persistent Background Service Lifetime (`ServiceLife`)
- **Problem with plain `&` / `nohup`:** Interactive `omp` kills unregistered leftovers on session end (`packages/coding-agent/src/session/leftover-processes.ts:94-104`, `exec/session-processes.ts:194-196`) and disposes plain bash jobs (`session/agent-session.ts:8262-8268`).
- **Solution — Named Service in `persist` Mode:**
  - Manager starts `runner.py` via `bash` tool with `name: "retranslator-<slug>"` (1–48 chars `[A-Za-z0-9][A-Za-z0-9._-]`, `tools/bash.ts:549-570`, `launch/services.ts:462-465`).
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
      # plus "--output-schema", schema_path ONLY for memory/repair JSON calls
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
  4. Final assistant output non-empty (and valid JSON matching schema when `--output-schema` used; replicate narration handling if needed per `ai/src/utils/narration.ts:10-19`).
  5. Served `assistant.provider` and `assistant.model` match requested model (`ai/src/types.ts:1695-1756`).
  6. No `retry_fallback_*` or `model_changed` events (`agent-session-events.ts:78-110`).
- **5 Verified Prompt/CLI Hazards Avoided by This Invocation:**
  1. **No positional args / `@file`:** Stdin + positional merge (`cli/initial-message.ts:31-44`); whitespace-only stdin silently exits `0` without calling model (`main.ts:377-379`) → runner asserts non-empty stdin.
  2. **Slash-command hijack:** Positional messages starting with `/compact`, `/skill:...` dispatch locally (`print-mode.ts:373-411`); stdin is immune (`initial-message.ts:47-49`).
  3. **`--system-prompt` file hijack:** Newline-free string is checked as a file path (`system-prompt.ts:312-336`) → pass real file path (`prompts/*.md`) + `--append-system-prompt ""` to block `APPEND_SYSTEM.md`.
  4. **Flag errors:** Never combine `--no-tools` with `-e`/`--extension`/`--hook` (`cli/args.ts:302-304`); keep argv list explicit (`args.ts:224-235`).
  5. **Secrets redaction:** `secrets.enabled` defaults to `auto` (`secrets/settings.ts:16-37`), which could mask token-shaped strings in prose → set `secrets.enabled: off` in `overlay.yml`.
- **Residual context note:** `omp` always appends a small `<project-context>` (`<workstation>` + non-subagent `<critical>` block, `system-prompt.ts:1223-1229`). Using `--cwd <empty dir>` keeps this minimal and static for prompt caching. (`NULL_PROMPT=true` strips all system text, left unchosen unless needed.)

### 9.3 Three-Tier Error Policy (`Q17`, `Q34`, `Q39`)
| Tier | Failure Type | Action |
| :--- | :--- | :--- |
| **1 — Python Auto-Recover** | Network timeout / transient 5xx; rate-limit / quota pause (`Q17`); `stopReason: "length"` truncation; missing/bad paragraph IDs; malformed memory JSON | Bounded retry (transient); wait for reliable reset timestamp or save & pause cleanly (quota — **never** switch to paid API); split smaller pack (`length`); retry pack (structural) or memory call only (JSON) |
| **2 — Escalate & Continue** | Semantic warnings, glossary conflicts, repair calls > `MAX_REPAIR_CALLS_PER_PACK = 3` | Record in `review_queue` / `glossary_conflicts` in `book.db` and advance |
| **3 — Halt for Manager LLM** | Auth error, unexpected CLI/provider error, repeated structural failure after retries | Save exact stdout/stderr/NDJSON diagnostics + state in `book.db` & `logs/`, stop cleanly so next `/retranslator` Manager LLM inspects and resolves |

---

## 10. Model Selection & CLI Interface

### 10.1 Exact Model Identifiers (From User's `models.yml`)
Pass exact `omp` selectors (including optional `:effort[:speed]` suffixes); **no generic `--model` flag and no named model profiles (`Q27`, `Q30`, `Q42`)**:
- Known user models: `xingchi-1/gpt-6.1-sol` (1M/16k), `xingchi-1/gpt-6.3-astra` (1M/16k), `opencode-go/deepseek-v4.1-flash` (1M/32k), `opencode-go/muse-ember-1.1-free` (1M/32k), `z0/glm-5.3-flash` (300k/32k).
- **Flags (proposed `Q42`):**
  - `--translation-model <id>` — required when initializing a new book; persisted in `book.db`.
  - `--cheap-model <id>` — memory extraction, summaries, compression, semantic issue scan (defaults to `--translation-model`).
  - `--repair-model <id>` — targeted auto-repair (defaults to `--translation-model`).
- **Other settled / proposed flags:** `--to <lang>` (default `ru`), `--input <budget>` (default `16k`), `--output <budget>` (default `16k`), `--chapters <range>` (proposed `Q46`), `--auto` (skip sample approval checkpoint, proposed `Q47`), `--review` (optional proofreading pass from `Q5`).

---

## 11. Complete Decision Ledger (Rounds 1–4 + Inline Revisions)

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
| **Q8** | Seeding | **Settled** | Accept pre-existing translated chapters or glossary as starting reference *(mechanics in Round 6)* |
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
| **Q21** | Storage | **Revised → Q35** | `book.db` SQLite as canonical source of truth + generated readable TXT + `glossary.tsv` export/import |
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
| **Q36** | Workspace dir | **Settled** | `<book>.retranslator/` sibling directory per book (`book.db`, `style.md`, `prepare.py`, `glossary.tsv`, `logs/`) |
| **Q37** | Background run | **Researched → Q38** | Verified `omp` `persist` service mode survives interactive exit (Windows terminal job-object caveat to test) |

---

## 12. Open Questions & Next-Session Action Plan

### 12.1 Pending Round 5 Questions (Awaiting User Answer)
| # | Topic | Assistant's Recommended Default |
| :--- | :--- | :--- |
| **Q38** | Persistent execution | Launch `runner.py` as a named `omp` service in `persist` mode; allow closing interactive `omp`. |
| **Q39** | Unexpected errors | Automate predictable retries/pauses; stop on unknown errors with saved diagnostics for Manager LLM on next `/retranslator`. |
| **Q40** | Context allocation | Soft geometric memory priority (50% L0, 25% L1, 12.5% L2…), 4 protected L0s, 500-tok recall cap, no parent+descendant overlap, centralize constants. |
| **Q41** | Prompt format | 1 static Markdown system prompt + 1 dynamic XML/Markdown stdin user message per role (`translate` prose, `memory` JSON, `repair` JSON). |
| **Q42** | Model CLI args | `--translation-model` (req. new book), `--cheap-model`, `--repair-model` (default: translation model); no `--model` or profiles. |
| **Q43** | Hybrid preparation | Manager inspects each TXT, uses bundled helpers or generates book-specific `prepare.py`. |
| **Q44** | Source cleanup | Auto-strip obvious conversion ads/TOC/nav links; keep author notes, prologues, epilogues, metadata; report excluded items. |
| **Q45** | Chapter independence | Keep chapters independent per pack by default (do not merge short chapters; only split oversized ones). |
| **Q46** | Chapter range | Support `--chapters 1-10` / `--chapters 101-150` (warn when starting mid-book without prior memory). |
| **Q47** | Initial sample gate | For new books, translate 3 sample chapters first and present TXT + glossary + token stats for approval (`--auto` skips). |

### 12.2 Round 6 Topics Still to Grill
1. **Literary translation & Russian localization rules:** Pinyin (`程岩 → Чэн Янь`) vs Westernized fantasy transliteration (`罗兰·温布顿 → Роланд Уимблдон`), dialogue punctuation (`— …`), honorifics/titles, `ё` policy, measure units, `style.md` defaults.
2. **Existing translation & glossary seeding (`Q8`):** Accepted file formats (glossary TSV/JSON, aligned parallel TXT, partial RU + raw ZH matching), `locked` state on seeded entries, bootstrapping initial L0 summaries.
3. **Command UX & Sync Mechanics:** `/retranslator status|pause|resume|export`, exact path of assembled `.ru.txt`, how user edits to `glossary.tsv` or `style.md` sync into `book.db`, and whether `Q5 --review` full proofreading pass remains distinct from `--repair-model`.
4. **Offline Token Estimation:** Heuristic / tokenizer strategy in Python for CJK vs Cyrillic/Latin before calling `omp`.
5. **`grilling/spec-review.md` & `domain-modeling` Closure:**
   - Verify Closed Sets, Precedence rules (glossary match/injection, repair escalation, error tiers), State Matrix (retry, rate-limit cooldown, `length` split, structural vs semantic failure), Identity (`Cxxxx_Pxxx`, entity collisions), and Phase Boundaries (`prepare -> pack -> translate -> validate -> memory -> repair -> commit -> assemble`).
   - Apply ADR and glossary gates (`domain-modeling/ADR-FORMAT.md`).

### 12.3 Empirical Validation & `skill-creator` Roadmap (After Grilling Closes)
1. **Windows Service Test:** Verify whether closing `omp` *and* closing the terminal keeps a `persist` Python service alive under the user's Windows terminal job-object policy.
2. **`omp -p --mode json` Smoke Check:** Confirm `--config overlay.yml` disables retry/fallback/secrets-redaction cleanly and verify `assistant.provider`/`model` and `stopReason: "length"` detection on real models (`xingchi-1/*`, `opencode-go/*`, `z0/*`).
3. **3-Chapter Fixture Experiments (`tmp/chapters-0001-0003.txt`):**
   - Run `Q24` A/B test (`[Cxxxx_Pxxx]` markers vs unmarked prose) to evaluate prose quality vs alignment reliability.
   - Measure actual ZH → RU character and token expansion ratios, memory-JSON output quality, startup latency per `omp` call, and glossary growth rate to calibrate `constants.py`.
4. **Skill Creation & Eval Loop (`skill-creator`):** Draft `.omp/commands/retranslator.md`, `.omp/skills/retranslator/`, save `evals/evals.json`, run parallel with-skill vs baseline test prompts, grade/benchmark (`aggregate_benchmark`), review via `generate_review.py`, iterate, and optimize `SKILL.md` description triggering.
