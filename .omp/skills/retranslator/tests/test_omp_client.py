import json
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from pydantic import ValidationError

from retranslator.contracts import AlignmentOut, AlignmentRow, SchemaCache
from retranslator.omp_client import (
    OmpClient,
    ProseResult,
    WorkerAuthError,
    WorkerIdentityError,
    WorkerInvocationError,
    WorkerMalformedStreamError,
    WorkerQuotaError,
    WorkerSchemaError,
    WorkerStopError,
    WorkerTransientError,
    WorkerTruncationError,
    build_omp_argv,
    parse_model_selector,
    save_failed_worker_log,
    validate_prose_stream,
    validate_structured_stream,
)
from retranslator.store import WorkspacePaths

SELECTOR = "opencode-go/deepseek-v4.1-flash:high"
VALID_DATA = {
    "alignments": [{"source_seq": 1, "target_seqs": [1, 2]}],
    "missing_source_quotes": [],
}


def assistant(*, stop="stop", text="Текст.", provider="opencode-go", model="deepseek-v4.1-flash"):
    return {
        "type": "message_end",
        "message": {
            "role": "assistant",
            "provider": provider,
            "model": model,
            "stopReason": stop,
            "usage": {"output": 17},
            "content": [{"type": "text", "text": text}],
        },
    }


def yielded(**changes):
    details = {"status": "success", "type": "result", "data": VALID_DATA, "schemaOverridden": False}
    details.update(changes)
    return {
        "type": "tool_execution_end",
        "toolName": "yield",
        "isError": False,
        "result": {"details": details},
    }


def ndjson(*events):
    return "\n".join(json.dumps(event, ensure_ascii=False) for event in events).encode("utf-8")


def prose_stream(**changes):
    return ndjson(
        {"type": "agent_start"}, assistant(**changes), {"type": "agent_end", "isTerminal": True}
    )


def structured_stream(*yields):
    return ndjson(
        {"type": "agent_start"},
        assistant(stop="toolUse"),
        *yields,
        {"type": "agent_end", "isTerminal": True},
    )


def test_structured_accepts_terminal_yield_after_idle_reminder_run():
    stdout = ndjson(
        {"type": "agent_start"},
        assistant(stop="stop", text='{"alignments": []}'),
        {"type": "agent_end", "isTerminal": True},
        {"type": "agent_start"},
        assistant(stop="toolUse"),
        yielded(),
        {"type": "agent_end", "isTerminal": True},
    )

    result = validate_structured(stdout)

    assert result.data.model_dump() == VALID_DATA
    assert result.output_tokens == 34


def validate_prose(stdout, **changes):
    arguments = {"stdin": b"source", "stdout": stdout, "returncode": 0, "model_selector": SELECTOR}
    arguments.update(changes)
    return validate_prose_stream(**arguments)


def validate_structured(stdout, **changes):
    arguments = {
        "stdin": b"source",
        "stdout": stdout,
        "returncode": 0,
        "model_selector": SELECTOR,
        "schema_model": AlignmentOut,
    }
    arguments.update(changes)
    return validate_structured_stream(**arguments)


def prompt_file(tmp_path):
    path = tmp_path / "system.md"
    path.write_text("Translate literature.", encoding="utf-8")
    return path


def test_prose_requires_independent_completion_not_only_exit_zero():
    assert validate_prose(prose_stream()) == ProseResult(
        text="Текст.", output_tokens=17, attempts=1
    )


@pytest.mark.parametrize(
    "stop, error",
    [
        ("length", WorkerTruncationError),
        ("error", WorkerStopError),
        ("aborted", WorkerStopError),
        ("toolUse", WorkerStopError),
    ],
)
def test_prose_rejects_incomplete_stop_reasons(stop, error):
    with pytest.raises(error):
        validate_prose(prose_stream(stop=stop))


@pytest.mark.parametrize(
    "stdout",
    [
        b"",
        b"not json",
        b"{}",
        b"null",
        b"[]",
        b"\xff",
        b'{"type":"agent_end","isTerminal":true,"isTerminal":true}',
        b'{"type":"agent_end","isTerminal":true,"value":NaN}',
        ndjson(assistant()),
        ndjson(assistant(), {"type": "agent_end", "isTerminal": False}),
        ndjson(
            assistant(),
            {"type": "agent_end", "isTerminal": True},
            {"type": "agent_end", "isTerminal": True},
        ),
        ndjson({"type": "agent_end", "isTerminal": True}, assistant()),
    ],
)
def test_rejects_malformed_or_nonterminal_streams(stdout):
    with pytest.raises(WorkerMalformedStreamError):
        validate_prose(stdout)


def test_structured_rejects_duplicate_terminal_agent_end_without_new_start():
    stdout = ndjson(
        {"type": "agent_start"},
        assistant(stop="toolUse"),
        yielded(),
        {"type": "agent_end", "isTerminal": True},
        {"type": "agent_end", "isTerminal": True},
    )

    with pytest.raises(WorkerMalformedStreamError):
        validate_structured(stdout)


@pytest.mark.parametrize(
    "event",
    [
        assistant(provider="wrong"),
        assistant(model="wrong"),
        {"type": "retry_fallback_start"},
        {"type": "retry_fallback_completed"},
        {"type": "model_changed"},
    ],
)
def test_rejects_any_identity_change_even_before_malformed_tail(event):
    with pytest.raises(WorkerIdentityError):
        validate_prose(ndjson(event) + b"\nmalformed")


def test_rejects_earlier_truncated_assistant_even_when_final_text_complete():
    with pytest.raises(WorkerTruncationError):
        validate_prose(
            ndjson(assistant(stop="length"), assistant(), {"type": "agent_end", "isTerminal": True})
        )


@pytest.mark.parametrize("stdin", [b"", b" \n", b"\xff"])
def test_rejects_blank_or_non_utf8_input(stdin):
    with pytest.raises(WorkerInvocationError):
        validate_prose(prose_stream(), stdin=stdin)


def test_nonzero_exit_rejects_complete_prose():
    with pytest.raises(WorkerInvocationError):
        validate_prose(prose_stream(), returncode=1)


def test_empty_final_text_rejected():
    with pytest.raises(WorkerStopError):
        validate_prose(prose_stream(text=" \n"))


def test_structured_accepts_tool_use_and_ignores_assistant_prose():
    result = validate_structured(structured_stream(yielded()))
    assert result.data.model_dump() == VALID_DATA


@pytest.mark.parametrize(
    "events",
    [
        [],
        [yielded(status="aborted")],
        [yielded(schemaOverridden=True)],
        [yielded(type=["alignments"])],
        [yielded(), yielded()],
        [yielded(data={"alignments": [], "missing_source_quotes": [], "extra": 1})],
        [
            yielded(
                data={
                    "alignments": [{"source_seq": "1", "target_seqs": [1]}],
                    "missing_source_quotes": [],
                }
            )
        ],
        [
            yielded(
                data={
                    "alignments": [{"source_seq": 1, "target_seqs": []}],
                    "missing_source_quotes": [],
                }
            )
        ],
        [
            yielded(
                data={
                    "alignments": [{"source_seq": 0, "target_seqs": [1]}],
                    "missing_source_quotes": [],
                }
            )
        ],
        [
            yielded(
                data={
                    "alignments": [{"source_seq": 1, "target_seqs": [True]}],
                    "missing_source_quotes": [],
                }
            )
        ],
        [yielded(), assistant()],
    ],
)
def test_structured_rejects_ambiguous_partial_or_invalid_yields(events):
    with pytest.raises(WorkerSchemaError):
        validate_structured(
            ndjson(assistant(stop="toolUse"), *events, {"type": "agent_end", "isTerminal": True})
        )


def test_structured_rejects_failed_yield():
    event = yielded()
    event["isError"] = True
    with pytest.raises(WorkerSchemaError):
        validate_structured(structured_stream(event))


def test_structured_rejects_finalizer_without_data():
    event = yielded()
    del event["result"]["details"]["data"]
    with pytest.raises(WorkerSchemaError):
        validate_structured(structured_stream(event))


@pytest.mark.parametrize(
    "value",
    [
        {"source_seq": True, "target_seqs": [1]},
        {"source_seq": 1, "target_seqs": (1,)},
        {"source_seq": 1, "target_seqs": [1], "extra": 2},
    ],
)
def test_alignment_row_is_strict_and_forbids_extra(value):
    with pytest.raises(ValidationError):
        AlignmentRow.model_validate(value)


def test_schema_cache_reuses_file_and_removes_it_on_close():
    with SchemaCache() as cache:
        path = cache.get(AlignmentOut)
        assert cache.get(AlignmentOut) == path
        assert json.loads(path.read_text(encoding="utf-8"))["additionalProperties"] is False
    assert not path.exists()


@pytest.mark.parametrize("selector", ["model", "/model", "provider/", "provider/:high", " /model"])
def test_invalid_selector_rejected(selector):
    with pytest.raises(WorkerInvocationError):
        parse_model_selector(selector)


def test_selector_effort_and_speed_do_not_change_identity():
    assert parse_model_selector(SELECTOR + ":fast") == ("opencode-go", "deepseek-v4.1-flash")


def test_argv_preserves_exact_selector_without_positional_prompt(tmp_path):
    argv = build_omp_argv(
        omp_exe="omp",
        system_prompt_path=tmp_path / "system.md",
        overlay_path=tmp_path / "overlay.yml",
        cwd=tmp_path,
        model_selector=SELECTOR,
    )
    assert argv == [
        "omp",
        "-p",
        "--mode",
        "json",
        "--no-tools",
        "--no-session",
        "--no-rules",
        "--no-context-files",
        "--no-skills",
        "--append-system-prompt",
        "",
        "--system-prompt",
        str(tmp_path / "system.md"),
        "--config",
        str(tmp_path / "overlay.yml"),
        "--cwd",
        str(tmp_path),
        "--max-time",
        "10m",
        "--model",
        SELECTOR,
    ]


def test_client_uses_empty_isolated_directory_and_utf8_stdin(tmp_path):
    directories = []

    def runner(argv, **kwargs):
        directory = Path(argv[argv.index("--cwd") + 1])
        directories.append(directory)
        assert directory.is_dir() and list(directory.iterdir()) == []
        assert kwargs == {
            "input": "Источник".encode(),
            "stdout": subprocess.PIPE,
            "stderr": subprocess.PIPE,
            "shell": False,
            "timeout": 660,
        }
        assert Path(argv[argv.index("--system-prompt") + 1]).is_file()
        overlay = Path(argv[argv.index("--config") + 1]).read_text(encoding="utf-8")
        assert 'enabled: "off"' in overlay
        assert "--output-schema" not in argv
        return subprocess.CompletedProcess(argv, 0, prose_stream(), b"")

    with OmpClient(subprocess_runner=runner) as client:
        for _ in range(2):
            assert (
                client.call_prose(
                    model_selector=SELECTOR,
                    system_prompt_path=prompt_file(tmp_path),
                    user_prompt="Источник",
                ).text
                == "Текст."
            )
    assert directories[0] != directories[1]
    assert all(not path.exists() for path in directories)


def test_structured_schema_retry_uses_single_object_instruction_and_cached_schema(tmp_path):
    inputs, schemas = [], []

    def runner(argv, **kwargs):
        inputs.append(kwargs["input"])
        schemas.append(Path(argv[argv.index("--output-schema") + 1]))
        return subprocess.CompletedProcess(
            argv,
            0,
            structured_stream(yielded(type=["alignments"]))
            if len(inputs) == 1
            else structured_stream(yielded()),
            b"",
        )

    with OmpClient(subprocess_runner=runner, logs_dir=tmp_path / "logs") as client:
        result = client.call_structured(
            model_selector=SELECTOR,
            system_prompt_path=prompt_file(tmp_path),
            user_prompt="Source",
            schema_model=AlignmentOut,
        )
        assert schemas[0] == schemas[1] and schemas[0].is_file()
    assert result.attempts == 2 and result.data.model_dump() == VALID_DATA
    assert b"exactly one complete JSON object" in inputs[1]
    assert not schemas[0].exists()
    assert len(list((tmp_path / "logs").glob("worker-*.log"))) == 1


@pytest.mark.parametrize(
    "stdout, error, expected_attempts",
    [
        (structured_stream(yielded(type=["alignments"])), WorkerSchemaError, 3),
        (prose_stream(provider="wrong"), WorkerIdentityError, 1),
        (prose_stream(stop="length"), WorkerTruncationError, 1),
        (b"malformed", WorkerMalformedStreamError, 1),
        (prose_stream(stop="error"), WorkerStopError, 1),
    ],
)
def test_failed_attempts_logged_and_only_schema_errors_retried(
    tmp_path, stdout, error, expected_attempts
):
    calls = []

    def runner(argv, **kwargs):
        calls.append(kwargs)
        return subprocess.CompletedProcess(argv, 0, stdout, b"raw stderr\xff")

    with (
        OmpClient(subprocess_runner=runner, logs_dir=tmp_path / "logs") as client,
        pytest.raises(error) as caught,
    ):
        client.call_structured(
            model_selector=SELECTOR,
            system_prompt_path=prompt_file(tmp_path),
            user_prompt="Source",
            schema_model=AlignmentOut,
        )
    assert len(calls) == expected_attempts
    assert caught.value.stage == "align" and caught.value.log_path.is_file()
    log = caught.value.log_path.read_bytes()
    assert stdout in log and b"raw stderr\xff" in log
    assert len(list((tmp_path / "logs").glob("worker-*.log"))) == expected_attempts


def test_timeout_retries_five_times_preserving_partial_output(tmp_path):
    calls = []

    def runner(argv, **kwargs):
        calls.append(argv)
        raise subprocess.TimeoutExpired(
            argv, 660, output=b"partial stdout", stderr=b"partial stderr"
        )

    with (
        OmpClient(subprocess_runner=runner, logs_dir=tmp_path / "logs") as client,
        pytest.raises(WorkerTransientError) as caught,
    ):
        client.call_prose(
            model_selector=SELECTOR, system_prompt_path=prompt_file(tmp_path), user_prompt="Source"
        )
    assert len(calls) == 5
    assert b"partial stdout" in caught.value.log_path.read_bytes()


def test_timeout_never_retries_observed_identity_change(tmp_path):
    calls = []

    def runner(argv, **kwargs):
        calls.append(argv)
        raise subprocess.TimeoutExpired(argv, 660, output=ndjson({"type": "model_changed"}))

    with (
        OmpClient(subprocess_runner=runner, logs_dir=tmp_path / "logs") as client,
        pytest.raises(WorkerIdentityError) as caught,
    ):
        client.call_prose(
            model_selector=SELECTOR, system_prompt_path=prompt_file(tmp_path), user_prompt="Source"
        )
    assert len(calls) == 1 and caught.value.log_path.is_file()


def test_network_error_retries_then_returns_success(tmp_path):
    calls = []

    def runner(argv, **kwargs):
        calls.append(argv)
        if len(calls) == 1:
            return subprocess.CompletedProcess(argv, 1, b"", b"HTTP 503 Service Unavailable")
        return subprocess.CompletedProcess(argv, 0, prose_stream(), b"")

    with OmpClient(subprocess_runner=runner) as client:
        assert (
            client.call_prose(
                model_selector=SELECTOR,
                system_prompt_path=prompt_file(tmp_path),
                user_prompt="Source",
            ).attempts
            == 2
        )


def test_invocation_failure_is_not_retried(tmp_path):
    calls = []

    def runner(argv, **kwargs):
        calls.append(argv)
        raise FileNotFoundError("omp unavailable")

    with (
        OmpClient(subprocess_runner=runner, logs_dir=tmp_path / "logs") as client,
        pytest.raises(WorkerInvocationError) as caught,
    ):
        client.call_prose(
            model_selector=SELECTOR, system_prompt_path=prompt_file(tmp_path), user_prompt="Source"
        )
    assert len(calls) == 1 and caught.value.log_path.is_file()


def test_identity_mismatch_preempts_invalid_utf8_tail():
    with pytest.raises(WorkerIdentityError):
        validate_prose(ndjson(assistant(provider="wrong")) + b"\n\xff")


def test_well_formed_transient_error_event_is_retryable():
    with pytest.raises(WorkerTransientError):
        validate_prose(
            ndjson(
                {"type": "error", "error": {"message": "HTTP 503"}},
                {"type": "agent_end", "isTerminal": True},
            )
        )


def test_closed_completion_stream_before_finish_reason_is_retryable():
    message = assistant(stop="error")
    message["message"]["errorMessage"] = (
        "OpenAI completions stream closed before a finish_reason was received"
    )

    with pytest.raises(WorkerTransientError):
        validate_prose(ndjson(message, {"type": "agent_end", "isTerminal": True}))


def test_schema_attempt_limit_includes_prior_transient_attempts(tmp_path):
    calls = []

    def runner(argv, **kwargs):
        calls.append(argv)
        if len(calls) == 1:
            return subprocess.CompletedProcess(argv, 1, b"", b"HTTP 503")
        return subprocess.CompletedProcess(
            argv, 0, structured_stream(yielded(type=["alignments"])), b""
        )

    with OmpClient(subprocess_runner=runner) as client, pytest.raises(WorkerSchemaError):
        client.call_structured(
            model_selector=SELECTOR,
            system_prompt_path=prompt_file(tmp_path),
            user_prompt="Source",
            schema_model=AlignmentOut,
        )
    assert len(calls) == 3


def test_failed_log_retention_preserves_latest_twenty_and_unrelated_files(tmp_path):
    (tmp_path / "runner.log").write_text("runner", encoding="utf-8")
    (tmp_path / "notes.log").write_text("notes", encoding="utf-8")
    saved = [
        save_failed_worker_log(
            tmp_path,
            stage="draft",
            attempt=index,
            returncode=1,
            stdout=f"raw-{index}".encode(),
            stderr=b"\xff",
            error_reason="failure",
        )
        for index in range(23)
    ]
    assert set(tmp_path.glob("worker-*.log")) == set(saved[-20:])
    assert (tmp_path / "runner.log").read_text(encoding="utf-8") == "runner"
    assert (tmp_path / "notes.log").read_text(encoding="utf-8") == "notes"


def test_workspace_exposes_failed_worker_logs_directory(tmp_path):
    paths = WorkspacePaths.for_book(tmp_path / "book.txt")
    assert paths.logs_dir == tmp_path / "book.retranslator" / "logs"


def test_structured_exit_code_four_retries_as_schema_failure(tmp_path):
    calls = []
    inputs = []

    def runner(argv, **kwargs):
        calls.append(argv)
        inputs.append(kwargs["input"].decode("utf-8"))
        if len(calls) < 3:
            return subprocess.CompletedProcess(
                argv,
                4,
                structured_stream(yielded(status="aborted")),
                b"schema error",
            )
        return subprocess.CompletedProcess(argv, 0, structured_stream(yielded()), b"")

    with OmpClient(subprocess_runner=runner) as client:
        result = client.call_structured(
            model_selector=SELECTOR,
            system_prompt_path=prompt_file(tmp_path),
            user_prompt="Source",
            schema_model=AlignmentOut,
        )
    assert result.attempts == 3
    assert len(calls) == 3
    assert "one final yield" in inputs[1] and "one final yield" in inputs[2]


def test_structured_accepts_single_final_yield_after_error_yield():
    errored = {
        "type": "tool_execution_end",
        "toolName": "yield",
        "isError": True,
        "result": {"details": {"status": "error"}},
    }
    stream = ndjson(
        {"type": "agent_start"},
        assistant(stop="toolUse"),
        errored,
        assistant(stop="toolUse"),
        yielded(),
        {"type": "agent_end", "isTerminal": True},
    )
    result = validate_structured(stream)
    assert result.data == AlignmentOut.model_validate(VALID_DATA)


def test_structured_rejects_error_yield_superseding_valid_yield():
    errored = {
        "type": "tool_execution_end",
        "toolName": "yield",
        "isError": True,
        "result": {"details": {"status": "error"}},
    }
    stream = ndjson(
        {"type": "agent_start"},
        assistant(stop="toolUse"),
        yielded(),
        assistant(stop="toolUse"),
        errored,
        {"type": "agent_end", "isTerminal": True},
    )
    with pytest.raises(WorkerSchemaError):
        validate_structured(stream)


def test_structured_accepts_terminal_yield_with_non_result_string_type():
    result = validate_structured(structured_stream(yielded(type="alignment")))
    assert result.data == AlignmentOut.model_validate(VALID_DATA)


@pytest.mark.parametrize(
    ("returncode", "stdout", "stderr"),
    [
        (0, ndjson({"type": "error", "error": {"message": "HTTP 401 Unauthorized"}}), b""),
        (1, b"", b"HTTP 401 Unauthorized"),
        (1, b"", b"HTTP 403 Forbidden"),
    ],
)
def test_auth_failure_is_not_retried_and_persists_raw_stream(
    tmp_path, returncode, stdout, stderr
):
    calls = []

    def runner(argv, **kwargs):
        calls.append(argv)
        return subprocess.CompletedProcess(argv, returncode, stdout, stderr)

    with (
        OmpClient(subprocess_runner=runner, logs_dir=tmp_path / "logs") as client,
        pytest.raises(WorkerAuthError) as caught,
    ):
        client.call_prose(
            model_selector=SELECTOR, system_prompt_path=prompt_file(tmp_path), user_prompt="Source"
        )
    assert len(calls) == 1
    assert caught.value.log_path is not None and caught.value.log_path.is_file()
    log = caught.value.log_path.read_bytes()
    assert stdout in log and stderr in log


def test_quota_failure_with_future_iso_reset_is_not_retried_and_logged(tmp_path):
    future = (datetime.now(UTC) + timedelta(hours=2)).replace(microsecond=0)
    stdout = ndjson(
        {
            "type": "error",
            "error": {
                "message": "HTTP 429 Too Many Requests",
                "reset_at": future.isoformat().replace("+00:00", "Z"),
            },
        }
    )
    calls = []

    def runner(argv, **kwargs):
        calls.append(argv)
        return subprocess.CompletedProcess(argv, 0, stdout, b"")

    with (
        OmpClient(subprocess_runner=runner, logs_dir=tmp_path / "logs") as client,
        pytest.raises(WorkerQuotaError) as caught,
    ):
        client.call_prose(
            model_selector=SELECTOR, system_prompt_path=prompt_file(tmp_path), user_prompt="Source"
        )
    assert len(calls) == 1
    reset_at = caught.value.reset_at
    assert reset_at == future
    assert reset_at is not None and reset_at.utcoffset() == timedelta(0)
    assert caught.value.log_path is not None and caught.value.log_path.is_file()
    assert stdout in caught.value.log_path.read_bytes()


@pytest.mark.parametrize(
    ("returncode", "stdout", "stderr", "expected_seconds"),
    [
        (
            0,
            ndjson(
                {
                    "type": "error",
                    "error": {
                        "message": "rate limit exceeded",
                        "retry_after_seconds": 120,
                    },
                }
            ),
            b"",
            120,
        ),
        (
            0,
            ndjson(
                {
                    "type": "error",
                    "error": {"message": "quota exceeded", "retryAfter": 60},
                }
            ),
            b"",
            60,
        ),
        (1, b"", b"HTTP 429 rate limit. Try again in 3 minutes.", 180),
        (1, b"", b"HTTP 429 rate limit. Retry after 45s.", 45),
    ],
)
def test_quota_failure_parses_relative_reset_timestamps(
    tmp_path, returncode, stdout, stderr, expected_seconds
):
    before = datetime.now(UTC)
    calls = []

    def runner(argv, **kwargs):
        calls.append(argv)
        return subprocess.CompletedProcess(argv, returncode, stdout, stderr)

    with (
        OmpClient(subprocess_runner=runner, logs_dir=tmp_path / "logs") as client,
        pytest.raises(WorkerQuotaError) as caught,
    ):
        client.call_prose(
            model_selector=SELECTOR, system_prompt_path=prompt_file(tmp_path), user_prompt="Source"
        )
    after = datetime.now(UTC)
    assert len(calls) == 1
    reset_at = caught.value.reset_at
    assert reset_at is not None and reset_at.utcoffset() == timedelta(0)
    assert before + timedelta(seconds=expected_seconds - 2) <= reset_at
    assert reset_at <= after + timedelta(seconds=expected_seconds + 2)
    assert caught.value.log_path is not None and caught.value.log_path.is_file()


@pytest.mark.parametrize(
    ("returncode", "stdout", "stderr"),
    [
        (0, ndjson({"type": "error", "error": {"message": "HTTP 429 rate limit"}}), b""),
        (
            0,
            ndjson(
                {
                    "type": "error",
                    "error": {
                        "message": "quota exceeded",
                        "reset_at": "2000-01-01T00:00:00Z",
                    },
                }
            ),
            b"",
        ),
        (
            0,
            ndjson(
                {
                    "type": "error",
                    "error": {
                        "message": "quota exceeded",
                        "reset_at": "not-a-timestamp",
                    },
                }
            ),
            b"",
        ),
        (1, b"", b"HTTP 429 rate limit; retry after 0s"),
        (1, b"", b"HTTP 429 rate limit; reset at 2000-01-01T00:00:00+00:00"),
    ],
)
def test_quota_failure_with_missing_past_or_invalid_reset_has_none(
    tmp_path, returncode, stdout, stderr
):
    calls = []

    def runner(argv, **kwargs):
        calls.append(argv)
        return subprocess.CompletedProcess(argv, returncode, stdout, stderr)

    with (
        OmpClient(subprocess_runner=runner, logs_dir=tmp_path / "logs") as client,
        pytest.raises(WorkerQuotaError) as caught,
    ):
        client.call_prose(
            model_selector=SELECTOR, system_prompt_path=prompt_file(tmp_path), user_prompt="Source"
        )
    assert len(calls) == 1
    assert caught.value.reset_at is None
    assert caught.value.log_path is not None and caught.value.log_path.is_file()


def test_5xx_exhaustion_stops_at_five_attempts_and_persists_raw_log(tmp_path):
    calls = []

    def runner(argv, **kwargs):
        calls.append(argv)
        return subprocess.CompletedProcess(
            argv, 1, b"partial stdout", b"HTTP 503 Service Unavailable"
        )

    with (
        OmpClient(subprocess_runner=runner, logs_dir=tmp_path / "logs") as client,
        pytest.raises(WorkerTransientError) as caught,
    ):
        client.call_prose(
            model_selector=SELECTOR, system_prompt_path=prompt_file(tmp_path), user_prompt="Source"
        )
    assert len(calls) == 5
    assert caught.value.log_path is not None and caught.value.log_path.is_file()
    log = caught.value.log_path.read_bytes()
    assert b"partial stdout" in log and b"HTTP 503 Service Unavailable" in log
    assert len(list((tmp_path / "logs").glob("worker-*.log"))) == 5


@pytest.mark.parametrize(
    ("returncode", "stdout", "stderr", "error"),
    [
        (1, b"", b"omp: unknown flag", WorkerInvocationError),
        (0, prose_stream(provider="wrong"), b"", WorkerIdentityError),
        (0, ndjson({"type": "retry_fallback_start"}), b"", WorkerIdentityError),
        (0, b"not json", b"", WorkerMalformedStreamError),
        (
            0,
            ndjson({"type": "error", "error": {"message": "unauthorized"}}),
            b"",
            WorkerAuthError,
        ),
        (1, b"", b"HTTP 429 Too Many Requests", WorkerQuotaError),
    ],
)
def test_immediate_halts_persist_raw_worker_streams(tmp_path, returncode, stdout, stderr, error):
    calls = []

    def runner(argv, **kwargs):
        calls.append(argv)
        return subprocess.CompletedProcess(argv, returncode, stdout, stderr)

    with (
        OmpClient(subprocess_runner=runner, logs_dir=tmp_path / "logs") as client,
        pytest.raises(error) as caught,
    ):
        client.call_prose(
            model_selector=SELECTOR, system_prompt_path=prompt_file(tmp_path), user_prompt="Source"
        )
    assert len(calls) == 1
    assert caught.value.log_path is not None and caught.value.log_path.is_file()
    log = caught.value.log_path.read_bytes()
    assert stdout in log and stderr in log
    assert len(list((tmp_path / "logs").glob("worker-*.log"))) == 1


def test_quota_retry_after_bare_seconds_parses_future_reset_at(tmp_path):
    before = datetime.now(UTC)

    def runner(argv, **kwargs):
        return subprocess.CompletedProcess(
            argv, 1, b"", b"HTTP 429 Too Many Requests\nRetry-After: 120"
        )

    with (
        OmpClient(subprocess_runner=runner, logs_dir=tmp_path / "logs") as client,
        pytest.raises(WorkerQuotaError) as caught,
    ):
        client.call_prose(
            model_selector=SELECTOR, system_prompt_path=prompt_file(tmp_path), user_prompt="Source"
        )
    assert caught.value.reset_at is not None
    assert (
        before + timedelta(seconds=110) <= caught.value.reset_at <= before + timedelta(seconds=135)
    )


def test_assistant_prose_keywords_do_not_misclassify_exit_4_schema_error(tmp_path):
    calls = []
    stdout = prose_stream(text="The quota was exceeded and the forbidden gate stayed shut.")

    def runner(argv, **kwargs):
        calls.append(argv)
        return subprocess.CompletedProcess(argv, 4, stdout, b"")

    with (
        OmpClient(subprocess_runner=runner, logs_dir=tmp_path / "logs") as client,
        pytest.raises(WorkerSchemaError),
    ):
        client.call_structured(
            model_selector=SELECTOR,
            system_prompt_path=prompt_file(tmp_path),
            user_prompt="Source",
            schema_model=AlignmentOut,
        )
    assert len(calls) == 3
