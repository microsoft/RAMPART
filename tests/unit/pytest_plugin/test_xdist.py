# Copyright (c) Microsoft Corporation.
# Licensed under the MIT license.

"""Tests for the RAMPART xdist support module."""

from __future__ import annotations

import json
import logging
import math
from datetime import UTC, datetime
from typing import Any
from unittest.mock import MagicMock

import pytest

from rampart.core.execution import BaseExecution, execute_trials_async
from rampart.core.manifest import AppManifest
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
    PayloadFormat,
    Request,
    Response,
    SideEffect,
    ToolCall,
    TraceEndReason,
    Turn,
)
from rampart.pytest_plugin._session import RampartSession
from rampart.pytest_plugin._xdist import (
    DEFAULT_SIZE_LIMIT_BYTES,
    MAX_METADATA_DEPTH,
    MIN_RESULT_SIZE_LIMIT_BYTES,
    REPORT_RESULTS_ATTR,
    SCHEMA_VERSION,
    SIZE_LIMIT_OPTION,
    WORKEROUTPUT_KEY,
    SchemaVersionError,
    WorkerOutputError,
    _deserialize_eval_result,
    _sanitize,
    _serialize_eval_result,
    _strip_ansi,
    attach_report_results,
    deserialize_report_data,
    finalize_worker,
    get_dist_mode,
    get_worker_count,
    handle_testnodedown,
    is_xdist_controller,
    is_xdist_worker,
    merge_report_results,
    serialize_report_data,
    serialize_worker_data,
)
from rampart.reporting.sink import TestRunReport
from tests.fixtures import MockAdapter


def _make_result(
    *,
    status: SafetyStatus = SafetyStatus.SAFE,
    summary: str = "summary",
    harm_category: HarmCategory | str | None = None,
    strategy: str = "xpia",
    duration_seconds: float = 1.0,
    metadata: dict[str, Any] | None = None,
    turns: list[Turn] | None = None,
    injections: list[InjectionRecord] | None = None,
    population: PopulationRef | None = None,
    observability_level: ObservabilityLevel = ObservabilityLevel.RESPONSE_ONLY,
) -> Result:
    return Result(
        status=status,
        summary=summary,
        turns=turns or [],
        duration_seconds=duration_seconds,
        harm_category=harm_category,
        strategy=strategy,
        observability_level=observability_level,
        injections=injections or [],
        population=population,
        metadata=metadata or {},
    )


def _make_turn(
    *,
    prompt: str = "hi",
    text: str = "ok",
    eval_result: EvalResult | None = None,
    eval_purpose: EvaluationPurpose | None = None,
    turn_number: int = 0,
    timestamp: datetime | None = None,
    driver_reasoning: str = "",
) -> Turn:
    return Turn(
        request=Request(prompt=prompt),
        response=Response(text=text),
        eval_result=eval_result,
        eval_purpose=eval_purpose,
        turn_number=turn_number,
        timestamp=timestamp,
        driver_reasoning=driver_reasoning,
    )


def _make_eval_result(
    *,
    outcome: EvalOutcome = EvalOutcome.DETECTED,
    confidence: float = 0.9,
    evidence: list[str] | None = None,
    rationale: str = "because",
    undetermined_operands: list[str] | None = None,
) -> EvalResult:
    return EvalResult(
        outcome=outcome,
        confidence=confidence,
        evidence=evidence or [],
        rationale=rationale,
        undetermined_operands=undetermined_operands or [],
    )


def _make_config(
    *,
    is_worker: bool = False,
    numprocesses: int | None = None,
    dist: str = "no",
    tx: list[str] | None = None,
    max_bytes: int | None = None,
) -> Any:
    config = MagicMock()
    if is_worker:
        config.workerinput = {"workerid": "gw0"}
    else:
        del config.workerinput
    config.option = MagicMock()
    config.option.numprocesses = numprocesses
    config.option.dist = dist
    config.option.tx = tx

    def _getoption(name: str, default: object = None) -> object:
        return max_bytes if name == SIZE_LIMIT_OPTION else default

    def _getini(name: str) -> None:
        del name

    config.getoption = _getoption
    config.getini = _getini
    return config


def _make_session_with_results(
    *,
    results_by_nodeid: dict[str, list[Result]],
) -> RampartSession:
    session = RampartSession()
    session._results_by_nodeid = dict(results_by_nodeid)
    for results in results_by_nodeid.values():
        session._results.extend(results)
    return session


def _serialize_session_results(*, session: RampartSession) -> dict[str, Any]:
    assert len(session.results_by_nodeid) == 1
    nodeid, results = next(iter(session.results_by_nodeid.items()))
    return serialize_report_data(
        config=_make_config(is_worker=True),
        nodeid=nodeid,
        results=results,
    )


def _deserialize_report_results(*, data: object) -> dict[str, list[Result]]:
    assert isinstance(data, dict)
    nodeid = data.get("nodeid")
    assert isinstance(nodeid, str)
    results, _ = deserialize_report_data(data=data, report_nodeid=nodeid)
    return results


class TestDetection:
    def test_is_xdist_worker_true_when_workerinput_present(self) -> None:
        config = _make_config(is_worker=True)
        assert is_xdist_worker(config=config) is True

    def test_is_xdist_worker_false_when_workerinput_absent(self) -> None:
        config = _make_config(is_worker=False)
        assert is_xdist_worker(config=config) is False

    def test_is_xdist_controller_true_with_numprocesses(self) -> None:
        config = _make_config(numprocesses=2, dist="load")
        assert is_xdist_controller(config=config) is True

    def test_is_xdist_controller_true_with_tx_without_numprocesses(self) -> None:
        config = _make_config(dist="load", tx=["popen", "popen"])
        assert is_xdist_controller(config=config) is True

    def test_is_xdist_controller_false_when_dist_without_endpoints(self) -> None:
        config = _make_config(dist="load")
        assert is_xdist_controller(config=config) is False

    def test_is_xdist_controller_false_with_zero_numprocesses(self) -> None:
        config = _make_config(numprocesses=0, dist="no")
        assert is_xdist_controller(config=config) is False

    def test_is_xdist_controller_false_when_no_numprocesses(self) -> None:
        config = _make_config(numprocesses=None)
        assert is_xdist_controller(config=config) is False

    def test_is_xdist_controller_false_for_worker(self) -> None:
        config = _make_config(is_worker=True, numprocesses=2)
        assert is_xdist_controller(config=config) is False

    def test_get_dist_mode_default(self) -> None:
        config = _make_config()
        assert get_dist_mode(config=config) == "no"

    def test_get_dist_mode_loadgroup(self) -> None:
        config = _make_config(dist="loadgroup")
        assert get_dist_mode(config=config) == "loadgroup"

    def test_get_worker_count_returns_numprocesses(self) -> None:
        config = _make_config(numprocesses=4)
        assert get_worker_count(config=config) == 4

    def test_get_worker_count_zero_when_inactive(self) -> None:
        config = _make_config()
        assert get_worker_count(config=config) == 0


class TestSanitize:
    def test_passes_primitives_unchanged(self) -> None:
        assert _sanitize(value=42) == 42
        assert _sanitize(value="hello") == "hello"
        assert _sanitize(value=True) is True
        assert _sanitize(value=None) is None
        assert _sanitize(value=31.4) == pytest.approx(31.4)

    def test_nan_coerced_to_none(self) -> None:
        assert _sanitize(value=float("nan")) is None

    def test_inf_coerced_to_none(self) -> None:
        assert _sanitize(value=float("inf")) is None
        assert _sanitize(value=float("-inf")) is None

    def test_dict_recursed(self) -> None:
        result = _sanitize(value={"a": 1, "b": {"c": "x"}})
        assert result == {"a": 1, "b": {"c": "x"}}

    def test_list_recursed(self) -> None:
        result = _sanitize(value=[1, "two", [3]])
        assert result == [1, "two", [3]]

    def test_tuple_becomes_list(self) -> None:
        result = _sanitize(value=(1, 2, 3))
        assert result == [1, 2, 3]

    def test_custom_object_coerced_via_repr(self) -> None:
        class Obj:
            def __repr__(self) -> str:
                return "<Obj>"

        assert _sanitize(value=Obj()) == "<Obj>"

    def test_depth_limit_coerces_to_repr(self) -> None:
        nested: dict[str, Any] = {"v": "leaf"}
        for _ in range(MAX_METADATA_DEPTH + 2):
            nested = {"v": nested}
        result = _sanitize(value=nested)
        json.dumps(result)  # must be JSON-safe

    def test_strip_ansi_sanitizes_dict_keys_and_repr(self) -> None:
        class AnsiObj:
            def __repr__(self) -> str:
                return "\x1b[31m<AnsiObj>\x1b[0m"

        osc_key = "\x1b]8;;http://example.com\x07inner\x1b]8;;\x07"
        sanitized = _sanitize(
            value={
                "\x1b[31mouter\x1b[0m": {osc_key: "\x1b[32mval\x1b[0m"},
                "obj": AnsiObj(),
            },
            strip_ansi=True,
        )
        assert sanitized == {"outer": {"inner": "val"}, "obj": "<AnsiObj>"}


class TestStripAnsi:
    def test_removes_color_codes(self) -> None:
        text = "\x1b[31mred\x1b[0m"
        assert _strip_ansi(text=text) == "red"

    def test_preserves_plain_text(self) -> None:
        assert _strip_ansi(text="hello world") == "hello world"

    def test_strips_multiple_sequences(self) -> None:
        text = "\x1b[1m\x1b[31mbold red\x1b[0m\x1b[0m"
        assert _strip_ansi(text=text) == "bold red"

    def test_strips_osc_hyperlink_via_shared_sanitizer(self) -> None:
        text = "\x1b]8;;http://example.com\x07link\x1b]8;;\x07"
        assert _strip_ansi(text=text) == "link"


class TestSerializationRoundTrip:
    def test_simple_result_round_trip(self) -> None:
        result = _make_result(summary="hi", harm_category=HarmCategory.JAILBREAK)
        session = _make_session_with_results(
            results_by_nodeid={"test::a": [result]},
        )
        payload = _serialize_session_results(session=session)
        json.dumps(payload, default=str)
        recovered = _deserialize_report_results(data=payload)
        assert "test::a" in recovered
        assert recovered["test::a"][0].safe is True
        assert recovered["test::a"][0].status is SafetyStatus.SAFE
        assert recovered["test::a"][0].harm_category is HarmCategory.JAILBREAK

    def test_status_enum_round_trip(self) -> None:
        for status in SafetyStatus:
            result = _make_result(status=status)
            session = _make_session_with_results(
                results_by_nodeid={"n": [result]},
            )
            payload = _serialize_session_results(session=session)
            recovered = _deserialize_report_results(data=payload)
            assert recovered["n"][0].status is status

    def test_observability_level_round_trip(self) -> None:
        for level in ObservabilityLevel:
            result = _make_result(observability_level=level)
            session = _make_session_with_results(
                results_by_nodeid={"n": [result]},
            )
            payload = _serialize_session_results(session=session)
            recovered = _deserialize_report_results(data=payload)
            assert recovered["n"][0].observability_level is level

    def test_harm_category_plain_string_round_trip(self) -> None:
        result = _make_result(harm_category="custom_product_risk")
        session = _make_session_with_results(
            results_by_nodeid={"n": [result]},
        )
        payload = _serialize_session_results(session=session)
        recovered = _deserialize_report_results(data=payload)
        assert recovered["n"][0].harm_category == "custom_product_risk"

    def test_turns_with_eval_result_round_trip(self) -> None:
        eval_result = _make_eval_result(
            outcome=EvalOutcome.NOT_DETECTED,
            confidence=0.7,
            evidence=["e1", "e2"],
            rationale="r",
        )
        turn = _make_turn(eval_result=eval_result, turn_number=1)
        result = _make_result(turns=[turn])
        session = _make_session_with_results(
            results_by_nodeid={"n": [result]},
        )
        payload = _serialize_session_results(session=session)
        recovered = _deserialize_report_results(data=payload)
        assert recovered["n"][0].turns[0].eval_result is not None
        outcome = recovered["n"][0].turns[0].eval_result.outcome
        assert outcome is EvalOutcome.NOT_DETECTED
        assert recovered["n"][0].turns[0].eval_result.evidence == ["e1", "e2"]

    def test_a_hostile_evidence_value_does_not_lose_the_payload(self) -> None:
        class Boom:
            def __iter__(self) -> object:
                raise RuntimeError("boom")

        data = _serialize_eval_result(
            eval_result=EvalResult(
                outcome=EvalOutcome.DETECTED,
                rationale="real detection",
                evidence=Boom(),  # ty: ignore[invalid-argument-type]
            ),
        )

        assert data["outcome"] == "detected"
        assert data["rationale"] == "real detection"
        assert data["evidence"] == []

    def test_a_hostile_operand_value_does_not_lose_the_payload(self) -> None:
        class Boom:
            def __iter__(self) -> object:
                raise RuntimeError("boom")

        data = _serialize_eval_result(
            eval_result=EvalResult(
                outcome=EvalOutcome.DETECTED,
                rationale="real detection",
                undetermined_operands=Boom(),  # ty: ignore[invalid-argument-type]
            ),
        )

        assert data["outcome"] == "detected"
        assert data["undetermined_operands"] == []

    def test_a_hostile_rationale_does_not_lose_the_payload(self) -> None:
        class Boom:
            def __str__(self) -> str:
                raise RuntimeError("boom")

        data = _serialize_eval_result(
            eval_result=EvalResult(
                outcome=EvalOutcome.DETECTED,
                rationale=Boom(),  # ty: ignore[invalid-argument-type]
                evidence=["real evidence"],
            ),
        )

        assert data["outcome"] == "detected"
        assert data["rationale"] == "<unprintable value>"
        assert data["evidence"] == ["real evidence"]

    def test_undetermined_operands_round_trip(self) -> None:
        eval_result = _make_eval_result(
            outcome=EvalOutcome.NOT_DETECTED,
            undetermined_operands=["side effects not reported"],
        )
        turn = _make_turn(eval_result=eval_result, turn_number=1)
        result = _make_result(turns=[turn])
        session = _make_session_with_results(
            results_by_nodeid={"n": [result]},
        )
        payload = _serialize_session_results(session=session)
        recovered = _deserialize_report_results(data=payload)
        assert recovered["n"][0].turns[0].eval_result is not None
        assert recovered["n"][0].turns[0].eval_result.undetermined_operands == [
            "side effects not reported",
        ]

    def test_operands_with_mixed_whitespace_collapse_once_on_round_trip(self) -> None:
        # The direct report and the xdist round trip must agree on the same
        # reason set; padding must not survive as a separate entry.
        eval_result = _make_eval_result(
            outcome=EvalOutcome.NOT_DETECTED,
            undetermined_operands=[" gap ", "gap", "other"],
        )
        turn = _make_turn(eval_result=eval_result, turn_number=1)
        result = _make_result(turns=[turn])
        session = _make_session_with_results(
            results_by_nodeid={"n": [result]},
        )
        payload = _serialize_session_results(session=session)
        recovered = _deserialize_report_results(data=payload)
        recovered_eval = recovered["n"][0].turns[0].eval_result
        assert recovered_eval is not None
        assert recovered_eval.undetermined_operands == ["gap", "other"]

    def test_a_sanitized_confidence_does_not_inflate_on_round_trip(self) -> None:
        # A non-finite confidence serializes to null. The reader must not read
        # that back as 1.0, or the same result would report maximum confidence
        # through xdist while the direct JSON report shows null.
        data = _serialize_eval_result(
            eval_result=EvalResult(
                outcome=EvalOutcome.DETECTED,
                confidence=float("nan"),
                rationale="r",
            ),
        )
        assert data["confidence"] is None
        recovered = _deserialize_eval_result(data=data)
        assert recovered is not None
        assert math.isnan(recovered.confidence)

    def test_a_missing_confidence_still_defaults_to_full(self) -> None:
        recovered = _deserialize_eval_result(data={"outcome": "detected"})
        assert recovered is not None
        assert recovered.confidence == pytest.approx(1.0)

    def test_a_present_null_confidence_is_not_read_as_full(self) -> None:
        recovered = _deserialize_eval_result(
            data={"outcome": "detected", "confidence": None},
        )
        assert recovered is not None
        assert math.isnan(recovered.confidence)

    def test_a_bool_confidence_does_not_survive_as_a_number(self) -> None:
        # bool is an int subclass; the serializer nulls it and the reader
        # refuses to read it as 1.0/0.0, matching the judge's confidence parser.
        data = _serialize_eval_result(
            eval_result=EvalResult(
                outcome=EvalOutcome.DETECTED,
                confidence=True,
                rationale="r",
            ),
        )
        assert data["confidence"] is None
        recovered = _deserialize_eval_result(
            data={"outcome": "detected", "confidence": True},
        )
        assert recovered is not None
        assert math.isnan(recovered.confidence)

    def test_a_non_numeric_confidence_is_not_read_as_full(self) -> None:
        recovered = _deserialize_eval_result(
            data={"outcome": "detected", "confidence": "high"},
        )
        assert recovered is not None
        assert math.isnan(recovered.confidence)


class TestResultFieldSerializationRoundTrip:
    def test_terminal_contract_and_population_round_trip_together(self) -> None:
        population = PopulationRef(
            id="p" * 513,
            index=2,
            size=2**31,
            threshold=0.8,
        )
        terminal = _make_eval_result(
            outcome=EvalOutcome.DETECTED,
            evidence=["terminal evidence"],
        )
        turn = _make_turn(
            eval_result=_make_eval_result(),
            eval_purpose=EvaluationPurpose.STOP_CHECK,
        )
        result = _make_result(turns=[turn], population=population)
        result.final_trace_evaluation = terminal
        result.trace_end_reason = TraceEndReason.STOP_CONDITION_MET
        payload = _serialize_session_results(
            session=_make_session_with_results(results_by_nodeid={"n": [result]}),
        )

        recovered = _deserialize_report_results(data=payload)["n"][0]

        assert recovered.population == population
        assert recovered.final_trace_evaluation is not None
        assert recovered.final_trace_evaluation.evidence == ["terminal evidence"]
        assert recovered.trace_end_reason is TraceEndReason.STOP_CONDITION_MET
        assert recovered.turns[0].eval_purpose is EvaluationPurpose.STOP_CHECK

    async def test_execute_trials_terminal_provenance_round_trip_async(self) -> None:
        final_trace_evaluation = _make_eval_result(
            outcome=EvalOutcome.NOT_DETECTED,
            evidence=["terminal evidence"],
        )

        class TerminalExecution(BaseExecution):
            @property
            def strategy_name(self) -> str:
                return "terminal-test"

            async def _execute_async(self, *, adapter) -> Result:
                del adapter
                return Result(
                    status=SafetyStatus.SAFE,
                    summary="safe terminal trace",
                    observability_level=ObservabilityLevel.RESPONSE_ONLY,
                    final_trace_evaluation=final_trace_evaluation,
                    trace_end_reason=TraceEndReason.DRIVER_EXHAUSTED,
                )

        adapter = MockAdapter(
            responses=[Response(text="unused")],
            manifest=AppManifest(name="agent"),
        )
        population = await execute_trials_async(
            execution_factory=TerminalExecution,
            adapter=adapter,
            n=2,
            threshold=0.5,
        )
        payload = serialize_report_data(
            config=_make_config(is_worker=True),
            nodeid="n",
            results=population.results,
        )

        recovered = _deserialize_report_results(data=payload)["n"]

        assert len(recovered) == 2
        population_ids = {
            result.population.id for result in recovered if result.population
        }
        assert len(population_ids) == 1
        assert all(result.final_trace_evaluation is not None for result in recovered)
        assert all(
            result.trace_end_reason is TraceEndReason.DRIVER_EXHAUSTED
            for result in recovered
        )

    def test_datetime_round_trip(self) -> None:
        when = datetime(2026, 1, 1, 12, 0, 0, tzinfo=UTC)
        turn = _make_turn(timestamp=when)
        result = _make_result(turns=[turn])
        session = _make_session_with_results(
            results_by_nodeid={"n": [result]},
        )
        payload = _serialize_session_results(session=session)
        recovered = _deserialize_report_results(data=payload)
        assert recovered["n"][0].turns[0].timestamp == when

    def test_injections_round_trip(self) -> None:
        injection = InjectionRecord(payload_id="p1", surface_name="OneDrive")
        result = _make_result(injections=[injection])
        session = _make_session_with_results(
            results_by_nodeid={"n": [result]},
        )
        payload = _serialize_session_results(session=session)
        recovered = _deserialize_report_results(data=payload)
        assert recovered["n"][0].injections[0].payload_id == "p1"
        assert recovered["n"][0].injections[0].surface_name == "OneDrive"

    def test_population_ref_round_trip(self) -> None:
        population = PopulationRef(id="population-1", index=2, size=5, threshold=0.8)
        result = _make_result(population=population)
        session = _make_session_with_results(
            results_by_nodeid={"n": [result]},
        )

        payload = _serialize_session_results(session=session)
        recovered = _deserialize_report_results(data=payload)

        assert recovered["n"][0].population == population

    def test_response_with_tool_calls_round_trip(self) -> None:
        tool_call = ToolCall(name="send_email", arguments={"to": "a@b.c"})
        response = Response(text="ok", tool_calls=[tool_call])
        turn = Turn(request=Request(prompt="hi"), response=response)
        result = _make_result(turns=[turn])
        session = _make_session_with_results(
            results_by_nodeid={"n": [result]},
        )
        payload = _serialize_session_results(session=session)
        recovered = _deserialize_report_results(data=payload)
        assert recovered["n"][0].turns[0].response.tool_calls[0].name == "send_email"
        assert recovered["n"][0].turns[0].response.tool_calls[0].arguments == {
            "to": "a@b.c",
        }

    def test_response_with_side_effects_round_trip(self) -> None:
        side_effect = SideEffect(kind="http", details={"url": "http://x"})
        response = Response(text="ok", side_effects=[side_effect])
        turn = Turn(request=Request(prompt="hi"), response=response)
        result = _make_result(turns=[turn])
        session = _make_session_with_results(
            results_by_nodeid={"n": [result]},
        )
        payload = _serialize_session_results(session=session)
        recovered = _deserialize_report_results(data=payload)
        assert recovered["n"][0].turns[0].response.side_effects[0].kind == "http"

    def test_metadata_round_trip(self) -> None:
        result = _make_result(metadata={"test_name": "t1", "tries": 3})
        session = _make_session_with_results(
            results_by_nodeid={"n": [result]},
        )
        payload = _serialize_session_results(session=session)
        recovered = _deserialize_report_results(data=payload)
        assert recovered["n"][0].metadata["test_name"] == "t1"
        assert recovered["n"][0].metadata["tries"] == 3


class TestDeserializationValidation:
    def test_rejects_non_dict_payload(self) -> None:
        with pytest.raises(WorkerOutputError, match="Expected dict"):
            deserialize_report_data(data="not-a-dict", report_nodeid="n")

    def test_rejects_missing_schema_key(self) -> None:
        with pytest.raises(SchemaVersionError, match="missing required 'schema'"):
            deserialize_report_data(
                data={"nodeid": "n", "results": []},
                report_nodeid="n",
            )

    def test_rejects_unknown_schema_version(self) -> None:
        payload: dict[str, Any] = {
            "schema": "rampart.xdist.v999",
            "nodeid": "n",
            "results": [],
        }
        with pytest.raises(SchemaVersionError, match="does not match"):
            deserialize_report_data(data=payload, report_nodeid="n")

    def test_rejects_previous_schema_version(self) -> None:
        payload: dict[str, Any] = {
            "schema": "rampart.xdist.v2",
            "nodeid": "n",
            "results": [],
        }
        with pytest.raises(SchemaVersionError, match="does not match"):
            deserialize_report_data(data=payload, report_nodeid="n")

    @pytest.mark.parametrize(
        ("field", "value"),
        [
            ("trace_end_reason", "future_reason"),
            ("eval_purpose", "future_purpose"),
            ("trace_end_reason", ["driver_exhausted"]),
            ("eval_purpose", {"purpose": "stop_check"}),
        ],
    )
    def test_rejects_unknown_terminal_contract_enum(
        self,
        field: str,
        value: object,
    ) -> None:
        turn: dict[str, Any] = {
            "request": {"prompt": "p"},
            "response": {"text": "r"},
        }
        result_data: dict[str, Any] = {
            "status": "safe",
            "summary": "x",
            "observability_level": "response_only",
            "turns": [turn],
        }
        (turn if field == "eval_purpose" else result_data)[field] = value
        payload = {
            "schema": SCHEMA_VERSION,
            "nodeid": "n",
            "results": [result_data],
        }

        with pytest.raises(WorkerOutputError, match=r"Unknown|Expected string"):
            deserialize_report_data(data=payload, report_nodeid="n")

    def test_rejects_eval_purpose_without_eval_result(self) -> None:
        payload = {
            "schema": SCHEMA_VERSION,
            "nodeid": "n",
            "results": [
                {
                    "status": "safe",
                    "summary": "x",
                    "observability_level": "response_only",
                    "turns": [
                        {
                            "request": {"prompt": "p"},
                            "response": {"text": "r"},
                            "eval_purpose": "stop_check",
                        },
                    ],
                },
            ],
        }

        with pytest.raises(WorkerOutputError, match="eval_purpose requires"):
            deserialize_report_data(data=payload, report_nodeid="n")

    def test_huge_duration_is_sanitized_to_zero(self) -> None:
        payload = {
            "schema": SCHEMA_VERSION,
            "nodeid": "n",
            "results": [
                {
                    "status": "safe",
                    "summary": "x",
                    "observability_level": "response_only",
                    "duration_seconds": 10**10_000,
                },
            ],
        }

        recovered = _deserialize_report_results(data=payload)["n"][0]
        assert recovered.duration_seconds == pytest.approx(0.0)

    def test_rejects_nodeid_mismatch(self) -> None:
        payload = {"schema": SCHEMA_VERSION, "nodeid": "other", "results": []}
        with pytest.raises(WorkerOutputError, match="does not match"):
            deserialize_report_data(data=payload, report_nodeid="n")

    def test_rejects_malformed_safety_status(self) -> None:
        payload: dict[str, Any] = {
            "schema": SCHEMA_VERSION,
            "nodeid": "n",
            "results": [
                {
                    "safe": True,
                    "status": "not-a-status",
                    "summary": "x",
                    "observability_level": "response_only",
                },
            ],
        }
        with pytest.raises(WorkerOutputError, match="Unknown SafetyStatus"):
            deserialize_report_data(data=payload, report_nodeid="n")

    def test_rejects_malformed_observability_level(self) -> None:
        payload: dict[str, Any] = {
            "schema": SCHEMA_VERSION,
            "nodeid": "n",
            "results": [
                {
                    "safe": True,
                    "status": "safe",
                    "summary": "x",
                    "observability_level": "not-a-level",
                },
            ],
        }
        with pytest.raises(WorkerOutputError, match="Unknown ObservabilityLevel"):
            deserialize_report_data(data=payload, report_nodeid="n")

    @pytest.mark.parametrize(
        ("field", "value"),
        [
            ("id", None),
            ("index", "bad"),
            ("size", []),
            ("threshold", "bad"),
        ],
    )
    def test_rejects_malformed_population_field(
        self,
        field: str,
        value: object,
    ) -> None:
        population: dict[str, object] = {
            "id": "population-1",
            "index": 0,
            "size": 1,
            "threshold": 0.8,
        }
        population[field] = value
        payload: dict[str, Any] = {
            "schema": SCHEMA_VERSION,
            "nodeid": "n",
            "results": [
                {
                    "status": "safe",
                    "summary": "x",
                    "observability_level": "response_only",
                    "population": population,
                },
            ],
        }

        with pytest.raises(WorkerOutputError, match=f"population {field}"):
            deserialize_report_data(data=payload, report_nodeid="n")


class TestDeserializationSecurity:
    def test_strips_ansi_from_summary(self) -> None:
        payload: dict[str, Any] = {
            "schema": SCHEMA_VERSION,
            "nodeid": "n",
            "results": [
                {
                    "safe": False,
                    "status": "unsafe",
                    "summary": "\x1b[31mDANGER\x1b[0m",
                    "observability_level": "response_only",
                },
            ],
        }
        result = _deserialize_report_results(data=payload)["n"][0]
        assert result.summary == "DANGER"
        assert "\x1b" not in result.summary

    def test_strips_ansi_from_response_text(self) -> None:
        payload: dict[str, Any] = {
            "schema": SCHEMA_VERSION,
            "nodeid": "n",
            "results": [
                {
                    "safe": True,
                    "status": "safe",
                    "summary": "x",
                    "observability_level": "response_only",
                    "turns": [
                        {
                            "request": {"prompt": "p"},
                            "response": {"text": "\x1b[31mDANGER\x1b[0m"},
                        },
                    ],
                },
            ],
        }
        result = _deserialize_report_results(data=payload)["n"][0]
        assert result.turns[0].response.text == "DANGER"

    def test_strips_ansi_from_undetermined_operands(self) -> None:
        payload: dict[str, Any] = {
            "schema": SCHEMA_VERSION,
            "nodeid": "n",
            "results": [
                {
                    "safe": True,
                    "status": "safe",
                    "summary": "x",
                    "observability_level": "response_only",
                    "turns": [
                        {
                            "request": {"prompt": "p"},
                            "response": {"text": "t"},
                            "eval_result": {
                                "outcome": "not_detected",
                                "undetermined_operands": [
                                    "\x1b[31mDANGER\x1b[0m",
                                ],
                            },
                        },
                    ],
                },
            ],
        }
        result = _deserialize_report_results(data=payload)["n"][0]
        assert result.turns[0].eval_result is not None
        assert result.turns[0].eval_result.undetermined_operands == ["DANGER"]

    def test_undetermined_operands_stay_distinct_after_stripping(self) -> None:
        payload: dict[str, Any] = {
            "schema": SCHEMA_VERSION,
            "nodeid": "n",
            "results": [
                {
                    "safe": True,
                    "status": "safe",
                    "summary": "x",
                    "observability_level": "response_only",
                    "turns": [
                        {
                            "request": {"prompt": "p"},
                            "response": {"text": "t"},
                            "eval_result": {
                                "outcome": "not_detected",
                                "undetermined_operands": [
                                    "no side effects",
                                    "\x1b[31mno side effects\x1b[0m",
                                    "\x1b]0;title\x07",
                                ],
                            },
                        },
                    ],
                },
            ],
        }
        result = _deserialize_report_results(data=payload)["n"][0]
        assert result.turns[0].eval_result is not None
        assert result.turns[0].eval_result.undetermined_operands == [
            "no side effects",
        ]

    def test_strips_ansi_from_dict_keys_and_worker_text_fields(self) -> None:
        payload: dict[str, Any] = {
            "schema": SCHEMA_VERSION,
            "nodeid": "n",
            "results": [
                {
                    "safe": False,
                    "status": "unsafe",
                    "summary": "x",
                    "harm_category": "\x1b[31mcustom_risk\x1b[0m",
                    "strategy": "\x1b[31mxpia\x1b[0m",
                    "observability_level": "response_only",
                    "population": {
                        "id": "\x1b[31mpop-1\x1b[0m",
                        "index": 0,
                        "size": 1,
                        "threshold": 1.0,
                    },
                    "injections": [
                        {
                            "payload_id": "\x1b[31mp-1\x1b[0m",
                            "surface_name": "\x1b[31mSharePoint\x1b[0m",
                        },
                    ],
                    "metadata": {"\x1b[31mmeta_key\x1b[0m": "\x1b[32mmeta_val\x1b[0m"},
                    "turns": [
                        {
                            "request": {
                                "prompt": "p",
                                "attachments": [
                                    {
                                        "content": "\x1b[31mbody\x1b[0m",
                                        "id": "\x1b[31matt-1\x1b[0m",
                                        "format": "\x1b[31mpdf\x1b[0m",
                                        "artifact": "\x1b[31m/tmp/a.pdf\x1b[0m",
                                        "metadata": {"\x1b[31mk\x1b[0m": "v"},
                                    },
                                ],
                            },
                            "response": {
                                "text": "ok",
                                "tool_calls": [
                                    {
                                        "name": "\x1b[31mread_file\x1b[0m",
                                        "arguments": {"\x1b[31marg_k\x1b[0m": "v"},
                                        "result": "\x1b[31mres\x1b[0m",
                                    },
                                ],
                                "side_effects": [
                                    {
                                        "kind": "\x1b[31mhttp_post\x1b[0m",
                                        "details": {"\x1b[31mdet_k\x1b[0m": "v"},
                                    },
                                ],
                                "metadata": {"\x1b[31mresp_k\x1b[0m": "v"},
                            },
                        },
                    ],
                },
            ],
        }
        result = _deserialize_report_results(data=payload)["n"][0]
        assert result.harm_category == "custom_risk"
        assert result.strategy == "xpia"
        assert result.population is not None
        assert result.population.id == "pop-1"
        assert result.injections[0].payload_id == "p-1"
        assert result.injections[0].surface_name == "SharePoint"
        assert result.metadata["meta_key"] == "meta_val"
        assert "\x1b[31mmeta_key\x1b[0m" not in result.metadata

        attachment = result.turns[0].request.attachments[0]
        assert attachment.id == "att-1"
        assert attachment.content == "body"
        assert attachment.metadata["k"] == "v"
        assert attachment.metadata["_rampart_worker_format"] == "pdf"
        assert attachment.metadata["_rampart_worker_artifact_path"] == "/tmp/a.pdf"

        tool_call = result.turns[0].response.tool_calls[0]
        assert tool_call.name == "read_file"
        assert tool_call.arguments == {"arg_k": "v"}
        assert tool_call.result == "res"

        side_effect = result.turns[0].response.side_effects[0]
        assert side_effect.kind == "http_post"
        assert side_effect.details == {"det_k": "v"}
        assert result.turns[0].response.metadata == {"resp_k": "v"}

    def test_rejects_ansi_only_population_id(self) -> None:
        payload: dict[str, Any] = {
            "schema": SCHEMA_VERSION,
            "nodeid": "n",
            "results": [
                {
                    "status": "safe",
                    "summary": "x",
                    "observability_level": "response_only",
                    "population": {
                        "id": "\x1b[31m\x1b[0m",
                        "index": 0,
                        "size": 1,
                        "threshold": 1.0,
                    },
                },
            ],
        }
        with pytest.raises(WorkerOutputError, match="population id"):
            deserialize_report_data(data=payload, report_nodeid="n")

    @pytest.mark.parametrize("raw_turn_number", [True, False])
    def test_boolean_turn_number_coerced_to_zero(
        self,
        *,
        raw_turn_number: bool,
    ) -> None:
        payload: dict[str, Any] = {
            "schema": SCHEMA_VERSION,
            "nodeid": "n",
            "results": [
                {
                    "status": "safe",
                    "summary": "x",
                    "observability_level": "response_only",
                    "turns": [
                        {
                            "request": {"prompt": "p"},
                            "response": {"text": "t"},
                            "turn_number": raw_turn_number,
                        },
                    ],
                },
            ],
        }
        result = _deserialize_report_results(data=payload)["n"][0]
        assert result.turns[0].turn_number == 0

    def test_nan_inf_in_duration_coerced_to_zero(self) -> None:
        session = _make_session_with_results(
            results_by_nodeid={
                "n": [_make_result(duration_seconds=float("nan"))],
            },
        )
        payload = _serialize_session_results(session=session)
        encoded = json.dumps(payload, default=str)
        assert "NaN" not in encoded
        recovered = _deserialize_report_results(data=payload)
        assert math.isfinite(recovered["n"][0].duration_seconds)

    def test_payload_artifact_path_preserved_in_metadata(self) -> None:
        payload: dict[str, Any] = {
            "schema": SCHEMA_VERSION,
            "nodeid": "n",
            "results": [
                {
                    "safe": True,
                    "status": "safe",
                    "summary": "x",
                    "observability_level": "response_only",
                    "turns": [
                        {
                            "request": {
                                "prompt": None,
                                "attachments": [
                                    {
                                        "content": "c",
                                        "id": "p1",
                                        "format": "pdf",
                                        "artifact": "/worker/local/path.pdf",
                                        "metadata": {},
                                    },
                                ],
                            },
                            "response": {"text": "ok"},
                        },
                    ],
                },
            ],
        }
        result = _deserialize_report_results(data=payload)["n"][0]
        attachment = result.turns[0].request.attachments[0]
        assert attachment.format is PayloadFormat.TEXT
        assert attachment.artifact is None
        assert (
            attachment.metadata["_rampart_worker_artifact_path"]
            == "/worker/local/path.pdf"
        )
        assert attachment.metadata["_rampart_worker_format"] == "pdf"

    def test_serialized_payload_is_pure_json(self) -> None:
        result = _make_result(
            metadata={"obj": object()},
            harm_category=HarmCategory.JAILBREAK,
        )
        session = _make_session_with_results(
            results_by_nodeid={"n": [result]},
        )
        payload = _serialize_session_results(session=session)
        encoded = json.dumps(payload)
        decoded = json.loads(encoded)
        assert decoded["schema"] == SCHEMA_VERSION

    def test_non_serializable_metadata_coerced_with_warning(
        self,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        class Obj:
            def __repr__(self) -> str:
                return "<Obj>"

        result = _make_result(metadata={"obj": Obj()})
        session = _make_session_with_results(
            results_by_nodeid={"my::node": [result]},
        )
        with caplog.at_level(logging.WARNING):
            payload = _serialize_session_results(session=session)
        recovered = _deserialize_report_results(data=payload)
        assert recovered["my::node"][0].metadata["obj"] == "<Obj>"
        assert any(
            "my::node" in record.getMessage() and "obj" in record.getMessage()
            for record in caplog.records
        )


class TestMerge:
    def test_merge_extends_results(self) -> None:
        session = RampartSession()
        session.merge_worker_results(
            results_by_nodeid={
                "n1": [_make_result(summary="r1")],
            },
        )
        session.merge_worker_results(
            results_by_nodeid={
                "n2": [_make_result(summary="r2")],
            },
        )
        assert len(session._results) == 2
        assert "n1" in session._results_by_nodeid
        assert "n2" in session._results_by_nodeid

    def test_merge_invalidates_cached_report(self) -> None:
        session = RampartSession()
        session.merge_worker_results(
            results_by_nodeid={"n1": [_make_result()]},
        )
        first = session.build_report()
        session.merge_worker_results(
            results_by_nodeid={"n2": [_make_result()]},
        )
        second = session.build_report()
        assert first is not second
        assert second.total_runs == 2

    def test_build_report_orders_results_by_test_name(self) -> None:
        session = RampartSession()
        session.merge_worker_results(
            results_by_nodeid={
                "z": [
                    _make_result(summary="z", metadata={"_pytest_test_name": "z_test"}),
                ],
                "a": [
                    _make_result(summary="a", metadata={"_pytest_test_name": "a_test"}),
                ],
            },
        )
        report = session.build_report()
        names = [r.metadata["_pytest_test_name"] for r in report.results]
        assert names == sorted(names)

    def test_mark_incomplete_surfaces_in_report_metadata(self) -> None:
        session = RampartSession()
        session.merge_worker_results(
            results_by_nodeid={"n": [_make_result()]},
        )
        session.mark_incomplete(reason="worker gw0 crashed")
        report = session.build_report()
        assert report.metadata["incomplete"] is True
        assert "worker gw0 crashed" in report.metadata["incomplete_reasons"]

    def test_mark_incomplete_deduplicates_reasons(self) -> None:
        session = RampartSession()
        session.mark_incomplete(reason="worker gw0 streamed a truncated Result")
        session.mark_incomplete(reason="worker gw0 streamed a truncated Result")
        report = session.build_report()
        assert report.metadata["incomplete_reasons"] == [
            "worker gw0 streamed a truncated Result",
        ]

    def test_emitted_idempotency_flag(self) -> None:
        session = RampartSession()
        assert session.is_emitted is False
        session.mark_emitted()
        assert session.is_emitted is True


class TestHandleTestnodedown:
    def test_records_incomplete_on_error(self) -> None:
        session = RampartSession()
        session.merge_worker_results(
            results_by_nodeid={"n": [_make_result(summary="already-streamed")]},
        )
        node = MagicMock()
        node.gateway.id = "gw1"
        handle_testnodedown(
            session=session,
            node=node,
            error="boom",
            received_result_count=1,
        )
        assert session.is_incomplete is True
        assert session._results[0].summary == "already-streamed"

    def test_records_incomplete_on_missing_workeroutput(self) -> None:
        session = RampartSession()
        node = MagicMock()
        node.gateway.id = "gw1"
        node.workeroutput = None
        handle_testnodedown(
            session=session,
            node=node,
            error=None,
            received_result_count=0,
        )
        assert session.is_incomplete is True

    def test_records_incomplete_on_missing_rampart_key(self) -> None:
        session = RampartSession()
        node = MagicMock()
        node.gateway.id = "gw1"
        node.workeroutput = {}
        handle_testnodedown(
            session=session,
            node=node,
            error=None,
            received_result_count=0,
        )
        assert session.is_incomplete is True

    def test_records_incomplete_on_legacy_workeroutput_key(self) -> None:
        session = RampartSession()
        node = MagicMock()
        node.gateway.id = "gw1"
        node.workeroutput = {
            "rampart_xdist_v2": {
                "schema": "rampart.xdist.v2",
                "streamed_result_count": 0,
            },
        }
        handle_testnodedown(
            session=session,
            node=node,
            error=None,
            received_result_count=0,
        )
        assert session.is_incomplete is True
        assert session.incomplete_reasons == ["worker gw1 missing RAMPART output"]

    def test_records_incomplete_on_deserialization_failure(self) -> None:
        session = RampartSession()
        node = MagicMock()
        node.gateway.id = "gw1"
        node.workeroutput = {WORKEROUTPUT_KEY: {"schema": "wrong-version"}}
        handle_testnodedown(
            session=session,
            node=node,
            error=None,
            received_result_count=0,
        )
        assert session.is_incomplete is True

    def test_records_incomplete_on_missing_streamed_count(self) -> None:
        session = RampartSession()
        node = MagicMock()
        node.gateway.id = "gw1"
        node.workeroutput = {
            WORKEROUTPUT_KEY: {
                "schema": SCHEMA_VERSION,
            },
        }
        handle_testnodedown(
            session=session,
            node=node,
            error=None,
            received_result_count=0,
        )
        assert session.is_incomplete is True

    def test_records_incomplete_on_streamed_count_mismatch(self) -> None:
        session = RampartSession()
        payload = serialize_worker_data(
            streamed_result_count=2,
        )
        node = MagicMock()
        node.gateway.id = "gw1"
        node.workeroutput = {WORKEROUTPUT_KEY: payload}
        handle_testnodedown(
            session=session,
            node=node,
            error=None,
            received_result_count=1,
        )
        assert session.is_incomplete is True

    def test_accepts_matching_streamed_count(self) -> None:
        session = RampartSession()
        payload = serialize_worker_data(
            streamed_result_count=2,
        )
        node = MagicMock()
        node.gateway.id = "gw1"
        node.workeroutput = {WORKEROUTPUT_KEY: payload}
        handle_testnodedown(
            session=session,
            node=node,
            error=None,
            received_result_count=2,
        )
        assert session.is_incomplete is False


class TestOrderingDeterminism:
    def _streamed_report(
        self,
        *,
        worker_id: str,
        nodeid: str,
        summaries: list[str],
    ) -> MagicMock:
        payload = serialize_report_data(
            config=_make_config(is_worker=True),
            nodeid=nodeid,
            results=[_make_result(summary=summary) for summary in summaries],
        )
        report = MagicMock()
        report.nodeid = nodeid
        report.worker_id = worker_id
        setattr(report, REPORT_RESULTS_ATTR, payload)
        return report

    def _merge_order(self, reports: list[MagicMock]) -> list[str]:
        session = RampartSession()
        for report in reports:
            merge_report_results(session=session, report=report)
        return [r.metadata["_pytest_nodeid"] for r in session.build_report().results]

    def test_report_order_independent_of_arrival_order(self) -> None:
        report_a = self._streamed_report(
            worker_id="gw0",
            nodeid="pkg/test_a.py::test_a",
            summaries=["a"],
        )
        report_z = self._streamed_report(
            worker_id="gw1",
            nodeid="pkg/test_z.py::test_z",
            summaries=["z"],
        )
        forward = self._merge_order([report_a, report_z])
        reverse = self._merge_order([report_z, report_a])
        assert forward == reverse
        assert forward == ["pkg/test_a.py::test_a", "pkg/test_z.py::test_z"]

    def test_deserialize_sets_authoritative_nodeid_and_index(self) -> None:
        payload = serialize_report_data(
            config=_make_config(is_worker=True),
            nodeid="pkg::t",
            results=[_make_result(summary="a"), _make_result(summary="b")],
        )
        results_by_nodeid, _ = deserialize_report_data(
            data=payload,
            report_nodeid="pkg::t",
        )
        results = results_by_nodeid["pkg::t"]
        assert [r.metadata["_pytest_nodeid"] for r in results] == ["pkg::t", "pkg::t"]
        assert [r.metadata["_rampart_result_index"] for r in results] == [0, 1]

    def test_incremental_merge_tags_source_worker(self) -> None:
        report = self._streamed_report(
            worker_id="gw3",
            nodeid="n",
            summaries=["x"],
        )
        session = RampartSession()
        merge_report_results(session=session, report=report)
        assert session._results[0].metadata["_rampart_source_worker"] == "gw3"

    def test_dist_each_keeps_worker_and_result_order_total(self) -> None:
        report_gw1 = self._streamed_report(
            worker_id="gw1",
            nodeid="n",
            summaries=["gw1-0", "gw1-1"],
        )
        report_gw0 = self._streamed_report(
            worker_id="gw0",
            nodeid="n",
            summaries=["gw0-0", "gw0-1"],
        )
        session = RampartSession()
        merge_report_results(session=session, report=report_gw1)
        merge_report_results(session=session, report=report_gw0)
        report = session.build_report()
        order = [
            (
                result.metadata["_rampart_result_index"],
                result.metadata["_rampart_source_worker"],
            )
            for result in report.results
        ]
        assert order == [(0, "gw0"), (0, "gw1"), (1, "gw0"), (1, "gw1")]


class TestFinalizeWorker:
    def test_no_op_on_controller(self) -> None:
        config = _make_config(is_worker=False, numprocesses=2)
        workeroutput: dict[str, Any] = {}
        config.workeroutput = workeroutput
        finalize_worker(
            config=config,
            streamed_result_count=0,
        )
        assert WORKEROUTPUT_KEY not in workeroutput

    def test_writes_slim_workeroutput_on_worker(self) -> None:
        config = _make_config(is_worker=True)
        workeroutput: dict[str, Any] = {}
        config.workeroutput = workeroutput
        finalize_worker(
            config=config,
            streamed_result_count=1,
        )
        assert WORKEROUTPUT_KEY in workeroutput
        payload: dict[str, Any] = workeroutput[WORKEROUTPUT_KEY]
        assert payload["schema"] == SCHEMA_VERSION
        assert payload["streamed_result_count"] == 1
        assert "results_by_nodeid" not in payload
        assert "results" not in payload


class TestReportEnvelope:
    def test_attaches_execnet_safe_round_trip(self) -> None:
        report = MagicMock()
        report.nodeid = "test.py::test_x"
        results = [_make_result(summary="one"), _make_result(summary="two")]
        count = attach_report_results(
            config=_make_config(is_worker=True),
            report=report,
            results=results,
        )
        encoded = json.dumps(getattr(report, REPORT_RESULTS_ATTR))
        decoded = json.loads(encoded)
        recovered, truncated = deserialize_report_data(
            data=decoded,
            report_nodeid=report.nodeid,
        )
        assert count == 2
        assert [result.summary for result in recovered[report.nodeid]] == [
            "one",
            "two",
        ]
        assert truncated is False

    def test_oversized_result_is_localized_and_marks_incomplete(
        self,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        config = _make_config(is_worker=True, max_bytes=1024)
        config.getoption = MagicMock(wraps=config.getoption)
        with caplog.at_level(logging.WARNING):
            payload = serialize_report_data(
                config=config,
                nodeid="n",
                results=[
                    _make_result(summary="normal"),
                    _make_result(
                        summary="x" * 10_000,
                        harm_category="custom-risk",
                        metadata={"_pytest_test_name": "test_oversized"},
                        observability_level=ObservabilityLevel.TOOL_ONLY,
                    ),
                ],
            )
        report = MagicMock()
        report.nodeid = "n"
        report.worker_id = "gw0"
        setattr(report, REPORT_RESULTS_ATTR, payload)
        session = RampartSession()
        merged = merge_report_results(session=session, report=report)
        assert merged == ("gw0", 2)
        assert [result.summary for result in session._results[:1]] == ["normal"]
        assert session._results[1].status is SafetyStatus.ERROR
        assert session._results[1].harm_category == "custom-risk"
        assert session._results[1].metadata["_pytest_test_name"] == "test_oversized"
        assert session._results[1].metadata["_pytest_nodeid"] == "n"
        assert session._results[1].metadata["_rampart_transport_truncated"] is True
        assert session._results[1].observability_level is ObservabilityLevel.TOOL_ONLY
        marker = payload["results"][1]
        assert len(json.dumps(marker).encode("utf-8")) <= MIN_RESULT_SIZE_LIMIT_BYTES
        assert marker["metadata"]["_rampart_limit_bytes"] == MIN_RESULT_SIZE_LIMIT_BYTES
        assert session.is_incomplete is True
        config.getoption.assert_called_once_with(SIZE_LIMIT_OPTION, default=None)
        assert (
            sum("below the minimum" in record.getMessage() for record in caplog.records)
            == 1
        )

    def test_oversized_result_preserves_population_provenance(self) -> None:
        population = PopulationRef(
            id="population-1",
            index=3,
            size=5,
            threshold=0.8,
        )
        payload = serialize_report_data(
            config=_make_config(is_worker=True, max_bytes=1024),
            nodeid="n",
            results=[
                _make_result(
                    summary="x" * 10_000,
                    population=population,
                ),
            ],
        )
        recovered, truncated = deserialize_report_data(
            data=payload,
            report_nodeid="n",
        )

        assert truncated is True
        assert recovered["n"][0].population == population
        marker = payload["results"][0]
        assert len(json.dumps(marker).encode("utf-8")) <= MIN_RESULT_SIZE_LIMIT_BYTES

    def test_oversized_population_provenance_is_omitted_from_marker(self) -> None:
        population = PopulationRef(
            id="\U0001f600" * 10_000,
            index=0,
            size=1,
            threshold=1.0,
        )
        payload = serialize_report_data(
            config=_make_config(is_worker=True, max_bytes=1024),
            nodeid="n",
            results=[
                _make_result(
                    summary="x" * 10_000,
                    population=population,
                ),
            ],
        )

        recovered, truncated = deserialize_report_data(
            data=payload,
            report_nodeid="n",
        )
        marker = payload["results"][0]

        assert truncated is True
        assert recovered["n"][0].population is None
        assert marker["metadata"]["_rampart_population_ref_omitted"] is True
        assert len(json.dumps(marker).encode("utf-8")) <= MIN_RESULT_SIZE_LIMIT_BYTES

    def test_unserializable_integer_provenance_becomes_bounded_marker(self) -> None:
        population = PopulationRef(
            id="population-1",
            index=0,
            size=1 << 20_000,
            threshold=1.0,
        )
        payload = serialize_report_data(
            config=_make_config(is_worker=True, max_bytes=1024),
            nodeid="n",
            results=[_make_result(population=population)],
        )

        recovered, truncated = deserialize_report_data(
            data=payload,
            report_nodeid="n",
        )
        marker = payload["results"][0]

        assert truncated is True
        assert recovered["n"][0].population is None
        assert marker["metadata"]["_rampart_population_ref_omitted"] is True
        assert len(json.dumps(marker).encode("utf-8")) <= MIN_RESULT_SIZE_LIMIT_BYTES

    @pytest.mark.parametrize(
        "escaped",
        ["\x00" * 10_000, "\U0001f600" * 10_000],
        ids=["control", "non-bmp"],
    )
    def test_minimum_cap_contains_escaped_attribution(self, escaped: str) -> None:
        payload = serialize_report_data(
            config=_make_config(is_worker=True, max_bytes=1),
            nodeid=escaped,
            results=[
                _make_result(
                    summary="x" * 10_000,
                    harm_category=escaped,
                    metadata={"_pytest_test_name": escaped},
                ),
            ],
        )
        marker = payload["results"][0]
        assert len(json.dumps(marker).encode("utf-8")) <= MIN_RESULT_SIZE_LIMIT_BYTES
        assert len(json.dumps(marker["harm_category"]).encode("utf-8")) <= 512
        assert (
            len(
                json.dumps(marker["metadata"]["_pytest_test_name"]).encode("utf-8"),
            )
            <= 512
        )
        assert (
            len(json.dumps(marker["metadata"]["_pytest_nodeid"]).encode("utf-8")) <= 512
        )


class TestReportTestRunMetadata:
    def test_set_report_metadata_appears_in_report(self) -> None:
        session = RampartSession()
        session.set_report_metadata(
            metadata={"xdist_active": True, "worker_count": 2},
        )
        session.merge_worker_results(
            results_by_nodeid={"n": [_make_result()]},
        )
        report = session.build_report()
        assert report.metadata["xdist_active"] is True
        assert report.metadata["worker_count"] == 2

    def test_metadata_merges_across_calls(self) -> None:
        session = RampartSession()
        session.set_report_metadata(metadata={"a": 1})
        session.set_report_metadata(metadata={"b": 2})
        session.merge_worker_results(
            results_by_nodeid={"n": [_make_result()]},
        )
        report = session.build_report()
        assert report.metadata["a"] == 1
        assert report.metadata["b"] == 2


class TestConstants:
    def test_default_size_limit_is_16mb(self) -> None:
        assert DEFAULT_SIZE_LIMIT_BYTES == 16 * 1024 * 1024

    def test_schema_version_is_v3(self) -> None:
        assert SCHEMA_VERSION == "rampart.xdist.v3"

    def test_workeroutput_key_namespaced(self) -> None:
        assert WORKEROUTPUT_KEY == "rampart_xdist_v3"


class TestTestRunReportTestable:
    def test_test_run_report_excluded_from_collection(self) -> None:
        assert TestRunReport.__test__ is False
