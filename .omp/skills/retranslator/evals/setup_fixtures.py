from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import time
from collections.abc import Sequence
from contextlib import closing
from pathlib import Path

from retranslator import export, lifecycle, sample, store
from retranslator.prepare import prepare_book

MODEL = "opencode-go/deepseek-v4.1-flash:high"
FIXED_TIME = "2026-12-17T00:00:00+00:00"
ALIGNMENT_ERROR_MESSAGE = "Structured alignment omitted source paragraph 2"

BOOK_CHAPTERS: tuple[tuple[str, tuple[str, ...]], ...] = (
    (
        "Chapter 1: The Lantern",
        (
            "Mira opened the wooden shutter and looked at the empty street.",
            "A cold wind moved the paper lantern above the door.",
        ),
    ),
    (
        "Chapter 2: The Letter",
        (
            "A sealed letter lay on the kitchen table before noon.",
            "Mira broke the wax seal and read the first line twice.",
        ),
    ),
)

TWO_CHAPTER_TEXT = (
    "\n\n".join("\n\n".join((heading, *paragraphs)) for heading, paragraphs in BOOK_CHAPTERS) + "\n"
)

SAMPLE_TRANSLATED_HEADING = "Глава 1: Фонарь"
SAMPLE_TRANSLATED_PARAGRAPHS = (
    "Мира открыла деревянный ставень и посмотрела на пустую улицу.",
    "Холодный ветер качнул бумажный фонарь над дверью.",
)
SAMPLE_GLOSSARY_ROW = export.GlossaryRow("Mira", "Мира", "character", "main character")
OPS_OVERRIDE_ROW = export.GlossaryRow("Mira", "Мира-исправленная", "character", "preferred name")


def _write_book(book_path: Path) -> None:
    book_path.parent.mkdir(parents=True, exist_ok=True)
    book_path.write_text(TWO_CHAPTER_TEXT, encoding="utf-8")


def _prepare(book_path: Path) -> store.WorkspacePaths:
    prepare_book(book_path, manual_encoding="utf-8", auto=True, translation_model=MODEL)
    return store.WorkspacePaths.for_book(book_path)


def _update_book_meta(paths: store.WorkspacePaths, **values: str | int) -> None:
    assignments = ", ".join(f"{column} = ?" for column in values)
    with closing(store.open_writer(paths.db_path)) as conn, store.write_transaction(conn):
        conn.execute(
            f"UPDATE book_meta SET {assignments} WHERE id = 1",
            tuple(values.values()),
        )


def _create_sample_db(paths: store.WorkspacePaths) -> None:
    heading, source_paragraphs = BOOK_CHAPTERS[0]
    translated_prose = json.dumps(list(SAMPLE_TRANSLATED_PARAGRAPHS), ensure_ascii=False)
    paths.sample_dir.mkdir(parents=True, exist_ok=True)
    with closing(store.open_writer(paths.sample_db)) as conn:
        store.init_schema(conn)
        with store.write_transaction(conn):
            conn.execute(
                "INSERT INTO book_meta (id, target_lang, translation_model, editor_model) "
                "VALUES (1, ?, ?, ?)",
                ("ru", MODEL, MODEL),
            )
            conn.execute(
                "INSERT INTO chapters (chapter_num, original_heading, translated_heading, "
                "translation_status, proofread_status, final_prose) "
                "VALUES (1, ?, ?, 'translated', 'completed', ?)",
                (heading, SAMPLE_TRANSLATED_HEADING, translated_prose),
            )
            conn.executemany(
                "INSERT INTO source_paragraphs (chapter_num, seq, text) VALUES (1, ?, ?)",
                [(seq, text) for seq, text in enumerate(source_paragraphs, start=1)],
            )
            conn.execute(
                "INSERT INTO glossary (type, source, target, notes, first_seen_chapter) "
                "VALUES (?, ?, ?, ?, 1)",
                (
                    SAMPLE_GLOSSARY_ROW.entity_type,
                    SAMPLE_GLOSSARY_ROW.source,
                    SAMPLE_GLOSSARY_ROW.target,
                    SAMPLE_GLOSSARY_ROW.notes,
                ),
            )
            conn.executemany(
                "INSERT INTO section_calibration "
                "(model_id, role, source_units, reported_output_tokens, created_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (
                    (MODEL, "draft", 42.0, 120, FIXED_TIME),
                    (MODEL, "edit", 38.0, 95, FIXED_TIME),
                ),
            )


def _write_halted_logs(paths: store.WorkspacePaths) -> Path:
    paths.logs_dir.mkdir(parents=True, exist_ok=True)
    worker_log = paths.logs_dir / "chapter-002-alignment-failed.log"
    worker_log.write_text(
        "Synthetic failed-worker log for eval fixture.\n"
        "stage=alignment\n"
        "chapter=2\n"
        f"error={ALIGNMENT_ERROR_MESSAGE}\n",
        encoding="utf-8",
    )
    log_path = str(worker_log)
    records = (
        {
            "timestamp": FIXED_TIME,
            "book_slug": lifecycle.book_slug(paths.book_path),
            "active_range": None,
            "chapter_num": 2,
            "stage": "alignment",
            "outcome": "worker_error",
            "attempt": 1,
            "reason": ALIGNMENT_ERROR_MESSAGE,
            "reset_at": None,
            "output_path": log_path,
            "message": f"chapter 2: {ALIGNMENT_ERROR_MESSAGE}",
        },
        {
            "timestamp": FIXED_TIME,
            "book_slug": lifecycle.book_slug(paths.book_path),
            "active_range": None,
            "chapter_num": 2,
            "stage": "alignment",
            "outcome": "halted",
            "attempt": None,
            "reason": ALIGNMENT_ERROR_MESSAGE,
            "reset_at": None,
            "output_path": log_path,
            "message": f"chapter 2 halted: {ALIGNMENT_ERROR_MESSAGE}",
        },
    )
    (paths.logs_dir / "runner.log").write_text(
        "".join(
            json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n" for record in records
        ),
        encoding="utf-8",
    )
    return worker_log


def materialize_all(dest: Path) -> None:
    dest = dest.resolve()
    dest.mkdir(parents=True, exist_ok=True)

    tiny_destination = dest / "novels" / "tiny_book.txt"
    tiny_destination.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(Path(__file__).with_name("files") / "tiny_book.txt", tiny_destination)

    guarded = dest / "books" / "guarded_book.txt"
    _write_book(guarded)
    _update_book_meta(_prepare(guarded), run_state="running")

    sample_book = dest / "books" / "sample_book.txt"
    _write_book(sample_book)
    sample_paths = _prepare(sample_book)
    _update_book_meta(
        sample_paths,
        sample_status="pending",
        sample_export_complete=1,
        sample_chapters_json="[1]",
    )
    _create_sample_db(sample_paths)
    sample.export_sample_bundle(sample_paths, [1])

    halted_book = dest / "books" / "halted_book.txt"
    _write_book(halted_book)
    halted_paths = _prepare(halted_book)
    worker_log = _write_halted_logs(halted_paths)
    _update_book_meta(
        halted_paths,
        run_state="halted",
        last_error_stage="alignment",
        last_error_message=ALIGNMENT_ERROR_MESSAGE,
        last_error_log_path=str(worker_log),
    )

    ops_book = dest / "books" / "ops_book.txt"
    _write_book(ops_book)
    ops_paths = _prepare(ops_book)
    _update_book_meta(ops_paths, run_state="running", content_version=2, published_version=1)
    with closing(store.open_writer(ops_paths.db_path)) as conn, store.write_transaction(conn):
        conn.execute(
            "UPDATE chapters SET translated_heading = ?, final_prose = ?, "
            "translation_status = 'translated', proofread_status = 'completed' "
            "WHERE chapter_num = 1",
            (
                SAMPLE_TRANSLATED_HEADING,
                json.dumps(list(SAMPLE_TRANSLATED_PARAGRAPHS), ensure_ascii=False),
            ),
        )
        conn.execute(
            "INSERT INTO glossary (type, source, target, notes, first_seen_chapter) "
            "VALUES (?, ?, ?, ?, 1)",
            (
                SAMPLE_GLOSSARY_ROW.entity_type,
                SAMPLE_GLOSSARY_ROW.source,
                SAMPLE_GLOSSARY_ROW.target,
                SAMPLE_GLOSSARY_ROW.notes,
            ),
        )
    ops_paths.overrides_path.write_text(
        export.render_glossary_tsv([OPS_OVERRIDE_ROW]), encoding="utf-8"
    )


def hold_lock(book_path: Path, *, chapter: int, stage: str) -> None:
    paths = store.WorkspacePaths.for_book(book_path)
    if not paths.db_path.is_file():
        raise SystemExit(f"Prepared book not found: {paths.db_path}")
    service_name = lifecycle.service_name_for_book(paths.book_path)
    lock = lifecycle.RunnerLock(paths.lock_path, paths.status_path)
    lock.acquire()
    try:
        lifecycle.write_runner_status(
            paths.status_path,
            lifecycle.RunnerStatus(
                pid=os.getpid(),
                service_name=service_name,
                chapter_num=chapter,
                stage=stage,
                started_at=FIXED_TIME,
                updated_at=FIXED_TIME,
            ),
        )
        print(
            f"retranslator ready: service={service_name} pid={os.getpid()}",
            file=sys.stderr,
            flush=True,
        )
        while True:
            time.sleep(3600)
    finally:
        lock.release()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Materialize isolated external-cwd workspaces for the retranslator evals."
    )
    parser.add_argument("--dest", type=Path, help="Directory that receives eval 1-5 workspaces.")
    parser.add_argument(
        "--hold-lock",
        type=Path,
        metavar="BOOK",
        help="Acquire the book runner lock, publish runner status, and sleep until terminated.",
    )
    parser.add_argument("--chapter", type=int, default=1, help="Chapter number in runner status.")
    parser.add_argument("--stage", default="draft", help="Stage name in runner status.")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.hold_lock is not None:
        hold_lock(args.hold_lock, chapter=args.chapter, stage=args.stage)
        return 0
    if args.dest is None:
        raise SystemExit("--dest is required unless --hold-lock is used")
    materialize_all(args.dest)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
