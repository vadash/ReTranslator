# ReTranslator — Technical Design Document v2 (TDD v2)

**Status:** Implementation-ready design specification (reconciles V1 Q1–Q69 with V2 decisions Q70–Q156, three research reviews, and nine live Windows prototypes). Production code, skill packaging, and full-novel runs remain out of scope for this document.  
**Target Environment:** `omp` (`oh-my-pi`) on Windows (`win32 x64`), Python `>=3.12,<3.15` (`.python-version 3.13`) with `uv` and standard-library `sqlite3`  
**Project Root:** `C:\projects\_llm\ReTranslator`  
**Reference Runtime Source (Read-Only):** `C:\projects\_llm\oh-my-pi`  
**Prior Design (Archived in git history):** [`docs/tdd_v1.md` at `96fdaf5`](https://github.com/vadash/ReTranslator/blob/96fdaf5/docs/tdd_v1.md)  
**Domain Vocabulary:** [`GLOSSARY.md`](../GLOSSARY.md) (`Alias mapping`, `Sample approval`, `Targeted repair`, `Proofreading`)  
**Decision Priority Order:** Literary quality → Continuity → Unattended reliability → Inference cost and speed  

---

## 1. Scope, Evidence Classification & Changes from V1

### 1.1 Product Goals & Explicit Non-Goals
ReTranslator is a reusable `omp` skill, `/retranslator` file slash command, and local Python runner for unattended, resumable translation of long-form novels (thousands of chapters) through the user's configured `omp` providers and subscriptions.

**Core goals (preserved from V1 Q1–Q8 and Q70–Q77):**
- **Primary optimization:** Chinese → Russian literary fantasy translation; also supports English → Russian and other language pairs via source auto-detection and `--to <lang>` (default `ru`).
- **Literary quality first:** Natural target-language prose preserving meaning, character voice, humor, atmosphere, ambiguity, and deliberate repetition; forbids summarization, invented facts, silent omissions, and unnecessary censorship.
- **Unattended, resumable execution:** Sequential chapter processing with deterministic checkpoint recovery after interruption, quota waits, or console closure.
- **Strict `omp`-only inference:** Local Python handles preparation, sectioning, budgeting, glossary matching, validation, storage, and export. Python never calls an LLM API directly and never performs automatic paid fallback or silent model switching.
- **Incremental reading:** Maintain an up-to-date readable UTF-8 `.ru.txt` (or `.<lang>.txt`) file alongside the untouched original TXT.
- **Continuation support:** Accept pre-existing translated chapters (`--seed`) and starting glossaries (`--seed-glossary`), preserving seeded prose verbatim.

**Explicit non-goals (current scope):**
- Production code, packaging, full-book translation runs, and production benchmarks (outside this spec).
- Modifying the read-only `oh-my-pi` checkout (historical V1 is archived in git history at `96fdaf5`).
- Direct inference API calls, automatic paid/model fallback, EPUB generation, `omp` TypeScript extensions, parallel chapter translation, manual paragraph repair UX, `FTS5`, and `sqlite-vec`.

### 1.2 Epistemic Separation: Measured Behavior vs. Design Decisions vs. Provisional Calibration
This design strictly separates three categories of claims so implementers know what is verified, what is a product commitment, and what requires implementation-time calibration:

| Category | What belongs here | Examples in this spec |
| --- | --- | --- |
| **Observed / Measured** | Directly observed on Windows (`win32 x64` build 26100, `omp` 19.6.1) or cited from primary research; explicitly bounded by trial scale. | `persist` service surviving `ctx.shutdown()` and `WM_CLOSE` on PowerShell 7 `conhost`; HY4 exiting `0` on `stopReason: "length"` and failing drafting with 16k reasoning loops; blind rankings favoring compact Russian guidance, unmarked prose, matched earlier dialogue, independent literary revision (all 3 fresh chapter pairs, +52% calls), and DeepSeek drafting + Muse editing/memory/alignment. |
| **Design Decision** | Product rules chosen by the developer with explicit tradeoffs and acceptance criteria. | Source-order information cutoff + book-wide **Alias mapping** spellings (Q83–Q92); disposable **Sample approval** (Q93–Q101); chapter-level Draft and **Proofreading** checkpoints (Q102–Q109); default Draft → **Proofreading** (`--no-review` opt-out); disk-only `glossary-overrides.tsv` overlay; OS `runner.lock` and direct `mode=ro` exports. |
| **Provisional Calibration** | Tunable thresholds, lane budgets, retry caps, and unmeasured checks kept in `constants.py` and governed by reversal criteria (§7.4). | 600 CJK-equivalent source units/section; `0.75` output safety factor; 4 reserved lane token caps (`~2,000` / `~1,500–2,000` / `~1,000` / `~1,500`); retry counts (`5` transient, `3` structured/alignment); Q140 surface-defect false-positive rate; 1,500-chapter plot recall with `L0`-only summaries; automatic speaker attribution accuracy. |

Three-chapter and short-excerpt trials **cannot** establish 1,500-chapter reliability, billing multipliers, or long-range plot recall. Residual uncertainties are listed explicitly in §10.2.

### 1.3 Material Changes from `docs/tdd_v1.md`
Every V1 mechanism challenged and replaced in V2 is listed below with its deciding ticket and evidence.

| Area & V1 Reference | V1 Mechanism | V2 Mechanism | Evidence & Deciding Ticket |
| --- | --- | --- | --- |
| **Default pipeline** (V1 §6.1, §8.3; Q5, Q20, Q56, Q64–Q65) | Direct draft + combined memory/semantic scan + targeted repair default; optional `--review` proofreading pass on top. | **Draft → Proofreading** (unified independent literary revision) is the default; `--no-review` opts out to direct draft + narrow repair. No third full-chapter pass. | Independent revision won screening and all 3 fresh chapter pairs (+52% calls, within 3× budget); V1 scan+repair matched direct in 6/8 scenes and caused a major omission in Ch. 3. [Compare translation and revision workflows on the same text](https://github.com/vadash/ReTranslator/issues/15#issuecomment-7717778451), [Compare independent revision and direct translation on fresh chapters](https://github.com/vadash/ReTranslator/issues/21#issuecomment-7720674208), [Choose the translation pipeline and its failure rules](https://github.com/vadash/ReTranslator/issues/16#issuecomment-7757174597). |
| **Coverage & omission checks** (V1 §6.1, §8.1; Q16, Q24) | Echoed `[Cxxxx_Pxxx]` paragraph IDs inside prose + rolling non-whitespace char ratio `[0.65, 1.50]`. | **Unmarked literary prose** with natural Russian paragraph breaks + independent structured single-object source alignment after drafting and after revision. Char ratio demoted to zero-inference advisory diagnostic. | Unmarked prose won both blind rounds; 3–7% planted omissions passed V1's char ratio and ID checks missed dropped continuations/hidden range losses; Muse alignment caught planted drops and exposed Ch. 500 section duplication. [Compare marked and unmarked literary prose](https://github.com/vadash/ReTranslator/issues/13#issuecomment-7712368142), [Test cheaper models in shortlisted translation workflows](https://github.com/vadash/ReTranslator/issues/20#issuecomment-7733802876), [Choose the translation pipeline and its failure rules](https://github.com/vadash/ReTranslator/issues/16#issuecomment-7757174597). |
| **Model CLI flags & role split** (V1 §10.1; Q18, Q30, Q42) | `--translation-model`, `--cheap-model` (default: translation), `--repair-model` (default: translation). | `--translation-model` (drafting), `--editor-model` (default: translation; proofreading & **Targeted repair**), `--cheap-model` (default: editor; memory, alignment, continuity checks). | Reference trials proved DeepSeek drafting + Muse editing/memory/alignment beat All-DeepSeek/HY4 and All-Muse; HY4 failed drafting and structured calls repeatedly. Two flags now cover the winning split. [Test cheaper models in shortlisted translation workflows](https://github.com/vadash/ReTranslator/issues/20#issuecomment-7734016946), [Choose the translation pipeline and its failure rules](https://github.com/vadash/ReTranslator/issues/16#issuecomment-7757174597). |
| **Russian drafting guidance** (V1 §6.1.1; Q53) | General Russian literary defaults only. | Retains V1 defaults and freezes a compact Russian Humanizer paragraph inside every drafting prompt. | Both blind rounds preferred drafts with the compact paragraph (better address stability and verbal echoes, no systematic harm). [Test Russian Humanizer guidance on matched passages](https://github.com/vadash/ReTranslator/issues/19#issuecomment-7710623872). |
| **Story memory & context allocation** (V1 §5.3, §7.2; Q14, Q23, Q29, Q31, Q40) | Flat history pool + 3:1 recursive `L1+` summary compression tree + `<historical_recall>` summary fetch. | **Four reserved context lanes**: (1) Glossary/aliases/facts, (2) Protected previous-chapter ending, (3) Source-matched earlier Russian dialogue (`dialogue_records`), (4) Recent `L0`-only summaries (4–6 contiguous chapters). `L1+` tree deferred. | Primary research found stronger evidence for glossaries/recent prose than far-back compression; matched dialogue preserved returning familiar register in Ch. 478; flat pooling starved previous endings in Ch. 208 & 613. [Find evidence for continuity across distant chapters](https://github.com/vadash/ReTranslator/issues/5), [Compare ways to preserve names and character voice](https://github.com/vadash/ReTranslator/issues/14#issuecomment-7713779734), [Choose the translation pipeline and its failure rules](https://github.com/vadash/ReTranslator/issues/16#issuecomment-7757174597). |
| **Future alias visibility** (V1 §7.1; Q12–Q15, Q22, Q29) | All future aliases excluded when backfilling earlier chapters. | **Alias mapping** spellings are available book-wide (`source_alias → target_alias`) while identity links (`link_chapter_num < N`), profiles, facts, dialogue, and summaries remain strictly source-ordered (`< N`). | Prevents spelling drift during out-of-order backfill without leaking later identity reveals. [Define what earlier chapters may know](https://github.com/vadash/ReTranslator/issues/7#issuecomment-7708056572). |
| **Sectioning & output sizing** (V1 §5.2, §5.4; Q19, Q45) | One pack per chapter by default; visible-token expansion ratio (`0.85` headroom). | Chapter stays the commit/memory/revision unit, but **balanced paragraph-boundary sectioning** (~600 CJK-equivalent units) is standard, with a **one-way downward cap** calibrated on total reported output tokens (including reasoning) at `0.75` safety factor, and immediate halving on `length`. | Whole chapters (1,269–2,930 source chars) repeatedly truncated due to reasoning overhead (DeepSeek at 32k output tokens; HY4 at 16k output tokens). [Compare translation and revision workflows on the same text](https://github.com/vadash/ReTranslator/issues/15#issuecomment-7717393662), [Test cheaper models in shortlisted translation workflows](https://github.com/vadash/ReTranslator/issues/20#issuecomment-7722093940), [Choose the translation pipeline and its failure rules](https://github.com/vadash/ReTranslator/issues/16#issuecomment-7757174597). |
| **Continuity checks & Targeted repair** (V1 §8.2; Q25, Q32–Q34) | Blanket semantic scan triggering unverified targeted repair. | Four focused continuity checks (chapter lookback for place stems, pause-aware name spelling, speaker→addressee register tracking, focused source review) + provisional surface-defect check (Q140) → **alignment-gated** narrow **Targeted repair** with advisory fallback. | Caught Ch. 1 and Ch. 83 place splits (with Ch. 248 demonstrating short-first lookback retrieval), Ch. 478 paused-name consonant loss, Ch. 209–210 & 478 address drift, and prevents repair-induced omissions like screening Ch. 3. [Test continuity checks for recurring names and forms of address](https://github.com/vadash/ReTranslator/issues/22#issuecomment-7731512005), [Choose the translation pipeline and its failure rules](https://github.com/vadash/ReTranslator/issues/16#issuecomment-7757174597). |
| **Structured `omp` worker assembly** (V1 §9.2) | Python reconstructs incremental `yield` sections. | Require **one complete `yield` object**; reject sectioned `yield` and retry with single-object instruction within stage budget. | All 3 tested models produced complete nested `$ref` objects in one turn; duplicating `omp`'s section/supersession rules in Python adds failure surface without net benefit. [Check worker completion and structured output in omp](https://github.com/vadash/ReTranslator/issues/11#issuecomment-7709153996). |
| **Sample approval & isolation** (V1 §5.1.1; Q47, Q66) | Sample written into `book.db` (tagged `sample_batch_id`), reused in production, swapped via `presample.db`/`staging.db` multi-table reconciliation. | **Disposable preview** built in `sample/build.db` → atomic `os.replace` to `sample/sample.db`; zero sample rows in `book.db`. One-time **Sample approval** authorizes fresh production translation; `--auto` skips sample generation completely. | Eliminates `sample_batch_id` across 8 tables and complex rollback/reconciliation; developer accepted up to 3 re-translated chapters. [Set the boundary for sample approval and replacement](https://github.com/vadash/ReTranslator/issues/8#issuecomment-7708417962), [Choose the smallest reliable storage and runner design](https://github.com/vadash/ReTranslator/issues/17#issuecomment-7765045952). |
| **Checkpoints, pause & export failure** (V1 §4.5, §9.3, §10.2; Q50, Q64) | Per-pack `draft_payload` / `draft_stage` checkpoints; per-pack proofreading; pause between packs; halt on publication failure; runner-routed live export; persisted retry counts. | **Chapter-level** Draft (Tx 1) and **Proofreading** (Tx 2) checkpoints; pause between chapter operations (or immediately during quota wait); locked export logs stale output and **continues** translation; direct `mode=ro` `status`/`export`; in-memory per-run retry counters. | Fewer checkpoints and simpler recovery with bounded replay cost (at most one unfinished chapter operation); locked Windows TXT files no longer block unattended translation. [Decide which work must survive interruption](https://github.com/vadash/ReTranslator/issues/9#issuecomment-7708557744), [Choose the smallest reliable storage and runner design](https://github.com/vadash/ReTranslator/issues/17#issuecomment-7765045952). |
| **Storage schema & concurrency** (V1 §4.3, §9.1, §10.2–10.3; Q67) | 12 tables including `packs`, `translations` revisions, `summaries` tree, `base_*`/`inactive` override shadow columns; Manager-only concurrency check and Manager-deleted `pause.request`. | 11 streamlined tables: chapter `draft_prose`/`final_prose`, `dialogue_records`, `link_chapter_num`, `section_calibration`; **disk-only** `glossary-overrides.tsv` overlay; OS `runner.lock` (`msvcrt.locking`), `runner.status.json`, runner-consumed `pause.request`. | Removes 6 subsystems (packs, revisions, `L1+` tree, sample batches, shadow overrides, runner export IPC) while hardening Windows multi-process safety. [Choose the smallest reliable storage and runner design](https://github.com/vadash/ReTranslator/issues/17#issuecomment-7765045952). |

---

## 2. High-Level Architecture, Package Layout & Dependencies

### 2.1 Chosen Architecture: Two-Tier Skill + Persistent Python Runner
ReTranslator preserves V1's two-tier architecture: an interactive **Manager LLM** (`/retranslator`) paired with a detached persistent **Python runner** (`python -m retranslator`) that spawns fresh stateless `omp -p --mode json` worker processes per call. Pure `SKILL.md` orchestration bloats context across 1,500 chapters, and an `omp` TypeScript extension adds coupling without solving deterministic storage or SQLite transactions.

```mermaid
flowchart TD
    U["/retranslator book.txt [options]"] --> M["Manager checks omp ps + runner.lock + runner.status.json"]
    M -->|Live runner| S["Report live status (never replace active service)"]
    M -->|New book| P["Prepare source (+ optional --seed / --seed-glossary)"]
    M -->|Existing idle/paused/halted| G{"Sample approval needed?"}
    P --> G
    G -->|Pending & not --auto| SB["Build disposable sample/build.db -> sample/sample.db + 3-file bundle"]
    SB --> W["Present bundle + copyable eval prompt; wait for Sample approval"]
    W -->|Rejected| SB
    W -->|Approved| R["Start/resume persistent runner (hold=persist)"]
    G -->|Approved or --auto| R
    R --> N["Select next unfinished chapter in range"]
    N -->|translation_status=pending or needs_regen| D["Draft sections + Draft source alignment"]
    D -->|Valid| T1["Tx 1: Commit draft_prose + draft_alignment"]
    T1 -->|Default mode| PR["Independent literary revision + Revision alignment + Memory + Continuity/Surface checks + Alignment-gated Targeted repair"]
    T1 -->|--no-review| NR["Memory + Continuity/Surface checks + Alignment-gated Targeted repair -> Atomic Draft+Final commit"]
    N -->|translated & proofread_status=pending & review active| PR
    PR --> T2["Tx 2: Commit final_prose + final_alignment + memory + summary_l0"]
    T2 --> PUB["Publish readable TXT + glossary.tsv (retry later if Windows locked)"]
    NR --> PUB
    PUB -->|Pause requested or quota wait| PAUSE["Exit paused / wait for quota_reset_at"]
    PUB -->|More chapters| N
    PUB -->|Range complete| DONE["Mark idle and report output path"]
```

### 2.2 Division of Responsibility

| Layer | Responsibilities |
| --- | --- |
| **Manager LLM** (interactive `/retranslator` session) | Inspect source TXT encoding and structure; separate story text from ads/commentary (§4.1); run bundled `prepare` or generate book-specific `prepare.py`; present the disposable sample bundle and apply user critique to `glossary-overrides.tsv`/`style.md`; check `omp ps` + `runner.lock` before launching a `persist` service; diagnose saved halts on resume. Never writes `book.db` while a runner holds `runner.lock`. |
| **Python runner** (`python -m retranslator`) | Hold `runner.lock`; enforce SQLite durability, source-order `< N` context rules, disk-only override overlays, adaptive sectioning, `omp` completion validation, structural halt gates, alignment-gated **Targeted repair**, atomic checkpoints, rotating verified backups, and atomic file publication. |
| **Worker LLMs** (fresh stateless `omp -p` calls) | **Translator** (`--translation-model`) drafts unmarked literary prose; **Editor** (`--editor-model`) performs independent full-chapter **Proofreading** (sectioned output) and narrow **Targeted repair**; **Cheap Utility** (`--cheap-model`) performs structured source alignment, memory/dialogue extraction, the four continuity checks (§5.4), Q140 surface checks, and focused source review. |

### 2.3 Skill, Command & Python Package Layout
```tree
.omp/
  commands/
    retranslator.md        # File slash command /retranslator using $ARGUMENTS
  skills/
    retranslator/
      SKILL.md
      .python-version      # 3.13
      pyproject.toml
      uv.lock
      src/retranslator/
        __init__.py
        __main__.py        # CLI argument parser and command dispatch
        runner.py          # Chapter loop, runner.lock, status JSON, pause/quota handling
        prepare.py         # Codec probing, cleanup, chapter/paragraph extraction
        seed.py            # --seed alignment + memory extraction; --seed-glossary import
        sample.py          # Disposable sample/build.db -> sample/sample.db + 3-file bundle
        sectioning.py      # Script-weighted token estimation, adaptive balanced sectioning
        context.py         # Four reserved context lanes + < N cutoff + Q88 alias visibility
        glossary.py        # Longest-match lookup, disk-only override overlay, orphan pruning
        translation.py     # Draft sections + unmarked prose assembly
        alignment.py       # Independent structured source alignment + structural invariants
        review.py          # Proofreading (independent revision), continuity/Q140 checks, Targeted repair
        memory.py          # Structured memory + source-verified dialogue_records extraction
        omp_client.py      # omp -p --mode json invocation, overlay.yml, completion checks
        store.py           # SQLite writer/mode=ro reader, schema, explicit transactions, backups
        export.py          # Atomic TXT + glossary.tsv publication + manual mode=ro export
        constants.py       # Centralized measured & provisional thresholds
        contracts.py       # Strict Pydantic v2 structured output models
        prompts/           # Static Markdown system prompts per worker role
        config/overlay.yml # Disables omp retry, fallback, advisor, compaction, redaction
      tests/
        fixtures/
        test_prepare_seed.py
        test_store_resume.py
        test_sample_isolation.py
        test_sectioning_context.py
        test_alignment_review.py
        test_omp_client.py
```

Resolve prompts and `overlay.yml` from the installed package; resolve book and workspace paths relative to the caller's working directory (launch via absolute `.venv\Scripts\python.exe -m retranslator` without `cd`-ing). Generated book-specific `prepare.py` files live inside `<book>.retranslator/`.

### 2.4 Python Dependencies
- **Environment:** `requires-python = ">=3.12,<3.15"` with `.python-version` pinned to `3.13` on Windows x64, `pyproject.toml`, `uv_build`, and a committed `uv.lock`. Sync once with `uv sync --locked --no-dev` (then `--frozen --offline`); zero dependency resolution during translation.
- **Runtime dependencies (2 external packages; stdlib otherwise):**
  1. **Pydantic v2** (`strict=True`, `extra="forbid"`): Defines strict worker output contracts (`AlignmentOut`, `MemoryOut`, `ContinuityCheckOut`, `FocusedReviewOut`, `RepairOut`). Generate each JSON Schema once per runner session, pass via `--output-schema`, and always validate `details.data` locally (`omp` rewrites schemas per provider and can fail open). Keep `Field(description=...)` concise to minimize schema token overhead.
  2. **`charset-normalizer`**: Tie-breaker only when deterministic codec probing (§4.1) cannot disambiguate a source TXT encoding.
- **Development dependencies:** `pytest`, `ruff`, `hypothesis` (property tests for Unicode cleanup, monotonic alignment invariants, lane budget packing, and section splitting).
- **Deferred / rejected:** `SQLAlchemy`/`APSW` (stdlib `sqlite3` suffices for single-writer durability), `RapidFuzz` (unreliable for 2-char CJK names and cross-language matching), `pyahocorasick` (wait for a measured glossary scan bottleneck), `regex`, `tiktoken` (model-specific and inaccurate for arbitrary `omp` providers), `Typer`/`Click`, `Tenacity`, `Jinja2`.

### 2.5 TDD & Verification Seams
Implement each behavior red → green against real SQLite databases and temporary directories, substituting recorded NDJSON event streams at the `omp_client` subprocess seam:
- **Preparation & seeding:** Encoding probe order, cleanup retention, immutable `(chapter_num, seq)` IDs, ambiguous `--seed` pause even under `--auto`.
- **Storage, locking & resume:** `DELETE` + `EXTRA` + `foreign_keys=ON` PRAGMA assertions, Tx 1 vs. Tx 2 crash recovery, `runner.lock` contention, `pause.request` consumption, `mode=ro` live export under simulated locked target file, verified rotating backups.
- **Sample isolation:** Zero sample rows in `book.db`, crash before/after `build.db → sample.db` promotion, rejection retaining prior complete bundle, `--auto` making zero sample calls.
- **Context & continuity:** `< N` cutoff, Q88 book-wide bare **Alias mapping** without premature identity reveal (`link_chapter_num`), 4 reserved context lanes never starving Lane 2, disk-only override validation pause and precedence, `--regenerate` orphan-only pruning.
- **Pipeline, alignment & `omp` worker:** Single-object `yield` enforcement, rejection of exit-0 `stopReason: "length"`, immediate section halving, alignment detection of missing paragraphs / dropped scene breaks / backward jumps / duplicated blocks, alignment-gated **Targeted repair** rejecting defective replacements.

---

## 3. Workspace Layout, Storage Schema & Durability

### 3.1 Per-Book Portable Workspace & Artifact Ownership
Each book gets a sibling `<book>.retranslator/` directory next to the untouched original TXT file:

```tree
books/
  witch.txt                         # Original source (never modified)
  witch.ru.txt                      # Published readable UTF-8 translation (derived)
  witch.retranslator/
    book.db                         # Canonical SQLite database (single source of truth)
    style.md                        # User-owned book style instructions
    glossary-overrides.tsv          # User-owned terminology overrides (disk-only overlay)
    prepare.py                      # Generated ONLY if book needs custom preprocessing
    glossary.tsv                    # Derived effective glossary (auto/seed + overrides)
    runner.lock                     # Ephemeral OS exclusive lock held by active runner
    runner.status.json              # Ephemeral atomic runner heartbeat/stage snapshot
    pause.request                   # Ephemeral pause sentinel (written by Manager, deleted by runner)
    backups/                        # Latest 3 verified Connection.backup() snapshots
    sample/                         # Disposable preview directory
      build.db                      # Ephemeral in-progress sample DB (deleted on promotion/crash)
      sample.db                     # Promoted active sample DB (deleted on approval/--auto)
      original.txt                  # Matching cleaned source for sample chapters
      translation.txt               # Matching translated prose for sample chapters
      glossary.tsv                  # Relevant effective terms/aliases for sample chapters
    logs/                           # Runner service log + latest 20 failed worker NDJSON streams
```

| Ownership Class | Artifacts | Rules |
| --- | --- | --- |
| **Authoritative (preserve)** | `<book>.txt`, `book.db`, `glossary-overrides.tsv`, `style.md`, custom `prepare.py` (if any). | Never overwritten by exports or sample rejection. Backups cover `book.db` only; preserve user files separately. |
| **Derived / rebuildable** | `<book>.<lang>.txt`, `glossary.tsv`, `sample/{original.txt,translation.txt,glossary.tsv}` (while `sample.db` exists). | Atomically rebuilt from `book.db` + disk overrides without inference. |
| **Ephemeral / safe to drop** | In-memory sections before commit, `sample/build.db`, `sample/sample.db` (post-approval), `*.tmp`, `runner.lock`, `runner.status.json`, `pause.request`, rotated backups (`>3`), pruned failure logs (`>20`). | Cleaned up automatically on completion or resume. |

### 3.2 Minimal SQLite Schema (`book.db`)
`book.db` uses 11 tables. V1's `packs` (`draft_payload`/`draft_stage`), `translations` multi-revision history, `paragraphs.status`, `chapters.seeded_text`, `summaries` multi-level tree, `sample_batch_id` columns, `base_*`/`inactive` override shadow columns, and persisted per-stage retry counts are **dropped** ([Choose the smallest reliable storage and runner design](https://github.com/vadash/ReTranslator/issues/17#issuecomment-7765045952)).

| Table | Key Columns & Constraints | Purpose & Invariants |
| --- | --- | --- |
| `book_meta` | Single row (`id = 1 CHECK (id = 1)`): `title`, `author`, `source_path`, `source_lang`, `target_lang`, `encoding_report_json`, `translation_model`, `editor_model`, `cheap_model`, `input_budget`, `editor_input_budget`, `output_budget`, `active_range`, `no_review` (bool), `auto_approve` (bool), `sample_chapters_json`, `sample_status` (`none` \| `pending` \| `approved`), `sample_export_complete` (bool), `run_state` (`idle` \| `running` \| `paused` \| `halted` \| `waiting_quota`), `quota_reset_at`, `last_error_stage`, `last_error_message`, `last_error_log_path`, `content_version` (int), `published_version` (int), `overrides_sha256`, `chapters_since_backup` (int). | Single-row book configuration, active selection, approval/sample-export gate, diagnostics, publication dirty tracking (`published_version < content_version` for TXT+glossary, or `overrides_sha256 != sha256(glossary-overrides.tsv)` for `glossary.tsv`), and backup counter. |
| `chapters` | `chapter_num` (PK, book-local 1-based source position), `original_heading`, `volume_heading` (nullable), `translated_heading` (nullable), `section_kind` (`chapter` \| `prologue` \| `epilogue` \| `extra` \| `logical_section`), `origin` (`seed` \| `generated`), `translation_status` (`pending` \| `translated` \| `seeded`), `proofread_status` (`pending` \| `completed` \| `exempt`), `needs_regen` (bool), `draft_prose` (nullable JSON array of ordered Russian paragraphs), `draft_alignment` (nullable JSON source→target map), `final_prose` (nullable JSON array of ordered Russian paragraphs; also holds `--seed` prose), `final_alignment` (nullable JSON; NULL for seeds), `summary_l0` (nullable text). | **Core invariant:** **Proofreading** always revises `draft_prose`; `final_prose` is always the live publishable prose (`NULL` until publishable). |
| `source_paragraphs` | `(chapter_num, seq)` PK, `text` (non-empty cleaned source), `is_scene_break` (bool). FK `chapter_num → chapters`. | Immutable cleaned story paragraphs in source order. Never renumbered by sectioning or regeneration. |
| `glossary` | `entity_id` (PK), `type` (closed set: `character` \| `place` \| `organization` \| `title` \| `ability` \| `item` \| `concept` \| `other`), `source` (UNIQUE normalized), `target`, `notes`, `gender`, `speech`, `address_rules`, `first_seen_chapter`, `last_seen_chapter`, `occurrences`, `origin` (`auto` \| `seed`), `origin_chapter_num`. | Auto/seed canonical entities only. Zero `override` rows, zero `base_*` shadow columns, zero `inactive` tombstones. |
| `glossary_aliases` | `alias_id` (PK), `entity_id` (nullable FK → `glossary`), `source_alias` (UNIQUE normalized), `target_alias`, `origin` (`auto` \| `seed`), `origin_chapter_num`, `link_chapter_num` (nullable int). | Separates book-wide **Alias mapping** spelling visibility (`source_alias → target_alias`, Q88) from entity identity reveal (`entity_id IS NOT NULL AND link_chapter_num < N`). `entity_id` and `link_chapter_num` remain `NULL` until a chapter reveals which entity owns the alias (§6.1, §6.3). |
| `character_facts` | `fact_id` (PK), `entity_id` (FK → `glossary`), `chapter_num` (FK → `chapters`), `fact_text`, `origin` (`auto` \| `seed`). Index on `(entity_id, chapter_num)`. | Chapter-stamped facts strictly filtered by `chapter_num < N`. |
| `dialogue_records` | `record_id` (PK), `chapter_num` (FK → `chapters`), `source_speaker_form`, `source_addressee_form`, `speaker_entity_id` (nullable FK), `addressee_entity_id` (nullable FK), `register` (`ty` \| `vy` \| `plural` \| `mixed` \| `unknown`), `title_used` (nullable), `source_excerpt`, `russian_excerpt`, `origin` (`auto` \| `seed`). Indexes on `(chapter_num)` and `(source_speaker_form, source_addressee_form)`. | Source-verified speaker→addressee exchanges powering Context Lane 3 (§6.2) and speaker→addressee register checks (§5.4). |
| `chapter_entities` | `(chapter_num, entity_id)` PK. FKs to `chapters` and `glossary`. | Indexed join table for recently active characters (Lane 1) and orphan pruning when chapter memory is replaced. |
| `glossary_conflicts` | `conflict_id` (PK), `chapter_num` (FK), `entity_id` (nullable FK), `source_term`, `expected_target`, `observed_target`, `reason`, `status` (`open` \| `resolved`). | Advisory terminology conflicts logged without halting publication. |
| `review_queue` | `issue_id` (PK), `chapter_num` (FK), `para_seq` (nullable 1-based `source_paragraphs.seq`; `NULL` for chapter-wide advisories), `issue_type`, `severity` (`blocking` \| `advisory`), `source_stage` (`structural` \| `alignment` \| `continuity` \| `surface` \| `repair_escalated` \| `diagnostic`), `reason`, `status` (`open` \| `resolved`). | Advisory post-revision, escalated **Targeted repair**, and diagnostic char-ratio findings (target span derived via alignment when `para_seq` is set). |
| `section_calibration` | `sample_id` (PK), `model_id`, `role` (`draft` \| `edit`), `source_units`, `reported_output_tokens`, `created_at`. Index on `(model_id, role, sample_id DESC)`. | Rolling output-ratio samples per `(model_id, role)` driving Q138's one-way adaptive downward section cap (§4.3). |

### 3.3 Durability, Explicit Transactions & Chapter State Machine
- **Connection policy:** One writer per book on local disk. Open writer connections with `sqlite3.connect(db_path, autocommit=True)` (Python 3.12+ explicit transaction control), then execute and **assert** each PRAGMA result on open:
  - `PRAGMA journal_mode=DELETE`
  - `PRAGMA synchronous=EXTRA`
  - `PRAGMA foreign_keys=ON`
  - `PRAGMA busy_timeout=5000`
- **Short explicit transactions only:** Wrap every write in `BEGIN IMMEDIATE` / `COMMIT` / `ROLLBACK`. Never hold an open transaction across an `omp` worker call or file export. On crash/reboot, SQLite recovers its rollback journal on next open.
- **Direct read-only queries:** `/retranslator status` and `/retranslator export` open `book.db` directly via `sqlite3.connect(f"file:{uri}?mode=ro", uri=True)` with `busy_timeout=5000` in a single read transaction — zero runner IPC, zero writes to `book.db`.

**Chapter state transitions (universal idempotent memory replacement):**
Every final chapter commit (Tx 2 in default mode, Tx 2 on standalone `--review` after `--no-review`, or the single commit under `--no-review`, whether first run or `--regenerate`) performs the same idempotent chapter-memory replacement inside its `BEGIN IMMEDIATE` transaction:
- Delete any existing rows with `chapter_num = N` in `character_facts`, `dialogue_records`, `chapter_entities`, `glossary_conflicts`, and `review_queue`.
- Insert chapter `N`'s newly accepted chapter-scoped memory rows and apply additive-only `glossary`/`glossary_aliases` additions and NULL-only alias links (§6.3).
- Preserve any `glossary` and `glossary_aliases` entries referenced by other chapters (via `chapter_entities`, `character_facts`, or `dialogue_records`); prune only unreferenced auto orphans whose `origin_chapter_num = N` and `origin = 'auto'`.
- Because this replacement is unconditional on final commit, standalone `--review` over a `--no-review` chapter and crash recovery between a regenerated Tx 1 and Tx 2 never duplicate rows or collide on `chapter_entities` PKs.

1. **Default two-pass pipeline (`no_review = 0`):**
   - **Tx 1 (Translation checkpoint):** After all draft sections finish and **draft source alignment** validates, atomically commit `draft_prose`, `draft_alignment`, `translated_heading`, `translation_status = 'translated'`, `proofread_status = 'pending'`, `needs_regen = 0`, and `section_calibration` samples. Writes zero memory; leaves `final_prose` unchanged (`NULL` for new chapters, or old published prose during `--regenerate`).
   - **Tx 2 (Proofreading checkpoint):** After independent literary revision, **revision source alignment**, memory/dialogue extraction, the four continuity checks + Q140 surface check (§5.4), alignment-gated **Targeted repair**, and optional single memory refresh (if a `REPLACE` changed terms, facts, or dialogue), atomically commit `final_prose`, `final_alignment`, `translated_heading`, `summary_l0`, `proofread_status = 'completed'`, the universal chapter-memory replacement above, `section_calibration`, `content_version += 1`, and (only if `final_prose` was previously `NULL`) `chapters_since_backup += 1`.
2. **`--no-review` mode (`no_review = 1`):**
   - Run Draft → draft alignment → memory extraction → continuity/Q140 checks → alignment-gated **Targeted repair** (+ optional memory refresh), then commit `draft_prose`, `draft_alignment`, `final_prose` (repaired draft), `final_alignment`, `translated_heading`, `summary_l0`, universal chapter-memory replacement, `translation_status = 'translated'`, `proofread_status = 'pending'`, `needs_regen = 0`, `content_version += 1`, and (only if `final_prose` was previously `NULL`) `chapters_since_backup += 1` in **one** atomic transaction.
   - Later standalone `--review` runs **Proofreading** on `draft_prose` (keeping existing `final_prose` published until Tx 2 swaps prose and replaces chapter memory atomically) using current models, `style.md`, and `glossary-overrides.tsv` (Q107).
3. **Explicit regeneration (`--regenerate --chapters <range>`):**
   - `--chapters <range>` is **required** whenever `--regenerate` is supplied (exit with an explicit error and zero changes if omitted).
   - Skip seeded chapters (`origin = 'seed'`, Q68). Take a verified pre-operation backup (§3.5). Set `needs_regen = 1` on selected generated chapters in one short transaction without touching `final_prose` or memory.
   - Process each chapter normally under `< N` context + latest overrides; Tx 1 leaves old `final_prose` published and Tx 2 (or `--no-review` commit) atomically swaps `final_prose` and replaces chapter `N`'s memory with orphan-only pruning.
4. **Publication & dirty tracking:** Define `overrides_sha256` as the SHA-256 hex digest of `<book>.retranslator/glossary-overrides.tsv` bytes (or the SHA-256 of empty bytes if the file does not exist). Output is stale when `published_version < content_version` (readable TXT + `glossary.tsv` stale) or `book_meta.overrides_sha256 != current_disk_overrides_sha256` (`glossary.tsv` stale). After Tx 2 (or `--no-review` commit), or at the start of a resumed run when dirty, publish `<book>.<lang>.txt` and `glossary.tsv` via temp file in destination directory → flush → `os.fsync` → close → `os.replace`, then record `published_version = content_version` and current `overrides_sha256` in `book_meta`. If Windows locks a target file (`PermissionError`/`OSError`), log the stale output path, leave the dirty indicator intact, and **continue** translating subsequent chapters (Q108); retry publication after the next chapter or via `/retranslator export` (note: manual `mode=ro` export refreshes disk files immediately without writing `book_meta`, and the runner updates its dirty markers on its next publish).

### 3.4 Disposable Sample Isolation & Sample Approval Lifecycle
Per [Set the boundary for sample approval and replacement](https://github.com/vadash/ReTranslator/issues/8#issuecomment-7708417962) (Q93–Q101) and [Choose the smallest reliable storage and runner design](https://github.com/vadash/ReTranslator/issues/17#issuecomment-7765045952) (Q147, Q154):

- **Selection:** Choose the first up to **3 untranslated story chapters** in the requested range (using cleaned chapters from §4.1; narrative prologues count; ads, synopsis, TOC, commentary, and seeded chapters are skipped). Save `sample_chapters_json` in `book_meta`. If zero untranslated story chapters exist, skip sampling. Even if the sample covers the entire requested range, still present it and wait for **Sample approval** (sampling completes zero production chapters).
- **One-time authorization & `--auto`:** **Sample approval** persists for the life of the book across later ranges, model changes, and preference edits. Explicit `--auto` sets `sample_status = 'approved'` immediately, skips sample generation (even if a sample was pending), deletes any `sample/*.db`, and starts production.
- **Disposable build & Windows-safe atomic promotion:**
  1. Clone `book.db` via `sqlite3.Connection.backup()` into `sample/build.db` (inheriting seeded or previously committed chapters).
  2. Run the selected chapters inside `sample/build.db` using the normal pipeline (including **Proofreading** unless `--no-review`) and current `glossary-overrides.tsv` + `style.md`. Close `sample/build.db`.
  3. Atomically promote via single-file `os.replace("sample/build.db", "sample/sample.db")`, then commit `sample_status = 'pending'` and `sample_export_complete = 0` in `book_meta`.
  4. Export all three matching UTF-8 files from `sample/sample.db` (each via temp file + `fsync` + `os.replace`): `sample/original.txt`, `sample/translation.txt`, and `sample/glossary.tsv` (terms/aliases relevant to the sample chapters, with disk overrides overlaid).
  5. Commit `sample_export_complete = 1` in `book_meta`.
- **Presentation:** The Manager presents the three bundle paths, a target-language excerpt, key term choices, usage summary, and a copyable target-language evaluation prompt asking an external reviewer to compare `original.txt` vs. `translation.txt` + `glossary.tsv` chapter by chapter, quote original/translated passages, separate factual errors from stylistic preferences, output reusable `glossary-overrides.tsv`/`style.md` updates, and **not** rewrite the entire sample (Q69).
- **Edits, rejection & crash recovery:**
  - Editing `glossary-overrides.tsv` or `style.md` leaves the existing preview intact; the user may approve it or request replacement.
  - Rejection regenerates the **same** `sample_chapters_json` in a fresh `sample/build.db` with the latest user files; prior complete `sample/` files remain untouched until `build.db → sample.db` succeeds.
  - Crash before promotion: resume deletes stale `sample/build.db` and restarts from the first sample chapter (never exposing a partial bundle). Crash during file export after `sample.db` promotion leaves `sample_export_complete = 0`: before presenting any pending sample, resume checks `sample_export_complete == 1` and file presence, rebuilding all three bundle files from `sample/sample.db` and setting `sample_export_complete = 1` if incomplete.
  - On **Sample approval**: commit `sample_status = 'approved'` and `sample_export_complete = 0` in `book_meta`, delete `sample/sample.db` and any `sample/build.db`, and translate production chapters afresh (including the sampled chapters) using the latest user preferences.

### 3.5 Rotating Verified Backups & Log Retention
- **Triggers:** Run `sqlite3.Connection.backup()` into a temporary file under `backups/` (1) after every `BACKUP_INTERVAL_CHAPTERS = 50` newly completed **generated** chapters (incremented once per generated chapter when `final_prose` transitions from `NULL` to non-`NULL`; retries, re-exports, sample attempts, regeneration, and standalone **Proofreading** do not increment), and (2) before `--seed`, `--seed-glossary`, or `--regenerate`. Each successful scheduled backup resets `chapters_since_backup = 0`; a bulk `--seed` takes one pre-import backup and resets `chapters_since_backup = 0` without incrementing per seeded chapter.
- **Verification before publish:** Run `PRAGMA integrity_check` and `PRAGMA foreign_key_check` on the backup copy, close it, `os.replace` into its final timestamped filename in `backups/`, and only then prune older snapshots to retain the latest `BACKUP_RETENTION_COUNT = 3`. If backup or verification fails, preserve earlier backups, report the error, and halt before starting the mutating operation.
- **Log retention:** Keep the active runner log plus the latest `MAX_FAILED_WORKER_LOGS = 20` raw failed worker NDJSON streams under `logs/`.

---

## 4. Book Preparation, Seeding & Adaptive Sectioning

### 4.1 Hybrid Book Preparation & Immutable Paragraph Identity
1. **Encoding detection (strict full-file decode before import):** Probe in deterministic order using Python `codecs`:
   - BOM (`utf-8-sig` / `utf-16`) → strict `utf-8` → `gb18030` (WHATWG superset; never probe `gbk` first) → single-byte Cyrillic candidates (`cp1251`, `koi8-r`, `cp866`) scored by Russian word/`Глава` plausibility.
   - Use `charset-normalizer` only when probes tie. Log candidate scores and margin in `book_meta.encoding_report_json` and allow manual encoding override.
2. **Structure inspection & cleanup:** Manager samples beginning, middle, and end of the untouched original TXT. Keep narration, dialogue, chapter headings, scene breaks (`is_scene_break = 1`), prologues, epilogues, and side stories. Strip ads, promotional synopses, generated tables of contents, navigation links, download notices, and author/translator commentary (including in-chapter notes), while preserving in-story letters or narrator asides.
3. **Bundled vs. custom preparation:** Use `retranslator.prepare` for regular layouts; generate `<book>.retranslator/prepare.py` only when book-specific rules (e.g., hard-wrapped line joining) are required.
4. **Autonomy gate:** No upfront questionnaire. If cleanup cannot settle a rule that could delete story text, show a short translated example and ask the user; under `--auto`, retain ambiguous passages and report them.
5. **Immutable identity:** After cleanup, assign 1-based book-local `chapter_num` and per-chapter 1-based `seq` in `source_paragraphs`. Preserve printed headings and nullable `volume_heading` separately so repeated chapter numbers across volumes remain unambiguous. Report excluded lines/sections and verify source-order completeness before any inference.

### 4.2 Seeding Existing Translations & Glossaries
- **`--seed <existing.ru.txt>`:** Align chapters by number, order, and heading. If alignment is ambiguous, **pause for the user even under `--auto`** (never silently misalign). Take a pre-import backup (§3.5). Import chapters in source order: preserve the seed chapter heading verbatim in `translated_heading` and prose verbatim in `final_prose` (`origin = 'seed'`, `translation_status = 'seeded'`, `proofread_status = 'exempt'`), run `--cheap-model` chapter-level memory extraction (terms, aliases, facts, `dialogue_records`, `summary_l0`; no paragraph alignment), and commit each chapter atomically. Seeded chapters are included in readable exports and permanently exempt from rewriting, regeneration, and **Proofreading** (Q68, Q91).
- **`--seed-glossary <file.tsv>`:** UTF-8 TSV (`source`, `target`, optional closed-set `type` defaulting to `other`, optional `notes`). Validate every row before touching `book.db`; on invalid rows or conflicting duplicate keys, pause with file/row diagnostics leaving prior state intact. Valid rows populate the `seed` base layer in `glossary` (never copied into `glossary-overrides.tsv`).

### 4.3 Working Token Budgets & Reasoning-Calibrated Adaptive Sectioning
Live trials showed whole chapters (1,269–2,930 source chars) hitting 16k–32k output limits due to reasoning tokens ([Compare translation and revision workflows on the same text](https://github.com/vadash/ReTranslator/issues/15#issuecomment-7717393662), [Test cheaper models in shortlisted translation workflows](https://github.com/vadash/ReTranslator/issues/20#issuecomment-7722093940)). V2 keeps the chapter as the commit, memory, and full-context revision unit while making balanced sub-chapter sectioning standard (Q138, Q144):

- **Role budgets (provisional defaults in `constants.py`):**
  - Translator (`--translation-model`): `--input` default `16_000`, `--output` default `16_000`.
  - Editor (`--editor-model`): `--editor-input` default `24_000` (holds full chapter source + full frozen draft + instructions), `--output` default `16_000` for sectioned revision; `8_000` input for narrow **Targeted repair**. If an unusually long chapter's full source + full frozen draft + prompt exceeds `editor_input_budget`, fall back cleanly to a **windowed-context edit** (target section + `EDITOR_OVERFLOW_CONTEXT_PARAGRAPHS = 5` surrounding source and frozen-draft paragraphs on each side + glossary/style) and log an advisory notice rather than halting.
  - Utility (`--cheap-model`): `32_000` input for chapter-scale memory extraction and source alignment (falls back to section-level on overflow or `length`).
- **Script-weighted offline token estimation:** Estimate tokens offline with separate per-character weights for CJK, Cyrillic, and Latin/ASCII plus prompt framing overhead (no external tokenizer). Convert source lengths to **CJK-equivalent source units** so English and other alphabetic novels are not micro-sliced.
- **Balanced paragraph-boundary sectioning:**
  - Target ceiling: `DEFAULT_SECTION_TARGET_UNITS = 600` CJK-equivalent source units (provisional).
  - **One-way adaptive downward cap & cold-start rule:** Per exact `(model_id, role)` (`draft` or `edit`), take the latest `CALIBRATION_WINDOW_SAMPLES = 20` valid samples (`source_units > 0` and `reported_output_tokens > 0`) from `section_calibration`. While fewer than `CALIBRATION_MIN_SAMPLES = 3` samples exist (first chapters or a newly selected model), set $U_{\text{cap}} = \text{DEFAULT\_SECTION\_TARGET\_UNITS}$. Once at least `CALIBRATION_MIN_SAMPLES` samples exist, compute their median $R = \text{reported\_output\_tokens} / \text{source\_units}$ (including reasoning tokens):
    $$U_{\text{cap}} = \min\!\left(\text{DEFAULT\_SECTION\_TARGET\_UNITS},\ \left\lfloor \frac{0.75 \times B_{\text{output}}}{R} \right\rfloor\right)$$
    The cap may tighten downward when reasoning overhead grows, and **never** auto-grows above `DEFAULT_SECTION_TARGET_UNITS`.
  - Split a chapter of $U$ total units into $k = \lceil U / U_{\text{cap}} \rceil$ balanced sections of $\approx U / k$ units at paragraph boundaries (never greedy full+tiny remainder), snapping $\pm 1\text{–}2$ paragraphs to a nearby `is_scene_break` when present.
  - On `stopReason == "length"` during any draft or edit section, **halve that section immediately** at a paragraph boundary (never blind-retry the same size). Halt if a single paragraph still truncates.
- **Memory & alignment scaling:** Run memory extraction and source alignment at **chapter scale** by default. Only when a chapter exceeds `--cheap-model`'s input budget (`32k`) or returns `stopReason == "length"` do they fall back to section-level extraction/alignment with deterministic chapter merge.

---

## 5. Translation Pipeline, Prompts & Defect Checks

### 5.1 Default Two-Pass Pipeline & `--no-review` / Standalone `--review`
Per [Choose the translation pipeline and its failure rules](https://github.com/vadash/ReTranslator/issues/16#issuecomment-7757174597) (Q134, Q141), **Draft → Proofreading** (unified independent literary revision) is the default pipeline:

1. **Draft stage (Translation checkpoint — Tx 1):**
   - Split chapter into balanced sections (§4.3). Include `<chapter_heading>` at the top of section 1's `<source>` (when `original_heading` is non-empty); the translator outputs the translated heading as the first paragraph followed by body paragraphs, validated non-empty and separated cleanly into `translated_heading` + `draft_prose`.
   - Draft each section sequentially via `--translation-model` using the four reserved context lanes (§6.2), up to `DRAFT_PRECEDING_PARAGRAPHS = 5` preceding target-language draft paragraphs from earlier sections of the same chapter, and the compact Russian guidance when `--to ru` (§5.2).
   - Assemble the full chapter's unmarked target draft (`draft_prose`) and run **draft source alignment** via `--cheap-model` (§5.3). On alignment structural failure, retry only the offending draft section (up to `MAX_STRUCTURAL_ATTEMPTS = 3` total attempts, else halt).
   - Commit Tx 1 (`draft_prose`, `draft_alignment`, `translated_heading`, `translation_status = 'translated'`, `proofread_status = 'pending'`). A pause or crash after Tx 1 never replays drafting (Q103).
2. **Proofreading stage (default; skipped only under `--no-review` — Tx 2):**
   - Run **independent literary revision** via `--editor-model` across balanced sections. Each call receives the **entire** chapter source and **entire** frozen `draft_prose` (or windowed context if `editor_input_budget` overflows, §4.3) with only its target section delimited for output, plus eligible glossary/overrides, `style.md`, and the fuller editorial checklist. Section 1 includes the original and draft headings and returns the revised heading as its first line. The editor receives **no** alignment flags, prior critique, or repaired text, and may return unchanged prose.
   - Assemble revised prose and run **revision source alignment** via `--cheap-model` (§5.3). On alignment structural failure (missing paragraph, dropped scene break, backward jump, duplicated block), retry only the offending edit section (up to `MAX_STRUCTURAL_ATTEMPTS = 3` total attempts, else halt).
   - Run `--cheap-model` **memory & dialogue extraction** (new terms, aliases, chapter-stamped facts, source-verified speaker→addressee `dialogue_records`, `summary_l0`, active entities) alongside the four continuity checks and the provisional Q140 surface-defect check (§5.4).
   - Route conflicting continuity findings through focused source review (§5.4 check 4); route focused-review-confirmed continuity defects and cheap-model-confirmed Q140 objective surface defects to narrow alignment-gated **Targeted repair** (§5.5). If any accepted `REPLACE` alters terms, facts, or dialogue, refresh the chapter's memory extraction once.
   - Commit Tx 2 (`final_prose`, `final_alignment`, `translated_heading`, `summary_l0`, `proofread_status = 'completed'`, universal chapter-memory replacement) atomically, then publish `<book>.<lang>.txt` and `glossary.tsv`.
3. **`--no-review` & standalone `--review`:**
   - Under `--no-review`, step 2 skips independent literary revision and runs memory extraction, continuity/Q140 checks, and alignment-gated **Targeted repair** directly on the alignment-verified `draft_prose`, committing both `draft_prose` and `final_prose` (plus universal chapter-memory replacement) in one transaction (`proofread_status = 'pending'`) and publishing immediately.
   - Running `--review` later on an already-translated chapter executes step 2 against its stored `draft_prose` using current models, `style.md`, and `glossary-overrides.tsv` (Q107), keeping old `final_prose` published until Tx 2 swaps prose and replaces chapter memory atomically.

### 5.2 Worker Roles, Prompt Structure & Frozen Russian Guidance
- **Recommended default allocation (measured in [Test cheaper models in shortlisted translation workflows](https://github.com/vadash/ReTranslator/issues/20#issuecomment-7734016946)):** `--translation-model opencode-go/deepseek-v4.1-flash:high` + `--editor-model opencode-go/muse-ember-1.1-free:max` (`--cheap-model` defaults to `--editor-model`). `opencode-go/hy4-flash` is unused due to drafting reasoning-length failures and high structured-output rejection rates. Any user-authorized `omp` selectors may be pinned per book.
- **Prompt format (V1 Q41 preserved):** One static Markdown system prompt (`--system-prompt prompts/<role>.md`) + one UTF-8 stdin user message with XML-delimited sections, placing `<previous_translation>` (and `<preceding_draft>` for mid-chapter sections) immediately above `<source>`. Summaries and earlier prose are explicitly marked reference-only; translate/revise only the requested `<source>` / target section.
- **Target-language literary defaults (`--to ru` vs. other targets; V1 §6.1.1 preserved):** For `--to ru`, restore plausible Western spellings for Western fantasy names; use Palladius transcription for Chinese names; never automatically Westernize genuinely Chinese names or settings; use Russian dialogue typography (em dashes, `«…»`, nested `„…“`, valid Rosenthal §49 dialogue punctuation); use `ё` consistently; match titles, honorifics, and `ты`/`вы` to speaker relationship and voice; preserve idiomatic meaning, imagery, profanity, ambiguity, and deliberate repetition; allow grammatical declension/agreement of canonical glossary lemmas. For non-`ru` targets, apply the general literary fidelity, naturalness, voice, and canonical-glossary inflection rules without Russian-specific typography or the Russian paragraph below.
- **Frozen compact Russian Humanizer guidance (mandatory in every drafting prompt when `--to ru`; verified in [Test Russian Humanizer guidance on matched passages](https://github.com/vadash/ReTranslator/issues/19#issuecomment-7710623872)):**

> Проверь про себя, как фраза звучит по-русски. Освободи её от калек и канцелярита, если они чужды говорящему. В обычной речи «он кивнул» звучит естественнее, чем «он произвёл кивок», а в указе «настоящим повелеваю» уместно. Сохраняй ритм и нарочитые шероховатости. Испуганное «Я… я не знаю» не приглаживай до «Не знаю». Следи за интонацией реплик и дистанцией между собеседниками. Не меняй имя на «юношу» ради разнообразия и не объясняй намёк за автора.

- **Editor checklist (`prompts/proofread.md`):** Receives the fuller checklist for Russian rhythm, dialogue naturalness, speaker voice, register consistency, calques, bureaucratic phrasing, and unmotivated synonym drift. May substantially restructure syntax while preserving all source facts, imagery, ambiguity, and intentional roughness. Never applies a word blacklist or edit quota; critique stays internal.

### 5.3 Unmarked Prose & Independent Structured Source Alignment
Echoed `[Cxxxx_Pxxx]` IDs are permanently removed (Q135). Translators and editors output clean unmarked Russian prose with natural Russian paragraph breaks (including splitting mixed Chinese narration+speech paragraphs into separate Russian dialogue lines).

After assembling a chapter's draft or revision, Python numbers cleaned source paragraphs `1..M` and Russian target paragraphs `1..K` independently and invokes `--cheap-model` with strict `AlignmentOut` schema. Local Python validation enforces all six invariants:
1. Exactly one alignment row per source paragraph `1..M` in strictly ascending order.
2. Every referenced target paragraph index exists within `1..K`.
3. Shared target indices (merges) are allowed **only** between adjacent source paragraphs; non-adjacent reuse is rejected.
4. Monotonic target progression: no backward target jumps and no separated duplicate target blocks (specifically catching the Ch. 500 section-duplication defect observed in [Test cheaper models in shortlisted translation workflows](https://github.com/vadash/ReTranslator/issues/20#issuecomment-7733802876)).
5. Zero orphaned target blocks (every target paragraph `1..K` is covered by at least one source row) and zero flagged missing source content (`missing_source_quotes` empty).
6. Every source `is_scene_break` paragraph maps to a preserved target scene break.

**Demoted length check:** Compute each generated chapter's non-whitespace target/source character ratio directly from `final_prose` and `source_paragraphs` against the rolling median of the latest `CHAR_RATIO_WINDOW_CHAPTERS = 20` committed generated chapters (excluding seeded chapters). While fewer than `CHAR_RATIO_MIN_CHAPTERS = 3` generated chapters exist, collect the observation silently and rely on alignment and continuity checks. Thereafter, ratios outside `[0.65, 1.50]` relative to the rolling median are logged in Python with zero inference solely as an advisory `review_queue` diagnostic; they never block publication when alignment passes.

### 5.4 Continuity Checks & Provisional Surface-Defect Check
Run inside the post-revision `--cheap-model` pass (or post-draft under `--no-review`) using strictly `< N` eligible history and disk overrides, adopting all four checks from [Test continuity checks for recurring names and forms of address](https://github.com/vadash/ReTranslator/issues/22#issuecomment-7731512005). Prose stays untouched during detection:

1. **Incremental discovery + same-chapter stem lookback:** Discover terms incrementally. When a full multi-character place/organization name first appears, Python looks back within the current chapter for earlier short stems (for CJK sources, a 2-character stem preceding a place/organization suffix; for alphabetic sources, case-aware prefix/token stems) and compares their aligned target renderings before treating them as the same entity. Keep candidate links separate from confirmed `glossary` entries.
2. **Pause-aware name spelling:** When a known source name is split by a hesitation/pause, construct a comparison-only copy joining the split target fragments and verify it against the eligible canonical spelling (allowing normal inflection while preserving the pause in prose). Catches dropped-consonant defects missed by alignment (Ch. 478).
3. **Speaker→addressee register tracking:** Compare each speaker's address to each addressee separately against eligible `dialogue_records`, tracking title, given name, and familiar/formal register independently. Respect explicit in-scene changes, distinguish plural address, and flag ambiguous attribution or unmotivated mid-scene/cross-boundary switches (Ch. 209–210, Ch. 478) for focused review rather than guessing.
4. **Focused source review:** Send only conflicting continuity evidence—together with the relevant source-language passage, current target passage, and eligible prior target evidence—for focused confirmation before any edit is permitted. Record provenance distinguishing missing evidence, retrieval misses, and ignored prompt evidence.
5. **Objective surface-defect check (Q140 — provisional/uncalibrated):** Fold a narrow check for unambiguous grammar/agreement errors (e.g., Ch. 6 editor-introduced plural/singular mismatch), corrupted words, and merged/inline dialogue breaks into the existing post-revision cheap-model review (no extra full-chapter pass). Explicitly exclude stylistic preferences and valid target dialogue punctuation (for `--to ru`, valid Rosenthal §49 punctuation such as `— ... —. Независимое предложение.`). Unambiguous Q140 findings confirmed by this check route directly to narrow alignment-gated **Targeted repair** without a separate focused-review call. False-positive rate requires calibration during implementation (§7.4 reversal trigger #6).

### 5.5 Narrow Alignment-Gated Targeted Repair
**Targeted repair** (`--editor-model`, strict `RepairOut` schema) runs **only** on localized defects confirmed either by §5.4 focused source review (for continuity conflicts) or by the §5.4 Q140 objective surface-defect check (Q139):
- **Window & batching:** Group adjacent confirmed defects into one request with `REPAIR_CONTEXT_PARAGRAPHS = 2` surrounding paragraphs before and after. Hard cap: `MAX_REPAIR_CALLS_PER_CHAPTER = 3`.
- **Actions:** `KEEP` (preserve prose), `REPLACE` (candidate corrected prose for the window only), or `ESCALATE` (record advisory issue).
- **Mandatory alignment gate:** Every `REPLACE` is spliced into a candidate copy of the chapter and must pass fresh local + structured source alignment (§5.3). Any `REPLACE` that introduces an omission, duplication, or broken alignment is **rejected** (preventing screening Ch. 3's repair-induced omission).
- **Advisory fallback:** On `ESCALATE`, rejected replacement, or cap exhaustion, keep the intact revised prose, log an advisory item in `review_queue` and/or `glossary_conflicts`, and **continue publishing**.
- **Memory refresh:** If one or more accepted `REPLACE` edits alter terms, facts, or dialogue, refresh the chapter's memory extraction once before committing Tx 2.

---

## 6. Continuity, Context Lanes & Glossary Ownership

### 6.1 Source-Order Information Cutoff & Alias Mapping Rules (Q83–Q92)
Source order strictly governs narrative knowledge for both translation and **Proofreading**, even when chapters are translated out of order ([Define what earlier chapters may know](https://github.com/vadash/ReTranslator/issues/7#issuecomment-7708056572)):

- **Strict `< N` narrative cutoff (Q83, Q89, Q90, Q92):** Chapter `N` may see only its own source and committed narrative history from chapters strictly `< N` (`character_facts.chapter_num < N`, `dialogue_records.chapter_num < N`, `summary_l0` from contiguous committed chapters ending at `N−1`, and previous prose from committed chapter `N−1` only—omitted if `N−1` is missing). Facts extracted from `N` first enter history at `N+1`. The same `< N` cutoff applies to **Proofreading**: a later shift from *вы* to *ты* never justifies editing an earlier scene.
- **Book-wide Alias mapping spellings without future identity reveals (Q88):** When a source alias appears in chapter `N`, its committed `source_alias → target_alias` spelling from `glossary_aliases` is available regardless of `origin_chapter_num`. However, its link to the underlying `glossary` entity, profile, notes, and facts is **withheld** unless `entity_id IS NOT NULL AND link_chapter_num < N`. Before the revealing chapter, the translator receives only the bare spelling pair and preserves the alias in prose.
- **Book-wide user overrides (Q85):** `glossary-overrides.tsv` takes precedence across the entire book on every translation, **Proofreading**, or regeneration, regardless of when added. Editing overrides or `style.md` never invalidates existing prose or completed reviews.
- **Seeded chapters (Q91, Q68):** Imported translations sit at their source positions and contribute memory under the exact same `< N` rules while remaining exempt from rewriting, regeneration, and **Proofreading**.
- **Backfill & correction (Q84, Q86, Q87):** Filling earlier chapters or regenerating chapter `K` keeps all later committed translations and completed reviews valid (no automatic cascading regeneration). Conflicts with later committed work are logged in `glossary_conflicts` while keeping established mappings intact. Refreshing chapter `K` updates only `K`'s own `summary_l0`, facts, dialogue records, entity links, conflicts, and review queue (plus orphan-only pruning per §3.3).

### 6.2 Four Reserved Context Lanes (Q137, Q143)
Under the default `--input 16k` translator budget, V2 replaces V1's flat history pool and recursive `L1+` summary tree with **four reserved context lanes** so no lane can zero out another (solving the Ch. 208 and Ch. 613 tail-displacement failures observed in [Compare ways to preserve names and character voice](https://github.com/vadash/ReTranslator/issues/14#issuecomment-7713779734) and [Compare independent revision and direct translation on fresh chapters](https://github.com/vadash/ReTranslator/issues/21#issuecomment-7719581916)). Numeric token caps are provisional calibration in `constants.py`:

| Lane | XML Block | Provisional Cap | Selection & Degradation Rules |
| --- | --- | :---: | --- |
| **Lane 1** | `<glossary>` | ~2,000 tokens | Precedence: (1) disk overrides (`glossary-overrides.tsv`) matching `<source>` → (2) exact longest-match auto/seed terms and **Alias mapping** spellings in current chapter (withholding identity/profile whenever `entity_id IS NULL` or `link_chapter_num >= N`) → (3) characters active in recent chapters (`chapter_entities` with `chapter_num < N`). Include `character_facts` (`chapter_num < N`) and profile fields (`gender`, `speech`, `address_rules`). Under budget pressure, drop verbose `notes`/facts before dropping matched `source → target` pairs. |
| **Lane 2** | `<previous_translation>` | ~1,500–2,000 tokens | Trailing whole paragraphs from committed chapter `N−1`'s `final_prose` (newest first to fit, restored to reading order). Omitted if chapter `N−1` is uncommitted. **Protected:** never displaced by Lane 3 dialogue or Lane 4 summaries. |
| **Lane 3** | `<earlier_dialogue>` | ~1,000 tokens | Replaces V1's `<historical_recall>`. Selects committed `dialogue_records` (`chapter_num < N`) indexed by **source-verified** speaker/addressee forms (or matched eligible entity aliases where `link_chapter_num < N`). Labels each excerpt explicitly as `speaker → addressee [register; title]`. Priority: (1) **pair matches** (both speaker and addressee forms occur in current chapter, newest eligible first), then (2) **single-speaker matches** clearly tagged with their original addressee to fill remaining lane space. |
| **Lane 4** | `<history>` | ~1,500 tokens | `summary_l0` from the last **4–6 contiguous** committed chapters strictly before `N`, stopping at any missing chapter gap (Q90). Recursive `L1+` summary compression is deferred pending long-novel evidence (§7.4 reversal trigger #4). |

**Prompt assembly order (stdin):** `<book>` → `<style>` → `<glossary>` → `<history>` → `<earlier_dialogue>` → `<previous_translation>` → `<preceding_draft>` (up to 5 preceding draft paragraphs for section `2..k` of the same chapter) → `<source>`.

### 6.3 Glossary Entry Model, Additive-Only Policy & Disk-Only Override Overlay
- **Closed entity types:** `character`, `place`, `organization`, `title`, `ability`, `item`, `concept`, `other`. Character attributes (`gender`, `speech`, `address_rules`) and chapter-stamped `character_facts` attach directly to `character` rows.
- **Exact lookup (no `FTS5` / `sqlite-vec`):** Load canonical `source` and `source_alias` forms into memory and match directly—longest-match-first substring matching for Chinese (preventing short stems from shadowing full names), case-aware boundary matching with possessives/plurals for English. `FTS5` trigram fails on 2-character Chinese names; `sqlite-vec` waits for demonstrated recall failure.
- **Distinct alias targets & Russian inflection:** Store full and short forms with distinct targets (e.g., full name vs. given name) so short mentions are not artificially expanded. Store canonical nominative/lemma forms; prompts permit natural Russian declension and agreement.
- **Additive-only automatic policy & alias lifecycle (Python-enforced):** Memory extraction may add new canonical terms, add unambiguous aliases, append chapter-stamped facts, append source-verified `dialogue_records`, and log `glossary_conflicts`. Python updates `occurrences` and `first_seen_chapter`/`last_seen_chapter`. Workers may **never** overwrite an existing `target`, delete an entry, or merge entities automatically.
  - **Unlinked aliases & later reveals:** An alias discovered before its owner is revealed is inserted into `glossary_aliases` with `entity_id = NULL` and `link_chapter_num = NULL`. When a later chapter `R` reveals which canonical entity owns that alias, Python performs a strictly additive **NULL-only link** (`UPDATE glossary_aliases SET entity_id = :eid, link_chapter_num = :R WHERE alias_id = :aid AND entity_id IS NULL`), never overwriting an existing `target_alias` or non-null link. If the form was earlier recorded as a standalone `glossary` row (`source = alias_form`), Python leaves that `glossary` row untouched (preserving its spelling and facts) and inserts a `glossary_aliases` row with `entity_id = :canonical_eid`, `target_alias = existing_target`, and `link_chapter_num = R` (logging a conflict in `glossary_conflicts` if the revealed chapter proposes a different spelling).
- **Disk-only override overlay (Q149):**
  - `glossary-overrides.tsv` and `style.md` are user-owned; `book.db` stores zero override rows, zero `base_*` shadow columns, and zero `inactive` tombstones.
  - Format (UTF-8 TSV): `source`, `target`, optional closed-set `type` (default `other`), optional `notes`.
  - Reload and validate both files before every chapter and on `/retranslator export`. If `glossary-overrides.tsv` has malformed rows, unknown types, or conflicting duplicate keys, **pause cleanly** with file/row diagnostics without touching `book.db`.
  - Effective precedence: `glossary-overrides.tsv` > `book.db` (`seed`/`auto`) > general `style.md` > language defaults. Removing an override line immediately reveals the underlying `book.db` entry (or removes an override-only term cleanly with zero FK conflicts).
  - `glossary.tsv` is always generated by merging `book.db` with valid disk overrides.

### 6.4 Centralized Tunable Constants (`src/retranslator/constants.py`)
Every numeric threshold lives in one module, explicitly annotated as **provisional calibration** vs. **structural/design choice**:

```python
# Role working token budgets (provisional calibration)
DEFAULT_INPUT_BUDGET_TOKENS = 16_000
DEFAULT_OUTPUT_BUDGET_TOKENS = 16_000
EDITOR_INPUT_BUDGET_TOKENS = 24_000
EDITOR_OVERFLOW_CONTEXT_PARAGRAPHS = 5
CHEAP_MODEL_INPUT_BUDGET_TOKENS = 32_000
REPAIR_MODEL_INPUT_BUDGET_TOKENS = 8_000

# Reserved context lane targets (provisional calibration)
LANE_GLOSSARY_MAX_TOKENS = 2_000
LANE_PREVIOUS_ENDING_MAX_TOKENS = 2_000
LANE_DIALOGUE_MAX_TOKENS = 1_000
LANE_SUMMARY_L0_MAX_TOKENS = 1_500
LANE_SUMMARY_L0_MAX_CHAPTERS = 6
DRAFT_PRECEDING_PARAGRAPHS = 5

# Sectioning & reasoning-calibrated output headroom (provisional calibration)
DEFAULT_SECTION_TARGET_UNITS = 600      # CJK-equivalent source units
OUTPUT_SAFETY_FACTOR = 0.75             # Applied to total reported output (incl. reasoning)
SCENE_BREAK_SNAP_PARAGRAPHS = 2
CALIBRATION_WINDOW_SAMPLES = 20
CALIBRATION_MIN_SAMPLES = 3             # Cold start uses DEFAULT_SECTION_TARGET_UNITS below this

# Advisory diagnostics & Targeted repair bounds (provisional calibration)
CHAR_RATIO_WARN_LOW = 0.65              # Advisory diagnostic only (never halts)
CHAR_RATIO_WARN_HIGH = 1.50
CHAR_RATIO_WINDOW_CHAPTERS = 20
CHAR_RATIO_MIN_CHAPTERS = 3             # Collect silently below this threshold
REPAIR_CONTEXT_PARAGRAPHS = 2
MAX_REPAIR_CALLS_PER_CHAPTER = 3

# Attempt & timeout limits (provisional calibration; in-memory per run; inclusive of initial call)
MAX_TRANSIENT_ATTEMPTS = 5
MAX_STRUCTURAL_ATTEMPTS = 3
MAX_SCHEMA_ATTEMPTS = 3
WORKER_MAX_TIME_ARG = "10m"             # Passed to omp --max-time
WORKER_SUBPROCESS_TIMEOUT_SECONDS = 660 # 60s grace above --max-time

# Durability, backups & retention (design choices)
SQLITE_BUSY_TIMEOUT_MS = 5_000
BACKUP_INTERVAL_CHAPTERS = 50
BACKUP_RETENTION_COUNT = 3
MAX_FAILED_WORKER_LOGS = 20
PAUSE_POLL_INTERVAL_SECONDS = 5
```

---

## 7. `oh-my-pi` Runtime Contract, Runner Lifecycle & Failure Policy

### 7.1 Persistent Background Service on Windows (`persist` Mode)
- **Measured on Windows ([Test what survives closing omp on Windows](https://github.com/vadash/ReTranslator/issues/6#issuecomment-7708189280)):** On Windows x64 build 26100, classic `conhost.exe`, PowerShell 7.6.5 (`-NoProfile`), and `omp` 19.6.1, a named service launched with `launch.persist` and `restart=no` survived both `ctx.shutdown()` and `WM_CLOSE` on the console window, keeping the original Python PID alive and inspectable via fresh `omp ps info <name> --json` and `omp ps logs <name>`.
- **Untested boundaries (mandatory user guidance):** The trial did **not** verify typed `/exit`, Windows Terminal / other console hosts, restrictive Windows job objects that disallow `CREATE_BREAKAWAY_FROM_JOB`, daemon crashes, user sign-out, or OS reboot. The Manager advises the user they may exit interactive `omp` (or close the tested PowerShell 7 console) **only after confirming `ready` and `hold=persist`**, and recommends keeping the window open on untested hosts when uninterrupted runs matter. Checkpoint recovery in `book.db` remains mandatory regardless of host.
- **Deterministic service naming & launch guard (Q156):** Name the service `retranslator-<book-slug>` (1–48 chars `[A-Za-z0-9._-]`). Because `omp` uses `restart=no` and reusing a live service name **stops and replaces** the running worker, the Manager **must** inspect both `omp ps info <name>` and `<book>.retranslator/runner.lock` + `runner.status.json` before starting a runner. Never relaunch if either reports a live worker.

### 7.2 OS-Level Locking, Liveness, Pause & Quota Cooldown (Q151, Q104–Q105)
- **Exclusive OS lock (`runner.lock`):** On startup, the runner acquires a non-blocking exclusive OS file lock on `<book>.retranslator/runner.lock` (`msvcrt.locking` on Windows; `fcntl.flock` fallback on POSIX). Because the OS kernel automatically releases the lock if the process crashes or is killed, stale lockfiles cannot permanently wedge recovery. A second runner attempting to start sees the lock held, reads `runner.status.json`, reports the active PID/stage, and exits non-zero without touching `book.db`.
- **Atomic status heartbeat (`runner.status.json`):** Updated via temp file + `os.replace` on every chapter/stage transition with `{pid, service_name, chapter_num, stage, started_at, updated_at}`.
- **Pause sentinel (`pause.request`):**
  - `/retranslator pause <book>` writes `pause.request` atomically if a runner holds `runner.lock` (or commits `run_state = 'paused'` and `quota_reset_at = NULL` directly if no runner is live).
  - The runner polls `pause.request` **between chapter operations** (after Tx 1 commit, or after Tx 2 + publication—never mid-chapter) and every `PAUSE_POLL_INTERVAL_SECONDS` during a quota cooldown sleep.
  - When seen, the runner **deletes `pause.request` itself** while committing `run_state = 'paused'` and `quota_reset_at = NULL` in `book_meta`, then releases `runner.lock` and exits cleanly. A pause after Tx 1 cleanly leaves **Proofreading** pending for the next run (Q105).
- **Quota wait (Q104):** When a provider returns a quota/rate-limit error with a reliable future reset timestamp, commit `run_state = 'waiting_quota'` and `quota_reset_at` in `book_meta` and sleep (polling `pause.request`) until reset, then resume the same stage automatically. If the runner restarts before `quota_reset_at`, it honors the remaining wait. If no reliable reset time is available, commit `run_state = 'paused'` and exit. Never switch models or billing sources automatically.

### 7.3 Subprocess Invocation, `overlay.yml` & Single-Object Completion Checks
Every LLM call runs in a fresh, isolated `omp` subprocess (`shell=False`):

```python
argv = [
    omp_exe, "-p", "--mode", "json",
    "--no-tools", "--no-session", "--no-rules",
    "--no-context-files", "--no-skills",
    "--append-system-prompt", "",
    "--system-prompt", str(system_prompt_path),
    "--config", str(overlay_yml_path),
    "--cwd", str(isolated_empty_dir),
    "--max-time", WORKER_MAX_TIME_ARG,
    "--model", pinned_model_selector,
    # Append "--output-schema", str(schema_path) ONLY for structured calls
]
subprocess.run(
    argv,
    input=user_prompt.encode("utf-8"),
    capture_output=True,
    shell=False,
    timeout=WORKER_SUBPROCESS_TIMEOUT_SECONDS,
)
```

- **Prompt & CLI hazard guards (verified in V1 §9.2 and [Check worker completion and structured output in omp](https://github.com/vadash/ReTranslator/issues/11#issuecomment-7708967556)):** Assert non-empty UTF-8 stdin (prevents silent exit `0` or exit `4` on whitespace); pass payload via stdin only (immune to `/slash` command hijack); pass real file paths to `--system-prompt` + `--append-system-prompt ""`; never combine `--no-tools` with `-e`/`--extension`/`--hook`; run with `--cwd` pointing to an empty directory so `AGENTS.md`/project context cannot bleed into workers.
- **`config/overlay.yml`:** Verified via `omp config list --config` in [Check worker completion and structured output in omp](https://github.com/vadash/ReTranslator/issues/11#issuecomment-7708967556) to disable `retry.enabled`, `retry.modelFallback`, usage-aware fallback, context promotion, advisor, automatic stop detection, compaction, auto-learn continuation, and `secrets.enabled: off` (prevents token-shaped story text from being redacted).
- **Mandatory independent completion predicate ([Check worker completion and structured output in omp](https://github.com/vadash/ReTranslator/issues/11#issuecomment-7709153996)):** Exit code `0` alone does **not** prove success (HY4 returned truncated 16k-token output with `stopReason: "length"` and exit `0`). Accept a worker call **only** when **all** checks pass:
  1. Non-blank input was sent and stdout parses as a well-formed NDJSON event stream.
  2. Subprocess exit code `== 0`.
  3. Exactly one final terminal `agent_end` (`isTerminal: true`) appears at the end of the stream. For **strict structured calls** only, an earlier terminal `agent_end` may appear when `omp` injects an idle-reminder continuation: it must be followed by a fresh `agent_start`, and the stream must still end with one final terminal `agent_end` and the single accepted final `yield` in check 7. Prose calls remain strictly single-terminal.
  4. Every completed assistant message reports the exact requested `provider` and base `model`, with zero `retry_fallback_*` or `model_changed` events (halt immediately on mismatch or fallback).
  5. No assistant message has `stopReason` in `{"length", "error", "aborted"}`.
  6. **Prose calls** (drafting, independent revision): non-empty final assistant text ending with `stopReason == "stop"`, followed by source alignment (§5.3).
  7. **Strict structured calls** (alignment, memory/dialogue extraction, continuity/surface checks, focused review, **Targeted repair**): a **single, unambiguous final `yield`** tool submission with `isError == false`, `details.status == "success"`, no schema override, and a complete `details.data` object passing strict local Pydantic v2 validation (`stopReason == "toolUse"` is valid; accompanying assistant prose is ignored). **Reject** missing, partial, superseded, or sectioned `yield` submissions; retry sectioned responses with an explicit single-object instruction within `MAX_SCHEMA_ATTEMPTS` total attempts.

### 7.4 Failure, Retry & Publication-Halt Matrix (Q142) & Reversal Criteria (Q145)
Attempt counters are kept **in memory per run** (Q155) and count **total attempts inclusive of the initial call**, so an explicit resume after inspecting a halt starts fresh while `run_state`, `quota_reset_at`, and `last_error_*` persist in `book_meta`. Structural completeness and worker integrity are hard publication gates; soft continuity/editorial findings and diagnostic length outliers never halt unattended publication.

| Failure Class | Automated Response | Exhaustion / Publication Effect |
| --- | --- | --- |
| Auth failure, CLI error, model/provider mismatch, fallback event, malformed NDJSON stream | Save raw stream to `logs/` and diagnostics in `book_meta` immediately | **Halt** (never retry or publish) |
| Quota / rate limit | Save `quota_reset_at` and wait if reliable future time; else pause (Q104) | **Pause** (never switch model or billing) |
| Network timeout or transient 5xx | Retry same call up to `MAX_TRANSIENT_ATTEMPTS = 5` total attempts | **Halt** before commit |
| `stopReason == "length"` on draft or edit section | **Halve section immediately** at paragraph boundary (no blind retry of same size) | **Halt** if a single paragraph still truncates |
| Structured-output failure (sectioned `yield`, schema error, invalid alignment indices) | Retry same stage with single-object instruction up to `MAX_SCHEMA_ATTEMPTS = 3` total attempts (fall back to section-level memory/alignment on budget or `length` overflow) | **Halt** before commit |
| Alignment detects missing source paragraph, dropped scene break, backward jump, or duplicated/orphaned target block | Retry only the offending draft or edit section up to `MAX_STRUCTURAL_ATTEMPTS = 3` total attempts | **Halt** before commit or publication |
| Confirmed localized continuity (§5.4) or Q140 surface-defect finding | Run narrow alignment-gated **Targeted repair** (±2 paragraphs, max 3 calls/chapter) | Keep intact revised prose, log **advisory** in `review_queue`/`glossary_conflicts`, **publish and continue** |
| Diagnostic char-ratio outlier with valid alignment | Log **advisory** in `review_queue` | **Publish and continue** |
| Malformed `glossary-overrides.tsv` | Report file and row diagnostics without modifying `book.db` | **Pause** cleanly |
| Export file locked or write failure on Windows (Q108) | Keep committed chapter, report stale output (`published_version < content_version`), retry later | **Continue** translation |
| SQLite write failure or rotating backup verification failure | Roll back transaction, preserve prior backups, log diagnostics | **Halt** at failed operation |

**Reversal criteria (Q145 — govern post-implementation tuning):**
1. **Default Proofreading (Q134):** Reverse to direct-only default if longer runs or newer drafting models eliminate consistent blind literary/fidelity gains or introduce uncheckable meaning drift faster than it repairs draft defects.
2. **Model allocation (Q136):** Reopen Muse as editor/utility if provider changes, quotas, or longer runs raise rejection rates or cause recurring fluency/continuity regressions; reconsider HY4 only if a new release eliminates its reasoning-length loops and structured rejects.
3. **Unmarked prose + alignment (Q135):** Reopen multiline marked IDs if production runs show repeated missed omissions, unreliable repair localization, or excessive alignment retry overhead.
4. **Deferred `L1+` summary compression (Q137):** Re-enable hierarchical `L1+` summaries (and Q87 covering-summary refresh) if multi-hundred-chapter runs demonstrate plot amnesia that `L0` summaries, `character_facts`, and `dialogue_records` fail to prevent.
5. **Sub-chapter sectioning (Q138, Q144):** Raise or remove sectioning if newer models stop truncating whole chapters without quality loss; lower `DEFAULT_SECTION_TARGET_UNITS` if `length` halving fires on `>10%` of sections.
6. **Narrow Targeted repair & Q140 surface check (Q139, Q140):** Demote post-revision rewriting to advisory-only `review_queue` if sampled repair audits show net harm or high false-positive churn.

### 7.5 Progress Logging & Diagnostics
Every stage transition, retry, section halving, commit, advisory warning, pause, quota wait, halt, and publication writes a structured line to `logs/runner.log` containing timestamp, book slug, active range, `chapter_num`, stage, outcome, attempt count, and reason/reset time/output path. Raw failed worker stdout/stderr streams save under `logs/` (pruned to the latest 20), and `book_meta.last_error_*` points to the latest halting failure. If SQLite itself is unwritable, emit diagnostics to the service stderr stream before exiting.

---

## 8. CLI Interface & User Commands

### 8.1 Exact Model Selectors & Translation Options
Pass exact `omp` model selectors (including optional `:effort[:speed]` suffixes); no generic `--model` flag and no named presets (V1 Q27, Q30; revised in Q136):

| Option | Default | Behavior |
| --- | --- | --- |
| `--translation-model <id>` | Required on new book | Primary drafting worker; persisted in `book_meta`. |
| `--editor-model <id>` | `--translation-model` | **Proofreading** (independent literary revision) and narrow **Targeted repair**. |
| `--cheap-model <id>` | `--editor-model` | Source alignment, memory/dialogue extraction, continuity/Q140 checks (§5.4), focused review, and `--seed` memory extraction. |
| `--to <lang>` | `ru` | Target language code; sets readable output filename `<book>.<lang>.txt`. |
| `--input <tokens>` | `16k` | Translator working input token budget. |
| `--editor-input <tokens>` | `24k` | Editor working input token budget for full-chapter **Proofreading** (overflows fall back to windowed context, §4.3). |
| `--output <tokens>` | `16k` | Translator/editor output token budget for sectioning calibration. |
| `--chapters <range>` | Full remaining book | Inclusive book-local chapter range (e.g., `101-150`); replaces saved active range (Q106). Warns when starting mid-book without prior memory. **Required** when `--regenerate` is used. |
| `--seed <file>` | None | Import existing translated chapters verbatim + bootstrap memory (§4.2). |
| `--seed-glossary <file>` | None | Import validated TSV into `seed` base glossary layer (§4.2). |
| `--no-review` | Off (review is default) | Skip **Proofreading**; commit and publish after Draft + checks + narrow **Targeted repair**, leaving chapters eligible for later `--review`. |
| `--review` | Active by default | Explicitly enable **Proofreading**; on an already-translated book/range, performs pending **Proofreading** on generated chapters without re-drafting. |
| `--regenerate` | Off | Requires `--chapters <range>` (fails with no changes if omitted). Marks selected generated chapters (skipping seeds) `needs_regen = 1` after a verified backup and re-translates cleanly (§3.3). |
| `--auto` | Off | Immediately grants **Sample approval**, skips sample generation, and runs unattended (§3.4). |

### 8.2 Operational Commands & Resume Semantics
- **`/retranslator <book.txt> [options]`:** Initializes a new book (requires `--translation-model`) or resumes an existing book with its saved settings (no `--resume` flag). Always checks `omp ps` + `runner.lock` + `runner.status.json` first: if live, reports progress without replacing the worker; if halted, reports `last_error_*` for diagnosis before restarting; if `sample_status == 'pending'` (and no `--auto`), verifies `sample_export_complete == 1` (rebuilding the 3 files from `sample/sample.db` if needed) before presenting the saved sample bundle again.
  - **Range & settings updates:** Explicit `--chapters`, model flags, or `--no-review`/`--review` update `book_meta` and apply to unfinished stages going forward without repeating committed translations or completed reviews (Q106–Q107). A bare invocation resumes the earliest unfinished stage in the saved range; once that range completes, a subsequent bare invocation continues through the remaining book in source order. Standalone `--review` without `--chapters` on a completed book selects all unreviewed generated chapters.
- **`/retranslator status <book.txt>`:** Opens `book.db` directly (`mode=ro`), checks `omp ps` + `runner.lock` + `runner.status.json`, and reports live/idle/paused/halted/waiting state, completed vs. pending translation/**Proofreading** counts, model selectors, stale export status (`published_version < content_version` for TXT+glossary and/or `overrides_sha256 != sha256(glossary-overrides.tsv)` for `glossary.tsv`), open advisory counts, and any `quota_reset_at` or `last_error_*`.
- **`/retranslator pause <book.txt>`:** Writes atomic `pause.request` if a runner is live (or updates `book_meta` directly if idle/unlocked). Cancels quota cooldown immediately; otherwise stops cleanly after the active chapter operation commits.
- **`/retranslator export <book.txt>`:** Opens `book.db` directly (`mode=ro`) in one read transaction, overlays validated `glossary-overrides.tsv` from disk, and atomically writes `<book>.<lang>.txt` and `glossary.tsv` without IPC to any live runner and without modifying `book.db` (Q109, Q150).

---

## 9. Empirical Evidence Summary & Decision Ledger

### 9.1 Research & Prototype Evidence Index
All live trials ran on Windows x64 (`win32` build 26100, `omp` 19.6.1) under the authorized model scope (`opencode-go/deepseek-v4.1-flash:high`, `opencode-go/hy4-flash`, `opencode-go/muse-ember-1.1-free:max`; [Choose the models and limits for live trials](https://github.com/vadash/ReTranslator/issues/2#issuecomment-7707507679)) and the blind Russian reader + source-aware evaluation protocol ([Choose how to compare Russian literary translations](https://github.com/vadash/ReTranslator/issues/10#issuecomment-7708770727)). Book text and raw logs remain local.

| Ticket | Key Measured Finding / Research Conclusion | Stated Limits |
| --- | --- | --- |
| [Find reliable ways to judge literary translation](https://github.com/vadash/ReTranslator/issues/3#issuecomment-7706451004) | [Research](https://github.com/vadash/ReTranslator/blob/research/literary-evaluation/docs/research/literary-evaluation.md): fluent prose hides adequacy errors/omissions; pair blind target-reader preference with source-aware error checks; automatic metrics and LLM scores cannot gate literary quality. | Short excerpts, English-centric; no controlled ZH→RU novel human eval. |
| [Find evidence for alternative translation workflows](https://github.com/vadash/ReTranslator/issues/4#issuecomment-7706431384) | [Research](https://github.com/vadash/ReTranslator/blob/research/translation-workflows/docs/research/translation-workflows.md): paragraph context beats sentence-level; general refinement beats critic prompts on fluency/style; no standalone chapter-planning advantage. | Short inputs; no ZH→RU book-length comparison. |
| [Find evidence for continuity across distant chapters](https://github.com/vadash/ReTranslator/issues/5#issuecomment-7706522177) | [Research](https://github.com/vadash/ReTranslator/blob/research/story-continuity/docs/research/story-continuity.md): explicit glossary/name records + recent prose have strongest evidence; far-back compressed summaries/retrieval have thinner evidence. | Mostly ZH→EN / EN→RU on older models. |
| [Test what survives closing omp on Windows](https://github.com/vadash/ReTranslator/issues/6#issuecomment-7708189280) | [Probe](https://github.com/vadash/ReTranslator/tree/prototype/pwsh-service-lifetime/prototype): named `persist` service survived `ctx.shutdown()` and `WM_CLOSE` on PowerShell 7 `conhost` with original Python PID intact. | Excludes `/exit`, Windows Terminal, restrictive jobs, daemon crash, sign-out, reboot. |
| [Check worker completion and structured output in omp](https://github.com/vadash/ReTranslator/issues/11#issuecomment-7709153996) | [Probe](https://github.com/vadash/ReTranslator/tree/prototype/worker-completion/prototype) (20 CLI runs): HY4 exited `0` on `stopReason: "length"` (16k tokens); all 3 models returned single-object nested `$ref` `yield` cleanly; `overlay.yml` disabled internal retry/fallback/redaction. | CLI-reported identity only; no live quota switch or billing audit induced. |
| [Test Russian Humanizer guidance on matched passages](https://github.com/vadash/ReTranslator/issues/19#issuecomment-7710623872) | [Trial](https://github.com/vadash/ReTranslator/tree/14a3167/prototype) (12 drafts, 2 blind rounds): compact Russian paragraph preferred in both rounds (K > J; V > P), better address stability and verbal echo preservation. | Two rounds on 3 short excerpts; exposed one-line dialogue layout hazard. |
| [Compare marked and unmarked literary prose](https://github.com/vadash/ReTranslator/issues/13#issuecomment-7712368142) | [Trial 1](https://github.com/vadash/ReTranslator/tree/6b7737d/prototype) & [Trial 2](https://github.com/vadash/ReTranslator/blob/9d305b6/prototype/trial.py): unmarked prose narrowly preferred in both blind rounds (K > M; X > Z); 3–7% planted losses passed V1's char-ratio band; alignment caught planted drops (and 1 schema-valid bad alignment was caught by local validation + retried). | Short excerpts without shared chapter history; observed ~2.88–2.92× ZH→RU char expansion. |
| [Compare ways to preserve names and character voice](https://github.com/vadash/ReTranslator/issues/14#issuecomment-7713779734) | [Trial](https://github.com/vadash/ReTranslator/blob/0c74d0c/prototype/continuity.py): matched earlier Russian dialogue + remaining previous ending (H) won blind review by preserving familiar `ты` + title in Ch. 478; exposed flat-budget tail displacement in Ch. 208 and paused-name consonant loss missed by alignment. | Hand-selected 14-entry fixture and 600-char trial cap; automatic extraction untested here. |
| [Compare translation and revision workflows on the same text](https://github.com/vadash/ReTranslator/issues/15#issuecomment-7717778451) | [Trial](https://github.com/vadash/ReTranslator/blob/8a0f1be/prototype/screen.py) (Ch. 1–3 + 5 focused scenes): independent revision won both bundles (X > B > K; L > N ≈ B); V1 scan+repair matched direct in 6/8 scenes and dropped a speaker/action in Ch. 3; exposed whole-chapter 32k truncation. | Shared draft history; failed whole-chapter attempts mixed into call counts. |
| [Compare independent revision and direct translation on fresh chapters](https://github.com/vadash/ReTranslator/issues/21#issuecomment-7720674208) | [Trial](https://github.com/vadash/ReTranslator/blob/a070ea9/prototype/finals.py) (Ch. 5–6, 209–210, unseen 612–613, independent histories): independent revision won all 3 pairs (123 vs. 81 calls, +52%; 159 vs. 109 summed min); exposed 3 required checks: Ch. 210 address drift, Ch. 613 term drift, Ch. 6 editor grammar error. | Three pairs with sparse starting history; novel-length drift untested. |
| [Test continuity checks for recurring names and forms of address](https://github.com/vadash/ReTranslator/issues/22#issuecomment-7731512005) | [Replay](https://github.com/vadash/ReTranslator/blob/c48701f/prototype/checks.py) (Ch. 1, 83, 248, 209–210, 478, 542, 613, 885): stem lookback recovered 8/8 place links (2 unrelated, 97–122 µs/ch); pause-join caught both dropped-consonant cases; speaker→addressee check flagged all 3 address shifts and passed stable/plural controls. | Manually attributed pairs; automatic attribution and repair harm rate unmeasured. |
| [Test cheaper models in shortlisted translation workflows](https://github.com/vadash/ReTranslator/issues/20#issuecomment-7734016946) | [Role trial](https://github.com/vadash/ReTranslator/blob/3f18a2a/prototype/cheap.py) & [Combined trial](https://github.com/vadash/ReTranslator/blob/de7a78a/prototype/combined.py) (Ch. 33, 74, 100, 123, 500, 507–508): HY4 failed all drafting attempts (16k reasoning loops), missed a Ch. 100 dropped paragraph, and failed Ch. 508 memory after 3 rejects; DeepSeek edit ranked below unedited draft and duplicated Ch. 500 ending; Mixed (DeepSeek draft + Muse edit/memory/alignment) ranked #1 with 0 Muse rejects across both runs. | Short excerpts and 2-chapter combined handoff; long-run provider stability unmeasured. |

### 9.2 Complete Decision Ledger (V1 Q1–Q69 Reconciled + V2 Q70–Q156)
**V1 decisions retained unchanged:** `Arch` (skill + slash command + Python runner), `Q1–Q4`, `Q6–Q13`, `Q15`, `Q17`, `Q22`, `Q26–Q28`, `Q33`, `Q35–Q36`, `Q38–Q39`, `Q41`, `Q43–Q44`, `Q46`, `Q48–Q49`, `Q51–Q54`, `Q57–Q63`, `Q65–Q69`.

**V1 decisions reopened or superseded in V2:**
- `Q5`, `Q20`, `Q56`, `Q64` → superseded by **Q103, Q134, Q141** (Draft → **Proofreading** default; chapter-level checkpoints; `--no-review` opt-out).
- `Q14`, `Q23`, `Q29`, `Q31`, `Q40` → superseded by **Q137, Q143** (4 reserved context lanes, `dialogue_records`, `L0`-only summaries; `L1+` deferred).
- `Q16`, `Q24` → superseded by **Q135** (unmarked prose + independent structured alignment; char ratio demoted to advisory).
- `Q18`, `Q30`, `Q42` → revised by **Q136** (`--translation-model`, `--editor-model`, `--cheap-model`).
- `Q19`, `Q45` → revised by **Q138, Q144** (chapter commit unit with balanced 600-unit sectioning and one-way reasoning-calibrated downward cap).
- `Q21`, `Q35`, `Q55`, `Q67` → refined by **Q146, Q149** (11-table schema; disk-only `glossary-overrides.tsv` overlay).
- `Q25`, `Q32`, `Q34` → refined by **Q139–Q140, Q142** (narrow alignment-gated **Targeted repair** after focused continuity review or Q140 surface detection; structural hard gates vs. advisory quality fallback).
- `Q37`, `Q50` → refined by **Q105–Q106, Q108–Q109, Q150–Q151, Q155–Q156** (chapter-op pause boundary, explicit range switch, continue on locked export, `mode=ro` exports, OS `runner.lock`, in-memory retries).
- `Q47` → revised by **Q93–Q101, Q147, Q154** (disposable `sample/build.db → sample/sample.db`, one-time **Sample approval**, `--auto` zero sample calls).
- `Q7.1` future-alias exclusion → revised by **Q88** (book-wide bare **Alias mapping** spellings with `link_chapter_num < N` identity cutoff).

**V2 decision tickets (Q70–Q156 + prototype resolutions):**

| IDs | Topic | Deciding Ticket | Final V2 Position |
| --- | --- | --- | --- |
| **Q70–Q77** | V2 scope & priority order | [ReTranslator TDD v2 map](https://github.com/vadash/ReTranslator/issues/1) | Keep V1 goals; challenge any mechanism with evidence; rank Literary quality → Continuity → Unattended reliability → Cost/speed. |
| **Q78–Q82** | Trial model scope | [Choose the models and limits for live trials](https://github.com/vadash/ReTranslator/issues/2#issuecomment-7707507679) | Authorized DeepSeek Flash high, HY4 Flash high, Muse Ember max only; no silent fallback; book text/logs kept local. |
| **Q83–Q92** | Source-order context & aliases | [Define what earlier chapters may know](https://github.com/vadash/ReTranslator/issues/7#issuecomment-7708056572) | Strict `< N` story cutoff; book-wide bare **Alias mapping** spellings (`link_chapter_num < N` reveal); user overrides global; backfill leaves later work valid. |
| **Q93–Q101** | Disposable sample boundary | [Set the boundary for sample approval and replacement](https://github.com/vadash/ReTranslator/issues/8#issuecomment-7708417962) | Disposable preview (≤3 story chapters); one-time **Sample approval** authorizes fresh production; `--auto` skips sample. |
| **Q102–Q109** | Interruption & export boundary | [Decide which work must survive interruption](https://github.com/vadash/ReTranslator/issues/9#issuecomment-7708557744) | Separate Draft and **Proofreading** chapter checkpoints; saved `quota_reset_at`; pause cancels cooldown or finishes active chapter op; locked export logs & continues; consistent live export. |
| **Q110–Q121** | Evaluation protocol | [Choose how to compare Russian literary translations](https://github.com/vadash/ReTranslator/issues/10#issuecomment-7708770727) | Blind Russian reader judgment + source-aware error checks; severity rules; consistent preference on fresh & unseen chapters; tie-breaker hierarchy. |
| **Q122–Q132** | Workflow comparison protocol | [Choose translation workflows for a fair comparison](https://github.com/vadash/ReTranslator/issues/12#issuecomment-7709346994) | Matched screening & finals protocol for Direct vs. V1 Scan+Repair vs. Independent Revision; separate Russian guidance test; planning deferred. |
| **Q133** | Compact Russian guidance | [Test Russian Humanizer guidance on matched passages](https://github.com/vadash/ReTranslator/issues/19#issuecomment-7710623872) | Frozen compact Humanizer paragraph appended to every drafting prompt. |
| **Windows probe** | Service lifetime | [Test what survives closing omp on Windows](https://github.com/vadash/ReTranslator/issues/6#issuecomment-7708189280) | Confirm `ready` + `hold=persist`; `conhost` PowerShell 7 close verified; inspect before launch; document untested host caveats. |
| **Worker probe** | Completion contract | [Check worker completion and structured output in omp](https://github.com/vadash/ReTranslator/issues/11#issuecomment-7709153996) | Independent 7-point check; require single complete `yield` object; retry sectioned responses within stage budget. |
| **Coverage trial** | Unmarked prose | [Compare marked and unmarked literary prose](https://github.com/vadash/ReTranslator/issues/13#issuecomment-7712368142) | Unmarked Russian prose with natural paragraph breaks + independent structured alignment. |
| **Continuity trial** | Continuity context | [Compare ways to preserve names and character voice](https://github.com/vadash/ReTranslator/issues/14#issuecomment-7713779734) | Matched earlier Russian dialogue alongside glossary and protected previous ending. |
| **Workflow trials** | Workflow selection | [Compare translation and revision workflows on the same text](https://github.com/vadash/ReTranslator/issues/15#issuecomment-7717778451), [Compare independent revision and direct translation on fresh chapters](https://github.com/vadash/ReTranslator/issues/21#issuecomment-7720674208) | Independent literary revision won screening and all 3 fresh chapter pairs (+52% calls); required checks for address drift, term drift, grammar errors. |
| **Checks replay** | Continuity checks | [Test continuity checks for recurring names and forms of address](https://github.com/vadash/ReTranslator/issues/22#issuecomment-7731512005) | Incremental lookback for place stems, pause-aware name check, speaker→addressee register tracking, focused source review. |
| **Model trials** | Cheaper model roles | [Test cheaper models in shortlisted translation workflows](https://github.com/vadash/ReTranslator/issues/20#issuecomment-7734016946) | DeepSeek Flash high for drafting; Muse Ember max for editing, memory, alignment; HY4 Flash unused. |
| **Q134–Q145** | Unified V2 pipeline & failure rules | [Choose the translation pipeline and its failure rules](https://github.com/vadash/ReTranslator/issues/16#issuecomment-7757174597) | Draft → **Proofreading** default (`--no-review` opt-out); 3 model flags; 4 reserved context lanes (`L0`-only); balanced 600-unit sectioning; alignment-gated **Targeted repair**; Q140 provisional surface check; Q142 halt matrix; 6 Q145 reversal triggers. |
| **Q146–Q156** | Minimal storage & runner | [Choose the smallest reliable storage and runner design](https://github.com/vadash/ReTranslator/issues/17#issuecomment-7765045952) | 11-table schema (`draft_prose`/`final_prose`, `dialogue_records`, `link_chapter_num`, `section_calibration`); disk-only overrides; `sample/build.db → sample/sample.db`; OS `runner.lock` + `runner.status.json`; direct `mode=ro` `status`/`export`; `--regenerate` orphan-only pruning; in-memory retries. |

---

## 10. Scenario Walkthroughs & Implementation Readiness Verification

### 10.1 End-to-End Spec Verification Against Representative Scenarios
Each representative scenario was traced end-to-end against §§2–8 to verify that no unresolved product choice, schema gap, or conflicting invariant remains:

1. **New Chinese novel with ads/TOC + Sample rejection + Crash mid-replacement + Approval:**
   - Preparation (§4.1) probes `gb18030`, strips banner/synopsis/TOC, and writes cleaned `chapters` and `source_paragraphs` to `book.db`.
   - Sampling (§3.4) picks first 3 story chapters, clones `book.db → sample/build.db`, translates + proofreads inside `build.db`, promotes `build.db → sample/sample.db`, exports 3 matching `sample/*` files, and sets `sample_status = 'pending'`. `book.db` contains zero sample prose or memory.
   - User edits `glossary-overrides.tsv` and `style.md`, rejects the sample, and kills the runner halfway through replacement: `sample/sample.db` and the prior 3-file bundle stay intact; both user files are untouched. Resume deletes stale `sample/build.db` and restarts replacement cleanly with the new preferences.
   - Upon **Sample approval**, `sample_status = 'approved'`, `sample/*.db` are deleted, and production translates chapters 1–3 afresh under normal rules. A later `--chapters 50-100` with a different `--editor-model` never re-prompts for approval.
2. **Out-of-order backfill (`--chapters 101-150`, then `1-100`) + Future alias + Chapter 80 regeneration:**
   - Translating 101–150 commits an alias discovered in Ch. 140 (`link_chapter_num = 140`) and an entity linked in Ch. 101.
   - Backfilling Ch. 80 supplies only `source_alias → target_alias` in Lane 1 (Q88) while withholding the Ch. 140 identity reveal, facts, and dialogue (`link_chapter_num >= 80`). Lane 2 uses Ch. 79's ending; Lane 4 stops at any gap.
   - User adds an override in `glossary-overrides.tsv`: zero DB writes occur; chapters 101–150 stay valid and untouched.
   - User runs `--regenerate --chapters 80`: runner takes a verified backup (§3.5), marks `chapters[80].needs_regen = 1`, leaves Ch. 80's old `final_prose` published during drafting/proofreading, swaps `final_prose` and Ch. 80's memory atomically at Tx 2, preserves any entity also referenced by Ch. 90, and prunes only unreferenced Ch. 80-only auto orphans. Later chapters 101–150 remain intact.
3. **Crash mid-Draft vs. Crash mid-Proofreading (Chapter 23):**
   - Crash during section 2/3 of drafting Ch. 23: zero rows written to `book.db`; OS releases `runner.lock`. Resume sees `translation_status = 'pending'` and replays Ch. 23 drafting cleanly from section 1 (Q102).
   - Crash during independent revision or **Targeted repair** of Ch. 23: Tx 1 already committed `draft_prose` (`translation_status = 'translated'`, `proofread_status = 'pending'`, `final_prose IS NULL`). Exports show chapters 1–22. Resume skips drafting and runs **Proofreading** directly from `draft_prose` (Q103).
4. **Windows locked `.ru.txt` + Concurrent live `/retranslator export` + Quota pause + Unclean console kill:**
   - After Tx 2 increments `content_version`, `os.replace` raises `PermissionError` because a reader app holds `witch.ru.txt`. Runner logs stale output (`published_version < content_version`) and advances to Ch. 24 (Q108).
   - Concurrent `/retranslator export` opens `book.db` via `mode=ro` in one read transaction, overlays `glossary-overrides.tsv`, and writes a consistent snapshot through Ch. 23 without touching the runner or `book.db` (Q109, Q150).
   - Quota error with reset time sets `run_state = 'waiting_quota'` and `quota_reset_at`; `/retranslator pause` writes `pause.request`; runner wakes within 5s, deletes `pause.request`, commits `run_state = 'paused'` and `quota_reset_at = NULL`, releases `runner.lock`, and exits cleanly (Q104–Q105).
   - Unclean kill releases `runner.lock` while `run_state` still reads `'running'`. Next `/retranslator` or `status` checks `omp ps` + `runner.lock`, sees no live holder, reports the abrupt stop at `runner.status.json`'s last stage, and resumes safely from SQLite journal recovery ([Test what survives closing omp on Windows](https://github.com/vadash/ReTranslator/issues/6#issuecomment-7708189280)).
5. **Quality, truncation, duplication, and continuity defect gates:**
   - Draft section hits `stopReason == "length"` with exit `0`: `omp_client` rejects it (§7.3); runner immediately halves the section at a paragraph boundary without blind retry (§7.4).
   - Editor duplicates 8 paragraphs across a section boundary (Ch. 500 failure): revision alignment detects non-monotonic target indices / separated duplicate blocks (§5.3) and retries only the offending edit section (halting if still defective after 3 total attempts—never publishing duplicated prose).
   - Revised chapter exhibits a paused-name consonant loss (Ch. 478), a place-name stem split (Ch. 1/83; short-first lookback validated on Ch. 248), an unmotivated `вы`→`ты` switch (Ch. 210), or an editor-introduced agreement error (Ch. 6): continuity focused review or Q140 surface detection confirms the localized defect → narrow **Targeted repair** generates a candidate `REPLACE` → candidate must pass fresh source alignment (rejecting any omission like screening Ch. 3) → if accepted and memory-affecting, memory refreshes once before Tx 2; if rejected or escalated, intact revised prose publishes with an advisory `review_queue` entry.

### 10.2 Residual Uncertainties & Implementation Verification Roadmap
Because prototype evidence covers short excerpts and up to three-chapter pairs on one Windows host, the following items remain **explicitly unverified** and must be tested during implementation:

1. **Long-novel continuity (hundreds to 1,500 chapters):** Plot amnesia under `L0`-only summaries (Q145 trigger #4), automatic speaker/addressee attribution accuracy in `dialogue_records`, `dialogue_records` query selectivity and export latency at 1,500 chapters, and glossary growth under automatic extraction.
2. **Uncalibrated defect checks & repair harm rate:** False-positive rate of the provisional Q140 surface-defect check and net help vs. harm rate of automatic alignment-gated **Targeted repair** (Q145 trigger #6).
3. **Adaptive sectioning calibration:** Whether `DEFAULT_SECTION_TARGET_UNITS = 600` and `OUTPUT_SAFETY_FACTOR = 0.75` keep `length` halving below `10%` across diverse chapter styles and non-CJK (e.g., English) novels (Q145 trigger #5).
4. **Windows filesystem & host edges:** `msvcrt.locking` and `os.replace` behavior under Windows antivirus/search indexers; `persist` service survival under Windows Terminal, typed `/exit`, restrictive job objects, and daemon restarts.
5. **Live provider failure paths:** Real quota-exhaustion responses, `quota_reset_at` header/message parsing, and backend billing/routing stability over multi-hour unattended runs.

**Implementation sequence:**
1. Scaffold `.omp/skills/retranslator/` (`pyproject.toml`, `.python-version`, `uv.lock`, `config/overlay.yml`, `prompts/`, `contracts.py`, `constants.py`).
2. Build core Python modules via red → green TDD along the §2.5 seams (`prepare`/`seed` → `store`/`runner`/`export` → `sample` → `sectioning`/`context`/`glossary` → `omp_client`/`alignment`/`translation`/`memory`/`review`), including real Windows killed-writer journal recovery, `msvcrt.locking` contention, and locked-file export tests.
3. Run a small post-implementation live calibration pass on `tmp/witch-cn-chapters-0001-0003.txt` and an English excerpt to measure section `length` halving rate, Q140 false positives, and automatic `dialogue_records` attribution before full-book use.
4. Package `.omp/commands/retranslator.md` and `.omp/skills/retranslator/SKILL.md` and run `skill-creator` evals.
