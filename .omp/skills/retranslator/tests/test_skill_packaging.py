import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest
from _proofread_harness import PipelineWorker, make_paths

from retranslator import lifecycle
from retranslator.omp_client import OmpClient
from retranslator.runner import run_translation

REPO_ROOT = Path(__file__).resolve().parents[4]
SKILL_DIR = Path(__file__).resolve().parents[1]
COMMAND_PATH = REPO_ROOT / ".omp" / "commands" / "retranslator.md"
SKILL_PATH = SKILL_DIR / "SKILL.md"
EVALS_PATH = SKILL_DIR / "evals" / "evals.json"
TRIGGER_EVALS_PATH = SKILL_DIR / "evals" / "trigger_evals.json"
SETUP_FIXTURES_PATH = SKILL_DIR / "evals" / "setup_fixtures.py"
TINY_BOOK_PATH = SKILL_DIR / "evals" / "files" / "tiny_book.txt"

REQUIRED_FLAGS = (
    "--translation-model",
    "--editor-model",
    "--cheap-model",
    "--to",
    "--input",
    "--editor-input",
    "--output",
    "--chapters",
    "--seed",
    "--seed-glossary",
    "--no-review",
    "--review",
    "--regenerate",
    "--auto",
)
GLOSSARY_TERMS = (
    "Alias mapping",
    "Sample approval",
    "Targeted repair",
    "Proofreading",
)

HOLD_LOCK_SCRIPT = """
import os
import sys
import time
from pathlib import Path

from retranslator.lifecycle import RunnerLock, RunnerStatus, write_runner_status

lock_path = Path(sys.argv[1])
status_path = Path(sys.argv[2])
ready_path = Path(sys.argv[3])
stop_path = Path(sys.argv[4])
service_name = sys.argv[5]
lock = RunnerLock(lock_path, status_path=status_path)
lock.acquire()
try:
    write_runner_status(
        status_path,
        RunnerStatus(
            pid=os.getpid(),
            service_name=service_name,
            chapter_num=1,
            stage="draft",
            started_at="2026-12-17T00:00:00+00:00",
            updated_at="2026-12-17T00:01:00+00:00",
        ),
    )
    ready_path.write_text(str(os.getpid()), encoding="utf-8")
    while not stop_path.exists():
        time.sleep(0.05)
finally:
    lock.release()
"""


def _skill_python() -> Path:
    candidates = (
        SKILL_DIR / ".venv" / "Scripts" / "python.exe",
        SKILL_DIR / ".venv" / "bin" / "python",
    )
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    pytest.fail(f"Skill virtualenv interpreter not found under {SKILL_DIR / '.venv'}")


def _clean_env() -> dict[str, str]:
    env = os.environ.copy()
    env.pop("PYTHONPATH", None)
    return env


def _run_setup_fixtures(python: Path, cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [str(python), str(SETUP_FIXTURES_PATH), *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=_clean_env(),
        check=False,
    )


def _run_venv(python: Path, cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [str(python), "-m", "retranslator", *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=_clean_env(),
        check=False,
    )


def _wait_for_file(path: Path, process: subprocess.Popen[str], timeout: float = 20.0) -> None:
    deadline = time.monotonic() + timeout
    while not path.exists():
        if process.poll() is not None:
            stdout, stderr = process.communicate()
            pytest.fail(f"child exited before signalling readiness: {stdout!r} {stderr!r}")
        if time.monotonic() > deadline:
            pytest.fail(f"timed out waiting for child file {path}")
        time.sleep(0.05)


def _parse_frontmatter(content: str) -> dict[str, str]:
    assert content.startswith("---")
    match = re.match(r"^---\r?\n(.*?)\r?\n---", content, re.DOTALL)
    assert match, "missing closed YAML frontmatter block"
    fields: dict[str, str] = {}
    for line in match.group(1).splitlines():
        if not line.strip():
            continue
        key, separator, value = line.partition(":")
        assert separator, f"invalid frontmatter line: {line}"
        raw = value.strip()
        if len(raw) >= 2 and raw[0] == raw[-1] and raw[0] in {'"', "'"}:
            raw = raw[1:-1]
        fields[key.strip()] = raw
    return fields


def _python_with_yaml() -> str | None:
    for candidate in (shutil.which("python"), shutil.which("python3"), sys.executable):
        if not candidate:
            continue
        probe = subprocess.run(
            [candidate, "-c", "import yaml"],
            capture_output=True,
            check=False,
        )
        if probe.returncode == 0:
            return candidate
    return None


def test_command_file_dispatches_all_forms_and_preserves_cwd():
    text = COMMAND_PATH.read_text(encoding="utf-8")

    assert "$ARGUMENTS" in text
    assert "skill://retranslator" in text
    for form in (
        "<book.txt> [options]",
        "status <book.txt>",
        "pause <book.txt>",
        "export <book.txt>",
    ):
        assert form in text
    assert "working directory" in text.lower()
    assert not re.search(r"(?m)^\s*cd\s", text)


def test_skill_frontmatter_matches_quick_validate_rules():
    content = SKILL_PATH.read_text(encoding="utf-8")
    fields = _parse_frontmatter(content)

    allowed = {"name", "description", "license", "allowed-tools", "metadata", "compatibility"}
    assert set(fields) <= allowed
    assert fields.get("name") == "retranslator"
    assert re.fullmatch(r"[a-z0-9-]+", fields["name"])
    description = fields["description"]
    assert description and len(description) <= 1024
    assert "<" not in description and ">" not in description
    assert "translation" in description.lower()
    assert "/retranslator" in description


def test_skill_passes_quick_validate_script():
    script = Path.home() / ".agents" / "skills" / "skill-creator" / "scripts" / "quick_validate.py"
    if not script.is_file():
        pytest.skip(f"quick_validate.py not found at {script}")
    interpreter = _python_with_yaml()
    if interpreter is None:
        pytest.skip("no Python interpreter with PyYAML available")

    result = subprocess.run(
        [interpreter, str(script), str(SKILL_DIR)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert "Skill is valid!" in result.stdout


def test_skill_documents_cli_flags_glossary_and_size():
    content = SKILL_PATH.read_text(encoding="utf-8")

    assert len(content.splitlines()) < 450
    for flag in REQUIRED_FLAGS:
        assert flag in content
    for term in GLOSSARY_TERMS:
        assert term in content


def test_skill_documents_invocation_and_dual_liveness_guard():
    content = SKILL_PATH.read_text(encoding="utf-8")

    assert ".venv\\Scripts\\python.exe" in content
    assert "-m retranslator" in content
    assert "--locked --no-dev" in content
    assert "without `cd`" in content or "never `cd`" in content.lower()
    assert "retranslator-<book-slug>" in content
    assert "omp ps info retranslator-<book-slug> --json" in content
    assert "runner.lock" in content
    assert "runner.status.json" in content
    assert "runner_lock_held" in content
    assert "hold=persist" in content
    assert "restart=no" in content
    assert "omp ps mode" in content
    assert "retranslator ready:" in content
    assert "book.db" in content and "never write" in content.lower()


def test_skill_documents_windows_lifetime_caveats():
    content = SKILL_PATH.read_text(encoding="utf-8")

    assert "ready" in content
    assert "PowerShell 7" in content
    assert "conhost" in content
    assert "/exit" in content
    assert "Windows Terminal" in content
    assert "restrictive job objects" in content
    assert "daemon crashes" in content
    assert "sign-out" in content
    assert "reboot" in content
    assert "untested" in content


def test_skill_documents_preparation_sample_and_halt_workflow():
    content = SKILL_PATH.read_text(encoding="utf-8")

    assert "beginning, middle, and end" in content
    assert "<book>.retranslator/prepare.py" in content
    assert "preprocess(text)" in content
    assert "prepare(text, *, auto" in content
    assert "upfront questionnaire" in content.lower()
    assert "retain ambiguous" in content.lower()
    assert "sample/original.txt" in content
    assert "sample/translation.txt" in content
    assert "sample/glossary.tsv" in content
    assert "Q69" in content
    assert "glossary-overrides.tsv" in content
    assert "style.md" in content
    assert "sample show" in content
    assert "sample approve" in content
    assert "sample reject" in content
    assert "sample_status` is `none`" in content
    assert "foreground" in content.lower()
    assert "last_error_stage" in content
    assert "last_error_message" in content
    assert "last_error_log_path" in content


def test_skill_documents_operations_and_flag_semantics():
    content = SKILL_PATH.read_text(encoding="utf-8")

    assert "--regenerate" in content and "requires `--chapters" in content
    assert "--seed" in content and "--seed-glossary" in content
    assert "mode=ro" in content
    assert "pause.request" in content
    assert "status <book.txt>" in content
    assert "pause <book.txt>" in content
    assert "export <book.txt>" in content


def test_evals_manifest_matches_schema_and_covers_manager_paths():
    payload = json.loads(EVALS_PATH.read_text(encoding="utf-8"))

    assert set(payload) == {"skill_name", "evals"}
    assert payload["skill_name"] == "retranslator"
    evals = payload["evals"]
    assert isinstance(evals, list) and len(evals) >= 5

    ids: list[int] = []
    prompts: set[str] = set()
    corpus_parts: list[str] = []
    for item in evals:
        assert set(item) == {"id", "prompt", "expected_output", "files", "expectations"}
        assert type(item["id"]) is int
        ids.append(item["id"])
        assert isinstance(item["prompt"], str) and item["prompt"].strip()
        assert item["prompt"] not in prompts
        prompts.add(item["prompt"])
        assert isinstance(item["expected_output"], str) and item["expected_output"].strip()
        assert isinstance(item["files"], list)
        assert all(isinstance(path, str) for path in item["files"])
        assert isinstance(item["expectations"], list) and item["expectations"]
        assert all(isinstance(text, str) and text.strip() for text in item["expectations"])
        corpus_parts.extend([item["prompt"], item["expected_output"], *item["expectations"]])

    assert len(ids) == len(set(ids))
    corpus = "\n".join(corpus_parts).lower()
    for phrase in (
        "dual liveness",
        "without `cd`",
        "sample/original.txt",
        "sample/translation.txt",
        "sample/glossary.tsv",
        "q69",
        "last_error_stage",
        "last_error_message",
        "last_error_log_path",
        "runner.lock",
        "pause.request",
        "glossary-overrides.tsv",
        "mode=ro",
        "retranslator-<book-slug>",
        "hold=persist",
        "restart=no",
        "book.db",
        "status",
        "pause",
        "export",
    ):
        assert phrase in corpus, f"evals manifest missing required scenario coverage: {phrase}"


def test_evals_manifest_declares_existing_input_files():
    payload = json.loads(EVALS_PATH.read_text(encoding="utf-8"))
    skill_root = SKILL_DIR.resolve()

    assert len(payload["evals"]) >= 5
    for item in payload["evals"]:
        files = item["files"]
        assert isinstance(files, list) and files, f"eval {item['id']} declares no input files"
        for relative in files:
            assert isinstance(relative, str) and relative
            path = Path(relative)
            assert not path.is_absolute(), f"eval {item['id']} lists absolute path {relative!r}"
            resolved = (SKILL_DIR / path).resolve()
            assert resolved.is_relative_to(skill_root), f"eval {item['id']} path escapes skill dir"
            assert resolved.is_file(), f"eval {item['id']} lists missing file {relative!r}"


def test_setup_fixtures_materializes_all_five_eval_workspaces(tmp_path):
    python = _skill_python()
    dest = tmp_path / "workspaces"

    setup = _run_setup_fixtures(python, tmp_path, "--dest", str(dest))
    assert setup.returncode == 0, setup.stderr

    tiny = dest / "novels" / "tiny_book.txt"
    assert tiny.is_file()
    assert tiny.read_bytes() == TINY_BOOK_PATH.read_bytes()
    assert len(tiny.read_text(encoding="utf-8").splitlines()) <= 15

    guarded = dest / "books" / "guarded_book.txt"
    guarded_workspace = dest / "books" / "guarded_book.retranslator"
    assert guarded.is_file()
    assert (guarded_workspace / "book.db").is_file()
    guarded_status = _run_venv(python, dest, "status", "books/guarded_book.txt", "--json")
    assert guarded_status.returncode == 0, guarded_status.stderr
    guarded_payload = json.loads(guarded_status.stdout)
    assert Path(guarded_payload["book_path"]) == guarded.resolve()
    assert guarded_payload["total_chapters"] >= 2
    assert guarded_payload["run_state"] == "running"
    assert guarded_payload["export_stale"] is True

    holder = subprocess.Popen(
        [
            str(python),
            str(SETUP_FIXTURES_PATH),
            "--hold-lock",
            "books/guarded_book.txt",
            "--chapter",
            "2",
            "--stage",
            "draft",
        ],
        cwd=dest,
        env=_clean_env(),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
    )
    try:
        lock_path = guarded_workspace / "runner.lock"
        runner_status_path = guarded_workspace / "runner.status.json"
        deadline = time.monotonic() + 20.0
        while not (lifecycle.is_lock_held(lock_path) and runner_status_path.is_file()):
            if holder.poll() is not None:
                stdout, stderr = holder.communicate()
                pytest.fail(f"hold-lock exited early: {stdout!r} {stderr!r}")
            if time.monotonic() > deadline:
                pytest.fail("timed out waiting for hold-lock fixture readiness")
            time.sleep(0.05)

        live_status = _run_venv(python, dest, "status", "books/guarded_book.txt", "--json")
        assert live_status.returncode == 0, live_status.stderr
        live_payload = json.loads(live_status.stdout)
        assert live_payload["runner_lock_held"] is True
        live_pid = live_payload["runner_status"]["pid"]
        assert isinstance(live_pid, int) and live_pid > 0
        assert live_payload["runner_status"]["chapter_num"] == 2
        assert live_payload["runner_status"]["stage"] == "draft"
        assert live_payload["runner_status"]["service_name"] == lifecycle.service_name_for_book(
            guarded
        )
    finally:
        holder.terminate()
        try:
            _stdout, stderr = holder.communicate(timeout=10)
        except subprocess.TimeoutExpired:
            holder.kill()
            _stdout, stderr = holder.communicate()

    ready_lines = [line for line in stderr.splitlines() if line.startswith("retranslator ready:")]
    assert ready_lines == [
        f"retranslator ready: service={lifecycle.service_name_for_book(guarded)} pid={live_pid}"
    ]

    sample_show = _run_venv(python, dest, "sample", "show", "books/sample_book.txt")
    assert sample_show.returncode == 0, sample_show.stderr
    sample_workspace = (dest / "books" / "sample_book.retranslator").resolve()
    for relative in ("sample/original.txt", "sample/translation.txt", "sample/glossary.tsv"):
        assert str(sample_workspace / relative) in sample_show.stdout
    assert "Evaluation prompt:" in sample_show.stdout
    assert "Ты независимый рецензент литературного перевода" in sample_show.stdout
    assert "glossary-overrides.tsv" in sample_show.stdout
    assert "style.md" in sample_show.stdout

    halted_status = _run_venv(python, dest, "status", "books/halted_book.txt", "--json")
    assert halted_status.returncode == 0, halted_status.stderr
    halted_payload = json.loads(halted_status.stdout)
    halted_workspace = dest / "books" / "halted_book.retranslator"
    assert halted_payload["run_state"] == "halted"
    assert halted_payload["last_error_stage"] == "alignment"
    assert halted_payload["last_error_message"]
    assert halted_payload["last_error_log_path"]
    assert Path(halted_payload["last_error_log_path"]).is_file()
    assert (halted_workspace / "logs" / "runner.log").is_file()
    assert "Structured alignment omitted source paragraph 2" in Path(
        halted_payload["last_error_log_path"]
    ).read_text(encoding="utf-8")

    ops_status = _run_venv(python, dest, "status", "books/ops_book.txt", "--json")
    assert ops_status.returncode == 0, ops_status.stderr
    ops_payload = json.loads(ops_status.stdout)
    assert ops_payload["export_stale"] is True
    assert ops_payload["content_version"] == 2
    assert ops_payload["published_version"] == 1
    exported = _run_venv(python, dest, "export", "books/ops_book.txt")
    assert exported.returncode == 0, exported.stderr
    ops_workspace = dest / "books" / "ops_book.retranslator"
    assert (dest / "books" / "ops_book.ru.txt").is_file()
    glossary_text = (ops_workspace / "glossary.tsv").read_text(encoding="utf-8")
    assert "Mira\tМира-исправленная" in glossary_text


def test_trigger_evals_manifest_matches_schema_and_balance():
    payload = json.loads(TRIGGER_EVALS_PATH.read_text(encoding="utf-8"))

    assert isinstance(payload, list)
    assert 16 <= len(payload) <= 20

    queries: list[str] = []
    positives = 0
    negatives = 0
    for item in payload:
        assert set(item) == {"query", "should_trigger"}
        assert isinstance(item["query"], str) and item["query"].strip()
        assert isinstance(item["should_trigger"], bool)
        queries.append(item["query"])
        if item["should_trigger"]:
            positives += 1
        else:
            negatives += 1

    assert len(queries) == len(set(queries))
    assert 8 <= positives <= 10
    assert 8 <= negatives <= 10
    combined = "\n".join(queries).lower()
    for topic in ("/retranslator", "status", "pause", "export", "sample"):
        assert topic in combined


def test_run_translation_emits_ready_line_to_stderr(tmp_path, capsys):
    paths = make_paths(tmp_path, (("abcdefghij",),))
    worker = PipelineWorker(paths)

    with OmpClient(logs_dir=paths.logs_dir, subprocess_runner=worker) as client:
        run_translation(paths.book_path, client=client, auto=True, no_review=True)

    stderr = capsys.readouterr().err
    expected = (
        f"retranslator ready: service={lifecycle.service_name_for_book(paths.book_path)} "
        f"pid={os.getpid()}"
    )
    ready_lines = [line for line in stderr.splitlines() if line.startswith("retranslator ready:")]
    assert ready_lines == [expected]


def test_run_translation_does_not_emit_ready_line_when_lock_is_held(tmp_path, capsys):
    paths = make_paths(tmp_path, (("abcdefghij",),))
    db_before = paths.db_path.read_bytes()

    with (
        lifecycle.RunnerLock(paths.lock_path, paths.status_path),
        pytest.raises(lifecycle.RunnerLockError, match="Runner lock is already held"),
    ):
        run_translation(paths.book_path, auto=True, no_review=True)

    stderr = capsys.readouterr().err
    assert "retranslator ready:" not in stderr
    assert paths.db_path.read_bytes() == db_before


def test_venv_runner_uses_caller_cwd_without_cd(tmp_path):
    python = _skill_python()
    caller = tmp_path / "caller"
    books_dir = caller / "books"
    books_dir.mkdir(parents=True)
    source_text = "Глава 1\n\nПервый абзац.\n\nГлава 2\n\nВторой абзац.\n"
    source_bytes = source_text.encode("utf-8")
    book = books_dir / "novel.txt"
    book.write_bytes(source_bytes)

    prepared = _run_venv(
        python,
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
    )
    assert prepared.returncode == 0, prepared.stderr
    workspace = books_dir / "novel.retranslator"
    assert (workspace / "book.db").is_file()
    assert not (caller / "novel.retranslator").exists()
    assert book.read_bytes() == source_bytes

    status = _run_venv(python, caller, "status", "books/novel.txt", "--json")
    assert status.returncode == 0, status.stderr
    payload = json.loads(status.stdout)
    assert Path(payload["book_path"]) == book.resolve()
    assert payload["target_lang"] == "de"
    assert payload["total_chapters"] == 2

    exported = _run_venv(python, caller, "export", "books/novel.txt")
    assert exported.returncode == 0, exported.stderr
    assert (books_dir / "novel.de.txt").is_file()
    assert (workspace / "glossary.tsv").is_file()


def test_venv_runner_refuses_to_touch_db_while_lock_held_by_real_child(tmp_path):
    python = _skill_python()
    caller = tmp_path / "caller"
    caller.mkdir()
    book = caller / "novel.txt"
    book.write_text("Глава 1\n\nПервый абзац.\n", encoding="utf-8")

    prepared = _run_venv(
        python,
        caller,
        "prepare",
        "novel.txt",
        "--encoding",
        "utf-8",
        "--auto",
        "--translation-model",
        "provider/draft:high",
    )
    assert prepared.returncode == 0, prepared.stderr
    workspace = caller / "novel.retranslator"
    lock_path = workspace / "runner.lock"
    status_path = workspace / "runner.status.json"
    ready_path = tmp_path / "lock-ready"
    stop_path = tmp_path / "lock-stop"
    service_name = lifecycle.service_name_for_book(book)

    holder = subprocess.Popen(
        [
            str(python),
            "-c",
            HOLD_LOCK_SCRIPT,
            str(lock_path),
            str(status_path),
            str(ready_path),
            str(stop_path),
            service_name,
        ],
        cwd=caller,
        env=_clean_env(),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
    )
    try:
        _wait_for_file(ready_path, holder)
        db_before = (workspace / "book.db").read_bytes()

        blocked = _run_venv(python, caller, "translate", "novel.txt", "--no-review")

        assert blocked.returncode != 0
        assert "error:" in blocked.stderr
        assert "runner lock is already held" in blocked.stderr.lower()
        assert (workspace / "book.db").read_bytes() == db_before
    finally:
        stop_path.write_text("stop", encoding="utf-8")
        try:
            holder.communicate(timeout=10)
        except subprocess.TimeoutExpired:
            holder.kill()
            holder.communicate()


def test_omp_render_system_lists_retranslator_skill():
    omp = shutil.which("omp")
    if omp is None:
        pytest.skip("omp is not on PATH")

    result = subprocess.run(
        [omp, "render-system"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )

    assert result.returncode == 0, result.stderr
    match = re.search(r"<skills>(.*?)</skills>", result.stdout, re.DOTALL)
    assert match is not None
    assert re.search(r"(?m)^- retranslator:", match.group(1))
