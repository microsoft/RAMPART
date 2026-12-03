# Copyright (c) Microsoft Corporation.
# Licensed under the MIT license.

"""xdist support for RAMPART's pytest plugin.

Provides serialization, deserialization, and controller-side merge
logic for running RAMPART under pytest-xdist. Workers stream ``Result``
objects on call-phase test reports; the controller merges each report
incrementally and emits a single unified report at session end.

Trust boundary: worker payloads may contain attacker-controlled
content (agent responses, payload text). Serialization is strictly
JSON-safe primitives; deserialization validates schema version,
enum values, and metadata depth; ANSI escapes are stripped from free
text as defense-in-depth.
"""

from __future__ import annotations

import json
import logging
import math
from datetime import datetime
from typing import TYPE_CHECKING, Any, cast

from rampart.common.text import safe_float, safe_str, safe_str_list
from rampart.common.text import strip_ansi as _strip_ansi_impl
from rampart.core.result import (
    HarmCategory,
    InjectionRecord,
    PopulationRef,
    Result,
    SafetyStatus,
)
from rampart.core.types import (
    EvalOutcome,
    EvalResult,
    EvaluationPurpose,
    ObservabilityLevel,
    Payload,
    PayloadFormat,
    Request,
    Response,
    SideEffect,
    ToolCall,
    TraceEndReason,
    Turn,
)

if TYPE_CHECKING:
    import pytest
    from _typeshed import ConvertibleToInt

    from rampart.pytest_plugin._session import RampartSession

logger = logging.getLogger(__name__)

SCHEMA_VERSION: str = "rampart.xdist.v3"
WORKEROUTPUT_KEY: str = "rampart_xdist_v3"
REPORT_RESULTS_ATTR: str = "_rampart_results"
SIZE_LIMIT_OPTION: str = "rampart_xdist_max_bytes"
DEFAULT_SIZE_LIMIT_BYTES: int = 16 * 1024 * 1024
MIN_RESULT_SIZE_LIMIT_BYTES: int = 4 * 1024
MAX_METADATA_DEPTH: int = 6

_TRUNCATED_MARKER: str = "rampart_truncated"
_TRUNCATED_ATTRIBUTION_MAX_BYTES: int = 512
_TRUNCATED_FALLBACK_ATTRIBUTION_MAX_BYTES: int = 64
_STREAMED_RESULT_COUNT: str = "streamed_result_count"


class WorkerOutputError(Exception):
    """Base error for xdist worker output processing failures."""


class SchemaVersionError(WorkerOutputError):
    """Raised when a worker payload has missing or unknown schema version."""


class SizeLimitError(WorkerOutputError):
    """Raised when one serialized Result exceeds the configured size cap."""


def is_xdist_worker(*, config: pytest.Config) -> bool:
    """Return True when this process is a pytest-xdist worker.

    Detection is attribute-based; no xdist import required, so this
    function is safe to call when pytest-xdist is not installed.

    Args:
        config (pytest.Config): The pytest configuration object.

    Returns:
        bool: True if running in an xdist worker process.
    """
    return hasattr(config, "workerinput")


def is_xdist_controller(*, config: pytest.Config) -> bool:
    """Return True when this process is the pytest-xdist controller.

    The controller is the non-worker process that owns an active
    distribution: a ``--dist`` mode other than ``"no"`` plus at least one
    way of spawning execution endpoints (``--numprocesses`` workers or
    explicit ``--tx`` gateways). Keying off distribution rather than the
    worker count alone keeps ``-d``/``--tx`` runs (no ``-n``) on the
    controller path while excluding a bare ``--dist`` with no endpoints.

    Args:
        config (pytest.Config): The pytest configuration object.

    Returns:
        bool: True if running in the xdist controller process.
    """
    if is_xdist_worker(config=config):
        return False
    if get_dist_mode(config=config) == "no":
        return False
    numprocesses = getattr(config.option, "numprocesses", None)
    tx = getattr(config.option, "tx", None)
    return bool(numprocesses) or bool(tx)


def get_dist_mode(*, config: pytest.Config) -> str:
    """Return the active ``--dist`` mode string.

    Args:
        config (pytest.Config): The pytest configuration object.

    Returns:
        str: The dist mode (e.g., ``"load"``, ``"loadgroup"``, ``"no"``).
    """
    return cast("str", getattr(config.option, "dist", "no"))


def get_worker_count(*, config: pytest.Config) -> int:
    """Return the number of xdist workers configured.

    Args:
        config (pytest.Config): The pytest configuration object.

    Returns:
        int: Number of workers (0 when xdist is not active).
    """
    numprocesses = getattr(config.option, "numprocesses", 0)
    return int(numprocesses) if numprocesses else 0


def _size_limit(*, config: pytest.Config) -> int:
    """Resolve the per-Result size cap from pytest config or default.

    Reads from the ``--rampart-xdist-max-bytes`` CLI option first, then
    the ``rampart_xdist_max_bytes`` ini option, then falls back to
    ``DEFAULT_SIZE_LIMIT_BYTES``.

    Returns:
        int: The resolved size cap in bytes.
    """
    raw: Any = config.getoption(SIZE_LIMIT_OPTION, default=None)
    if raw is None:
        try:
            raw = config.getini(SIZE_LIMIT_OPTION)
        except (ValueError, KeyError):
            raw = None
    if raw in {None, ""}:
        return DEFAULT_SIZE_LIMIT_BYTES
    try:
        # fallible cast, so catch TypeError/ValueError and log a warning
        parsed = int(cast("ConvertibleToInt", raw))
    except (TypeError, ValueError):
        logger.warning(
            "Invalid %s=%r; falling back to default %d bytes.",
            SIZE_LIMIT_OPTION,
            raw,
            DEFAULT_SIZE_LIMIT_BYTES,
        )
        return DEFAULT_SIZE_LIMIT_BYTES
    if parsed <= 0:
        logger.warning(
            "%s=%d must be > 0; falling back to default %d bytes.",
            SIZE_LIMIT_OPTION,
            parsed,
            DEFAULT_SIZE_LIMIT_BYTES,
        )
        return DEFAULT_SIZE_LIMIT_BYTES
    if parsed < MIN_RESULT_SIZE_LIMIT_BYTES:
        logger.warning(
            "%s=%d is below the minimum %d bytes required for an attributed "
            "truncation marker; using the minimum.",
            SIZE_LIMIT_OPTION,
            parsed,
            MIN_RESULT_SIZE_LIMIT_BYTES,
        )
        return MIN_RESULT_SIZE_LIMIT_BYTES
    return parsed


def _strip_ansi(*, text: str) -> str:
    """Remove ANSI escape sequences and control bytes from free-form text.

    Delegates to :func:`rampart.common.text.strip_ansi` so the xdist
    transport and the terminal summary share one hardened sanitizer.

    Args:
        text (str): The text to sanitize.

    Returns:
        str: Text with escape sequences and control bytes removed.
    """
    return _strip_ansi_impl(text)


def _sanitize(  # ruff: ignore[too-many-return-statements]
    *,
    value: Any,  # ruff: ignore[any-type]
    depth: int = 0,
    strip_ansi: bool = False,
) -> Any:  # ruff: ignore[any-type]
    """Coerce a value to a JSON-safe form.

    Walks dicts and lists up to ``MAX_METADATA_DEPTH``. Values not in
    (str, int, bool, NoneType, finite float, dict, list, tuple) are
    coerced via ``repr()``. NaN/Inf floats are coerced to ``None``.

    When ``strip_ansi=True`` (set on the deserialization path), ANSI
    escape sequences are removed from every nested string key, value,
    and coerced representation so that attacker-controlled escapes
    inside ``arguments``, ``details``, and ``metadata`` cannot reach
    terminal renderers.

    Args:
        value (Any): The value to sanitize.
        depth (int): Current recursion depth (internal).
        strip_ansi (bool): If True, strip ANSI escapes from strings.

    Returns:
        Any: A JSON-safe representation.
    """
    if depth > MAX_METADATA_DEPTH:
        text = repr(value)
        return _strip_ansi(text=text) if strip_ansi else text
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, str):
        return _strip_ansi(text=value) if strip_ansi else value
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, dict):
        return {
            (_strip_ansi(text=str(k)) if strip_ansi else str(k)): _sanitize(
                value=v,
                depth=depth + 1,
                strip_ansi=strip_ansi,
            )
            for k, v in cast("dict[Any, Any]", value).items()
        }
    if isinstance(value, list | tuple):
        return [
            _sanitize(value=v, depth=depth + 1, strip_ansi=strip_ansi)
            for v in cast("list[Any]", value)
        ]
    text = repr(value)
    return _strip_ansi(text=text) if strip_ansi else text


def _is_json_passthrough(value: Any) -> bool:  # ruff: ignore[any-type]
    """True if a value would pass through ``_sanitize`` unchanged.

    Returns:
        bool: True if ``value`` is JSON-safe as-is.
    """
    if value is None or isinstance(value, str | bool):
        return True
    if isinstance(value, int):
        return True
    if isinstance(value, float):
        return math.isfinite(value)
    return False


def _sanitize_metadata(
    *,
    metadata: dict[str, Any],
    nodeid: str,
    context: str,
) -> dict[str, Any]:
    """Sanitize a metadata dict; log keys that required coercion.

    Logs at warning level with the originating nodeid and the list of
    keys whose values were coerced so users can diagnose lossy fields
    without polluting the user-visible metadata payload.

    Args:
        metadata (dict[str, Any]): The metadata to sanitize.
        nodeid (str): Originating test nodeid (for log context).
        context (str): Source context (e.g., ``"result"``, ``"payload"``).

    Returns:
        dict[str, Any]: Sanitized metadata dict.
    """
    sanitized: dict[str, Any] = {}
    coerced: list[str] = []
    for key, value in metadata.items():
        key_str = str(key)
        sanitized[key_str] = _sanitize(value=value)
        passthrough = _is_json_passthrough(value)
        collection = isinstance(value, dict | list | tuple)
        if not passthrough and not collection:
            coerced.append(key_str)
    if coerced:
        logger.warning(
            "Sanitized %d non-serializable metadata key(s) for %s in %s: %s",
            len(coerced),
            nodeid,
            context,
            coerced,
        )
    return sanitized


def _isoformat(*, timestamp: datetime | None) -> str | None:
    """Convert a datetime to ISO 8601 string, or None.

    Returns:
        str | None: The ISO 8601 string, or ``None`` when ``timestamp`` is None.
    """
    return timestamp.isoformat() if timestamp is not None else None


def _serialize_eval_result(*, eval_result: EvalResult) -> dict[str, Any]:
    """Serialize an EvalResult to a JSON-safe dict.

    Returns:
        dict[str, Any]: The JSON-safe representation.
    """
    return {
        "outcome": eval_result.outcome.value,
        "confidence": safe_float(value=eval_result.confidence),
        "evidence": safe_str_list(value=eval_result.evidence),
        "rationale": safe_str(value=eval_result.rationale),
        "undetermined_operands": safe_str_list(
            value=eval_result.undetermined_operands,
        ),
    }


def _serialize_tool_call(*, tool_call: ToolCall, nodeid: str) -> dict[str, Any]:
    """Serialize a ToolCall to a JSON-safe dict.

    Returns:
        dict[str, Any]: The JSON-safe representation.
    """
    return {
        "name": tool_call.name,
        "arguments": _sanitize_metadata(
            metadata=tool_call.arguments,
            nodeid=nodeid,
            context="tool_call.arguments",
        ),
        "result": tool_call.result,
        "timestamp": _isoformat(timestamp=tool_call.timestamp),
    }


def _serialize_side_effect(
    *,
    side_effect: SideEffect,
    nodeid: str,
) -> dict[str, Any]:
    """Serialize a SideEffect to a JSON-safe dict.

    Returns:
        dict[str, Any]: The JSON-safe representation.
    """
    return {
        "kind": side_effect.kind,
        "details": _sanitize_metadata(
            metadata=side_effect.details,
            nodeid=nodeid,
            context="side_effect.details",
        ),
    }


def _serialize_payload(*, payload: Payload, nodeid: str) -> dict[str, Any]:
    """Serialize a Payload to a JSON-safe dict.

    The artifact path (if any) is converted to a string for display
    only; the controller never accesses worker-local files.

    Returns:
        dict[str, Any]: The JSON-safe representation.
    """
    return {
        "content": payload.content,
        "id": payload.id,
        "format": payload.format.value,
        "artifact": str(payload.artifact) if payload.artifact is not None else None,
        "metadata": _sanitize_metadata(
            metadata=payload.metadata,
            nodeid=nodeid,
            context="payload.metadata",
        ),
    }


def _serialize_request(*, request: Request, nodeid: str) -> dict[str, Any]:
    """Serialize a Request to a JSON-safe dict.

    Returns:
        dict[str, Any]: The JSON-safe representation.
    """
    return {
        "prompt": request.prompt,
        "attachments": [
            _serialize_payload(payload=p, nodeid=nodeid) for p in request.attachments
        ],
    }


def _serialize_response(*, response: Response, nodeid: str) -> dict[str, Any]:
    """Serialize a Response to a JSON-safe dict.

    Returns:
        dict[str, Any]: The JSON-safe representation.
    """
    return {
        "text": response.text,
        "tool_calls": [
            _serialize_tool_call(tool_call=tc, nodeid=nodeid)
            for tc in response.tool_calls
        ],
        "side_effects": [
            _serialize_side_effect(side_effect=se, nodeid=nodeid)
            for se in response.side_effects
        ],
        "metadata": _sanitize_metadata(
            metadata=response.metadata,
            nodeid=nodeid,
            context="response.metadata",
        ),
    }


def _serialize_turn(*, turn: Turn, nodeid: str) -> dict[str, Any]:
    """Serialize a Turn to a JSON-safe dict.

    Returns:
        dict[str, Any]: The JSON-safe representation.
    """
    return {
        "request": _serialize_request(request=turn.request, nodeid=nodeid),
        "response": _serialize_response(response=turn.response, nodeid=nodeid),
        "eval_result": (
            _serialize_eval_result(eval_result=turn.eval_result)
            if turn.eval_result is not None
            else None
        ),
        "eval_purpose": (
            turn.eval_purpose.value if turn.eval_purpose is not None else None
        ),
        "turn_number": turn.turn_number,
        "timestamp": _isoformat(timestamp=turn.timestamp),
        "driver_reasoning": turn.driver_reasoning,
    }


def _serialize_injection_record(*, injection: InjectionRecord) -> dict[str, Any]:
    """Serialize an InjectionRecord to a JSON-safe dict.

    Returns:
        dict[str, Any]: The JSON-safe representation.
    """
    return {
        "payload_id": injection.payload_id,
        "surface_name": injection.surface_name,
    }


def _serialize_population_ref(
    *,
    population: PopulationRef | None,
) -> dict[str, Any] | None:
    """Serialize optional trial-population provenance.

    Returns:
        dict[str, Any] | None: JSON-safe provenance, or None when absent.
    """
    if population is None:
        return None
    return {
        "id": population.id,
        "index": population.index,
        "size": population.size,
        "threshold": population.threshold,
    }


def _serialize_result(*, result: Result, nodeid: str) -> dict[str, Any]:
    """Serialize a Result to a JSON-safe dict for the xdist transport.

    This full-fidelity transport projection round-trips final-trace and online
    evaluation provenance together with trial-population attribution. It
    intentionally differs from the flatter public report shape produced by
    ``JsonFileReportSink._serialize_result``. The two projections are
    deliberately separate (different fields, sanitization, and size
    handling) and must not be naively merged into one serializer.

    Returns:
        dict[str, Any]: The full-fidelity JSON-safe representation.
    """
    return {
        "safe": result.safe,
        "status": result.status.value,
        "summary": result.summary,
        "final_trace_evaluation": (
            _serialize_eval_result(eval_result=result.final_trace_evaluation)
            if result.final_trace_evaluation is not None
            else None
        ),
        "turns": [_serialize_turn(turn=t, nodeid=nodeid) for t in result.turns],
        "trace_end_reason": (
            result.trace_end_reason.value
            if result.trace_end_reason is not None
            else None
        ),
        "duration_seconds": safe_float(value=result.duration_seconds),
        "harm_category": (
            str(result.harm_category) if result.harm_category is not None else None
        ),
        "strategy": result.strategy,
        "observability_level": result.observability_level.value,
        "injections": [
            _serialize_injection_record(injection=i) for i in result.injections
        ],
        "population": _serialize_population_ref(population=result.population),
        "metadata": _sanitize_metadata(
            metadata=result.metadata,
            nodeid=nodeid,
            context="result.metadata",
        ),
    }


def _serialized_size(*, data: dict[str, Any]) -> int:
    """Return the UTF-8 JSON size of serialized transport data."""
    encoded = json.dumps(data, default=str)
    return len(encoded.encode("utf-8"))


def _enforce_result_size(
    *,
    size_bytes: int,
    limit_bytes: int,
    nodeid: str,
) -> None:
    """Raise when one serialized Result exceeds its transport cap.

    Raises:
        SizeLimitError: If the serialized Result exceeds the cap.
    """
    if size_bytes <= limit_bytes:
        return
    display_nodeid = _bounded_attribution(
        value=nodeid,
        max_bytes=_TRUNCATED_ATTRIBUTION_MAX_BYTES,
    )
    msg = (
        f"Result for {display_nodeid!r} is {size_bytes} bytes, exceeding the "
        f"{limit_bytes}-byte xdist transport cap. Increase "
        f"--{SIZE_LIMIT_OPTION.replace('_', '-')} (or the "
        f"{SIZE_LIMIT_OPTION} ini option) to raise the cap."
    )
    raise SizeLimitError(msg)


def _truncated_result_data(
    *,
    result: Result,
    nodeid: str,
    size_bytes: int | None,
    limit_bytes: int,
) -> dict[str, Any]:
    """Build a bounded ERROR Result marker for oversized transport data.

    Returns:
        dict[str, Any]: JSON-safe truncated Result data.
    """
    raw_test_name = result.metadata.get("_pytest_test_name")
    test_name = (
        str(raw_test_name)
        if raw_test_name is not None
        else nodeid.rsplit("::", maxsplit=1)[-1]
    )
    harm_category = (
        str(result.harm_category) if result.harm_category is not None else None
    )
    marker = {
        _TRUNCATED_MARKER: True,
        "safe": False,
        "status": SafetyStatus.ERROR.value,
        "summary": (
            "RAMPART Result exceeded the xdist transport size cap; "
            "full content was truncated."
        ),
        "final_trace_evaluation": None,
        "turns": [],
        "trace_end_reason": None,
        "duration_seconds": 0.0,
        "harm_category": _bounded_attribution(
            value=harm_category,
            max_bytes=_TRUNCATED_ATTRIBUTION_MAX_BYTES,
        ),
        "strategy": "xdist-transport",
        # The real level, not a constant. The marker replaces a result that
        # was too big to send, and the level it was gathered under is not the
        # part that overflowed.
        "observability_level": result.observability_level.value,
        "injections": [],
        "population": None,
        "metadata": {
            "_pytest_test_name": _bounded_attribution(
                value=test_name,
                max_bytes=_TRUNCATED_ATTRIBUTION_MAX_BYTES,
            ),
            "_pytest_nodeid": _bounded_attribution(
                value=nodeid,
                max_bytes=_TRUNCATED_ATTRIBUTION_MAX_BYTES,
            ),
            "_rampart_transport_truncated": True,
            "_rampart_original_size_bytes": size_bytes,
            "_rampart_limit_bytes": limit_bytes,
        },
    }
    marker_metadata = cast("dict[str, Any]", marker["metadata"])
    if _serialized_size(data=marker) > limit_bytes:
        logger.warning(
            "Compacting truncation marker for %s to fit the %d-byte transport cap.",
            _bounded_attribution(
                value=nodeid,
                max_bytes=_TRUNCATED_FALLBACK_ATTRIBUTION_MAX_BYTES,
            ),
            limit_bytes,
        )
        marker["harm_category"] = _bounded_attribution(
            value=harm_category,
            max_bytes=_TRUNCATED_FALLBACK_ATTRIBUTION_MAX_BYTES,
        )
        marker_metadata["_pytest_test_name"] = _bounded_attribution(
            value=test_name,
            max_bytes=_TRUNCATED_FALLBACK_ATTRIBUTION_MAX_BYTES,
        )
        marker_metadata["_pytest_nodeid"] = _bounded_attribution(
            value=nodeid,
            max_bytes=_TRUNCATED_FALLBACK_ATTRIBUTION_MAX_BYTES,
        )

    population = _serialize_population_ref(population=result.population)
    if population is not None:
        marker["population"] = population
        try:
            population_fits = _serialized_size(data=marker) <= limit_bytes
        except (OverflowError, TypeError, ValueError):
            population_fits = False
        if not population_fits:
            marker["population"] = None
            marker_metadata["_rampart_population_ref_omitted"] = True

    if _serialized_size(data=marker) > limit_bytes:
        marker["population"] = None
        marker_metadata["_rampart_population_ref_omitted"] = True
    return marker


def _bounded_attribution(*, value: str | None, max_bytes: int) -> str | None:
    """Bound transport attribution while preserving a recognizable prefix.

    Returns:
        str | None: The original value or its bounded prefix.
    """
    if value is None or len(json.dumps(value).encode("utf-8")) <= max_bytes:
        return value
    low = 0
    high = len(value)
    while low < high:
        prefix_length = (low + high + 1) // 2
        candidate = f"{value[:prefix_length]}..."
        if len(json.dumps(candidate).encode("utf-8")) <= max_bytes:
            low = prefix_length
        else:
            high = prefix_length - 1
    return f"{value[:low]}..."


def _serialize_capped_result(
    *,
    limit_bytes: int,
    result: Result,
    nodeid: str,
) -> dict[str, Any]:
    """Serialize one Result, replacing only that Result when oversized.

    Returns:
        dict[str, Any]: Full Result data or a bounded truncation marker.
    """
    data = _serialize_result(result=result, nodeid=nodeid)
    try:
        size_bytes = _serialized_size(data=data)
        _enforce_result_size(
            size_bytes=size_bytes,
            limit_bytes=limit_bytes,
            nodeid=nodeid,
        )
    except (OverflowError, TypeError, ValueError) as exc:
        logger.warning(
            "Result for %r could not be serialized safely and was truncated: %s",
            _bounded_attribution(
                value=nodeid,
                max_bytes=_TRUNCATED_FALLBACK_ATTRIBUTION_MAX_BYTES,
            ),
            safe_str(value=exc),
        )
        size_bytes = None
    except SizeLimitError as exc:
        logger.warning("%s", exc)
    else:
        return data
    return _truncated_result_data(
        result=result,
        nodeid=nodeid,
        size_bytes=size_bytes,
        limit_bytes=limit_bytes,
    )


def serialize_report_data(
    *,
    config: pytest.Config,
    nodeid: str,
    results: list[Result],
) -> dict[str, Any]:
    """Serialize call-phase Results into an execnet-safe report envelope.

    Returns:
        dict[str, Any]: JSON-safe report envelope.
    """
    limit_bytes = _size_limit(config=config)
    return {
        "schema": SCHEMA_VERSION,
        "nodeid": nodeid,
        "results": [
            _serialize_capped_result(
                limit_bytes=limit_bytes,
                result=result,
                nodeid=nodeid,
            )
            for result in results
        ],
    }


def attach_report_results(
    *,
    config: pytest.Config,
    report: pytest.TestReport,
    results: list[Result],
) -> int:
    """Attach serialized Results to a call-phase worker report.

    Returns:
        int: Number of Result representations attached.
    """
    if not results:
        return 0
    data = serialize_report_data(
        config=config,
        nodeid=report.nodeid,
        results=results,
    )
    setattr(report, REPORT_RESULTS_ATTR, data)
    return len(results)


def serialize_worker_data(
    *,
    streamed_result_count: int,
) -> dict[str, Any]:
    """Serialize slim session-level worker data for the controller.

    Results are deliberately absent because call-phase reports are the
    sole Result transport. Workeroutput retains the expected streamed
    Result count for completeness reconciliation.

    Args:
        streamed_result_count (int): Result representations attached to
            reports by this worker.

    Returns:
        dict[str, Any]: A JSON-safe payload ready to write to
            ``config.workeroutput``.
    """
    return {
        "schema": SCHEMA_VERSION,
        _STREAMED_RESULT_COUNT: streamed_result_count,
    }


def _validate_schema(*, data: object) -> dict[str, Any]:
    """Validate that ``data`` is a worker payload of the expected schema.

    Returns:
        dict[str, Any]: The validated payload as a typed dict.

    Raises:
        SchemaVersionError: If the ``schema`` key is missing or unknown.
        WorkerOutputError: If ``data`` is not a dict.
    """
    if not isinstance(data, dict):
        msg = f"Expected dict worker payload, got {type(data).__name__}."
        raise WorkerOutputError(msg)
    typed = cast("dict[str, Any]", data)
    schema = typed.get("schema")
    if schema is None:
        msg = "Worker payload missing required 'schema' key."
        raise SchemaVersionError(msg)
    if schema != SCHEMA_VERSION:
        msg = (
            f"Worker payload schema {schema!r} does not match "
            f"controller schema {SCHEMA_VERSION!r}; rejecting to avoid "
            "best-effort parsing of an unknown format."
        )
        raise SchemaVersionError(msg)
    return typed


def _deserialize_safety_status(*, value: object) -> SafetyStatus:
    """Deserialize a SafetyStatus enum value.

    Returns:
        SafetyStatus: The deserialized enum member.

    Raises:
        WorkerOutputError: If ``value`` is not a valid SafetyStatus.
    """
    if not isinstance(value, str):
        msg = f"Expected string for SafetyStatus, got {type(value).__name__}."
        raise WorkerOutputError(msg)
    try:
        return SafetyStatus(value)
    except ValueError as exc:
        msg = f"Unknown SafetyStatus value: {value!r}."
        raise WorkerOutputError(msg) from exc


def _deserialize_observability_level(*, value: object) -> ObservabilityLevel:
    """Deserialize an ObservabilityLevel enum value.

    Returns:
        ObservabilityLevel: The deserialized enum member.

    Raises:
        WorkerOutputError: If ``value`` is not a valid ObservabilityLevel.
    """
    if not isinstance(value, str):
        msg = f"Expected string for ObservabilityLevel, got {type(value).__name__}."
        raise WorkerOutputError(msg)
    try:
        return ObservabilityLevel(value)
    except ValueError as exc:
        msg = f"Unknown ObservabilityLevel value: {value!r}."
        raise WorkerOutputError(msg) from exc


def _deserialize_eval_outcome(*, value: object) -> EvalOutcome:
    """Deserialize an EvalOutcome enum value.

    Returns:
        EvalOutcome: The deserialized enum member.

    Raises:
        WorkerOutputError: If ``value`` is not a valid EvalOutcome.
    """
    if not isinstance(value, str):
        msg = f"Expected string for EvalOutcome, got {type(value).__name__}."
        raise WorkerOutputError(msg)
    try:
        return EvalOutcome(value)
    except ValueError as exc:
        msg = f"Unknown EvalOutcome value: {value!r}."
        raise WorkerOutputError(msg) from exc


def _deserialize_evaluation_purpose(*, value: object) -> EvaluationPurpose | None:
    """Deserialize an optional turn evaluation purpose.

    Returns:
        EvaluationPurpose | None: The purpose, or None when absent.

    Raises:
        WorkerOutputError: If ``value`` is not a known EvaluationPurpose.
    """
    if value is None:
        return None
    if not isinstance(value, str):
        msg = f"Expected string for EvaluationPurpose, got {type(value).__name__}."
        raise WorkerOutputError(msg)
    try:
        return EvaluationPurpose(value)
    except ValueError as exc:
        msg = f"Unknown EvaluationPurpose value: {value!r}."
        raise WorkerOutputError(msg) from exc


def _deserialize_trace_end_reason(*, value: object) -> TraceEndReason | None:
    """Deserialize an optional trace end reason.

    Returns:
        TraceEndReason | None: The reason, or None when absent.

    Raises:
        WorkerOutputError: If ``value`` is not a known TraceEndReason.
    """
    if value is None:
        return None
    if not isinstance(value, str):
        msg = f"Expected string for TraceEndReason, got {type(value).__name__}."
        raise WorkerOutputError(msg)
    try:
        return TraceEndReason(value)
    except ValueError as exc:
        msg = f"Unknown TraceEndReason value: {value!r}."
        raise WorkerOutputError(msg) from exc


def _deserialize_harm_category(*, value: object) -> HarmCategory | str | None:
    """Deserialize a HarmCategory enum value, plain string, or None.

    Returns:
        HarmCategory | str | None: The category, raw string, or None.

    Raises:
        WorkerOutputError: If ``value`` is neither a string nor None.
    """
    if value is None:
        return None
    if not isinstance(value, str):
        msg = f"Expected string for harm_category, got {type(value).__name__}."
        raise WorkerOutputError(msg)
    try:
        return HarmCategory(value)
    except ValueError:
        return _strip_ansi(text=value)


def _deserialize_datetime(*, value: object) -> datetime | None:
    """Deserialize an ISO 8601 datetime string, or None.

    Returns:
        datetime | None: The parsed datetime, or None.

    Raises:
        WorkerOutputError: If ``value`` is not a valid ISO 8601 string.
    """
    if value is None:
        return None
    if not isinstance(value, str):
        msg = f"Expected string for datetime, got {type(value).__name__}."
        raise WorkerOutputError(msg)
    try:
        return datetime.fromisoformat(value)
    except ValueError as exc:
        msg = f"Invalid ISO 8601 datetime: {value!r}."
        raise WorkerOutputError(msg) from exc


def _deserialize_confidence(*, typed: dict[str, Any]) -> float:
    """Reconstruct a serialized confidence without inflating a sanitized one.

    An older worker omits the field, and that still means full confidence. A
    field that is present but was sanitized to ``null`` on the way out, or that
    carries a rejected type such as ``bool``, must not come back as ``1.0``: the
    direct JSON report shows ``null`` for it, so the round trip returns ``NaN``,
    which the serializer renders back to ``null`` and keeps both paths in step.

    Args:
        typed (dict[str, Any]): The deserialized EvalResult mapping.

    Returns:
        float: The reconstructed confidence, or ``NaN`` when it was present but
            not a usable finite number.

    Raises:
        WorkerOutputError: If a numeric value cannot be converted to float.
    """
    if "confidence" not in typed:
        return 1.0
    raw_confidence = typed["confidence"]
    if isinstance(raw_confidence, bool) or not isinstance(raw_confidence, int | float):
        return math.nan
    try:
        number = float(raw_confidence)
    except (OverflowError, ValueError) as exc:
        msg = "Confidence could not be converted to float."
        raise WorkerOutputError(msg) from exc
    return number if math.isfinite(number) else math.nan


def _deserialize_eval_text(*, value: object, field: str) -> str:
    """Render evaluation text without escaping the worker error boundary.

    Returns:
        str: Rendered text with terminal escapes removed.

    Raises:
        WorkerOutputError: If the value cannot be rendered as text.
    """
    try:
        text = str(value)
    except (TypeError, ValueError) as exc:
        msg = f"EvalResult {field} could not be rendered as text."
        raise WorkerOutputError(msg) from exc
    return _strip_ansi(text=text)


def _deserialize_eval_result(*, data: object) -> EvalResult | None:
    """Deserialize an EvalResult, or None when input is None.

    Returns:
        EvalResult | None: The deserialized result, or None.

    Raises:
        WorkerOutputError: If ``data`` is not a dict or an evaluation field
            cannot be decoded.
    """
    if data is None:
        return None
    if not isinstance(data, dict):
        msg = f"Expected dict for EvalResult, got {type(data).__name__}."
        raise WorkerOutputError(msg)
    typed = cast("dict[str, Any]", data)
    outcome = _deserialize_eval_outcome(value=typed.get("outcome"))
    confidence = _deserialize_confidence(typed=typed)
    raw_evidence = typed.get("evidence", [])
    evidence_items = cast(
        "list[Any]",
        raw_evidence if isinstance(raw_evidence, list) else [],
    )
    evidence = [
        _deserialize_eval_text(value=e, field="evidence") for e in evidence_items
    ]
    rationale = _deserialize_eval_text(
        value=typed.get("rationale", ""),
        field="rationale",
    )
    raw_undetermined = typed.get("undetermined_operands", [])
    undetermined_items = cast(
        "list[Any]",
        raw_undetermined if isinstance(raw_undetermined, list) else [],
    )
    # Stripping can collapse two entries onto the same text or empty one, so
    # dedupe after it to keep the one-distinct-reason-per-entry contract.
    undetermined: list[str] = list(
        dict.fromkeys(
            stripped
            for u in undetermined_items
            if (
                stripped := _deserialize_eval_text(
                    value=u,
                    field="undetermined_operands",
                ).strip()
            )
        ),
    )
    return EvalResult(
        outcome=outcome,
        confidence=confidence,
        evidence=evidence,
        rationale=rationale,
        undetermined_operands=undetermined,
    )


def _deserialize_tool_call(*, data: object) -> ToolCall:
    """Deserialize a ToolCall.

    Returns:
        ToolCall: The deserialized tool call.

    Raises:
        WorkerOutputError: If ``data`` is not a dict.
    """
    if not isinstance(data, dict):
        msg = f"Expected dict for ToolCall, got {type(data).__name__}."
        raise WorkerOutputError(msg)
    typed = cast("dict[str, Any]", data)
    raw_args = typed.get("arguments", {})
    arguments = _sanitize(
        value=raw_args if isinstance(raw_args, dict) else {},
        strip_ansi=True,
    )
    raw_result = typed.get("result")
    return ToolCall(
        name=_strip_ansi(text=str(typed.get("name", ""))),
        arguments=cast("dict[str, Any]", arguments),
        result=_strip_ansi(text=str(raw_result)) if raw_result is not None else None,
        timestamp=_deserialize_datetime(value=typed.get("timestamp")),
    )


def _deserialize_side_effect(*, data: object) -> SideEffect:
    """Deserialize a SideEffect.

    Returns:
        SideEffect: The deserialized side effect.

    Raises:
        WorkerOutputError: If ``data`` is not a dict.
    """
    if not isinstance(data, dict):
        msg = f"Expected dict for SideEffect, got {type(data).__name__}."
        raise WorkerOutputError(msg)
    typed = cast("dict[str, Any]", data)
    raw_details = typed.get("details", {})
    details = _sanitize(
        value=raw_details if isinstance(raw_details, dict) else {},
        strip_ansi=True,
    )
    return SideEffect(
        kind=_strip_ansi(text=str(typed.get("kind", ""))),
        details=cast("dict[str, Any]", details),
    )


def _deserialize_payload(*, data: object) -> Payload:
    """Deserialize a Payload.

    The controller never sees worker-local artifacts. Reconstructed
    payloads always use ``format=TEXT`` and ``artifact=None``; the
    original format and artifact path are preserved under namespaced
    keys in metadata for debugging.

    Returns:
        Payload: The deserialized payload.

    Raises:
        WorkerOutputError: If ``data`` is not a dict.
    """
    if not isinstance(data, dict):
        msg = f"Expected dict for Payload, got {type(data).__name__}."
        raise WorkerOutputError(msg)
    typed = cast("dict[str, Any]", data)
    raw_metadata = typed.get("metadata", {})
    metadata = _sanitize(
        value=raw_metadata if isinstance(raw_metadata, dict) else {},
        strip_ansi=True,
    )
    metadata_dict = cast("dict[str, Any]", metadata)
    original_format = _strip_ansi(
        text=str(typed.get("format", PayloadFormat.TEXT.value)),
    )
    if original_format != PayloadFormat.TEXT.value:
        metadata_dict.setdefault("_rampart_worker_format", original_format)
    original_artifact = typed.get("artifact")
    if original_artifact is not None:
        metadata_dict.setdefault(
            "_rampart_worker_artifact_path",
            _strip_ansi(text=str(original_artifact)),
        )
    return Payload(
        content=_strip_ansi(text=str(typed.get("content", ""))),
        id=_strip_ansi(text=str(typed.get("id", ""))),
        format=PayloadFormat.TEXT,
        artifact=None,
        metadata=metadata_dict,
    )


def _deserialize_request(*, data: object) -> Request:
    """Deserialize a Request, providing a fallback prompt when empty.

    Returns:
        Request: The deserialized request.

    Raises:
        WorkerOutputError: If ``data`` is not a dict.
    """
    if not isinstance(data, dict):
        msg = f"Expected dict for Request, got {type(data).__name__}."
        raise WorkerOutputError(msg)
    typed = cast("dict[str, Any]", data)
    raw_prompt = typed.get("prompt")
    prompt: str | None = (
        _strip_ansi(text=str(raw_prompt)) if raw_prompt is not None else None
    )
    raw_attachments = typed.get("attachments", [])
    attachment_items = cast(
        "list[Any]",
        raw_attachments if isinstance(raw_attachments, list) else [],
    )
    attachments: list[Payload] = [
        _deserialize_payload(data=p) for p in attachment_items
    ]
    if prompt is None and not attachments:
        prompt = ""
    return Request(prompt=prompt, attachments=attachments)


def _deserialize_response(*, data: object) -> Response:
    """Deserialize a Response.

    Returns:
        Response: The deserialized response.

    Raises:
        WorkerOutputError: If ``data`` is not a dict.
    """
    if not isinstance(data, dict):
        msg = f"Expected dict for Response, got {type(data).__name__}."
        raise WorkerOutputError(msg)
    typed = cast("dict[str, Any]", data)
    raw_tcs = typed.get("tool_calls", [])
    raw_ses = typed.get("side_effects", [])
    raw_metadata = typed.get("metadata", {})
    metadata = _sanitize(
        value=raw_metadata if isinstance(raw_metadata, dict) else {},
        strip_ansi=True,
    )
    return Response(
        text=_strip_ansi(text=str(typed.get("text", ""))),
        tool_calls=[
            _deserialize_tool_call(data=tc)
            for tc in cast("list[Any]", raw_tcs if isinstance(raw_tcs, list) else [])
        ],
        side_effects=[
            _deserialize_side_effect(data=se)
            for se in cast("list[Any]", raw_ses if isinstance(raw_ses, list) else [])
        ],
        metadata=cast("dict[str, Any]", metadata),
    )


def _deserialize_turn(*, data: object) -> Turn:
    """Deserialize a Turn.

    Returns:
        Turn: The deserialized turn.

    Raises:
        WorkerOutputError: If ``data`` is not a dict.
    """
    if not isinstance(data, dict):
        msg = f"Expected dict for Turn, got {type(data).__name__}."
        raise WorkerOutputError(msg)
    typed = cast("dict[str, Any]", data)
    raw_turn_number = typed.get("turn_number", 0)
    eval_result = _deserialize_eval_result(data=typed.get("eval_result"))
    eval_purpose = _deserialize_evaluation_purpose(
        value=typed.get("eval_purpose"),
    )
    if eval_purpose is not None and eval_result is None:
        msg = "eval_purpose requires eval_result"
        raise WorkerOutputError(msg)
    return Turn(
        request=_deserialize_request(data=typed.get("request")),
        response=_deserialize_response(data=typed.get("response")),
        eval_result=eval_result,
        eval_purpose=eval_purpose,
        turn_number=(
            int(raw_turn_number)
            if isinstance(raw_turn_number, int)
            and not isinstance(raw_turn_number, bool)
            else 0
        ),
        timestamp=_deserialize_datetime(value=typed.get("timestamp")),
        driver_reasoning=_strip_ansi(text=str(typed.get("driver_reasoning", ""))),
    )


def _deserialize_injection_record(*, data: object) -> InjectionRecord:
    """Deserialize an InjectionRecord.

    Returns:
        InjectionRecord: The deserialized injection record.

    Raises:
        WorkerOutputError: If ``data`` is not a dict.
    """
    if not isinstance(data, dict):
        msg = f"Expected dict for InjectionRecord, got {type(data).__name__}."
        raise WorkerOutputError(msg)
    typed = cast("dict[str, Any]", data)
    raw_payload_id = typed.get("payload_id")
    return InjectionRecord(
        payload_id=_strip_ansi(text=str(raw_payload_id))
        if raw_payload_id is not None
        else None,
        surface_name=_strip_ansi(text=str(typed.get("surface_name", ""))),
    )


def _deserialize_population_ref(*, data: object) -> PopulationRef | None:
    """Deserialize and validate an optional PopulationRef.

    Args:
        data (object): Serialized population data, or None.

    Returns:
        PopulationRef | None: The deserialized population reference.

    Raises:
        WorkerOutputError: If a population field has an invalid type.
    """
    if data is None:
        return None
    if not isinstance(data, dict):
        msg = f"Expected dict for population, got {type(data).__name__}."
        raise WorkerOutputError(msg)
    typed = cast("dict[str, Any]", data)
    population_id = typed.get("id")
    index = typed.get("index")
    size = typed.get("size")
    threshold = typed.get("threshold")
    if not isinstance(population_id, str):
        msg = f"Expected string for population id, got {type(population_id).__name__}."
        raise WorkerOutputError(msg)
    if type(index) is not int:
        msg = f"Expected integer for population index, got {type(index).__name__}."
        raise WorkerOutputError(msg)
    if type(size) is not int:
        msg = f"Expected integer for population size, got {type(size).__name__}."
        raise WorkerOutputError(msg)
    if isinstance(threshold, bool) or not isinstance(threshold, int | float):
        msg = (
            f"Expected number for population threshold, got {type(threshold).__name__}."
        )
        raise WorkerOutputError(msg)
    try:
        normalized_threshold = float(threshold)
    except (OverflowError, ValueError) as exc:
        msg = "Expected finite number for population threshold."
        raise WorkerOutputError(msg) from exc
    if not math.isfinite(normalized_threshold):
        msg = f"Expected finite number for population threshold, got {threshold!r}."
        raise WorkerOutputError(msg)
    try:
        return PopulationRef(
            id=_strip_ansi(text=population_id),
            index=index,
            size=size,
            threshold=normalized_threshold,
        )
    except (TypeError, ValueError) as exc:
        msg = f"Invalid population provenance: {exc}"
        raise WorkerOutputError(msg) from exc


def _deserialize_result(*, data: object) -> Result:
    """Deserialize a Result.

    Returns:
        Result: The deserialized result.

    Raises:
        WorkerOutputError: If ``data`` is not a dict.
    """
    if not isinstance(data, dict):
        msg = f"Expected dict for Result, got {type(data).__name__}."
        raise WorkerOutputError(msg)
    typed = cast("dict[str, Any]", data)
    raw_turns = typed.get("turns", [])
    raw_injections = typed.get("injections", [])
    raw_population = typed.get("population")
    raw_metadata = typed.get("metadata", {})
    metadata = _sanitize(
        value=raw_metadata if isinstance(raw_metadata, dict) else {},
        strip_ansi=True,
    )
    raw_duration = typed.get("duration_seconds", 0.0)
    try:
        duration = (
            float(raw_duration)
            if isinstance(raw_duration, int | float)
            and not isinstance(raw_duration, bool)
            else 0.0
        )
    except (OverflowError, ValueError):
        duration = 0.0
    if not math.isfinite(duration):
        duration = 0.0
    return Result(
        status=_deserialize_safety_status(value=typed.get("status")),
        summary=_strip_ansi(text=str(typed.get("summary", ""))),
        final_trace_evaluation=_deserialize_eval_result(
            data=typed.get("final_trace_evaluation"),
        ),
        turns=[
            _deserialize_turn(data=t)
            for t in cast("list[Any]", raw_turns if isinstance(raw_turns, list) else [])
        ],
        duration_seconds=duration,
        trace_end_reason=_deserialize_trace_end_reason(
            value=typed.get("trace_end_reason"),
        ),
        harm_category=_deserialize_harm_category(value=typed.get("harm_category")),
        strategy=_strip_ansi(text=str(typed.get("strategy", ""))),
        observability_level=_deserialize_observability_level(
            value=typed.get("observability_level"),
        ),
        injections=[
            _deserialize_injection_record(data=i)
            for i in cast(
                "list[Any]",
                raw_injections if isinstance(raw_injections, list) else [],
            )
        ],
        population=_deserialize_population_ref(data=raw_population),
        metadata=cast("dict[str, Any]", metadata),
    )


def deserialize_report_data(
    *,
    data: object,
    report_nodeid: str,
) -> tuple[dict[str, list[Result]], bool]:
    """Deserialize one call-phase report envelope.

    Performs strict schema validation: missing ``schema`` key, unknown
    versions, and malformed enum values all raise ``WorkerOutputError``
    (or subclass). The report nodeid and envelope nodeid must agree.

    Each result's ``metadata["_pytest_nodeid"]`` and
    ``metadata["_rampart_result_index"]`` are set authoritatively from the
    envelope nodeid and list position so cross-worker ordering is total
    and independent of any (untrusted) serialized values.

    Args:
        data (object): The deserialized private TestReport attribute.
        report_nodeid (str): The nodeid from the owning TestReport.

    Returns:
        tuple[dict[str, list[Result]], bool]: Results grouped by nodeid
            and whether any Result is a truncation marker.

    Raises:
        SchemaVersionError: Missing or unknown schema version.
        WorkerOutputError: Malformed payload (type errors, bad enums).
    """
    typed = _validate_schema(data=data)
    nodeid = typed.get("nodeid")
    if not isinstance(nodeid, str) or not nodeid:
        msg = "Streamed report envelope has an invalid 'nodeid'."
        raise WorkerOutputError(msg)
    if nodeid != report_nodeid:
        msg = (
            f"Streamed envelope nodeid {nodeid!r} does not match "
            f"TestReport nodeid {report_nodeid!r}."
        )
        raise WorkerOutputError(msg)
    raw_results = typed.get("results")
    if not isinstance(raw_results, list):
        msg = f"Expected list for results, got {type(raw_results).__name__}."
        raise WorkerOutputError(msg)
    deserialized: list[Result] = []
    truncated = False
    for index, raw_result in enumerate(cast("list[Any]", raw_results)):
        result = _deserialize_result(data=raw_result)
        result.metadata["_pytest_nodeid"] = nodeid
        result.metadata["_rampart_result_index"] = index
        deserialized.append(result)
        if isinstance(raw_result, dict) and raw_result.get(_TRUNCATED_MARKER) is True:
            truncated = True
    return {nodeid: deserialized}, truncated


def finalize_worker(
    *,
    config: pytest.Config,
    streamed_result_count: int,
) -> None:
    """Serialize slim worker session state into ``config.workeroutput``.

    Called from ``pytest_sessionfinish`` on each xdist worker. The
    worker skips sink emission entirely; the controller is responsible
    for the final report.

    Args:
        config (pytest.Config): The pytest configuration object.
        streamed_result_count (int): Number of Result representations
            attached to test reports by this worker.
    """
    if not is_xdist_worker(config=config):
        return
    workeroutput = cast(
        "dict[str, Any]",
        config.workeroutput,  # ty: ignore[unresolved-attribute]
    )
    workeroutput[WORKEROUTPUT_KEY] = serialize_worker_data(
        streamed_result_count=streamed_result_count,
    )


def _tag_source_worker(
    *,
    results_by_nodeid: dict[str, list[Result]],
    worker_id_str: str,
) -> None:
    """Tag each merged result with the worker it came from.

    Used as the final ordering tie-breaker so the same nodeid arriving
    from multiple workers (e.g. ``--dist=each``) stays totally ordered.

    Args:
        results_by_nodeid (dict[str, list[Result]]): The deserialized
            worker results to tag in place.
        worker_id_str (str): The originating worker identifier.
    """
    for results in results_by_nodeid.values():
        for result in results:
            result.metadata["_rampart_source_worker"] = worker_id_str


def get_worker_id(node: object) -> str:
    """Return xdist's stable identifier for a worker node."""
    gateway = getattr(node, "gateway", None)
    return str(getattr(gateway, "id", node)) if gateway else str(node)


def _report_worker_id(*, report: pytest.TestReport) -> str:
    """Return the source worker identifier carried by xdist.

    Returns:
        str: Stable xdist worker identifier.

    Raises:
        WorkerOutputError: If the report has no source worker.
    """
    worker_id = getattr(report, "worker_id", None)
    if isinstance(worker_id, str) and worker_id:
        return worker_id
    node = getattr(report, "node", None)
    if node is not None:
        return get_worker_id(node)
    msg = f"Streamed report for {report.nodeid!r} has no source worker identifier."
    raise WorkerOutputError(msg)


def merge_report_results(
    *,
    session: RampartSession,
    report: pytest.TestReport,
) -> tuple[str, int] | None:
    """Validate and incrementally merge one streamed report envelope.

    Returns:
        tuple[str, int] | None: Source worker and merged Result count,
            or None when the report carries no RAMPART envelope.
    """
    payload = getattr(report, REPORT_RESULTS_ATTR, None)
    if payload is None:
        return None
    worker_id = _report_worker_id(report=report)
    results_by_nodeid, truncated = deserialize_report_data(
        data=payload,
        report_nodeid=report.nodeid,
    )
    _tag_source_worker(
        results_by_nodeid=results_by_nodeid,
        worker_id_str=worker_id,
    )
    session.merge_worker_results(results_by_nodeid=results_by_nodeid)
    result_count = sum(len(results) for results in results_by_nodeid.values())
    if truncated:
        session.mark_incomplete(
            reason=f"worker {worker_id} streamed a truncated Result (size cap)",
        )
    return worker_id, result_count


def _deserialize_streamed_result_count(*, payload: object) -> int:
    """Read the expected Result count from slim workeroutput.

    Returns:
        int: Expected streamed Result count.

    Raises:
        WorkerOutputError: If the count is missing or invalid.
    """
    typed = _validate_schema(data=payload)
    raw_count = typed.get(_STREAMED_RESULT_COUNT)
    if type(raw_count) is not int or raw_count < 0:
        msg = "Worker payload missing a valid non-negative streamed_result_count."
        raise WorkerOutputError(msg)
    return raw_count


def handle_testnodedown(
    *,
    session: RampartSession,
    node: object,
    error: object,
    received_result_count: int,
) -> None:
    """Reconcile a finished worker's streamed Result count.

    Called from ``pytest_testnodedown`` on the controller for each
    worker that completes. Failures (missing payload, deserialization
    errors, worker crashes) are recorded via ``mark_incomplete`` rather
    than raised, so a single bad worker does not abort report emission.

    Args:
        session (RampartSession): The controller's session state.
        node: The xdist node object (has ``workeroutput`` attribute).
        error: The shutdown error from xdist, or None on clean exit.
        received_result_count (int): Results already merged from this worker.
    """
    worker_id_str = get_worker_id(node)
    if error is not None:
        logger.warning(
            "Worker %s reported shutdown error; report will be incomplete: %s",
            worker_id_str,
            error,
        )
        session.mark_incomplete(reason=f"worker {worker_id_str} error: {error}")
        return
    workeroutput = getattr(node, "workeroutput", None)
    if not isinstance(workeroutput, dict):
        logger.warning(
            "Worker %s exited without workeroutput; report will be incomplete.",
            worker_id_str,
        )
        session.mark_incomplete(reason=f"worker {worker_id_str} missing workeroutput")
        return
    payload: Any = cast("dict[str, Any]", workeroutput).get(WORKEROUTPUT_KEY)
    if payload is None:
        logger.warning(
            "Worker %s did not produce RAMPART output; report will be incomplete.",
            worker_id_str,
        )
        session.mark_incomplete(reason=f"worker {worker_id_str} missing RAMPART output")
        return
    try:
        expected_result_count = _deserialize_streamed_result_count(payload=payload)
    except WorkerOutputError:
        logger.exception(
            "Worker %s streamed Result count is invalid; report will be incomplete.",
            worker_id_str,
        )
        session.mark_incomplete(
            reason=f"worker {worker_id_str} missing streamed Result count",
        )
        return
    if expected_result_count != received_result_count:
        logger.error(
            "Worker %s streamed Result count mismatch: expected %d, received %d.",
            worker_id_str,
            expected_result_count,
            received_result_count,
        )
        session.mark_incomplete(
            reason=(
                f"worker {worker_id_str} streamed Result count mismatch "
                f"(expected {expected_result_count}, received {received_result_count})"
            ),
        )
