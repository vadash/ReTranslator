import hashlib
import json
import os
import stat
import subprocess
import sys
from contextlib import closing, contextmanager
from pathlib import Path

import pytest

from retranslator import export, lifecycle, store


def _execute(paths, sql, params=()):
    with (
        closing(store.open_writer(paths.db_path)) as conn,
        store.write_transaction(conn),
    ):
        conn.execute(sql, params)


def _insert(paths, table, values):
    columns = list(values)
    placeholders = ", ".join("?" for _ in columns)
    _execute(
        paths,
        f"INSERT INTO {table} ({', '.join(columns)}) VALUES ({placeholders})",
        tuple(values[column] for column in columns),
    )


def _update(paths, table, values, where="", params=()):
    assignments = ", ".join(f"{column} = ?" for column in values)
    suffix = f" {where}" if where else ""
    _execute(
        paths,
        f"UPDATE {table} SET {assignments}{suffix}",
        (*values.values(), *params),
    )


def _create_book(tmp_path, *, name="novel.txt", meta=None):
    book = tmp_path / name
    book.write_bytes("Глава 1\n\nИсходный текст.\n".encode())
    paths = store.WorkspacePaths.for_book(book)
    paths.ensure_workspace_dir()
    with closing(store.open_writer(paths.db_path)) as conn:
        store.init_schema(conn)
    merged = {"run_state": "idle", "target_lang": "ru"}
    if meta:
        merged.update(meta)
    _insert(paths, "book_meta", {"id": 1, **merged})
    return book, paths


def _insert_chapter(
    paths,
    chapter_num,
    *,
    translated_heading=None,
    final_prose=None,
    translation_status="pending",
    proofread_status="pending",
    origin="generated",
):
    _insert(
        paths,
        "chapters",
        {
            "chapter_num": chapter_num,
            "original_heading": f"Глава {chapter_num}",
            "translated_heading": translated_heading,
            "origin": origin,
            "translation_status": translation_status,
            "proofread_status": proofread_status,
            "final_prose": final_prose,
        },
    )


def _read_tsv_rows(path):
    rows = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line:
            continue
        cells = line.split("\t")
        assert len(cells) == 4
        rows.append(cells)
    return rows


def _run_cli(cwd, *args):
    return subprocess.run(
        [sys.executable, "-m", "retranslator", *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )


def test_load_glossary_overrides_returns_empty_when_file_is_absent(tmp_path):
    assert export.load_glossary_overrides(tmp_path / "glossary-overrides.tsv") == []


def test_load_glossary_overrides_parses_headerless_and_optional_header(tmp_path):
    headerless = tmp_path / "headerless.tsv"
    headerless.write_text("Alice\tАлиса\tcharacter\tmain\nBob\tБоб\n", encoding="utf-8")
    with_header = tmp_path / "with_header.tsv"
    with_header.write_bytes(
        "\ufeffsource\ttarget\ttype\tnotes\r\nAlice\tАлиса\tcharacter\tmain\r\nBob\tБоб\r\n".encode()
    )
    expected = [
        export.GlossaryRow("Alice", "Алиса", "character", "main"),
        export.GlossaryRow("Bob", "Боб", "other", ""),
    ]

    assert export.load_glossary_overrides(headerless) == expected
    assert export.load_glossary_overrides(with_header) == expected


@pytest.mark.parametrize(
    ("content", "line_num"),
    [
        ("Alice\tАлиса\nOnlyOneColumn\n", 2),
        ("Alice\tАлиса\tcharacter\nBob\tБоб\talien\n", 2),
        ("Alice\tАлиса\n ALICE \tАлиса-2\n", 2),
        ("Alice\tАлиса\nBob\tБоб\tcharacter\tnotes\textra\n", 2),
        ("\tАлиса\n", 1),
    ],
)
def test_load_glossary_overrides_rejects_malformed_file_with_path_and_line(
    tmp_path, content, line_num
):
    overrides_path = tmp_path / "glossary-overrides.tsv"
    overrides_path.write_text(content, encoding="utf-8")

    with pytest.raises(export.OverridesValidationError) as caught:
        export.load_glossary_overrides(overrides_path)

    error = caught.value
    assert isinstance(error, ValueError)
    assert error.path == overrides_path
    assert error.line_num == line_num
    assert error.reason
    assert str(overrides_path) in str(error)
    assert f"line {line_num}" in str(error)


def test_load_glossary_overrides_rejects_invalid_utf8_with_line_number(tmp_path):
    overrides_path = tmp_path / "glossary-overrides.tsv"
    overrides_path.write_bytes(b"Alice\t\xd0\x90\n\xff\xfe\n")

    with pytest.raises(export.OverridesValidationError) as caught:
        export.load_glossary_overrides(overrides_path)

    assert caught.value.path == overrides_path
    assert caught.value.line_num == 2


def test_get_status_reports_all_fields_and_uses_canonical_proofreading_term(tmp_path):
    override_bytes = "Alice\tАлиса\tcharacter\tmain\n".encode()
    override_hash = hashlib.sha256(override_bytes).hexdigest()
    book, paths = _create_book(
        tmp_path,
        meta={
            "run_state": "halted",
            "target_lang": "de",
            "translation_model": "openai/draft:high",
            "editor_model": "anthropic/edit:medium",
            "cheap_model": "openai/cheap:low",
            "content_version": 5,
            "published_version": 4,
            "overrides_sha256": override_hash,
            "quota_reset_at": "2026-12-17T00:00:00Z",
            "last_error_stage": "proofreading",
            "last_error_message": "worker failed",
            "last_error_log_path": "logs/runner.log",
        },
    )
    paths.overrides_path.write_bytes(override_bytes)
    _insert_chapter(
        paths,
        1,
        translated_heading="Kapitel 1",
        final_prose='["Eins."]',
        translation_status="translated",
        proofread_status="completed",
    )
    _insert_chapter(
        paths,
        2,
        final_prose='["Zwei."]',
        translation_status="seeded",
        proofread_status="exempt",
        origin="seed",
    )
    _insert_chapter(paths, 3, translation_status="pending", proofread_status="pending")
    _insert_chapter(
        paths,
        4,
        translation_status="translated",
        proofread_status="pending",
    )
    for chapter_num, severity, status in (
        (1, "advisory", "open"),
        (2, "advisory", "open"),
        (1, "blocking", "open"),
        (2, "advisory", "resolved"),
    ):
        _insert(
            paths,
            "review_queue",
            {
                "chapter_num": chapter_num,
                "issue_type": "style",
                "severity": severity,
                "source_stage": "continuity",
                "reason": "finding",
                "status": status,
            },
        )
    for chapter_num, status in ((1, "open"), (2, "open"), (1, "resolved")):
        _insert(
            paths,
            "glossary_conflicts",
            {
                "chapter_num": chapter_num,
                "source_term": "Alice",
                "expected_target": "Алиса",
                "observed_target": "Элис",
                "reason": "spelling",
                "status": status,
            },
        )

    status = export.get_status(book)

    assert status.book_path == book.resolve()
    assert status.workspace_dir == paths.workspace_dir
    assert status.db_path == paths.db_path
    assert status.run_state == "halted"
    assert status.target_lang == "de"
    assert status.total_chapters == 4
    assert status.translated_chapters == 2
    assert status.seeded_chapters == 1
    assert status.completed_translation_chapters == 3
    assert status.pending_translation_chapters == 1
    assert status.proofread_completed == 1
    assert status.proofread_pending == 2
    assert status.proofread_exempt == 1
    assert status.translation_model == "openai/draft:high"
    assert status.editor_model == "anthropic/edit:medium"
    assert status.cheap_model == "openai/cheap:low"
    assert status.content_version == 5
    assert status.published_version == 4
    assert status.overrides_sha256_db == override_hash
    assert status.overrides_sha256_disk == override_hash
    assert status.txt_stale is True
    assert status.glossary_stale is True
    assert status.export_stale is True
    assert status.open_review_advisories == 2
    assert status.open_review_blocking == 1
    assert status.open_glossary_conflicts == 2
    assert status.open_advisory_count == 4
    assert status.quota_reset_at == "2026-12-17T00:00:00Z"
    assert status.last_error_stage == "proofreading"
    assert status.last_error_message == "worker failed"
    assert status.last_error_log_path == "logs/runner.log"
    assert status.active_range is None
    assert status.service_name == lifecycle.service_name_for_book(book)
    assert status.runner_lock_held is False
    assert status.runner_status is None
    assert status.abrupt_stop_detected is False

    data = status.to_dict()
    assert data["book_path"] == str(book.resolve())
    assert data["workspace_dir"] == str(paths.workspace_dir)
    assert data["db_path"] == str(paths.db_path)
    assert data["target_lang"] == "de"
    assert data["open_advisory_count"] == 4
    assert data["active_range"] is None
    assert data["service_name"] == lifecycle.service_name_for_book(book)
    assert data["runner_lock_held"] is False
    assert data["runner_status"] is None
    assert data["abrupt_stop_detected"] is False
    assert json.loads(json.dumps(data)) == data
    assert len(data) == 36

    formatted = status.format_status()
    assert "Proofreading" in formatted
    assert "editing pass" not in formatted.lower()
    assert "post-editing" not in formatted.lower()
    for text in (
        "halted",
        "openai/draft:high",
        "anthropic/edit:medium",
        "openai/cheap:low",
        "2026-12-17T00:00:00Z",
        "worker failed",
    ):
        assert text in formatted


def test_status_stale_flags_track_versions_and_override_file_lifecycle(tmp_path):
    empty_digest = hashlib.sha256(b"").hexdigest()
    first_bytes = b"Alice\t\xd0\x90\xd0\xbb\xd0\xb8\xd1\x81\xd0\xb0\n"
    first_digest = hashlib.sha256(first_bytes).hexdigest()
    book, paths = _create_book(
        tmp_path,
        meta={
            "content_version": 2,
            "published_version": 2,
            "overrides_sha256": empty_digest,
        },
    )

    fresh = export.get_status(book)
    assert (fresh.txt_stale, fresh.glossary_stale, fresh.export_stale) == (
        False,
        False,
        False,
    )

    paths.overrides_path.write_bytes(first_bytes)
    changed_disk = export.get_status(book)
    assert (changed_disk.txt_stale, changed_disk.glossary_stale) == (False, True)
    assert changed_disk.export_stale is True

    _update(paths, "book_meta", {"overrides_sha256": first_digest}, "WHERE id = ?", (1,))
    synced = export.get_status(book)
    assert (synced.txt_stale, synced.glossary_stale, synced.export_stale) == (
        False,
        False,
        False,
    )

    paths.overrides_path.write_bytes(b"Alice\tChanged\n")
    modified = export.get_status(book)
    assert (modified.txt_stale, modified.glossary_stale) == (False, True)

    paths.overrides_path.unlink()
    deleted = export.get_status(book)
    assert (deleted.txt_stale, deleted.glossary_stale) == (False, True)

    _update(paths, "book_meta", {"overrides_sha256": empty_digest}, "WHERE id = ?", (1,))
    deleted_synced = export.get_status(book)
    assert (deleted_synced.txt_stale, deleted_synced.glossary_stale) == (False, False)

    _update(paths, "book_meta", {"content_version": 3}, "WHERE id = ?", (1,))
    unpublished = export.get_status(book)
    assert (unpublished.txt_stale, unpublished.glossary_stale) == (True, True)
    assert unpublished.export_stale is True

    _update(paths, "book_meta", {"published_version": 3}, "WHERE id = ?", (1,))
    published = export.get_status(book)
    assert (published.txt_stale, published.glossary_stale, published.export_stale) == (
        False,
        False,
        False,
    )


def test_status_and_export_use_mode_ro_single_read_transaction_and_zero_writes(
    tmp_path, monkeypatch
):
    book, paths = _create_book(
        tmp_path,
        meta={"content_version": 1, "published_version": 1},
    )
    _insert_chapter(
        paths,
        1,
        translated_heading="Глава 1",
        final_prose='["Текст."]',
        translation_status="translated",
        proofread_status="completed",
    )
    source_bytes = book.read_bytes()
    db_bytes = paths.db_path.read_bytes()
    before_stat = paths.db_path.stat()
    events = []
    real_open = store.open_readonly
    real_transaction = store.read_transaction

    def tracking_open(db_path):
        events.append("open")
        return real_open(db_path)

    @contextmanager
    def tracking_transaction(conn):
        events.append("begin")
        with real_transaction(conn):
            yield conn
        events.append("end")

    monkeypatch.setattr(store, "open_readonly", tracking_open)
    monkeypatch.setattr(store, "read_transaction", tracking_transaction)
    original_mode = stat.S_IMODE(before_stat.st_mode)
    os.chmod(paths.db_path, stat.S_IREAD)
    try:
        status = export.get_status(book)
        result = export.export_book(book)
    finally:
        os.chmod(paths.db_path, original_mode)

    assert status.total_chapters == 1
    assert result.chapter_count == 1
    assert events == ["open", "begin", "end", "open", "begin", "end"]
    assert paths.db_path.read_bytes() == db_bytes
    assert paths.db_path.stat().st_mtime_ns == before_stat.st_mtime_ns
    for suffix in ("-journal", "-wal", "-shm"):
        assert not paths.db_path.with_name(paths.db_path.name + suffix).exists()
    assert book.read_bytes() == source_bytes


def test_export_writes_utf8_text_in_chapter_order_and_skips_unpublished(tmp_path):
    book, paths = _create_book(tmp_path)
    _insert_chapter(
        paths,
        3,
        final_prose="Третий абзац.",
        translation_status="translated",
        proofread_status="completed",
    )
    _insert_chapter(
        paths,
        1,
        translated_heading="Глава 1",
        final_prose=json.dumps(["Первый абзац.", "Второй абзац."], ensure_ascii=False),
        translation_status="translated",
        proofread_status="completed",
    )
    _insert_chapter(
        paths,
        2,
        translated_heading="Глава 2",
        final_prose=None,
        translation_status="translated",
        proofread_status="pending",
    )

    result = export.export_book(book)

    assert result.txt_path == paths.output_txt_path("ru")
    assert result.glossary_path == paths.glossary_path
    assert result.chapter_count == 2
    assert result.glossary_entry_count == 0
    expected = "Глава 1\n\nПервый абзац.\n\nВторой абзац.\n\nТретий абзац.\n"
    raw = result.txt_path.read_bytes()
    assert not raw.startswith(b"\xef\xbb\xbf")
    assert b"\r\n" not in raw
    assert raw == expected.encode("utf-8")
    assert result.glossary_path.read_bytes() == b""


def test_export_merges_aliases_and_overrides_and_restores_db_entries(tmp_path):
    book, paths = _create_book(tmp_path, meta={"content_version": 2, "published_version": 2})
    _insert_chapter(
        paths,
        1,
        translated_heading="Глава 1",
        final_prose="Текст.",
        translation_status="translated",
        proofread_status="completed",
    )
    _insert(
        paths,
        "glossary",
        {
            "entity_id": 1,
            "type": "character",
            "source": "Alice",
            "target": "Алиса",
            "notes": "main",
        },
    )
    _insert(
        paths,
        "glossary",
        {
            "entity_id": 2,
            "type": "place",
            "source": "Paris",
            "target": "Париж",
        },
    )
    _insert(
        paths,
        "glossary_aliases",
        {
            "alias_id": 1,
            "entity_id": 1,
            "source_alias": "Ali",
            "target_alias": "Эли",
        },
    )
    _insert(
        paths,
        "glossary_aliases",
        {
            "alias_id": 2,
            "entity_id": None,
            "source_alias": "Liz",
            "target_alias": "Лиз",
        },
    )
    db_bytes = paths.db_path.read_bytes()
    paths.overrides_path.write_text(
        "alice\tАлиса-2\tcharacter\toverride\nNewTerm\tНовый\nParis\tПариж-2\tplace\tcapital\n",
        encoding="utf-8",
    )

    result = export.export_book(book)

    rows = _read_tsv_rows(result.glossary_path)
    by_key = {row[0].casefold(): row for row in rows}
    assert len(rows) == len(by_key) == 5
    assert by_key["alice"] == ["alice", "Алиса-2", "character", "override"]
    assert by_key["paris"] == ["Paris", "Париж-2", "place", "capital"]
    assert by_key["newterm"] == ["NewTerm", "Новый", "other", ""]
    assert by_key["ali"][0:2] == ["Ali", "Эли"]
    assert by_key["ali"][2] in ("character", "other")
    assert by_key["liz"] == ["Liz", "Лиз", "other", ""]
    assert result.glossary_entry_count == 5

    paths.overrides_path.write_text("Paris\tПариж-2\tplace\tcapital\n", encoding="utf-8")
    second = export.export_book(book)
    second_rows = {row[0].casefold(): row for row in _read_tsv_rows(second.glossary_path)}
    assert len(second_rows) == 4
    assert second_rows["alice"] == ["Alice", "Алиса", "character", "main"]
    assert "newterm" not in second_rows
    assert second.glossary_entry_count == 4

    paths.overrides_path.unlink()
    third = export.export_book(book)
    third_rows = {row[0].casefold(): row for row in _read_tsv_rows(third.glossary_path)}
    assert len(third_rows) == 4
    assert third_rows["paris"] == ["Paris", "Париж", "place", ""]
    assert third.glossary_entry_count == 4
    assert paths.db_path.read_bytes() == db_bytes


@pytest.mark.parametrize(
    ("content", "line_num", "reason_fragment"),
    [
        ("Alice\tАлиса\nOnlyOneColumn\n", 2, "column"),
        ("Alice\tАлиса\tcharacter\nBob\tБоб\talien\n", 2, "unknown"),
        ("Alice\tАлиса\n ALICE \tАлиса-2\n", 2, "duplicate"),
        ("Alice\tАлиса\nBob\tБоб\tcharacter\tnotes\textra\n", 2, "column"),
    ],
)
def test_export_rejects_invalid_overrides_without_touching_outputs_or_db(
    tmp_path, content, line_num, reason_fragment
):
    book, paths = _create_book(
        tmp_path,
        meta={"content_version": 1, "published_version": 1},
    )
    _insert_chapter(
        paths,
        1,
        translated_heading="Глава 1",
        final_prose="Текст.",
        translation_status="translated",
        proofread_status="completed",
    )
    txt_path = paths.output_txt_path("ru")
    txt_path.write_bytes(b"old txt")
    paths.glossary_path.write_bytes(b"old glossary")
    paths.overrides_path.write_text(content, encoding="utf-8")
    db_bytes = paths.db_path.read_bytes()

    with pytest.raises(export.OverridesValidationError) as caught:
        export.export_book(book)

    error = caught.value
    assert error.path == paths.overrides_path
    assert error.line_num == line_num
    assert reason_fragment in error.reason.lower()
    assert str(paths.overrides_path) in str(error)
    assert f"line {line_num}" in str(error)
    assert txt_path.read_bytes() == b"old txt"
    assert paths.glossary_path.read_bytes() == b"old glossary"
    assert paths.db_path.read_bytes() == db_bytes
    assert list(tmp_path.rglob("*.tmp")) == []


def test_atomic_write_replaces_via_same_directory_temp_with_fsync_before_replace(
    tmp_path, monkeypatch
):
    destination = tmp_path / "book.txt"
    destination.write_bytes(b"old")
    content = "Новый текст.\nВторая строка.\n"
    events = []
    real_fsync = os.fsync
    real_replace = os.replace

    def tracking_fsync(fd):
        entries = sorted(path.name for path in tmp_path.iterdir())
        events.append("fsync")
        assert len(entries) == 2
        assert "book.txt" in entries
        temp = next(name for name in entries if name != "book.txt")
        assert (tmp_path / temp).stat().st_size == len(content.encode("utf-8"))
        assert destination.read_bytes() == b"old"
        return real_fsync(fd)

    def tracking_replace(src, dst):
        events.append("replace")
        src_path = Path(src)
        dst_path = Path(dst)
        assert dst_path == destination
        assert src_path != destination
        assert src_path.parent == destination.parent
        assert src_path.exists()
        assert destination.read_bytes() == b"old"
        return real_replace(src, dst)

    monkeypatch.setattr(export.os, "fsync", tracking_fsync)
    monkeypatch.setattr(export.os, "replace", tracking_replace)

    export.atomic_write_text(destination, content)

    assert events == ["fsync", "replace"]
    assert destination.read_bytes() == content.encode("utf-8")
    assert sorted(path.name for path in tmp_path.iterdir()) == ["book.txt"]


@pytest.mark.parametrize("failing_call", ["fsync", "replace"])
def test_atomic_write_failure_removes_temp_and_preserves_destination(
    tmp_path, monkeypatch, failing_call
):
    destination = tmp_path / "book.txt"
    destination.write_bytes(b"old")

    def fail(*args):
        raise OSError("simulated failure")

    monkeypatch.setattr(export.os, failing_call, fail)

    with pytest.raises(OSError, match="simulated failure"):
        export.atomic_write_text(destination, "new text")

    assert destination.read_bytes() == b"old"
    assert sorted(path.name for path in tmp_path.iterdir()) == ["book.txt"]


def test_cli_prepare_status_export_end_to_end_from_external_working_directory(tmp_path):
    caller = tmp_path / "caller"
    books_dir = caller / "books"
    books_dir.mkdir(parents=True)
    source_text = "Глава 1\n\nПервый абзац.\n\nГлава 2\n\nВторой абзац.\n"
    source_bytes = source_text.encode("utf-8")
    book = books_dir / "novel.txt"
    book.write_bytes(source_bytes)

    prepared = _run_cli(
        caller,
        "prepare",
        "books/novel.txt",
        "--encoding",
        "utf-8",
        "--to",
        "de",
        "--auto",
        "--translation-model",
        "provider/draft:high",
        "--editor-model",
        "provider/edit:medium",
        "--cheap-model",
        "provider/cheap:low",
        "--title",
        "Книга",
        "--author",
        "Автор",
        "--source-lang",
        "ru",
    )

    assert prepared.returncode == 0, prepared.stderr
    assert "Encoding: utf-8" in prepared.stdout
    assert "Chapters: 2; paragraphs: 2" in prepared.stdout
    assert "Retained ambiguous passages: 0" in prepared.stdout
    paths = store.WorkspacePaths.for_book(book)
    assert paths.db_path.is_file()
    assert not (caller / "novel.retranslator").exists()
    assert book.read_bytes() == source_bytes
    with (
        closing(store.open_readonly(paths.db_path)) as conn,
        store.read_transaction(conn),
    ):
        meta_row = conn.execute(
            "SELECT title, author, source_lang, target_lang, translation_model, "
            "editor_model, cheap_model, run_state, sample_status "
            "FROM book_meta WHERE id = 1"
        ).fetchone()
    assert meta_row == (
        "Книга",
        "Автор",
        "ru",
        "de",
        "provider/draft:high",
        "provider/edit:medium",
        "provider/cheap:low",
        "idle",
        "none",
    )

    _update(
        paths,
        "chapters",
        {
            "translated_heading": "Kapitel 1",
            "final_prose": json.dumps(["Erster Absatz."], ensure_ascii=False),
            "translation_status": "translated",
            "proofread_status": "completed",
        },
        "WHERE chapter_num = ?",
        (1,),
    )
    _update(
        paths,
        "chapters",
        {
            "translated_heading": "Kapitel 2",
            "final_prose": "Zweiter Absatz.",
            "origin": "seed",
            "translation_status": "seeded",
            "proofread_status": "exempt",
        },
        "WHERE chapter_num = ?",
        (2,),
    )
    _insert(
        paths,
        "glossary",
        {
            "entity_id": 1,
            "type": "character",
            "source": "Alice",
            "target": "Алиса",
            "notes": "main",
        },
    )
    override_bytes = "Alice\tАлиса-2\tcharacter\toverride\n".encode()
    paths.overrides_path.write_bytes(override_bytes)
    _update(
        paths,
        "book_meta",
        {
            "run_state": "paused",
            "content_version": 2,
            "published_version": 2,
            "overrides_sha256": hashlib.sha256(override_bytes).hexdigest(),
            "quota_reset_at": "2026-12-17T00:00:00Z",
            "last_error_stage": "structural",
            "last_error_message": "worker failed",
            "last_error_log_path": "logs/runner.log",
        },
        "WHERE id = ?",
        (1,),
    )

    status_text = _run_cli(caller, "status", "books/novel.txt")
    assert status_text.returncode == 0, status_text.stderr
    assert "Proofreading" in status_text.stdout
    for text in (
        "paused",
        "de",
        "provider/draft:high",
        "provider/edit:medium",
        "provider/cheap:low",
        "2026-12-17T00:00:00Z",
        "worker failed",
    ):
        assert text in status_text.stdout

    status_json = _run_cli(caller, "status", "books/novel.txt", "--json")
    assert status_json.returncode == 0, status_json.stderr
    data = json.loads(status_json.stdout)
    assert data["book_path"] == str(book.resolve())
    assert data["workspace_dir"] == str(paths.workspace_dir)
    assert data["db_path"] == str(paths.db_path)
    assert data["run_state"] == "paused"
    assert data["target_lang"] == "de"
    assert data["total_chapters"] == 2
    assert data["translated_chapters"] == 1
    assert data["seeded_chapters"] == 1
    assert data["completed_translation_chapters"] == 2
    assert data["pending_translation_chapters"] == 0
    assert data["proofread_completed"] == 1
    assert data["proofread_pending"] == 0
    assert data["proofread_exempt"] == 1
    assert data["translation_model"] == "provider/draft:high"
    assert data["editor_model"] == "provider/edit:medium"
    assert data["cheap_model"] == "provider/cheap:low"
    assert data["txt_stale"] is False
    assert data["glossary_stale"] is False
    assert data["export_stale"] is False
    assert data["open_advisory_count"] == 0
    assert data["quota_reset_at"] == "2026-12-17T00:00:00Z"
    assert data["last_error_stage"] == "structural"
    assert data["last_error_message"] == "worker failed"
    assert data["last_error_log_path"] == "logs/runner.log"

    exported = _run_cli(caller, "export", "books/novel.txt")
    assert exported.returncode == 0, exported.stderr
    output_txt = books_dir / "novel.de.txt"
    assert output_txt.is_file()
    output_text = output_txt.read_text(encoding="utf-8")
    assert output_text == ("Kapitel 1\n\nErster Absatz.\n\nKapitel 2\n\nZweiter Absatz.\n")
    assert list(books_dir.joinpath("novel.retranslator").rglob("*.tmp")) == []
    assert _read_tsv_rows(paths.glossary_path) == [["Alice", "Алиса-2", "character", "override"]]
    assert book.read_bytes() == source_bytes


def test_cli_reports_errors_with_nonzero_exit_and_clear_stderr(tmp_path):
    caller = tmp_path / "caller"
    caller.mkdir()
    (caller / "books").mkdir()

    missing_status = _run_cli(caller, "status", "books/missing.txt")
    assert missing_status.returncode != 0
    assert "not found" in missing_status.stderr.lower()

    missing_prepare = _run_cli(caller, "prepare", "books/missing.txt")
    assert missing_prepare.returncode != 0
    assert "missing.txt" in missing_prepare.stderr
    assert not (caller / "books" / "missing.retranslator").exists()

    book = caller / "books" / "novel.txt"
    book.write_bytes("Глава 1\n\nПервый абзац.\n".encode())
    prepared = _run_cli(caller, "prepare", "books/novel.txt")
    assert prepared.returncode == 0, prepared.stderr
    paths = store.WorkspacePaths.for_book(book)
    paths.overrides_path.write_text("Alice\tАлиса\nBob\n", encoding="utf-8")
    paths.output_txt_path("ru").write_bytes(b"old txt")
    paths.glossary_path.write_bytes(b"old glossary")
    db_bytes = paths.db_path.read_bytes()

    failed_export = _run_cli(caller, "export", "books/novel.txt")
    assert failed_export.returncode != 0
    assert str(paths.overrides_path) in failed_export.stderr
    assert "line 2" in failed_export.stderr
    assert paths.output_txt_path("ru").read_bytes() == b"old txt"
    assert paths.glossary_path.read_bytes() == b"old glossary"
    assert paths.db_path.read_bytes() == db_bytes

    missing_export = _run_cli(caller, "export", "books/other.txt")
    assert missing_export.returncode != 0
    assert "not found" in missing_export.stderr.lower()
