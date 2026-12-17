import json
import re
import subprocess
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from importlib.resources import as_file
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, Self, overload
from uuid import uuid4

from pydantic import BaseModel, ValidationError

from retranslator import get_package_resource
from retranslator.constants import (
    MAX_FAILED_WORKER_LOGS,
    MAX_SCHEMA_ATTEMPTS,
    MAX_TRANSIENT_ATTEMPTS,
    WORKER_MAX_TIME_ARG,
    WORKER_SUBPROCESS_TIMEOUT_SECONDS,
)
from retranslator.contracts import SchemaCache


class WorkerError(RuntimeError):
    def __init__(
        self,
        message: str,
        *,
        log_path: Path | None = None,
        stage: str | None = None,
        attempts: int | None = None,
    ) -> None:
        super().__init__(message)
        self.log_path = log_path
        self.stage = stage
        self.attempts = attempts


class WorkerInvocationError(WorkerError):
    pass


class WorkerAuthError(WorkerError):
    pass


class WorkerQuotaError(WorkerError):
    def __init__(
        self,
        message: str,
        *,
        reset_at: datetime | None = None,
        log_path: Path | None = None,
        stage: str | None = None,
    ) -> None:
        super().__init__(message, log_path=log_path, stage=stage)
        self.reset_at = reset_at


class WorkerMalformedStreamError(WorkerError):
    pass


class WorkerIdentityError(WorkerError):
    pass


class WorkerTruncationError(WorkerError):
    pass


class WorkerStopError(WorkerError):
    pass


class WorkerSchemaError(WorkerError):
    pass


class WorkerTransientError(WorkerError):
    pass


@dataclass(frozen=True)
class ProseResult:
    text: str
    output_tokens: int | None
    attempts: int


@dataclass(frozen=True)
class StructuredResult[T: BaseModel]:
    data: T
    output_tokens: int | None
    attempts: int


def parse_model_selector(selector: str) -> tuple[str, str]:
    provider, separator, model_with_options = selector.partition("/")
    model = model_with_options.split(":", 1)[0]
    if (
        not separator
        or not provider.strip()
        or not model.strip()
        or provider != provider.strip()
        or model != model.strip()
    ):
        raise WorkerInvocationError("Model selector requires non-empty provider/model")
    return provider, model


def build_omp_argv(
    *,
    omp_exe: str,
    system_prompt_path: Path,
    overlay_path: Path,
    cwd: Path,
    model_selector: str,
    max_time: str = WORKER_MAX_TIME_ARG,
    schema_path: Path | None = None,
) -> list[str]:
    parse_model_selector(model_selector)
    argv = [
        omp_exe,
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
        str(system_prompt_path),
        "--config",
        str(overlay_path),
        "--cwd",
        str(cwd),
        "--max-time",
        max_time,
        "--model",
        model_selector,
    ]
    if schema_path is not None:
        argv.extend(["--output-schema", str(schema_path)])
    return argv


def save_failed_worker_log(
    logs_dir: Path,
    *,
    stage: str,
    attempt: int,
    returncode: int | None,
    stdout: bytes,
    stderr: bytes,
    error_reason: str,
) -> Path:
    logs_dir.mkdir(parents=True, exist_ok=True)
    timestamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S.%fZ")
    path = logs_dir / f"worker-{timestamp}-{uuid4().hex}.log"
    header = json.dumps(
        {
            "stage": stage,
            "attempt": attempt,
            "returncode": returncode,
            "error_reason": error_reason,
        },
        ensure_ascii=False,
    ).encode("utf-8")
    with path.open("xb") as stream:
        stream.write(header + b"\n--- stdout ---\n")
        stream.write(stdout)
        stream.write(b"\n--- stderr ---\n")
        stream.write(stderr)
    logs = sorted(
        logs_dir.glob("worker-*.log"), key=lambda item: (item.stat().st_mtime_ns, item.name)
    )
    for old in logs[:-MAX_FAILED_WORKER_LOGS]:
        old.unlink()
    return path


_TRANSIENT = re.compile(
    r"\b(?:HTTP(?:/\d(?:\.\d)?)?\s*|status(?:\s+code)?[\s:=]*|error[\s:=]*)5\d\d\b"
    r"|\b(?:ECONNRESET|ECONNREFUSED|ETIMEDOUT|EAI_AGAIN)\b"
    r"|\bstream closed before a finish_reason\b"
    r"|\b(?:network error|network connection|connection reset|connection timed out|"
    r"connection refused|fetch failed|service unavailable|bad gateway|gateway timeout)\b",
    re.IGNORECASE,
)
_AUTH = re.compile(
    r"\bHTTP(?:/\d(?:\.\d)?)?\s*40[13]\b"
    r"|\bstatus(?:\s+code)?[\s:=]*40[13]\b"
    r"|\berror[\s:=]*40[13]\b"
    r"|\bunauthorized\b"
    r"|\bforbidden\b"
    r"|\bauthentication\b"
    r"|\binvalid[\s_-]*api[\s_-]*key\b"
    r"|\bexpired\s+token\b"
    r"|\blogin\s+required\b"
    r"|\bnot\s+authenticated\b",
    re.IGNORECASE,
)
_QUOTA = re.compile(
    r"\bHTTP(?:/\d(?:\.\d)?)?\s*429\b"
    r"|\bstatus(?:\s+code)?[\s:=]*429\b"
    r"|\berror[\s:=]*429\b"
    r"|\brate[\s_-]*limit(?:ed|ing)?\b"
    r"|\bquota(?:\b|[_-])"
    r"|\bresource[_-]exhausted\b"
    r"|\btoo\s+many\s+requests\b"
    r"|\busage\s+limit\b",
    re.IGNORECASE,
)
_RESET_KEYS = {
    "reset_at",
    "resetAt",
    "quota_reset_at",
    "quotaResetAt",
    "reset_time",
    "resetTime",
    "retry_after",
    "retryAfter",
    "retry_after_seconds",
}
_RELATIVE_RESET_KEYS = {"retry_after", "retryAfter", "retry_after_seconds"}
_ISO_TIMESTAMP = re.compile(
    r"\b\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}"
    r"(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:?\d{2})\b"
)
_RELATIVE_RESET_TEXT = re.compile(
    r"\b(?:retry[\s_-]*after|try\s+again\s+in)\s*[:=]?\s*(\d+(?:\.\d+)?)"
    r"(?:\s*(s|secs?|seconds?|m|mins?|minutes?|h|hrs?|hours?))?\b",
    re.IGNORECASE,
)
_DURATION_TEXT = re.compile(
    r"^\s*(\d+(?:\.\d+)?)\s*(s|secs?|seconds?|m|mins?|minutes?|h|hrs?|hours?)?\s*$",
    re.IGNORECASE,
)


def _unit_seconds(unit: str) -> float:
    lowered = unit.lower()
    if lowered.startswith("h"):
        return 3600.0
    if lowered.startswith("m"):
        return 60.0
    return 1.0


def _parse_duration_text(value: str, *, allow_bare_seconds: bool) -> float | None:
    match = _DURATION_TEXT.fullmatch(value)
    if match is None:
        return None
    number, unit = match.groups()
    if number is None:
        return None
    if unit is None:
        return float(number) if allow_bare_seconds else None
    return float(number) * _unit_seconds(unit)


def _parse_iso_timestamp(value: str) -> datetime | None:
    normalized = value.strip()
    if normalized.endswith(("Z", "z")):
        normalized = normalized[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError:
        return None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        return None
    return parsed.astimezone(UTC)


def _iter_reset_fields(payload: object) -> Iterator[tuple[str, object]]:
    if isinstance(payload, Mapping):
        for key, value in payload.items():
            if isinstance(key, str) and key in _RESET_KEYS:
                yield key, value
        for value in payload.values():
            yield from _iter_reset_fields(value)
    elif isinstance(payload, (list, tuple)):
        for item in payload:
            yield from _iter_reset_fields(item)


def _parse_reset_value(key: str, value: object, now: datetime) -> datetime | None:
    relative = key in _RELATIVE_RESET_KEYS
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        seconds = float(value)
        if relative:
            if seconds <= 0:
                return None
            return now + timedelta(seconds=seconds)
        try:
            parsed_ts = datetime.fromtimestamp(seconds, UTC)
        except (OverflowError, OSError, ValueError):
            return None
        return parsed_ts if parsed_ts > now else None
    if isinstance(value, str):
        parsed_iso = _parse_iso_timestamp(value)
        if parsed_iso is not None:
            return parsed_iso if parsed_iso > now else None
        duration = _parse_duration_text(value, allow_bare_seconds=relative)
        if duration is not None and duration > 0:
            return now + timedelta(seconds=duration)
    return None


def _parse_reset_at(
    diagnostic: str,
    payloads: Sequence[object],
    *,
    now: datetime | None = None,
) -> datetime | None:
    reference = now if now is not None else datetime.now(UTC)
    for payload in payloads:
        for key, value in _iter_reset_fields(payload):
            parsed = _parse_reset_value(key, value, reference)
            if parsed is not None:
                return parsed
    for match in _ISO_TIMESTAMP.finditer(diagnostic):
        parsed = _parse_iso_timestamp(match.group(0))
        if parsed is not None and parsed > reference:
            return parsed
    for match in _RELATIVE_RESET_TEXT.finditer(diagnostic):
        number, unit = match.groups()
        if number is None:
            continue
        seconds = float(number) * (_unit_seconds(unit) if unit is not None else 1.0)
        if seconds > 0:
            return reference + timedelta(seconds=seconds)
    return None


def _error_diagnostic(stderr: bytes, error_payloads: Sequence[object]) -> str:
    parts = [stderr.decode("utf-8", errors="replace")]
    for payload in error_payloads:
        if isinstance(payload, Mapping):
            sanitized = {k: v for k, v in payload.items() if k != "content"}
            parts.append(json.dumps(sanitized))
        else:
            parts.append(json.dumps(payload))
    return "\n".join(parts)


def _auth_quota_error(diagnostic: str, payloads: Sequence[object]) -> WorkerError | None:
    if _AUTH.search(diagnostic):
        return WorkerAuthError("Worker authentication failed")
    if _QUOTA.search(diagnostic):
        return WorkerQuotaError(
            "Worker quota or rate limit exceeded",
            reset_at=_parse_reset_at(diagnostic, payloads),
        )
    return None


def _reject_json_constant(value: str) -> None:
    raise ValueError(f"Invalid JSON constant: {value}")


def _unique_object(pairs: list[tuple[str, object]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"Duplicate JSON key: {key}")
        result[key] = value
    return result


def _read_stream(*, stdout: bytes, model_selector: str) -> list[dict[str, Any]]:
    expected = parse_model_selector(model_selector)
    events = []
    for raw_line in stdout.splitlines():
        try:
            line = raw_line.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise WorkerMalformedStreamError("Worker stdout is not UTF-8") from exc
        if not line.strip():
            continue
        try:
            event = json.loads(
                line, parse_constant=_reject_json_constant, object_pairs_hook=_unique_object
            )
        except (ValueError, TypeError) as exc:
            raise WorkerMalformedStreamError("Worker stdout is not well-formed NDJSON") from exc
        if not isinstance(event, dict) or not isinstance(event.get("type"), str):
            raise WorkerMalformedStreamError("Worker NDJSON event requires a type")
        event_type = event["type"]
        if event_type.startswith("retry_fallback_") or event_type == "model_changed":
            raise WorkerIdentityError("Worker attempted model fallback or model change")
        if event_type == "message_end":
            message = event.get("message")
            if not isinstance(message, dict):
                raise WorkerMalformedStreamError("Completed message is not an object")
            if message.get("role") == "assistant":
                actual = (message.get("provider"), message.get("model"))
                if actual != expected:
                    raise WorkerIdentityError(
                        f"Worker identity {actual!r} differs from requested {expected!r}"
                    )
        events.append(event)
    return events


def _validated_stream(
    *,
    stdin: bytes,
    stdout: bytes,
    stderr: bytes,
    returncode: int,
    model_selector: str,
    is_structured: bool = False,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], int | None]:

    try:
        nonblank = bool(stdin.decode("utf-8").strip())
    except (UnicodeDecodeError, AttributeError) as exc:
        raise WorkerInvocationError("Worker stdin must be non-blank UTF-8 bytes") from exc
    if not nonblank:
        raise WorkerInvocationError("Worker stdin must be non-blank UTF-8 bytes")
    try:
        events = _read_stream(stdout=stdout, model_selector=model_selector)
    except WorkerMalformedStreamError:
        if returncode != 0:
            raw_diagnostic = (
                stderr.decode("utf-8", errors="replace")
                + "\n"
                + stdout.decode("utf-8", errors="replace")
            )
            classified = _auth_quota_error(raw_diagnostic, [])
            if classified is not None:
                raise classified from None
            if _TRANSIENT.search(raw_diagnostic):
                raise WorkerTransientError(
                    f"Worker service failed with exit code {returncode}"
                ) from None
        raise
    messages = [
        event["message"]
        for event in events
        if event["type"] == "message_end" and event["message"].get("role") == "assistant"
    ]
    error_events = [event for event in events if event["type"] in {"error", "agent_error"}]
    error_payloads: list[object] = [
        *(message for message in messages if message.get("stopReason") in {"error", "aborted"}),
        *error_events,
    ]
    for message in messages:
        stop_reason = message.get("stopReason")
        if stop_reason == "length":
            raise WorkerTruncationError("Worker output reached length limit")
        if stop_reason in {"error", "aborted"}:
            diagnostic = _error_diagnostic(stderr, error_payloads)
            classified = _auth_quota_error(diagnostic, error_payloads)
            if classified is not None:
                raise classified
            if _TRANSIENT.search(diagnostic):
                raise WorkerTransientError("Worker stopped after a transient service failure")
            raise WorkerStopError(f"Worker stopped with {stop_reason}")
    diagnostic = _error_diagnostic(stderr, error_events)
    if returncode != 0 or error_events:
        classified = _auth_quota_error(diagnostic, error_payloads)
        if classified is not None:
            raise classified
        if _TRANSIENT.search(diagnostic):
            raise WorkerTransientError(f"Worker service failed with exit code {returncode}")
        # omp --output-schema exits 4 when a run ends without a valid yield result.
        if returncode == 4 and is_structured:
            raise WorkerSchemaError(
                "Worker exited with code 4 (structured output rejected or missing yield)"
            )
        if returncode != 0:
            raise WorkerInvocationError(f"Worker exited with code {returncode}")
        raise WorkerStopError("Worker emitted an error event")
    terminals = [
        index
        for index, event in enumerate(events)
        if event["type"] == "agent_end" and event.get("isTerminal") is True
    ]
    if not terminals or terminals[-1] != len(events) - 1:
        raise WorkerMalformedStreamError("Worker requires one final terminal agent_end")
    if len(terminals) > 1:
        if not is_structured:
            raise WorkerMalformedStreamError("Worker requires exactly one final terminal agent_end")
        previous_terminal = -1
        for terminal in terminals:
            if not any(
                events[index]["type"] == "agent_start"
                for index in range(previous_terminal + 1, terminal)
            ):
                raise WorkerMalformedStreamError(
                    "Structured worker terminal agent_end events require intervening agent_start"
                )
            previous_terminal = terminal
    if not messages:
        raise WorkerMalformedStreamError("Worker produced no completed assistant message")
    outputs = [
        message.get("usage", {}).get("output")
        for message in messages
        if isinstance(message.get("usage"), dict)
    ]
    tokens = [value for value in outputs if type(value) is int and value >= 0]
    return events, messages, sum(tokens) if tokens else None


def validate_prose_stream(
    *,
    stdin: bytes,
    stdout: bytes,
    returncode: int,
    model_selector: str,
    stderr: bytes = b"",
    attempts: int = 1,
) -> ProseResult:
    _, messages, tokens = _validated_stream(
        stdin=stdin,
        stdout=stdout,
        stderr=stderr,
        returncode=returncode,
        model_selector=model_selector,
    )
    final = messages[-1]
    content = final.get("content")
    if not isinstance(content, list):
        raise WorkerStopError("Worker final prose content is missing")
    text = "".join(
        part["text"]
        for part in content
        if isinstance(part, dict)
        and part.get("type") == "text"
        and isinstance(part.get("text"), str)
    )
    if final.get("stopReason") != "stop" or not text.strip():
        raise WorkerStopError("Worker prose requires non-empty final text and stopReason stop")
    return ProseResult(text=text, output_tokens=tokens, attempts=attempts)


def validate_structured_stream[T: BaseModel](
    *,
    stdin: bytes,
    stdout: bytes,
    returncode: int,
    model_selector: str,
    schema_model: type[T],
    stderr: bytes = b"",
    attempts: int = 1,
) -> StructuredResult[T]:
    events, _, tokens = _validated_stream(
        stdin=stdin,
        stdout=stdout,
        stderr=stderr,
        returncode=returncode,
        model_selector=model_selector,
        is_structured=True,
    )
    yields = [
        (index, event)
        for index, event in enumerate(events)
        if event["type"] == "tool_execution_end" and event.get("toolName") == "yield"
    ]
    for _, yield_event in yields:
        yield_result = yield_event.get("result")
        yield_details = yield_result.get("details") if isinstance(yield_result, dict) else None
        if isinstance(yield_details, dict) and isinstance(yield_details.get("type"), list):
            raise WorkerSchemaError("Worker emitted a sectioned yield")
    # Allow an earlier tool-error yield when followed by one unambiguous final accepted yield.
    accepted = [(index, event) for index, event in yields if event.get("isError") is False]
    if len(accepted) != 1 or accepted[0][0] != yields[-1][0]:
        raise WorkerSchemaError("Worker requires one complete, non-sectioned final yield object")
    index, event = accepted[0]
    result = event.get("result")
    details = result.get("details") if isinstance(result, dict) else None
    if (
        not isinstance(details, dict)
        or details.get("status") != "success"
        or "data" not in details
        or details.get("schemaOverridden", False) is not False
        or (details.get("type") is not None and not isinstance(details.get("type"), str))
        or any(
            later["type"] == "message_end" and later["message"].get("role") == "assistant"
            for later in events[index + 1 :]
        )
    ):
        raise WorkerSchemaError(
            "Worker yield is incomplete, superseded, sectioned, or schema-overridden"
        )
    try:
        data = schema_model.model_validate(details["data"], strict=True, extra="forbid")
    except ValidationError as exc:
        raise WorkerSchemaError(f"Worker yield failed local schema validation: {exc}") from exc
    return StructuredResult(data=data, output_tokens=tokens, attempts=attempts)


_SINGLE_OBJECT_INSTRUCTION = (
    "\n\nReturn exactly one complete JSON object matching the supplied schema via one final yield. "
    "Do not yield sections, partial fields, multiple objects, or override the schema."
)


class OmpClient:
    def __init__(
        self,
        *,
        logs_dir: Path | None = None,
        omp_exe: str = "omp",
        subprocess_runner: Callable[..., subprocess.CompletedProcess[bytes]] = subprocess.run,
        schema_cache: SchemaCache | None = None,
        on_retry: Callable[[str, int, WorkerError], None] | None = None,
    ) -> None:
        self.logs_dir = logs_dir
        self.omp_exe = omp_exe
        self._run = subprocess_runner
        self._owns_cache = schema_cache is None
        self._schema_cache = schema_cache if schema_cache is not None else SchemaCache()
        self._closed = False
        self.on_retry = on_retry

    def close(self) -> None:
        if self._owns_cache:
            self._schema_cache.close()
        self._closed = True

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def call_prose(
        self,
        *,
        model_selector: str,
        system_prompt_path: Path,
        user_prompt: str,
        stage: str = "draft",
    ) -> ProseResult:
        return self._call(
            model_selector=model_selector,
            system_prompt_path=system_prompt_path,
            user_prompt=user_prompt,
            stage=stage,
            schema_model=None,
        )

    def call_structured[T: BaseModel](
        self,
        *,
        model_selector: str,
        system_prompt_path: Path,
        user_prompt: str,
        schema_model: type[T],
        stage: str = "align",
    ) -> StructuredResult[T]:
        return self._call(
            model_selector=model_selector,
            system_prompt_path=system_prompt_path,
            user_prompt=user_prompt,
            stage=stage,
            schema_model=schema_model,
        )

    @overload
    def _call(
        self,
        *,
        model_selector: str,
        system_prompt_path: Path,
        user_prompt: str,
        stage: str,
        schema_model: None = None,
    ) -> ProseResult: ...

    @overload
    def _call[T: BaseModel](
        self,
        *,
        model_selector: str,
        system_prompt_path: Path,
        user_prompt: str,
        stage: str,
        schema_model: type[T],
    ) -> StructuredResult[T]: ...

    def _call[T: BaseModel](
        self,
        *,
        model_selector: str,
        system_prompt_path: Path,
        user_prompt: str,
        stage: str,
        schema_model: type[T] | None = None,
    ) -> ProseResult | StructuredResult[T]:

        if self._closed:
            raise WorkerInvocationError("OmpClient is closed", stage=stage)
        parse_model_selector(model_selector)
        system_prompt_path = system_prompt_path.resolve()
        if not system_prompt_path.is_file():
            raise WorkerInvocationError("System prompt must be a real file", stage=stage)
        try:
            stdin = user_prompt.encode("utf-8")
        except (AttributeError, UnicodeEncodeError) as exc:
            raise WorkerInvocationError(
                "Worker stdin must be non-blank UTF-8", stage=stage
            ) from exc
        if not user_prompt.strip():
            raise WorkerInvocationError("Worker stdin must be non-blank UTF-8", stage=stage)
        schema_path = self._schema_cache.get(schema_model) if schema_model is not None else None
        attempt = 0
        while True:
            attempt += 1
            stdout = stderr = b""
            returncode = None
            try:
                with (
                    TemporaryDirectory(prefix="retranslator-worker-") as isolated,
                    as_file(get_package_resource("config", "overlay.yml")) as overlay,
                ):
                    argv = build_omp_argv(
                        omp_exe=self.omp_exe,
                        system_prompt_path=system_prompt_path,
                        overlay_path=overlay,
                        cwd=Path(isolated),
                        model_selector=model_selector,
                        schema_path=schema_path,
                    )
                    completed = self._run(
                        argv,
                        input=stdin,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE,
                        shell=False,
                        timeout=WORKER_SUBPROCESS_TIMEOUT_SECONDS,
                    )
                stdout, stderr, returncode = (
                    completed.stdout,
                    completed.stderr,
                    completed.returncode,
                )
                if schema_model is not None:
                    return validate_structured_stream(
                        stdin=stdin,
                        stdout=stdout,
                        stderr=stderr,
                        returncode=returncode,
                        model_selector=model_selector,
                        attempts=attempt,
                        schema_model=schema_model,
                    )
                return validate_prose_stream(
                    stdin=stdin,
                    stdout=stdout,
                    stderr=stderr,
                    returncode=returncode,
                    model_selector=model_selector,
                    attempts=attempt,
                )

            except subprocess.TimeoutExpired as exc:
                stdout, stderr = exc.stdout or b"", exc.stderr or b""
                error: WorkerError = WorkerTransientError("Worker subprocess timed out")
                try:
                    _read_stream(stdout=stdout, model_selector=model_selector)
                except WorkerIdentityError as identity_error:
                    error = identity_error
                except WorkerMalformedStreamError:
                    # A timeout can interrupt the final NDJSON line.
                    pass
            except OSError as exc:
                error = WorkerInvocationError(f"Worker invocation failed: {exc}")
            except WorkerError as exc:
                error = exc
            error.stage = stage
            error.attempts = attempt
            if self.logs_dir is not None:
                error.log_path = save_failed_worker_log(
                    self.logs_dir,
                    stage=stage,
                    attempt=attempt,
                    returncode=returncode,
                    stdout=stdout,
                    stderr=stderr,
                    error_reason=str(error),
                )
            if isinstance(error, WorkerSchemaError) and attempt < MAX_SCHEMA_ATTEMPTS:
                if self.on_retry is not None:
                    self.on_retry(stage, attempt, error)
                stdin = (user_prompt + _SINGLE_OBJECT_INSTRUCTION).encode("utf-8")
                continue
            if isinstance(error, WorkerTransientError) and attempt < MAX_TRANSIENT_ATTEMPTS:
                if self.on_retry is not None:
                    self.on_retry(stage, attempt, error)
                continue
            raise error
