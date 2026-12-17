---
name: retranslator
description: Manage ReTranslator novel translation runs for full-length books, from preparation through Sample approval, Proofreading, Targeted repair, glossary overrides, and export. Use when the user asks to translate a novel or long book, starts or resumes a ReTranslator book, checks status, pauses or exports a book workspace, reviews or rejects a translation sample, edits glossary-overrides.tsv or style.md, diagnoses a halted run, or invokes /retranslator; do not use for translating short snippets or single paragraphs.
---

# ReTranslator Manager

Manage one long-form book workspace at a time while preserving the caller's working directory.

## Command routing

The slash command exposes `/retranslator <book.txt> [options]`, `/retranslator status <book.txt>`, `/retranslator pause <book.txt>`, and `/retranslator export <book.txt>`.

- `<book.txt> [options]`: initialize a new book or resume an existing book through this full Manager workflow.
- `status <book.txt>`: dual liveness check plus read-only workspace status.
- `pause <book.txt>`: request a clean pause from a live runner or mark an idle book paused.
- `export <book.txt>`: publish the readable translation and glossary from a read-only snapshot.

The slash command file is `.omp/commands/retranslator.md`; it forwards `$ARGUMENTS` here.

## Invocation and working directory

- `<SKILL_DIR>` is the absolute path of the directory containing this `SKILL.md` (resolve it to an absolute path before running any command; never use a repository-relative path). In this repository it is `<repo_root>\.omp\skills\retranslator`, where `<repo_root>` is the absolute repository root.
- Use the absolute interpreter `"<SKILL_DIR>\.venv\Scripts\python.exe"` on Windows (POSIX fallback: `"<SKILL_DIR>/.venv/bin/python"`) and invoke it with `-m retranslator`.
- If `.venv` is absent, sync dependencies once with `uv sync --project "<SKILL_DIR>" --locked --no-dev`. Never resolve or install dependencies during a run.
- Never `cd` into `<SKILL_DIR>` or any other directory. Run the absolute interpreter from the caller's current working directory so relative book paths, workspaces, and outputs resolve against the caller's cwd. Example: `"<SKILL_DIR>\.venv\Scripts\python.exe" -m retranslator status "books/novel.txt" --json`.
- The caller's cwd is never modified. Do not copy book files into the skill directory.

## Preflight: dual liveness check

Run this before any start, resume, status, pause, or export. Both probes are read-only and work before `book.db` exists.

1. Run a Python read-only probe from the caller's cwd with the absolute `.venv\Scripts\python.exe`. Compute `service_name = lifecycle.service_name_for_book(book)` (`retranslator-<book-slug>`, deterministic ASCII slug with hash suffix for non-ASCII or long stems), check `lifecycle.is_lock_held(paths.lock_path)`, read `lifecycle.read_runner_status(paths.status_path)`, and check `paths.db_path.is_file()`. This inspects `runner.lock` and `runner.status.json` without writing `book.db`.
2. Run `omp ps info retranslator-<book-slug> --json`. Exits non-zero when the unit does not exist. Filter the JSON to `{key, state, pids, policy, restartCount, readyAt, exitedAt, exitCode}`. Never dump `proc.env` secrets.

A runner is live if `omp ps` reports state `starting`, `ready`, or `running`, or reports non-empty `pids`, or the Python probe reports `runner_lock_held` as true. When live:

- For start/resume/prepare/sample/seed/regenerate requests: report live status using `status --json` if `book.db` exists, plus `runner.status.json`, plus `omp ps logs retranslator-<book-slug> --lines 20` filtered to safe fields, and stop.
- NEVER relaunch or replace the service. A second launch would try to replace an existing `restart=no` service and lose the run.
- Never write `book.db` while a runner holds `runner.lock`. Read-only `status` and `export` (`mode=ro`) and sentinel-based `pause` (`pause.request`) remain safe while a runner is live.

## Start or resume a book

1. Run the dual liveness check. If live, stop at the live report.
2. If `book.db` does not exist yet (new book; requires `--translation-model`), inspect the source text and run **Hybrid preparation** (`prepare <book.txt> ...`, generating `<book>.retranslator/prepare.py` only if needed).
3. If `--seed` or `--seed-glossary` was requested, run `translate <book.txt>` with those seed flags first (pausing on ambiguous `--seed` alignment even under `--auto`), then continue without the seed flags.
4. If `book.db` exists and `run_state` is `halted` (or `abrupt_stop_detected`), run **Halt diagnosis**: surface `last_error_stage`, `last_error_message`, and `last_error_log_path` before restarting. Inspect `logs/runner.log` and the pointed worker log, explain the cause, fix it, then resume. Never blindly restart a halted book.
5. Check the **Sample approval** gate unless `--auto` was passed:
   - If `sample_status` is `pending`, verify `sample_export_complete == 1` and the three sample files exist (rebuild from `sample/sample.db` with `sample show` when incomplete), then present the sample bundle and wait for user decision instead of starting production.
   - If `sample_status` is `none` (freshly prepared book with no sample yet), run `translate <book.txt> [options]` once in the foreground (not as a `hold=persist` service, after confirming the book is not live) to build the disposable `sample/build.db` -> `sample/sample.db`, export the 3-file bundle, and set `sample_status = 'pending'`. Present the resulting bundle (or run `sample show <book.txt>`) and wait for **Sample approval**. (If zero untranslated story chapters exist, `translate` skips sampling.)
6. Once `sample_status` is `approved` (or `--auto` is supplied), launch the persistent production run below. Existing books resume saved settings without any `--resume` flag; explicit model flags, `--chapters`, `--review`, or `--no-review` update saved settings for unfinished stages.

### CLI options

- `--translation-model <id>`: drafting model; required for a new book; persisted in `book_meta`.
- `--editor-model <id>`: Proofreading and Targeted repair model; defaults to the translation model.
- `--cheap-model <id>`: alignment, memory extraction, continuity checks, focused review, and seed memory extraction; defaults to the editor model.
- `--to <lang>`: target language code; defaults to `ru`; output filename uses `<book>.<lang>.txt`.
- `--input <tokens>`: translator input token budget; defaults to 16k.
- `--editor-input <tokens>`: editor input token budget for Proofreading; defaults to 24k.
- `--output <tokens>`: translator/editor output token budget; defaults to 16k.
- `--chapters <range>`: inclusive book-local chapter range such as `101-150`; replaces the saved active range; required with `--regenerate`.
- `--seed <file>`: import existing translated chapters verbatim and bootstrap story memory; returns after seeding.
- `--seed-glossary <file>`: validate and import a UTF-8 glossary TSV into the `seed` layer; returns after seeding. Invalid rows pause cleanly with file/row diagnostics and leave `book.db` untouched.
- `--no-review`: skip Proofreading, commit after Draft plus checks and Targeted repair, and leave chapters eligible for later `--review`.
- `--review`: Proofreading is enabled by default; on an already-translated book or range, run pending Proofreading without re-drafting.
- `--regenerate`: requires `--chapters <range>`; re-translates selected generated chapters after a verified backup and skips seeded chapters. Cannot combine with `--seed` or `--seed-glossary`.
- `--auto`: immediately grants Sample approval, skips sample generation, and runs unattended. Ambiguous seed alignment still pauses; ambiguous cleanup retains passages and reports them.

Passing `--seed` or `--seed-glossary` to `translate` performs seeding and returns `0`. To continue translation or generate a sample afterward, invoke `translate` again without those flags. Prepare accepts `--encoding`, `--title`, `--author`, `--source-lang`, and the same model, `--to`, budget, review, and `--auto` options.

## Hybrid preparation and autonomy gate

Inspect the beginning, middle, and end of `<book>.txt` before choosing preparation rules. Separate story prose (narration, dialogue, headings, scene breaks, prologues, epilogues, side stories) from ads, promotional synopses, generated tables of contents, navigation links, download notices, and author or translator commentary. Preserve in-story letters and narrator asides.

- Use bundled `prepare` when the layout is regular.
- Generate `<book>.retranslator/prepare.py` only when custom rules are required, such as hard-wrapped line joining.
- A custom `prepare.py` must define `preprocess(text)` and/or `prepare(text, *, auto: bool = False)`. Returned `PreparedBook` chapters and paragraphs need contiguous 1-based `chapter_num` and `seq`, valid `section_kind`, and non-empty prose paragraphs.
- Ask no upfront questionnaire. Only pause with a short translated example when cleanup could delete ambiguous story text. Under `--auto`, retain ambiguous passages and report them instead of deleting them.

## Sample approval (disposable 3-file bundle)

When a sample is pending and no `--auto` was requested, run `sample show <book.txt>` and present the complete bundle:

- The three paths: `sample/original.txt`, `sample/translation.txt`, `sample/glossary.tsv` under `<book>.retranslator/`.
- A target-language excerpt, key term choices, usage summary, and the copyable Q69 evaluation prompt. The prompt asks an external reviewer to compare original and translation chapter by chapter, quote both passages, separate factual adequacy errors from stylistic preferences, output reusable `glossary-overrides.tsv` and `style.md` updates, and not rewrite the entire sample.
- The sample is disposable preview data stored outside `book.db`; production rows are never reused from it.

Apply user critique to `<book>.retranslator/glossary-overrides.tsv` and `<book>.retranslator/style.md`. Editing either file leaves the current preview intact. If the user rejects the sample, run `sample reject <book.txt>` to regenerate the same sample chapters in a fresh `sample/build.db` with the latest preferences, then present the new bundle. When the user approves, run `sample approve <book.txt>` (which commits **Sample approval** and deletes pending `sample/*.db`), then launch fresh production as a persistent unattended run (production re-translates sampled chapters from scratch).

## Launch a persistent unattended run

Use persistent service launch for production runs only — after the dual liveness check proves the book is not live and either **Sample approval** exists (`sample_status == 'approved'`) or `--auto` grants it. (Initial foreground sample builds while `sample_status == 'none'` run once without `hold=persist`.)

1. Launch through the `omp` bash tool with deterministic service name `retranslator-<book-slug>`:

   - `command`: `"<SKILL_DIR>\.venv\Scripts\python.exe" -u -m retranslator translate "<book.txt>" <options>`
   - `name`: `retranslator-<book-slug>`
   - `ready`: `{ log: "retranslator ready:", timeout: 30 }`

   The runner emits one flushed stderr line only after acquiring `RunnerLock`: `retranslator ready: service=<service_name> pid=<pid>`. It never emits before the lock and never emits when lock acquisition fails.
2. Immediately promote the service: `omp ps mode retranslator-<book-slug> persist`.
3. Immediately verify with `omp ps info retranslator-<book-slug> --json` (filtering out `proc.env`): require `state == "ready"`, `hold=persist`, and `restart=no`. The default service policy is `restart=no`; never override it.
4. Only after confirming `ready` and `hold=persist`, tell the user they may exit the interactive `omp` session or close the tested PowerShell 7 `conhost` window. On untested hosts, recommend keeping the window open when uninterrupted runs matter.

Windows lifetime caveats: the persist behavior is tested only on PowerShell 7 `conhost`. Typed `/exit`, Windows Terminal, restrictive job objects, daemon crashes, user sign-out, and reboot are untested and may terminate the service. State these limits rather than promising persistence.

## Operations

- `status <book.txt> [--json]`: opens `book.db` with `mode=ro` and performs zero writes. Combine with the dual liveness check and report live/idle/paused/halted/waiting state, translation and Proofreading counts, saved models, stale export status, open advisories, `quota_reset_at`, and any `last_error_*` fields.
- `pause <book.txt>`: if a runner is live, write the atomic `pause.request` sentinel; the runner cancels quota cooldown and stops cleanly after the active chapter operation commits. If the book is unlocked and idle, the command directly commits `run_state = 'paused'`.
- `export <book.txt>`: opens `book.db` with `mode=ro` in one read transaction, overlays validated `glossary-overrides.tsv` from disk, and atomically writes `<book>.<lang>.txt` and `glossary.tsv`. It uses no IPC to a live runner and never modifies `book.db`.

## Halt diagnosis

On a halted book, always show `last_error_stage`, `last_error_message`, and `last_error_log_path` before proposing a restart. Read `logs/runner.log` and the referenced worker log to identify the failing stage, then fix the cause and resume with the appropriate flags. Do not start a parallel runner or clear halt state manually.

## Vocabulary

- **Alias mapping**: pairs a name or nickname in the source with its translated form, usable before the story reveals the referent.
- **Sample approval**: permission to translate the book after reviewing the disposable sample; published wording may differ from the sample.
- **Targeted repair**: checks a flagged passage against the source and corrects a specific defect when needed; a repaired chapter can still be due for Proofreading.
- **Proofreading**: the default full-chapter independent literary revision of generated prose, including passages without warnings; it counts as complete even when the reviewer makes no changes.
