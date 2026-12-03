"""KR domain failures and unresolved universe must not discard independent edits."""
from types import SimpleNamespace

from strategy_conversation import primary
from strategy_conversation.conversation.patch_applier import apply_patches
from strategy_conversation.conversation.patch_approval import PatchApproval
from strategy_conversation.interpreter.domain_approval import approve_domains, create_domain_candidates
from strategy_conversation.interpreter.models import PatchOp, StrategySpec
from strategy_conversation.validation.pipeline import run_validation
from test_strategy_conversation import _full_intent_dict, _rich_parsed, _stub_modify_interpreter


def _validate(intent):
    normalized, report = run_validation(intent)
    return SimpleNamespace(intent=normalized, report=report)


def _approve(original, patches):
    approval = PatchApproval(original, patches)
    current = apply_patches(original, patches)
    return approve_domains(approval, original, current, approval.condition_origins(current),
                           set(), _validate, apply_patches)


def test_invalid_risk_preserves_valid_count_and_original_conditions():
    original = StrategySpec.model_validate(_full_intent_dict()["strategy"])
    _, patches, blocked, result, diagnostics, _ = _approve(original, [
        PatchOp(op="replace", path="/risk_management/stop_loss", value=200),
        PatchOp(op="replace", path="/portfolio/selection_count", value=12)])
    assert blocked and diagnostics
    assert result.intent.strategy.risk_management.stop_loss == original.risk_management.stop_loss
    assert result.intent.strategy.portfolio.selection_count == 12
    assert result.intent.strategy.entry_conditions == original.entry_conditions
    assert [p.path for p in patches] == ["/portfolio/selection_count"]


def test_invalid_replacement_restores_old_condition_and_valid_scalar():
    original = StrategySpec.model_validate(_full_intent_dict()["strategy"])
    spec, patches, blocked, result, _, _ = _approve(original, [
        PatchOp(op="replace", path="/entry_conditions/0", value={"factor": "technical.rsi",
            "operator": "<", "value": 30, "parameters": {"period": -1}}),
        PatchOp(op="replace", path="/portfolio/selection_count", value=12)])
    assert blocked and not result.report.errors
    assert spec.entry_conditions == original.entry_conditions
    assert spec.portfolio.selection_count == 12
    assert [p.path for p in patches] == ["/portfolio/selection_count"]


def test_two_domain_failures_are_held_without_losing_third_change():
    original = StrategySpec.model_validate(_full_intent_dict()["strategy"])
    spec, patches, blocked, _, _, _ = _approve(original, [
        PatchOp(op="replace", path="/risk_management/stop_loss", value=200),
        PatchOp(op="replace", path="/backtest/fee_rate", value=50),
        PatchOp(op="replace", path="/portfolio/selection_count", value=12)])
    assert len(blocked) == 2
    assert spec.risk_management == original.risk_management
    assert spec.backtest == original.backtest
    assert [p.path for p in patches] == ["/portfolio/selection_count"]


def test_create_invalid_condition_does_not_remove_supported_per():
    spec = StrategySpec.model_validate(_full_intent_dict()["strategy"])
    from strategy_conversation.interpreter.models import StrategyCondition
    valid = StrategyCondition(factor="fundamental.per", operator="<=", value=10)
    invalid = StrategyCondition(factor="technical.rsi", operator="<", value=30, parameters={"period": -1})
    spec.entry_conditions = [valid, invalid]
    baseline, approval = create_domain_candidates(spec)
    held, _, blocked, _, _, _ = approve_domains(approval, baseline, spec,
        approval.condition_origins(spec), set(), _validate, apply_patches)
    assert blocked
    assert any(c.factor == "fundamental.per" and c.value == 10 for c in held.entry_conditions)
    assert not any(c.factor == "technical.rsi" for c in held.entry_conditions)


def test_primary_domain_hold_keeps_independent_count(monkeypatch):
    _stub_modify_interpreter(monkeypatch, {"intent": "MODIFY_STRATEGY", "patches": [
        {"op": "replace", "path": "/risk_management/stop_loss", "value": 200, "source_text": "손절 200%"},
        {"op": "replace", "path": "/portfolio/selection_count", "value": 12, "source_text": "종목 12개"}]})
    previous = _rich_parsed()
    result = primary.run_primary_modification("손절 200%, 종목 12개", previous.model_dump())
    assert result["parsed"].max_positions == 12
    assert result["parsed"].stop_loss_pct == previous.stop_loss_pct
    assert result["parsed"].exit_signals == previous.exit_signals
    assert any("200" in notice for notice in result["notices"])


def test_theme_scope_question_keeps_independent_count(monkeypatch):
    _stub_modify_interpreter(monkeypatch, {"intent": "MODIFY_STRATEGY", "patches": [
        {"op": "replace", "path": "/universe/sectors", "value": ["새 테마"], "source_text": "새 테마"},
        {"op": "replace", "path": "/portfolio/selection_count", "value": 12, "source_text": "종목 12개"}]})
    monkeypatch.setattr(primary, "_resolve_theme_change", lambda *a, **k: ("어느 범위인가요?", ["범위 A", "범위 B"]))
    previous = _rich_parsed()
    result = primary.run_primary_modification("새 테마로 변경하고 종목 12개", previous.model_dump())
    assert result["parsed"].max_positions == 12
    assert result["parsed"].sector == previous.sector
    assert result["parsed"].target_symbols == previous.target_symbols
    assert result["clarification_priority"] == "sector_unresolved"
    assert result["pending_ask"]["question"] == result["clarification_question"]


def test_missing_new_value_keeps_independent_count(monkeypatch):
    _stub_modify_interpreter(monkeypatch, {"intent": "MODIFY_STRATEGY", "patches": [
        {"op": "add", "path": "/entry_conditions/-", "source_text": "PER 조건 추가",
         "value": {"factor": "fundamental.per", "operator": "<=", "value": None, "source_text": "PER 조건 추가"}},
        {"op": "replace", "path": "/portfolio/selection_count", "value": 12, "source_text": "종목 12개"}]})
    previous = _rich_parsed()
    result = primary.run_primary_modification("PER 조건 추가, 종목 12개", previous.model_dump())
    assert result["parsed"].max_positions == 12
    assert result["parsed"].fundamental_filters == previous.fundamental_filters
    assert result["clarification_question"]


def test_missing_value_on_later_add_does_not_hold_earlier_independent_add():
    """2026-12-03: 신고가(값 불필요)와 거래량 배수(값 없음)를 함께 추가하면 거래량만 보류해야 한다.

    빠진 값 질문은 'entry_conditions[2].value'처럼 위치로 불린다. 앞의 신고가를 빼 본 반사실에서
    거래량이 [1]로 당겨지자 질문이 '사라진' 것으로 보여 신고가까지 보류됐다(사고: 52주 신고가 소실).
    """
    original = StrategySpec.model_validate(_full_intent_dict()["strategy"])
    breakout = {"factor": "technical.breakout", "operator": "crosses_above", "value": None,
                "parameters": {"lookback_period": 252}, "source_text": "52주 신고가를 새로 만들고"}
    volume = {"factor": "technical.volume_ratio", "operator": ">=", "value": None,
              "parameters": {}, "source_text": "거래량이 최근 평균보다 늘어난"}
    spec, patches, blocked, result, _, questions = _approve(original, [
        PatchOp(op="add", path="/entry_conditions/-", value=breakout),
        PatchOp(op="add", path="/entry_conditions/-", value=volume)])
    assert len(blocked) == 1
    assert any(c.factor == "technical.breakout" for c in spec.entry_conditions)
    assert not any(c.factor == "technical.volume_ratio" for c in spec.entry_conditions)
    assert questions


def test_held_volume_chip_keeps_breakout_added_in_same_turn(monkeypatch):
    """2026-12-03: 신고가와 값 없는 거래량을 함께 추가하면 신고가는 반영하고 거래량만 묻는다.

    배수 칩은 진입 신호 목록 전체를 결속한다. 수정 전 전략 위에서 결속하면 칩 클릭이 이번 턴에
    반영한 신고가를 이전 신호로 덮어 지웠다."""
    _stub_modify_interpreter(monkeypatch, {"intent": "MODIFY_STRATEGY", "patches": [
        {"op": "add", "path": "/entry_conditions/-", "value": {
            "factor": "technical.breakout", "operator": "crosses_above", "value": None,
            "parameters": {"lookback_period": 252}, "source_text": "52주 신고가를 새로 만들고"},
         "source_text": "52주 신고가를 새로 만들고"},
        {"op": "add", "path": "/entry_conditions/-", "value": {
            "factor": "technical.volume_ratio", "operator": ">=", "value": None,
            "parameters": {}, "source_text": "거래량이 최근 평균보다 늘어난"},
         "source_text": "거래량이 최근 평균보다 늘어난"},
        {"op": "replace", "path": "/portfolio/selection_count", "value": 6, "source_text": "종목 6개"}]})
    import json
    from strategy_conversation.interpreter.quote_check import QuoteVerdicts, Verdict

    def scope_chat(system, user, **_k):
        if "독립적으로 대조" in system:
            items = json.loads(user)["candidates"]
            return json.dumps({"items": [{"id": c["id"], "verdict": "yes", "quote": c["source_text"]}
                                         for c in items]}, ensure_ascii=False)
        return "{}"

    primary._interpreter_singleton._chat = scope_chat
    monkeypatch.setattr(primary, "_check_condition_quotes", lambda intent, *a, **k: QuoteVerdicts([
        (c, Verdict("yes", "new_high_breakout" if c.factor == "technical.breakout" else "other"))
        for c in intent.strategy.entry_conditions]))
    previous = _rich_parsed()
    result = primary.run_primary_modification(
        "52주 신고가를 새로 만들고 거래량이 최근 평균보다 늘어난 종목, 종목 6개", previous.model_dump())
    indicators = [s.indicator for s in result["parsed"].entry_signals]
    assert "breakout" in indicators and "volume_ratio" not in indicators
    assert result["parsed"].max_positions == 6
    bindings = (result.get("pending_ask") or {}).get("chip_bindings") or {}
    assert bindings, result.get("clarification_question")
    for binding in bindings.values():
        bound = [s["indicator"] for s in binding["entry_signals"]]
        assert "breakout" in bound and "volume_ratio" in bound


def _run_breakout_volume_modify(monkeypatch, add_only_answer):
    import json
    from strategy_conversation.interpreter.quote_check import QuoteVerdicts, Verdict

    _stub_modify_interpreter(monkeypatch, {"intent": "MODIFY_STRATEGY", "patches": [
        {"op": "add", "path": "/entry_conditions/-", "value": {
            "factor": "technical.breakout", "operator": "crosses_above", "value": None,
            "parameters": {"lookback_period": 252}, "source_text": "52주 신고가를 새로 만들고"},
         "source_text": "52주 신고가를 새로 만들고"},
        {"op": "add", "path": "/entry_conditions/-", "value": {
            "factor": "technical.volume_ratio", "operator": ">=", "value": None,
            "parameters": {}, "source_text": "거래량이 최근 평균보다 늘어난"},
         "source_text": "거래량이 최근 평균보다 늘어난"}]})

    def chat(system, user, **_k):
        if "추가만 하는 패치" in system:
            return add_only_answer
        if "독립적으로 대조" in system:
            items = json.loads(user)["candidates"]
            return json.dumps({"items": [{"id": c["id"], "verdict": "yes", "quote": c["source_text"]}
                                         for c in items]}, ensure_ascii=False)
        return "{}"

    primary._interpreter_singleton._chat = chat
    monkeypatch.setattr(primary, "_check_condition_quotes", lambda intent, *a, **k: QuoteVerdicts([
        (c, Verdict("yes", "new_high_breakout" if c.factor == "technical.breakout" else "other"))
        for c in intent.strategy.entry_conditions]))
    return primary.run_primary_modification(
        "52주 신고가를 새로 만들고 거래량이 최근 평균보다 늘어난 종목을 진입 대상으로 설정해 주세요",
        _rich_parsed().model_dump())


def test_add_only_patch_replaces_old_entry_when_llm_says_replace(monkeypatch):
    """2026-12-03 사용자 결정: '…종목을 진입 대상으로 설정해 주세요'는 기존 매수 조건의 교체다."""
    result = _run_breakout_volume_modify(
        monkeypatch, '{"action": "replace", "quote": "진입 대상으로 설정해 주세요"}')
    indicators = [s.indicator for s in result["parsed"].entry_signals]
    assert indicators == ["breakout"]
    bindings = (result.get("pending_ask") or {}).get("chip_bindings") or {}
    assert bindings
    for binding in bindings.values():
        assert [s["indicator"] for s in binding["entry_signals"]] == ["breakout", "volume_ratio"]


def test_add_only_patch_keeps_old_entry_when_llm_says_add(monkeypatch):
    result = _run_breakout_volume_modify(
        monkeypatch, '{"action": "add", "quote": "52주 신고가를 새로 만들고"}')
    assert [s.indicator for s in result["parsed"].entry_signals] == ["ma_crossover", "breakout"]


def test_add_only_patch_keeps_old_entry_when_verdict_unusable(monkeypatch):
    """판정 실패·unclear·원문에 없는 인용은 종전대로 덧붙인다(기존 조건을 지우지 않는 방향)."""
    for answer in ('{"action": "unclear", "quote": null}',
                   '{"action": "replace", "quote": "없는 말"}', "망가진 출력"):
        result = _run_breakout_volume_modify(monkeypatch, answer)
        assert [s.indicator for s in result["parsed"].entry_signals] == ["ma_crossover", "breakout"]
