from __future__ import annotations

from datetime import datetime
import math
from typing import Any
from zoneinfo import ZoneInfo

from app.ai import answer_evidence, answer_question, answer_radar, decision_engine
from app.ai.answer_data_limits import (
    SOURCE_HEALTH_RESOURCE_LABELS_EN,
    SOURCE_HEALTH_RESOURCE_LABELS_JA,
    append_source_health_data_limits,
    apply_confidence_cap,
    confidence_cap_from_evidence,
    filter_soft_data_gap_texts,
    generic_data_limits,
    human_missing_data_limit,
    llm_text_is_soft_data_gap,
    localized_data_limit_warning,
    source_health_data_limits,
    source_health_resource_label,
    warning_is_data_limit,
)
from app.ai.answer_localization import (
    analysis_horizon_label,
    append_unique_texts,
    confidence_label,
    consumer_detail_from_llm_report,
    consumer_text,
    detail_labels,
    pct_text,
    response_is_english,
    response_is_japanese,
    response_locale,
    stance_label,
    target_fallback_label,
    text_labels,
    text_list,
    text_value,
    undecided_label,
)
from app.ai.answer_scenarios import (
    counter_evidence_from_levels,
    position_scenarios_from_decision,
    scenario_plan_from_levels,
)


def build_requested_close_answer(fact: dict[str, Any], preferences: dict | None) -> dict:
    day, role = fact["trade_date"], fact["role"]
    volume = fact.get("volume_shares")
    amount = f"{volume:,}" if isinstance(volume, (int, float)) else None
    if response_is_english(preferences):
        labels = {"session_close": "regular-session close", "official_daily": "official final daily bar",
                  "regular_research": "regular-session research bar (official final volume pending)"}
        line = (f"{day} {labels[role]}. Close TWD {fact['close']}. Volume {amount + ' shares' if amount else 'unavailable'}."
                if role in labels else f"No qualifying close is available for {day}.")
    elif response_is_japanese(preferences):
        labels = {"session_close": "通常取引の終値", "official_daily": "公式確定日足",
                  "regular_research": "通常取引の研究用日足（公式最終出来高は未確定）"}
        line = (f"{day} {labels[role]}、終値 {fact['close']} 台湾ドル、出来高 {amount + ' 株' if amount else '未取得'}。"
                if role in labels else f"{day} の条件を満たす終値は未取得です。")
    else:
        labels = {"session_close": "一般交易收盤", "official_daily": "官方最終日 K",
                  "regular_research": "研究用日 K（一般交易範圍，官方最終量待發布）"}
        line = (f"{day} {labels[role]}，收盤 {fact['close']} 元，成交量 {amount + ' 股' if amount else '未提供'}。"
                if role in labels else f"{day} 尚無符合問題資格的收盤資料。")
    return {"style": "selected_market_facts", "headline": line, "summary": [line], "detail": line, "text": line}


SUMMARY_LIMIT_DEFAULT = 3

ANSWER_GAP_DOMAIN_PATTERNS: dict[str, tuple[str, ...]] = {
    "quote": ("quote", "price", "報價", "價格", "価格"),
    "chart": ("daily", "ohlcv", "日線", "日 k", "日足"),
    "technical": ("technical", "技術", "テクニカル"),
    "chips": (
        "institutional",
        "margin",
        "shareholding",
        "ownership",
        "foreign investor",
        "法人",
        "融資",
        "融券",
        "股權",
        "持股",
        "籌碼",
        "需給",
        "信用",
    ),
    "broker_branch": ("broker", "branch", "分點", "支店"),
    "fundamentals": (
        "fundamental",
        "financial",
        "monthly_revenue",
        "quarterly_revenue",
        "revenue",
        "eps",
        "基本面",
        "財報",
        "月營收",
        "營收",
    ),
    "cross_market": (
        "cross_market",
        "overnight",
        "us_overnight",
        "adr",
        "nvda",
        "跨市場",
        "隔夜",
        "美股",
    ),
}

CAPABILITY_ANSWER_DOMAINS: dict[str, str] = {
    "quote.snapshot": "quote",
    "quote.session_close": "quote",
    "daily.ohlcv": "chart",
    "intraday.bars": "chart",
    "technical.structure": "technical",
    "technical.indicators": "technical",
    "technical.swings": "technical",
    "technical.fibonacci": "technical",
    "technical.divergence": "technical",
    "technical.breakout": "technical",
    "technical.volume_profile": "technical",
    "technical.anchored_vwap": "technical",
    "technical.relative_strength": "technical",
    "chips.institutional": "chips",
    "chips.margin": "chips",
    "ownership.distribution": "chips",
    "ownership.insider_transactions": "chips",
    "broker_branch.summary": "broker_branch",
    "fundamentals.revenue": "fundamentals",
    "fundamentals.financials": "fundamentals",
    "cross_market.overnight": "cross_market",
    "cross_market.relations": "cross_market",
    "cross_market.parity": "cross_market",
    "market.cross_market": "cross_market",
}


def _answer_gap_domains(value: Any) -> set[str]:
    normalized = str(value or "").strip().casefold()
    if not normalized:
        return set()
    return {
        domain
        for domain, patterns in ANSWER_GAP_DOMAIN_PATTERNS.items()
        if any(pattern in normalized for pattern in patterns)
    }


def _selected_answer_gaps(
    values: list[Any],
    *,
    selected_capabilities: list[str] | tuple[str, ...] | None,
    requested_domains: list[str] | tuple[str, ...] | None,
) -> list[Any]:
    if not selected_capabilities and not requested_domains:
        return values
    selected_domains = {
        CAPABILITY_ANSWER_DOMAINS[capability_id]
        for capability_id in selected_capabilities or ()
        if capability_id in CAPABILITY_ANSWER_DOMAINS
    }
    selected_domains.update(
        str(domain).strip().casefold()
        for domain in requested_domains or ()
        if str(domain).strip()
    )
    return [
        value
        for value in values
        if not (domains := _answer_gap_domains(value))
        or bool(domains & selected_domains)
    ]
RADAR_BUCKET_LABELS_EN = answer_radar.RADAR_BUCKET_LABELS_EN
RADAR_BUCKET_LABELS_JA = answer_radar.RADAR_BUCKET_LABELS_JA
RADAR_ACTION_LABELS_EN = answer_radar.RADAR_ACTION_LABELS_EN
RADAR_ACTION_LABELS_JA = answer_radar.RADAR_ACTION_LABELS_JA
RADAR_SIGNAL_LABELS_EN = answer_radar.RADAR_SIGNAL_LABELS_EN
RADAR_SIGNAL_LABELS_JA = answer_radar.RADAR_SIGNAL_LABELS_JA
RADAR_SIGNAL_TEXT_EN = answer_radar.RADAR_SIGNAL_TEXT_EN
RADAR_SIGNAL_TEXT_JA = answer_radar.RADAR_SIGNAL_TEXT_JA
RADAR_STANCE_LABELS_EN = answer_radar.RADAR_STANCE_LABELS_EN
RADAR_STANCE_LABELS_JA = answer_radar.RADAR_STANCE_LABELS_JA
radar_bucket_label = answer_radar.radar_bucket_label
radar_action_label = answer_radar.radar_action_label
radar_signal_label = answer_radar.radar_signal_label
radar_stance_label = answer_radar.radar_stance_label

english_revenue_summary = answer_evidence.english_revenue_summary
japanese_revenue_summary = answer_evidence.japanese_revenue_summary
english_volatility_summary = answer_evidence.english_volatility_summary
japanese_volatility_summary = answer_evidence.japanese_volatility_summary
english_indicator_quality_warnings = answer_evidence.english_indicator_quality_warnings
japanese_indicator_quality_warnings = answer_evidence.japanese_indicator_quality_warnings
english_data_limit_text = answer_evidence.english_data_limit_text
japanese_data_limit_text = answer_evidence.japanese_data_limit_text
digest_summary_lines = answer_evidence.digest_summary_lines
technical_level_summary_lines = answer_evidence.technical_level_summary_lines
english_entry_decision_with_levels = answer_evidence.english_entry_decision_with_levels
english_entry_risk_text = answer_evidence.english_entry_risk_text
japanese_entry_decision_with_levels = answer_evidence.japanese_entry_decision_with_levels
english_trend_view_with_levels = answer_evidence.english_trend_view_with_levels
decision_evidence_summary_lines = answer_evidence.decision_evidence_summary_lines
decision_evidence_risk_lines = answer_evidence.decision_evidence_risk_lines
decision_evidence_data_lines = answer_evidence.decision_evidence_data_lines

build_position_decision_consumer_answer = answer_question.build_position_decision_consumer_answer
build_cross_market_consumer_answer = answer_question.build_cross_market_consumer_answer
build_question_aware_consumer_answer = answer_question.build_question_aware_consumer_answer


def build_price_level_safety_answer(
    *,
    target: dict[str, Any],
    validation: dict[str, Any],
    missing: list[Any],
    warnings: list[Any],
    position_math: dict[str, Any] | None = None,
    analysis_digest: dict[str, Any] | None = None,
    response_preferences: dict[str, Any] | None = None,
) -> dict[str, Any]:
    english = response_is_english(response_preferences)
    japanese = response_is_japanese(response_preferences)
    target_label = text_value(target.get("label")) or text_value(target.get("id")) or target_fallback_label(response_preferences)
    if english:
        headline = f"{target_label}: price levels did not pass the execution safety check"
        summary = [
            "Latest price can still be described, but entry and risk levels are not simultaneously valid."
        ]
        risks = ["Do not treat omitted or reclassified levels as an executable entry, stop, or invalidation price."]
        counter_evidence = ["Recalculate after a valid entry condition and a risk guardrail are both available."]
    elif japanese:
        headline = f"{target_label}：価格水準が実行安全チェックを通過していません"
        summary = ["現在値の説明は可能ですが、エントリー水準とリスク水準が同時に有効ではありません。"]
        risks = ["除外または上値抵抗へ再分類された水準を、売買可能な価格として扱わないでください。"]
        counter_evidence = ["有効なエントリー条件とリスク基準が揃ってから再計算してください。"]
    else:
        headline = f"{target_label} 的技術價位未通過執行安全檢查"
        summary = ["現價仍可描述，但進場條件與風控線沒有同時形成有效組合。"]
        risks = ["被移除或改列為上方壓力的價位，不得當成可執行的進場、停損或失效價。"]
        counter_evidence = ["等有效進場條件與風控線同時可用後再重新計算。"]

    position_math = position_math if isinstance(position_math, dict) else {}
    analysis_digest = analysis_digest if isinstance(analysis_digest, dict) else {}
    entry_price = decision_engine.numeric_data_value(position_math.get("entry_price"))
    latest_price = decision_engine.numeric_data_value(position_math.get("latest_price"))
    pnl_pct = position_math.get("unrealized_return_pct")
    if position_math.get("ready"):
        if english:
            math_line = (
                f"Cost {decision_engine.format_price(entry_price)} / latest "
                f"{decision_engine.format_price(latest_price)}; unrealized return "
                f"{decision_engine.format_pct_value(pnl_pct)}."
            )
        elif japanese:
            math_line = (
                f"取得価格 {decision_engine.format_price(entry_price)} / 最新 "
                f"{decision_engine.format_price(latest_price)}、含み損益 "
                f"{decision_engine.format_pct_value(pnl_pct)}。"
            )
        else:
            math_line = (
                f"成本 {decision_engine.format_price(entry_price)} / 最近收盤 "
                f"{decision_engine.format_price(latest_price)}，目前約 "
                f"{decision_engine.format_pct_value(pnl_pct)}。"
            )
        summary.insert(0, math_line)

    selected_summary = text_value(analysis_digest.get("selected_summary"))
    if selected_summary:
        summary.insert(1 if position_math.get("ready") else 0, selected_summary)
    summary = list(dict.fromkeys(summary))[:SUMMARY_LIMIT_DEFAULT]

    data_limits = generic_data_limits(
        missing=missing,
        warnings=warnings,
        response_preferences=response_preferences,
    )
    answer = {
        "kind": "consumer_market_answer",
        "style": "safety_block",
        "source": "backend_price_level_validator",
        "headline": headline,
        "stance": "insufficient_data",
        "confidence": "low",
        "summary": summary,
        "action_plan": [],
        "scenarios": [],
        "counter_evidence": counter_evidence,
        "risks": risks,
        "data_limits": data_limits,
        "price_level_validation": validation,
        "position_math": position_math or None,
    }
    answer["text"] = consumer_text(
        answer,
        summary_limit=SUMMARY_LIMIT_DEFAULT,
        response_preferences=response_preferences,
    )
    return answer

def build_llm_consumer_answer(
    *,
    report: dict[str, Any],
    target: dict[str, Any],
    analysis_digest: dict[str, Any],
    missing: list[Any],
    warnings: list[Any],
    summary_limit: int = SUMMARY_LIMIT_DEFAULT,
    response_preferences: dict[str, Any] | None = None,
) -> dict[str, Any]:
    english = response_is_english(response_preferences)
    japanese = response_is_japanese(response_preferences)
    stance = text_value(report.get("stance"))
    confidence = text_value(report.get("confidence"))
    headline = (
        text_value(report.get("headline"))
        or text_value(analysis_digest.get("selected_title"))
        or text_value(target.get("label"))
        or (
            "OMI analysis is ready"
            if english
            else "OMI分析が完了しました"
            if japanese
            else "OMI 已完成分析"
        )
    )

    backend_data_limits = generic_data_limits(
        missing=missing,
        warnings=warnings,
        response_preferences=response_preferences,
    )
    has_backend_missing = bool(text_list(missing))
    raw_observations = text_list(report.get("key_observations"))
    raw_interpretations = text_list(report.get("interpretation"))
    raw_next_checks = text_list(report.get("next_checks"))
    raw_risks = text_list(report.get("risks"))
    raw_missing_data = text_list(report.get("missing_data"))

    observations = filter_soft_data_gap_texts(raw_observations, has_backend_missing=has_backend_missing)
    interpretations = filter_soft_data_gap_texts(raw_interpretations, has_backend_missing=has_backend_missing)
    next_checks = filter_soft_data_gap_texts(raw_next_checks, has_backend_missing=has_backend_missing)
    risks = filter_soft_data_gap_texts(raw_risks, has_backend_missing=has_backend_missing)
    missing_data = raw_missing_data if has_backend_missing else []

    summary: list[str] = []
    append_unique_texts(summary, observations[:2], limit=summary_limit)
    append_unique_texts(summary, interpretations[:2], limit=summary_limit)
    if not summary and analysis_digest.get("display"):
        summary.append(str(analysis_digest["display"]))

    follow_up_checks = list(
        dict.fromkeys(next_checks + ([] if has_backend_missing else filter_soft_data_gap_texts(raw_missing_data, has_backend_missing=False)))
    )

    action_plan = [
        {
            "label": "Holding" if english else "保有中" if japanese else "已持有",
            "text": interpretations[0] if interpretations else (
                "Use the current conclusion as context first; do not treat one signal as confirmation."
                if english
                else "現在の結論はまず文脈として扱い、単一シグナルを確認済みとは見なさないでください。"
                if japanese
                else "先依目前結論觀察，不把單一訊號當成確認。"
            ),
        },
        {
            "label": "Entry" if english else "エントリー" if japanese else "想進場",
            "text": follow_up_checks[0] if follow_up_checks else (
                "Wait for the next price, volume, or key moving-average confirmation before deciding."
                if english
                else "次の価格、出来高、または主要移動平均の確認を待ってから判断してください。"
                if japanese
                else "等下一筆價格、量能或關鍵均線確認後再判斷。"
            ),
        },
        {
            "label": "Invalidation" if english else "失効" if japanese else "失效",
            "text": risks[0] if risks else (
                "Downgrade the view if price or volume weakens."
                if english
                else "価格または出来高が弱まる場合、見通しを下方修正してください。"
                if japanese
                else "若價格或量能轉弱，原本結論需要降級。"
            ),
        },
    ]
    data_limits = list(dict.fromkeys(missing_data[:3] + backend_data_limits))[:3] if has_backend_missing else backend_data_limits
    detail_report = dict(report)
    if not has_backend_missing:
        detail_report["missing_data"] = []

    answer = {
        "kind": "consumer_market_answer",
        "style": "layered_summary",
        "source": "llm_report",
        "headline": headline,
        "stance": stance,
        "stance_label": stance_label(stance, response_preferences),
        "confidence": confidence,
        "confidence_label": confidence_label(confidence, response_preferences),
        "summary": summary,
        "action_plan": action_plan,
        "risks": risks[:2],
        "data_limits": data_limits,
        "detail": consumer_detail_from_llm_report(
            detail_report,
            missing_data_label=(
                ("Data limits" if data_limits else "Next checks")
                if english
                else ("データ制約" if data_limits else "次の確認")
                if japanese
                else ("資料限制" if data_limits else "後續確認")
            ),
            response_preferences=response_preferences,
        ),
    }
    answer["text"] = consumer_text(
        answer,
        summary_limit=summary_limit,
        response_preferences=response_preferences,
    )
    return answer


WATCHLIST_RADAR_RISK_BUCKETS = answer_radar.WATCHLIST_RADAR_RISK_BUCKETS
WATCHLIST_RADAR_MOMENTUM_BUCKETS = answer_radar.WATCHLIST_RADAR_MOMENTUM_BUCKETS
watchlist_radar_rows_for_intent = answer_radar.watchlist_radar_rows_for_intent
watchlist_radar_row_text = answer_radar.watchlist_radar_row_text
watchlist_radar_bucket_summary = answer_radar.watchlist_radar_bucket_summary
build_watchlist_radar_consumer_answer = answer_radar.build_watchlist_radar_consumer_answer

def build_watchlist_consumer_answer(
    *,
    human_answer: dict[str, Any],
    overview: dict[str, Any],
    missing: list[Any],
    warnings: list[Any],
    summary_limit: int = SUMMARY_LIMIT_DEFAULT,
    response_preferences: dict[str, Any] | None = None,
) -> dict[str, Any]:
    sections = human_answer.get("sections") if isinstance(human_answer.get("sections"), list) else []
    section_map: dict[str, str] = {}
    for section in sections:
        if not isinstance(section, dict):
            continue
        label = text_value(section.get("label"))
        text = text_value(section.get("text"))
        if label and text:
            section_map[label] = text

    lines = text_list(human_answer.get("lines")) or text_list(overview.get("answer_outline"))
    headline = section_map.get("結論") or text_value(overview.get("display")) or (lines[0] if lines else "自選股整理完成")
    summary = [
        text
        for key in ("雷達", "追蹤", "等回測", "保守")
        if (text := section_map.get(key))
    ]
    if not summary:
        summary = lines[1 : 1 + summary_limit]

    action_plan = []
    if section_map.get("雷達"):
        action_plan.append({"label": "雷達", "text": section_map["雷達"]})
    action_plan.extend([
        {"label": "優先看", "text": section_map.get("追蹤") or "先看排名與量價最明確的個股。"},
        {"label": "等回測", "text": section_map.get("等回測") or "漲幅過大的標的等回測後再確認。"},
        {"label": "保守", "text": section_map.get("保守") or "弱勢或資料不足標的先降低追蹤權重。"},
    ])
    data_limits = []
    if section_map.get("資料"):
        data_limits.append(section_map["資料"])
    data_limits.extend(
        generic_data_limits(
            missing=missing,
            warnings=warnings,
            response_preferences=response_preferences,
        )
    )

    confidence = text_value(overview.get("confidence"))
    answer = {
        "kind": "consumer_market_answer",
        "style": "layered_summary",
        "source": "watchlist_overview",
        "headline": headline,
        "stance": text_value(overview.get("stance")),
        "stance_label": text_value(overview.get("stance")) or "未定",
        "confidence": confidence,
        "confidence_label": confidence_label(confidence, response_preferences),
        "summary": summary[:summary_limit],
        "action_plan": action_plan,
        "risks": [],
        "data_limits": list(dict.fromkeys(data_limits))[:3],
        "detail": text_value(human_answer.get("text")) or "\n".join(lines),
        "source_human_answer": human_answer,
    }
    answer["text"] = consumer_text(
        answer,
        summary_limit=summary_limit,
        response_preferences=response_preferences,
    )
    return answer


def build_digest_consumer_answer(
    *,
    target: dict[str, Any],
    analysis_digest: dict[str, Any],
    missing: list[Any],
    warnings: list[Any],
    summary_limit: int = SUMMARY_LIMIT_DEFAULT,
    response_preferences: dict[str, Any] | None = None,
) -> dict[str, Any]:
    english = response_is_english(response_preferences)
    japanese = response_is_japanese(response_preferences)
    confidence = text_value(analysis_digest.get("selected_confidence"))
    headline = (
        text_value(analysis_digest.get("selected_title"))
        or text_value(analysis_digest.get("display"))
        or text_value(target.get("label"))
        or (
            "OMI data summary is ready"
            if english
            else "OMIデータ整理が完了しました"
            if japanese
            else "OMI 已完成資料整理"
        )
    )
    summary = [
        text
        for text in (
            text_value(analysis_digest.get("display")),
            text_value(analysis_digest.get("selected_summary")),
        )
        if text
    ]
    scores = analysis_digest.get("scores") if isinstance(analysis_digest.get("scores"), dict) else {}
    if scores:
        score_parts = [
            f"{analysis_horizon_label(key, response_preferences)} {decision_engine.score_display(value) or '-'}"
            for key, value in scores.items()
            if value is not None
        ]
        if score_parts:
            summary.append(
                ("Score: " + ", ".join(score_parts[:4]))
                if english
                else ("スコア：" + "、".join(score_parts[:4]))
                if japanese
                else ("分數：" + "、".join(score_parts[:4]))
            )

    action_plan = [
        {
            "label": "Holding" if english else "保有中" if japanese else "已持有",
            "text": (
                "Observe with the current direction and wait for the next price-volume or indicator confirmation."
                if english
                else "現在の方向を参考にし、次の価格・出来高または指標確認を待ってください。"
                if japanese
                else "先依目前方向觀察，等待下一筆量價或指標確認。"
            ),
        },
        {
            "label": "Entry" if english else "エントリー" if japanese else "想進場",
            "text": (
                "Do not rely on one score; increase weight only after price, volume, and relative market strength align."
                if english
                else "単一スコアだけに頼らず、価格・出来高・相対的な市場強度がそろってから比重を上げてください。"
                if japanese
                else "不要只看單一評分，等價格、量能與市場相對強弱同向再提高權重。"
            ),
        },
        {
            "label": "Invalidation" if english else "失効" if japanese else "失效",
            "text": (
                "Recalculate this brief view if key moving averages or momentum weaken."
                if english
                else "主要移動平均またはモメンタムが弱まる場合、この短評を再計算してください。"
                if japanese
                else "若主要均線或動能轉弱，這份短評需要重新計算。"
            ),
        },
    ]
    answer = {
        "kind": "consumer_market_answer",
        "style": "layered_summary",
        "source": "analysis_digest",
        "headline": headline,
        "stance": None,
        "stance_label": undecided_label(response_preferences),
        "confidence": confidence,
        "confidence_label": confidence_label(confidence, response_preferences),
        "summary": list(dict.fromkeys(summary))[:summary_limit],
        "action_plan": action_plan,
        "risks": [],
        "data_limits": generic_data_limits(
            missing=missing,
            warnings=warnings,
            response_preferences=response_preferences,
        ),
        "detail": text_value(analysis_digest.get("display")) or "",
    }
    answer["text"] = consumer_text(
        answer,
        summary_limit=summary_limit,
        response_preferences=response_preferences,
    )
    return answer


def _futures_number(value: Any, *, signed: bool = False, suffix: str = "") -> str | None:
    if not isinstance(value, (int, float)):
        return None
    prefix = "+" if signed and value > 0 else ""
    if float(value).is_integer():
        rendered = f"{int(value):,}"
    else:
        rendered = f"{float(value):,.2f}".rstrip("0").rstrip(".")
    return f"{prefix}{rendered}{suffix}"


def build_tw_futures_consumer_answer(
    *,
    target: dict[str, Any],
    analysis_digest: dict[str, Any],
    missing: list[Any],
    warnings: list[Any],
    summary_limit: int = SUMMARY_LIMIT_DEFAULT,
    response_preferences: dict[str, Any] | None = None,
) -> dict[str, Any]:
    english = response_is_english(response_preferences)
    japanese = response_is_japanese(response_preferences)
    quote = analysis_digest.get("quote") if isinstance(analysis_digest.get("quote"), dict) else {}
    daily_close = analysis_digest.get("daily_close") if isinstance(analysis_digest.get("daily_close"), dict) else {}
    institutional = (
        analysis_digest.get("institutional_position")
        if isinstance(analysis_digest.get("institutional_position"), dict)
        else {}
    )
    options = (
        analysis_digest.get("options_sentiment")
        if isinstance(analysis_digest.get("options_sentiment"), dict)
        else {}
    )
    quote_price = _futures_number(quote.get("last_price") or quote.get("price"))
    quote_time = text_value(quote.get("quote_time"))
    session = text_value(quote.get("session"))
    daily_price = _futures_number(daily_close.get("close_price"))
    daily_date = text_value(daily_close.get("trade_date"))
    foreign_oi = _futures_number(institutional.get("foreign_futures_net_oi"), signed=True)
    foreign_oi_change = _futures_number(
        institutional.get("foreign_futures_net_oi_change"),
        signed=True,
    )
    pcr_volume = _futures_number(options.get("put_call_volume_ratio_pct"), suffix="%")
    pcr_oi = _futures_number(options.get("put_call_open_interest_ratio_pct"), suffix="%")

    if english:
        quote_label = "After-hours last trade" if session == "after_hours" else "Latest session trade"
        quote_line = f"{quote_label}: {quote_price or 'missing'}" + (f" ({quote_time})" if quote_time else "")
        daily_line = f"Daily K close: {daily_price or 'missing'}" + (f" ({daily_date})" if daily_date else "")
        chips_line = (
            f"Official post-close chips: foreign futures net OI {foreign_oi or 'missing'}"
            f", daily change {foreign_oi_change or 'missing'}; PCR volume {pcr_volume or 'missing'}, OI {pcr_oi or 'missing'}."
        )
        post_close_limit = "Foreign OI and Put/Call Ratio are official daily post-close data, not live night-session changes."
    elif japanese:
        quote_label = "夜間最終約定" if session == "after_hours" else "最新セッション約定"
        quote_line = f"{quote_label}：{quote_price or '欠損'}" + (f"（{quote_time}）" if quote_time else "")
        daily_line = f"日足終値：{daily_price or '欠損'}" + (f"（{daily_date}）" if daily_date else "")
        chips_line = (
            f"公式引け後需給：海外投資家先物ネットOI {foreign_oi or '欠損'}"
            f"、前日差 {foreign_oi_change or '欠損'}；PCR出来高 {pcr_volume or '欠損'}、OI {pcr_oi or '欠損'}。"
        )
        post_close_limit = "海外投資家OIとPut/Call Ratioは公式の日次引け後データで、夜間取引中のリアルタイム変化ではありません。"
    else:
        quote_label = "夜盤最後成交" if session == "after_hours" else "最新交易時段成交"
        quote_line = f"{quote_label}：{quote_price or '缺資料'}" + (f"（{quote_time}）" if quote_time else "")
        daily_line = f"日 K 收盤：{daily_price or '缺資料'}" + (f"（{daily_date}）" if daily_date else "")
        chips_line = (
            f"官方盤後籌碼：外資期貨淨未平倉 {foreign_oi or '缺資料'}"
            f"、單日變化 {foreign_oi_change or '缺資料'}；PCR 成交量 {pcr_volume or '缺資料'}、未平倉 {pcr_oi or '缺資料'}。"
        )
        post_close_limit = "外資未平倉與 Put/Call Ratio 是官方每日盤後資料，不代表目前夜盤的即時加空或回補。"

    selected_title = text_value(analysis_digest.get("selected_title"))
    selected_summary = text_value(analysis_digest.get("selected_summary"))
    label = text_value(target.get("label")) or text_value(target.get("id")) or "TXF"
    headline = f"{label}｜{selected_title}" if selected_title else label
    generic_limits = generic_data_limits(
        missing=missing,
        warnings=warnings,
        response_preferences=response_preferences,
    )
    data_limits = list(dict.fromkeys([post_close_limit, *generic_limits]))[:4]
    summary = [quote_line, daily_line, chips_line]
    action_plan = [
        {
            "label": "Technical" if english else "テクニカル" if japanese else "技術面",
            "text": selected_summary
            or (
                "Use the daily trend as background and the latest-session quote as the current price axis."
                if english
                else "日足トレンドを背景、最新セッション約定を現在の価格軸として扱います。"
                if japanese
                else "以日 K 趨勢作背景，並以最新交易時段成交作為目前價格軸。"
            ),
        },
        {
            "label": "Positioning" if english else "需給" if japanese else "籌碼",
            "text": chips_line,
        },
        {
            "label": "Invalidation" if english else "失効" if japanese else "失效",
            "text": (
                "Reassess when the latest-session quote and daily technical structure stop confirming each other."
                if english
                else "最新セッション約定と日足テクニカルが一致しなくなった場合は再評価します。"
                if japanese
                else "若最新交易時段成交與日 K 技術結構不再互相確認，需重新評估。"
            ),
        },
    ]
    confidence = text_value(analysis_digest.get("selected_confidence"))
    answer = {
        "kind": "consumer_market_answer",
        "style": "layered_summary",
        "source": "tw_futures_contract",
        "headline": headline,
        "stance": None,
        "stance_label": undecided_label(response_preferences),
        "confidence": confidence,
        "confidence_label": confidence_label(confidence, response_preferences),
        "summary": summary[:summary_limit],
        "action_plan": action_plan,
        "risks": [],
        "data_limits": data_limits,
        "detail": "\n".join(summary),
    }
    answer["text"] = consumer_text(
        answer,
        summary_limit=summary_limit,
        response_preferences=response_preferences,
    )
    return answer


def build_compact_context_consumer_answer(
    *,
    target: dict[str, Any],
    analysis_digest: dict[str, Any],
    missing: list[Any],
    warnings: list[Any],
    summary_limit: int = SUMMARY_LIMIT_DEFAULT,
    response_preferences: dict[str, Any] | None = None,
) -> dict[str, Any]:
    english = response_is_english(response_preferences)
    japanese = response_is_japanese(response_preferences)
    label = (
        text_value(target.get("label"))
        or text_value(target.get("id"))
        or target_fallback_label(response_preferences)
    )
    counts = analysis_digest.get("slot_status_counts") if isinstance(analysis_digest.get("slot_status_counts"), dict) else {}
    ready_slots = text_list(analysis_digest.get("ready_slots"))
    problem_slots = [
        item
        for item in (analysis_digest.get("problem_slots") or [])
        if isinstance(item, dict)
    ]
    key_numbers = analysis_digest.get("key_numbers") if isinstance(analysis_digest.get("key_numbers"), dict) else {}

    status_order = ("ready", "partial", "stale", "missing", "blocked", "failed", "planned")
    status_line = "、".join(
        f"{status} {counts[status]}"
        for status in status_order
        if counts.get(status)
    )
    if english:
        status_summary = f"Slot status: {status_line or 'no declared slots'}."
        ready_text = ", ".join(ready_slots[:6]) if ready_slots else "none"
        problem_text = (
            ", ".join(f"{item.get('key')}={item.get('status')}" for item in problem_slots[:6])
            if problem_slots
            else "none"
        )
        ready_summary = f"Ready: {ready_text}."
        problem_summary = f"Needs attention: {problem_text}."
        headline = f"{label} data status"
    elif japanese:
        status_summary = f"スロット状態：{status_line or '宣言済みスロットなし'}。"
        ready_text = "、".join(ready_slots[:6]) if ready_slots else "なし"
        problem_text = (
            "、".join(f"{item.get('key')}={item.get('status')}" for item in problem_slots[:6])
            if problem_slots
            else "なし"
        )
        ready_summary = f"利用可能：{ready_text}。"
        problem_summary = f"要確認：{problem_text}。"
        headline = f"{label} データ状態"
    else:
        status_summary = f"欄位狀態：{status_line or '尚未宣告欄位'}。"
        ready_text = "、".join(ready_slots[:6]) if ready_slots else "無"
        problem_text = (
            "、".join(f"{item.get('key')}={item.get('status')}" for item in problem_slots[:6])
            if problem_slots
            else "無"
        )
        ready_summary = f"可用：{ready_text}。"
        problem_summary = f"需處理：{problem_text}。"
        headline = f"{label} 資料狀態"

    number_parts = [
        f"{key}={value}"
        for key, value in list(key_numbers.items())[:8]
        if value is not None
    ]
    summary = [status_summary, ready_summary, problem_summary]
    if number_parts:
        summary.insert(1, " / ".join(number_parts))
    problem_limit = problem_summary if problem_slots else None
    generic_limits = generic_data_limits(
        missing=missing,
        warnings=warnings,
        response_preferences=response_preferences,
    )
    data_limits = list(dict.fromkeys([item for item in [problem_limit, *generic_limits] if item]))[:4]
    raw_next_fill = next(
        (text_value(item.get("next_fill")) for item in problem_slots if text_value(item.get("next_fill"))),
        "",
    )
    next_fill = (
        raw_next_fill
        if english
        else "欠損または遅延スロットは宣言済みのrefresh/provider経路で補完します。"
        if japanese
        else "缺失或過期欄位應走已宣告的 refresh/provider 路徑補齊。"
    )
    if english:
        action_plan = [
            {"label": "Available", "text": ready_text},
            {"label": "Gaps", "text": problem_text},
            {"label": "Next", "text": next_fill or "Use the declared refresh/provider path for missing or stale slots."},
        ]
    elif japanese:
        action_plan = [
            {"label": "利用可能", "text": ready_text},
            {"label": "不足", "text": problem_text},
            {"label": "次", "text": next_fill or "欠損または遅延スロットは宣言済みのrefresh/provider経路で補完します。"},
        ]
    else:
        action_plan = [
            {"label": "可用", "text": ready_text},
            {"label": "缺口", "text": problem_text},
            {"label": "下一步", "text": next_fill or "缺失或過期欄位應走已宣告的 refresh/provider 路徑補齊。"},
        ]
    confidence = text_value(analysis_digest.get("selected_confidence"))
    answer = {
        "kind": "consumer_market_answer",
        "style": "context_status_summary",
        "source": "compact_context_contract",
        "headline": headline,
        "stance": None,
        "stance_label": undecided_label(response_preferences),
        "confidence": confidence,
        "confidence_label": confidence_label(confidence, response_preferences),
        "summary": summary[:summary_limit],
        "action_plan": action_plan,
        "risks": [],
        "data_limits": data_limits,
        "detail": "\n".join(summary),
    }
    answer["text"] = consumer_text(
        answer,
        summary_limit=summary_limit,
        response_preferences=response_preferences,
    )
    return answer


def _broker_branch_rows_text(rows: Any, *, empty_text: str) -> str:
    if not isinstance(rows, list):
        return empty_text
    labels: list[str] = []
    for row in rows[:3]:
        if not isinstance(row, dict):
            continue
        branch = text_value(row.get("branch_name")) or text_value(row.get("branch_code"))
        net_lots = row.get("net_lots")
        if branch:
            labels.append(f"{branch}（淨額 {net_lots} 張）" if net_lots is not None else branch)
    return "、".join(labels) or empty_text


def _quote_price_text(value: Any, *, market: str, english: bool, japanese: bool) -> str:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return "unavailable" if english else "データなし" if japanese else "無資料"
    decimals = 2 if market.upper() in {"US", "NYSE", "NASDAQ"} else 2
    rendered = f"{number:,.{decimals}f}".rstrip("0").rstrip(".")
    if english:
        return f"{rendered} USD" if market.upper() in {"US", "NYSE", "NASDAQ"} else f"TWD {rendered}"
    if japanese:
        return f"{rendered}米ドル" if market.upper() in {"US", "NYSE", "NASDAQ"} else f"{rendered}台湾ドル"
    return f"{rendered} 美元" if market.upper() in {"US", "NYSE", "NASDAQ"} else f"{rendered} 元"


def _us_quote_time_text(value: Any, *, english: bool, japanese: bool) -> str | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return value
    if parsed.tzinfo is None:
        return value
    market_time = parsed.astimezone(ZoneInfo("America/New_York"))
    taipei_time = parsed.astimezone(ZoneInfo("Asia/Taipei"))
    market_label = market_time.strftime("%Y-%m-%d %H:%M %Z")
    taipei_label = taipei_time.strftime("%Y-%m-%d %H:%M")
    if english:
        return f"{market_label} / {taipei_label} Asia/Taipei"
    if japanese:
        return f"{market_label}／台北時間 {taipei_label}"
    return f"{market_label}／台北時間 {taipei_label}"


def _auction_acquisition_text(
    outcome: dict[str, Any], *, english: bool, japanese: bool,
) -> str:
    """Render canonical per-capability reconciliation without inferring IO."""
    def localized(zh: str, en: str, ja: str) -> str:
        return en if english else ja if japanese else zh

    receipt = outcome.get("primary_reader_acquisition") or {}
    if outcome.get("provider_fetch_attempted") is True:
        providers = receipt.get("providers_attempted") or [
            item.get("provider") for item in outcome.get("primary_reader_provider_attempts") or []
            if isinstance(item, dict) and item.get("provider")
        ]
        source = ", ".join(dict.fromkeys(providers)) or "unknown"
        status = receipt.get("status")
        if status == "completed" or outcome.get("provider_succeeded") is True:
            return localized(f"本次已查詢來源 {source}，取得程序完成。", f"Source {source} was queried; acquisition completed.", f"今回の取得元 {source} への照会は完了しました。")
        if status == "partial":
            return localized(f"本次已查詢來源 {source}，取得結果不完整（partial）。", f"Source {source} was queried; acquisition was partial.", f"今回の取得元 {source} への照会結果は一部のみです（partial）。")
        if status in {"failed", "unavailable"}:
            return localized(f"本次已嘗試查詢來源 {source}，取得失敗（{status}）。", f"Source {source} was queried; acquisition failed ({status}).", f"今回の取得元 {source} への照会は失敗しました（{status}）。")
        return localized(f"本次已嘗試查詢來源 {source}，取得結果尚未確認。", f"Source {source} was queried; the acquisition outcome is unverified.", f"今回の取得元 {source} への照会結果は未確認です。")
    if receipt.get("status") == "unverified" or outcome.get("reconciliation") == "acquisition_outcome_unverified":
        return localized("已提出更新要求，但缺少取得回執；無法確認是否查詢來源或取得結果。", "Refresh was requested, but the acquisition receipt is missing; provider access and outcome are unverified.", "更新要求はありますが取得記録がなく、取得元への照会と結果は未確認です。")
    if outcome.get("refresh_requested") is True or outcome.get("provider_fetch_requested") is True:
        if outcome.get("refresh_allowed") is False:
            return localized("已要求更新，但政策不允許執行；本次未查詢來源。", "Refresh was requested but policy denied execution; the provider was not queried.", "更新要求はポリシーにより実行されず、今回は取得元に照会していません。")
        return localized("已要求更新，但本次未執行來源查詢。", "Refresh was requested, but no provider query was executed.", "更新要求はありますが、今回は取得元への照会を実行していません。")
    if outcome.get("not_attempted_reason") == "refresh_not_requested":
        return localized("本次未要求更新，未查詢來源；不能據此判定來源沒有資料。", "No refresh was requested and the provider was not queried; this does not establish that the provider has no data.", "今回は更新を要求せず、取得元に照会していません。取得元にデータがないとは判断できません。")
    return localized("本次來源查詢狀態未確認。", "Provider query status is unverified.", "今回の取得元への照会状況は未確認です。")


def build_quote_consumer_answer(
    *,
    target: dict[str, Any],
    analysis_digest: dict[str, Any],
    missing: list[Any],
    warnings: list[Any],
    summary_limit: int,
    response_preferences: dict[str, Any] | None,
    auction_quality: dict[str, Any] | None = None,
    auction_reconciliation: dict[str, Any] | None = None,
) -> dict[str, Any]:
    compact = (
        analysis_digest.get("compact_evidence")
        if isinstance(analysis_digest.get("compact_evidence"), dict)
        else {}
    )
    quote = compact.get("quote") if isinstance(compact.get("quote"), dict) else {}
    label = text_value(target.get("label")) or text_value(target.get("id")) or target_fallback_label(response_preferences)
    market = str(target.get("market") or compact.get("target", {}).get("market") or "TW")
    price = quote.get("price") if quote.get("price") is not None else quote.get("last_price")
    trade_date = quote.get("trade_date") or quote.get("quote_time") or analysis_digest.get("as_of")
    freshness = quote.get("freshness") if isinstance(quote.get("freshness"), dict) else {}
    is_realtime = bool(quote.get("is_realtime"))
    quote_semantics = str(quote.get("quote_semantics") or "").strip().lower()
    english = response_is_english(response_preferences)
    japanese = response_is_japanese(response_preferences)
    price_text = _quote_price_text(price, market=market, english=english, japanese=japanese)
    auction = compact.get("auction")
    if isinstance(auction, dict):
        quality = auction_quality or {}
        freshness_status = quality.get("freshness_status") or (auction.get("freshness") or {}).get("status")
        stale = freshness_status == "stale"
        price = auction.get("indicative_match_price") if auction.get("indicative_match_available") else None
        price_text = _quote_price_text(price, market=market, english=english, japanese=japanese)
        reference = auction.get("change_reference") or {}
        reference_label = ("prior close" if english else "前日終値" if japanese else "昨收") if reference.get("type") == "prior_regular_close" else ("exchange/provider reference" if english else "取引所・配信元の基準値" if japanese else "交易所／來源參考價（未確認為昨收）")
        title = "Indicative auction" if english else "板寄せ参考値" if japanese else "試搓參考"
        if stale:
            title = "Expired indicative observation" if english else "期限切れの板寄せ観測" if japanese else "已過期試搓觀測"
        disclaimer = ("Provisional indication, not an actual trade; not usable for trading decisions or execution." if english
                      else "暫定参考値であり実約定ではありません。売買判断・執行には利用できません。" if japanese
                      else "試搓是暫定參考，並非正式成交；不可用於交易決策或執行。")
        basis = _quote_price_text(reference.get("price"), market=market, english=english, japanese=japanese)
        change = reference.get("auction_change")
        pct = reference.get("auction_change_pct")
        comparison = f"{reference_label}: {basis}; " + (
            f"{change:+.2f} ({pct:+.2f}%)" if isinstance(change, (int, float)) and isinstance(pct, (int, float))
            else "unavailable" if english else "比較不可" if japanese else "漲跌比較無可用證據"
        )
        acquisition = _auction_acquisition_text(auction_reconciliation or {}, english=english, japanese=japanese)
        if stale:
            observation = ("Cached observation is expired, not current indicative evidence." if english else "キャッシュの観測は期限切れで、現在の参考値ではありません。" if japanese else "快取觀測已過期，不代表目前試搓。")
        elif price is None:
            if (auction_reconciliation or {}).get("provider_succeeded") is True and auction.get("indicative_match_available") is False:
                observation = ("This acquisition produced no eligible indicative match price; an order book does not establish a match." if english else "今回の取得では適格な参考約定価格がなく、板情報から約定価格は推定できません。" if japanese else "本次取得未提供符合條件的試搓撮合價；有委託簿也不代表有試搓撮合。")
            elif (auction_reconciliation or {}).get("provider_succeeded") is True:
                observation = ("The indicative match price is unverified in this evidence; completed acquisition alone does not establish a match or its absence." if english else "今回の証拠では参考約定価格は未確認です。取得完了だけでは約定の有無を判断できません。" if japanese else "目前證據中的試搓撮合價未確認；取得完成不代表已確認撮合價或確認沒有撮合。")
            else:
                observation = ("The cache has no eligible current indicative observation." if english else "キャッシュに適格な現在の参考値がありません。" if japanese else "快取沒有符合條件的目前試搓觀測。")
        else:
            observation = disclaimer
        lines = [f"{observation} {acquisition}",
                 f"as_of: {auction.get('auction_time') or quality.get('event_time') or 'unknown'}; status: {freshness_status or auction.get('status') or 'unknown'}; source: {auction.get('provider') or 'unknown'}/{auction.get('source') or 'unknown'}",
                 comparison]
        answer = {"kind": "consumer_market_answer", "style": "quote_auction_summary", "source": "quote.auction",
                  "headline": f"{label} {title}: {price_text}", "summary": lines, "detail": "\n".join(lines),
                  "data_limits": [disclaimer, *generic_data_limits(missing=missing, warnings=warnings, response_preferences=response_preferences)],
                  "confidence": "low", "stance": None, "action_plan": [], "scenarios": [], "risks": [], "counter_evidence": []}
        answer["text"] = consumer_text(answer, summary_limit=summary_limit, response_preferences=response_preferences)
        return answer
    us_time_text = (
        _us_quote_time_text(
            quote.get("quote_time"),
            english=english,
            japanese=japanese,
        )
        if market.upper() in {"US", "NYSE", "NASDAQ"}
        else None
    )
    if quote_semantics == "historical_regular_session_close":
        if english:
            headline = f"{label} {trade_date or 'requested date'} regular-session close: {price_text}"
            snapshot = (
                f"US exchange trade date {trade_date or 'unknown'}"
                f"{f'; scheduled close time {us_time_text}' if us_time_text else ''}. "
                "This is a historical close, not an intraday or after-hours quote."
            )
        elif japanese:
            headline = f"{label} {trade_date or '指定日'} 通常取引終値：{price_text}"
            snapshot = (
                f"米国市場の取引日 {trade_date or '不明'}"
                f"{f'、通常取引の予定終了時刻 {us_time_text}' if us_time_text else ''}。"
                "過去の通常取引終値で、時間外取引価格ではありません。"
            )
        else:
            headline = f"{label} {trade_date or '指定日'} 美股正常盤收盤價為 {price_text}"
            snapshot = (
                f"美股交易日 {trade_date or '不明'}"
                f"{f'；正常盤排定收盤時間 {us_time_text}' if us_time_text else ''}。"
                "這是歷史正常盤收盤價，不是盤中或盤後成交價。"
            )
        if quote.get("current_session_phase") in {"market_closed", "post_close"}:
            closed_text = (
                "The US market is currently closed. " if english
                else "現在、米国市場は閉場しています。" if japanese
                else "目前美股市場已關閉。"
            )
            snapshot = closed_text + snapshot
    elif quote_semantics in {
        "after_hours_last_trade",
        "pre_market_last_trade",
        "regular_session_last_trade",
        "regular_session_close",
    }:
        session_labels = {
            "after_hours_last_trade": ("after-hours last trade", "時間外取引の直近値", "盤後最近成交價"),
            "pre_market_last_trade": ("pre-market last trade", "市場前取引の直近値", "盤前最近成交價"),
            "regular_session_last_trade": ("regular-session last trade", "通常取引の直近値", "正常盤最近成交價"),
            "regular_session_close": ("latest regular-session close", "直近の通常取引終値", "最近正常盤收盤價"),
        }
        session_label = session_labels[quote_semantics][
            0 if english else 1 if japanese else 2
        ]
        headline = f"{label} {session_label}: {price_text}" if english else f"{label} {session_label}：{price_text}"
        if english:
            snapshot = (
                f"US exchange trade date {trade_date or 'unknown'}"
                f"{f'; quote time {us_time_text}' if us_time_text else ''}."
            )
        elif japanese:
            snapshot = (
                f"米国市場の取引日 {trade_date or '不明'}"
                f"{f'、時刻 {us_time_text}' if us_time_text else ''}。"
            )
        else:
            snapshot = (
                f"美股交易日 {trade_date or '不明'}"
                f"{f'；報價時間 {us_time_text}' if us_time_text else ''}。"
            )
    elif english:
        headline = f"{label} latest quote: {price_text}"
        snapshot = (
            f"As of {trade_date or 'unknown'}; {'real-time quote' if is_realtime else 'market snapshot, not a real-time quote'}."
        )
    elif japanese:
        headline = f"{label} 最新価格：{price_text}"
        snapshot = f"時点：{trade_date or '不明'}。{'リアルタイム' if is_realtime else '市場スナップショット（リアルタイムではありません）'}。"
    else:
        headline = f"{label} 最近價格為 {price_text}"
        snapshot = f"資料時間 {trade_date or '不明'}；目前為{'即時報價' if is_realtime else '市場快照，非即時報價'}。"
    if (
        quote_semantics in {"after_hours_last_trade", "pre_market_last_trade"}
        and quote.get("regular_session_close") is not None
    ):
        regular_close_text = _quote_price_text(
            quote.get("regular_session_close"),
            market=market,
            english=english,
            japanese=japanese,
        )
        if english:
            snapshot += f" The regular-session close was {regular_close_text}."
        elif japanese:
            snapshot += f" 通常取引終値は {regular_close_text} です。"
        else:
            snapshot += f" 同交易日正常盤收盤價為 {regular_close_text}。"
    data_limits = generic_data_limits(
        missing=missing,
        warnings=warnings,
        response_preferences=response_preferences,
    )
    if quote.get("quote_time_basis") == "scheduled_regular_session_close":
        data_limits = [
            *data_limits,
            (
                "Close time uses the regular US 16:00 exchange schedule; special "
                "early-close sessions are not modeled."
                if english
                else "終値時刻は米国市場の通常 16:00 スケジュール換算で、特別短縮取引日は未反映です。"
                if japanese
                else "收盤時間依美股正常盤 16:00 排程換算；特殊提早收盤日尚未建模。"
            ),
        ]
    if freshness.get("status") == "stale":
        data_limits = [
            *data_limits,
            "Quote evidence is stale." if english else "報價データは古くなっています。" if japanese else "報價資料已過期。",
        ]
    answer = {
        "kind": "consumer_market_answer",
        "style": "quote_summary",
        "source": "compact_evidence.quote",
        "headline": headline,
        "stance": None,
        "stance_label": undecided_label(response_preferences),
        "confidence": "high" if price is not None and freshness.get("status") != "stale" else "low",
        "confidence_label": confidence_label(
            "high" if price is not None and freshness.get("status") != "stale" else "low",
            response_preferences,
        ),
        "summary": [snapshot][:summary_limit],
        "action_plan": [],
        "scenarios": [],
        "counter_evidence": [],
        "risks": [],
        "data_limits": list(dict.fromkeys(data_limits)),
        "detail": snapshot,
    }
    answer["text"] = consumer_text(
        answer,
        summary_limit=summary_limit,
        response_preferences=response_preferences,
    )
    return answer


def build_broker_branch_consumer_answer(
    *,
    target: dict[str, Any],
    analysis_digest: dict[str, Any],
    missing: list[Any],
    warnings: list[Any],
    summary_limit: int,
    response_preferences: dict[str, Any] | None,
) -> dict[str, Any]:
    compact = analysis_digest.get("compact_evidence") if isinstance(analysis_digest.get("compact_evidence"), dict) else {}
    chips = compact.get("chips") if isinstance(compact.get("chips"), dict) else {}
    broker = chips.get("broker_branch") if isinstance(chips.get("broker_branch"), dict) else {}
    label = text_value(target.get("label")) or text_value(target.get("id")) or target_fallback_label(response_preferences)
    available_days = broker.get("available_days")
    requested_days = broker.get("requested_days")
    trade_date = broker.get("trade_date")
    english = response_is_english(response_preferences)
    japanese = response_is_japanese(response_preferences)
    if english:
        headline = f"{label} broker-branch flow"
        coverage = f"Coverage: {available_days or 0}/{requested_days or 0} trading days; latest {trade_date or 'unavailable'}."
        empty_text = "No branch rows available"
        buy_label, sell_label = "Top net buyers", "Top net sellers"
    elif japanese:
        headline = f"{label} 証券会社支店別フロー"
        coverage = f"対象期間：{available_days or 0}/{requested_days or 0}営業日、最新 {trade_date or 'データなし'}。"
        empty_text = "支店データなし"
        buy_label, sell_label = "主要買い越し支店", "主要売り越し支店"
    else:
        headline = f"{label} 分點主要買賣方"
        coverage = f"涵蓋 {available_days or 0}/{requested_days or 0} 個交易日；最新日期 {trade_date or '無資料'}。"
        empty_text = "無可用分點資料"
        buy_label, sell_label = "主要買超分點", "主要賣超分點"
    buy_text = _broker_branch_rows_text(broker.get("buy_top"), empty_text=empty_text)
    sell_text = _broker_branch_rows_text(broker.get("sell_top"), empty_text=empty_text)
    answer = {
        "kind": "consumer_market_answer",
        "style": "broker_branch_summary",
        "source": "compact_evidence.chips.broker_branch",
        "headline": headline,
        "stance": None,
        "stance_label": undecided_label(response_preferences),
        "confidence": "medium" if broker.get("buy_top") or broker.get("sell_top") else "low",
        "confidence_label": confidence_label(
            "medium" if broker.get("buy_top") or broker.get("sell_top") else "low",
            response_preferences,
        ),
        "summary": [coverage, f"{buy_label}：{buy_text}", f"{sell_label}：{sell_text}"][:summary_limit],
        "action_plan": [],
        "risks": [],
        "data_limits": generic_data_limits(
            missing=missing,
            warnings=warnings,
            response_preferences=response_preferences,
        ),
        "detail": "\n".join([coverage, f"{buy_label}：{buy_text}", f"{sell_label}：{sell_text}"]),
    }
    answer["text"] = consumer_text(
        answer,
        summary_limit=summary_limit,
        response_preferences=response_preferences,
    )
    return answer


def _nested_price(container: dict[str, Any], *path: str) -> Any:
    value: Any = container
    for key in path:
        if not isinstance(value, dict):
            return None
        value = value.get(key)
    if isinstance(value, dict):
        return value.get("price")
    return value


def _compact_number(value: Any, *, signed: bool = False) -> str | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    prefix = "+" if signed and value > 0 else ""
    if float(value).is_integer():
        return f"{prefix}{int(value):,}"
    return f"{prefix}{float(value):,.2f}".rstrip("0").rstrip(".")


def build_multi_domain_stock_consumer_answer(
    *,
    target: dict[str, Any],
    analysis_digest: dict[str, Any],
    missing: list[Any],
    warnings: list[Any],
    summary_limit: int,
    response_preferences: dict[str, Any] | None,
) -> dict[str, Any]:
    compact = (
        analysis_digest.get("compact_evidence")
        if isinstance(analysis_digest.get("compact_evidence"), dict)
        else {}
    )
    quote = compact.get("quote") if isinstance(compact.get("quote"), dict) else {}
    technical = (
        compact.get("technical")
        if isinstance(compact.get("technical"), dict)
        else {}
    )
    technical_analysis = (
        technical.get("analysis")
        if isinstance(technical.get("analysis"), dict)
        else {}
    )
    levels = (
        technical.get("levels")
        if isinstance(technical.get("levels"), dict)
        else {}
    )
    chips = compact.get("chips") if isinstance(compact.get("chips"), dict) else {}
    institutional = (
        chips.get("institutional")
        if isinstance(chips.get("institutional"), dict)
        else {}
    )
    margin = chips.get("margin") if isinstance(chips.get("margin"), dict) else {}
    broker = (
        chips.get("broker_branch")
        if isinstance(chips.get("broker_branch"), dict)
        else {}
    )
    label = (
        text_value(target.get("label"))
        or text_value(target.get("id"))
        or target_fallback_label(response_preferences)
    )
    market = str(target.get("market") or "TW")
    price = (
        quote.get("price")
        if quote.get("price") is not None
        else quote.get("last_price")
    )
    quote_time = (
        quote.get("quote_time")
        or quote.get("trade_date")
        or analysis_digest.get("as_of")
    )
    technical_summary = (
        text_value(technical_analysis.get("selected_summary"))
        or text_value(analysis_digest.get("selected_summary"))
    )
    preferred_low = _nested_price(levels, "entry", "preferred_zone", "low")
    preferred_high = _nested_price(levels, "entry", "preferred_zone", "high")
    if preferred_low is None or preferred_high is None:
        preferred_low = _nested_price(
            levels,
            "entry",
            "aggressive_zone",
            "low",
        )
        preferred_high = _nested_price(
            levels,
            "entry",
            "aggressive_zone",
            "high",
        )
    breakout = _nested_price(levels, "entry", "breakout_confirm_above")
    invalidation = _nested_price(levels, "risk", "technical_invalidation")
    foreign_net = institutional.get("foreign_investor_net")
    institutional_net = institutional.get("total_institutional_net")
    margin_balance = margin.get("margin_today_balance")
    short_balance = margin.get("short_today_balance")
    buy_text = _broker_branch_rows_text(
        broker.get("buy_top"),
        empty_text="none",
    )
    sell_text = _broker_branch_rows_text(
        broker.get("sell_top"),
        empty_text="none",
    )
    english = response_is_english(response_preferences)
    japanese = response_is_japanese(response_preferences)
    price_text = _quote_price_text(
        price,
        market=market,
        english=english,
        japanese=japanese,
    )
    support_text = (
        f"{_compact_number(preferred_low)}–{_compact_number(preferred_high)}"
        if preferred_low is not None and preferred_high is not None
        else None
    )
    breakout_text = _compact_number(breakout)
    invalidation_text = _compact_number(invalidation)
    foreign_text = _compact_number(foreign_net, signed=True)
    institutional_text = _compact_number(institutional_net, signed=True)
    margin_text = _compact_number(margin_balance)
    short_text = _compact_number(short_balance)

    if english:
        headline = f"{label} multi-domain summary"
        price_line = f"Price: {price_text}; data time {quote_time or 'unknown'}."
        technical_line = (
            f"Technical: {technical_summary or 'no directional summary'}"
            f"; pullback zone {support_text or 'unavailable'}"
            f"; breakout confirmation {breakout_text or 'unavailable'}"
            f"; invalidation {invalidation_text or 'unavailable'}."
        )
        chips_line = (
            f"Flows: foreign net {foreign_text or 'unavailable'}, total institutional "
            f"net {institutional_text or 'unavailable'}; margin balance "
            f"{margin_text or 'unavailable'}, short balance {short_text or 'unavailable'}."
        )
        broker_line = (
            f"Broker branches ({broker.get('trade_date') or 'unknown'}): "
            f"buyers {buy_text}; sellers {sell_text}."
        )
    elif japanese:
        headline = f"{label} 複合サマリー"
        price_line = f"価格：{price_text}、データ時刻 {quote_time or '不明'}。"
        technical_line = (
            f"テクニカル：{technical_summary or '方向性サマリーなし'}"
            f"；押し目帯 {support_text or '欠損'}"
            f"；上抜け確認 {breakout_text or '欠損'}"
            f"；失効水準 {invalidation_text or '欠損'}。"
        )
        chips_line = (
            f"需給：海外投資家ネット {foreign_text or '欠損'}、機関合計 "
            f"{institutional_text or '欠損'}；信用買い残 {margin_text or '欠損'}、"
            f"空売り残 {short_text or '欠損'}。"
        )
        broker_line = (
            f"証券会社支店（{broker.get('trade_date') or '不明'}）："
            f"買い {buy_text}；売り {sell_text}。"
        )
    else:
        headline = f"{label} 綜合摘要"
        price_line = f"價格：{price_text}；資料時間 {quote_time or '不明'}。"
        technical_line = (
            f"技術面：{technical_summary or '缺方向摘要'}"
            f"；回測區 {support_text or '缺資料'}"
            f"；突破確認 {breakout_text or '缺資料'}"
            f"；技術失效 {invalidation_text or '缺資料'}。"
        )
        chips_line = (
            f"法人與融資券：外資淨額 {foreign_text or '缺資料'}、法人合計 "
            f"{institutional_text or '缺資料'}；融資餘額 {margin_text or '缺資料'}、"
            f"融券餘額 {short_text or '缺資料'}。"
        )
        broker_line = (
            f"分點（{broker.get('trade_date') or '不明'}）："
            f"買方 {buy_text}；賣方 {sell_text}。"
        )

    summary = [
        price_line,
        technical_line,
        f"{chips_line} {broker_line}",
    ]
    confidence = (
        text_value(technical_analysis.get("selected_confidence"))
        or text_value(analysis_digest.get("selected_confidence"))
        or "medium"
    )
    answer = {
        "kind": "consumer_market_answer",
        "style": "multi_domain_stock_summary",
        "source": "compact_evidence.multi_domain",
        "headline": headline,
        "stance": None,
        "stance_label": undecided_label(response_preferences),
        "confidence": confidence,
        "confidence_label": confidence_label(confidence, response_preferences),
        "summary": summary[:summary_limit],
        "action_plan": [],
        "scenarios": [],
        "counter_evidence": [],
        "risks": [],
        "data_limits": generic_data_limits(
            missing=missing,
            warnings=warnings,
            response_preferences=response_preferences,
        ),
        "detail": "\n".join([price_line, technical_line, chips_line, broker_line]),
    }
    answer["text"] = consumer_text(
        answer,
        summary_limit=summary_limit,
        response_preferences=response_preferences,
    )
    return answer


def build_market_breadth_consumer_answer(
    *,
    target: dict[str, Any],
    analysis_digest: dict[str, Any],
    missing: list[Any],
    warnings: list[Any],
    summary_limit: int,
    response_preferences: dict[str, Any] | None,
    auction_intent: bool = False,
) -> dict[str, Any]:
    breadth = (
        analysis_digest.get("breadth")
        if isinstance(analysis_digest.get("breadth"), dict)
        else {}
    )
    session = breadth.get("session_phase") or breadth.get("market_session")
    preopen = session in {"preopen", "preopen_pending", "pre_open", "opening_auction"} or (not session and breadth.get("status") == "pending")
    if auction_intent or preopen:
        # Select the canonical indicative lane without rewriting actual breadth.
        auction = breadth.get("auction_breadth")
        auction = auction if isinstance(auction, dict) else {}
        english = response_is_english(response_preferences)
        japanese = response_is_japanese(response_preferences)
        unavailable = "unavailable" if english else "データなし" if japanese else "無資料"

        def count(value: Any) -> str:
            return str(value) if type(value) is int and value >= 0 else unavailable

        disclaimer = (
            "Provisional auction indications, not actual trades; decision_usable=false."
            if english else "板寄せ参考値は暫定値であり、実約定ではありません。decision_usable=false。"
            if japanese else "試搓為 provisional 暫定觀測，並非正式成交；decision_usable=false。"
        )
        summary = [disclaimer]
        if preopen:
            summary[0] = ("Formal trading has not started. " if english else "通常取引はまだ始まっていません。" if japanese else "正式成交尚未開始，實際成交漲跌家數尚不適用。") + disclaimer
        markets = auction.get("markets")
        components = markets if isinstance(markets, dict) and markets else {"TW": auction}
        for market, component in components.items():
            if not isinstance(component, dict):
                continue
            status = str(component.get("status") or "missing")
            usable_counts = status in {"provisional", "partial", "stale"}
            values = [count(component.get(key)) if usable_counts else unavailable
                      for key in ("advance_count", "decline_count", "unchanged_count")]
            labels = ("advancers / decliners / unchanged" if english
                      else "上昇 / 下落 / 変わらず" if japanese else "上漲 / 下跌 / 持平")
            coverage_label = "coverage" if english else "取得範囲" if japanese else "覆蓋"
            advance, decline = component.get("advance_count"), component.get("decline_count")
            direction = ""
            if (usable_counts and type(advance) is int and type(decline) is int
                    and advance >= 0 and decline >= 0):
                direction = (
                    "more advancers" if advance > decline else "more decliners" if decline > advance else "balanced"
                ) if english else (
                    "上昇優勢" if advance > decline else "下落優勢" if decline > advance else "拮抗"
                ) if japanese else (
                    "上漲家數較多" if advance > decline else "下跌家數較多" if decline > advance else "漲跌家數相同"
                )
            summary.append(
                f"{market} {labels}：{' / '.join(values)}；{coverage_label} "
                f"{count(component.get('coverage_count'))} / {count(component.get('universe_count'))}；"
                f"status={status}；as_of={component.get('as_of') or unavailable}；{direction}"
            )
        status = str(auction.get("status") or "missing")
        missing_markets = auction.get("missing_markets")
        coverage_limits = (
            [f"auction_breadth.missing_markets={', '.join(str(market) for market in missing_markets)}"]
            if isinstance(missing_markets, list) and missing_markets else []
        )
        headline = ("Auction breadth" if english else "板寄せの市場の広がり" if japanese else "台股試搓廣度")
        answer = {
            "kind": "consumer_market_answer", "style": "market_breadth_summary",
            "source": "analysis_digest.breadth.auction_breadth",
            "headline": f"{headline}（{status}）", "stance": "insufficient_data",
            "stance_label": stance_label("insufficient_data", response_preferences),
            "confidence": "low", "confidence_label": confidence_label("low", response_preferences),
            "summary": summary[:summary_limit], "detail": "\n".join(summary),
            "action_plan": [], "scenarios": [], "counter_evidence": [], "risks": [],
            "data_limits": generic_data_limits(
                missing=missing, warnings=[disclaimer, *warnings, f"auction_breadth.status={status}", *coverage_limits],
                response_preferences=response_preferences,
            ),
        }
        answer["text"] = consumer_text(answer, summary_limit=summary_limit, response_preferences=response_preferences)
        return answer
    advance = breadth.get("advance_count")
    decline = breadth.get("decline_count")
    unchanged = breadth.get("unchanged_count")
    limit_up = breadth.get("limit_up_count")
    limit_down = breadth.get("limit_down_count")
    breadth_status = text_value(breadth.get("status")) or "unknown"
    decision_usable = bool(
        breadth.get("decision_usable") is True and breadth_status == "ready"
    )
    directional_total = (
        advance + decline
        if isinstance(advance, int) and isinstance(decline, int)
        else 0
    )
    decline_ratio = decline / directional_total if directional_total else None
    advance_ratio = advance / directional_total if directional_total else None
    if breadth_status == "pending":
        stance = "insufficient_data"
        direction_key = "pending"
    elif decline_ratio is not None and decline_ratio >= 0.6:
        stance = "bearish"
        direction_key = "weak" if decision_usable else "limited_weak"
    elif advance_ratio is not None and advance_ratio >= 0.6:
        stance = "bullish"
        direction_key = "strong" if decision_usable else "limited_strong"
    elif directional_total:
        stance = "mixed"
        direction_key = "mixed"
    else:
        stance = "insufficient_data"
        direction_key = "missing"

    english = response_is_english(response_preferences)
    japanese = response_is_japanese(response_preferences)
    label = text_value(target.get("label")) or "台股市場"
    unavailable = "unavailable" if english else "データなし" if japanese else "無資料"

    def breadth_count(value: Any) -> str:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return unavailable
        if isinstance(value, float) and not value.is_integer():
            return f"{value:,.2f}".rstrip("0").rstrip(".")
        return f"{int(value):,}"

    advance_text = breadth_count(advance)
    decline_text = breadth_count(decline)
    unchanged_text = breadth_count(unchanged)
    limit_up_text = breadth_count(limit_up)
    limit_down_text = breadth_count(limit_down)
    if english:
        direction = {
            "weak": "clearly weak",
            "strong": "clearly strong",
            "mixed": "mixed",
            "missing": "unavailable",
            "pending": "pending the regular session",
            "limited_weak": "weak within partial coverage",
            "limited_strong": "strong within partial coverage",
        }[direction_key]
        headline = f"{label} breadth is {direction}"
        counts = f"Advancers {advance_text}, decliners {decline_text}, unchanged {unchanged_text}."
        limits_line = f"Limit-up {limit_up_text}, limit-down {limit_down_text}."
    elif japanese:
        direction = {
            "weak": "明確に弱い",
            "strong": "明確に強い",
            "mixed": "まちまち",
            "missing": "データ不足",
            "pending": "通常取引開始待ち",
            "limited_weak": "一部範囲では弱い（データ不完全）",
            "limited_strong": "一部範囲では強い（データ不完全）",
        }[direction_key]
        headline = f"{label}の市場の広がりは{direction}です"
        counts = f"上昇 {advance_text}、下落 {decline_text}、変わらず {unchanged_text}。"
        limits_line = f"ストップ高 {limit_up_text}、ストップ安 {limit_down_text}。"
    else:
        direction = {
            "weak": "明顯偏弱",
            "strong": "明顯偏強",
            "mixed": "多空分歧",
            "missing": "資料不足",
            "pending": "尚待正式開盤",
            "limited_weak": "已覆蓋部分偏弱（資料不完整）",
            "limited_strong": "已覆蓋部分偏強（資料不完整）",
        }[direction_key]
        headline = f"{label}市場廣度{direction}"
        counts = f"上漲 {advance_text}、下跌 {decline_text}、持平 {unchanged_text}。"
        limits_line = f"漲停 {limit_up_text}、跌停 {limit_down_text}。"
    summary = [counts]
    if limit_up is not None or limit_down is not None:
        summary.append(limits_line)
    scope_label = text_value(breadth.get("label"))
    if scope_label:
        summary.append(scope_label)
    contract_warnings = list(warnings)
    if not decision_usable:
        if english:
            contract_warnings.append(
                "Regular-session breadth is pending; auction indicative prices "
                "are not actual trades."
                if breadth_status == "pending"
                else "Market breadth is not decision-usable; direction is limited "
                "to the reported coverage."
            )
        elif japanese:
            contract_warnings.append(
                "通常取引の市場の広がりは開始待ちです。板寄せ参考値は実約定ではありません。"
                if breadth_status == "pending"
                else "市場の広がりは意思決定に使える状態ではなく、方向は取得範囲に限定されます。"
            )
        else:
            contract_warnings.append(
                "正式市場廣度資料尚待開盤；試撮參考價不可視為實際成交。"
                if breadth_status == "pending"
                else "市場廣度資料尚未達 decision-usable；方向只代表已覆蓋範圍。"
            )
        stance = "insufficient_data"
    confidence = "high" if decision_usable and directional_total else "low"
    answer = {
        "kind": "consumer_market_answer",
        "style": "market_breadth_summary",
        "source": "analysis_digest.breadth",
        "headline": headline,
        "stance": stance,
        "stance_label": stance_label(stance, response_preferences),
        "confidence": confidence,
        "confidence_label": confidence_label(confidence, response_preferences),
        "summary": summary[:summary_limit],
        "action_plan": [],
        "scenarios": [],
        "counter_evidence": [],
        "risks": [],
        "data_limits": generic_data_limits(
            missing=missing,
            warnings=contract_warnings,
            response_preferences=response_preferences,
        ),
        "detail": "\n".join(summary),
    }
    answer["text"] = consumer_text(
        answer,
        summary_limit=summary_limit,
        response_preferences=response_preferences,
    )
    return answer


def has_answer_content(answer: dict[str, Any]) -> bool:
    """Readiness requires substantive content, not a confidence-only label."""
    if text_value(answer.get("headline")) or text_list(answer.get("summary")):
        return True
    text = text_value(answer.get("text"))
    label_only = {consumer_text(
        {key: answer.get(key) for key in ("stance_label", "confidence_label")},
        response_preferences={"locale": locale},
    ) for locale in ("zh-TW", "en-US", "ja-JP")}
    return bool(text and text not in label_only)


def build_intraday_evidence_gap_answer(
    *, target: dict[str, Any], background_date: str | None,
    intraday_quality: dict[str, Any],
    response_preferences: dict[str, Any] | None,
    intraday_evidence: dict[str, Any] | None = None,
) -> dict[str, Any]:
    english = response_is_english(response_preferences)
    japanese = response_is_japanese(response_preferences)
    label = text_value(target.get("label")) or text_value(target.get("id")) or ""
    headline = (
        f"{label}: insufficient intraday evidence" if english
        else f"{label}：ザラ場の判断に必要なデータが不足" if japanese
        else f"{label}：盤中證據不足"
    )
    availability = intraday_quality.get("availability_status") or intraday_quality.get("availability")
    freshness = intraday_quality.get("freshness_status") or intraday_quality.get("freshness")
    coverage = intraday_quality.get("coverage_status") or intraday_quality.get("completeness")
    evidence = intraday_evidence or {}
    point_count = next((source[key] for source in (evidence, intraday_quality)
                        for key in ("original_point_count", "point_count")
                        if type(source.get(key)) is int and source[key] >= 0), None)
    has_points = point_count is not None and point_count > 0
    analysis_usable = intraday_quality.get("intraday_research_usable") is True
    missing_bars = not has_points and (
        availability in {"missing", "unavailable", "error"}
        or (
            intraday_quality.get("facts_usable") is False and not analysis_usable
            and (coverage == "missing" or freshness in {"missing", "unavailable"})
            and (point_count is None or point_count == 0)
        )
    )
    if missing_bars:
        description = ("Required intraday bars are missing or unavailable." if english
                       else "必要な分足が不足または利用不可です。" if japanese
                       else "必要的分鐘 K 缺失或不可用。")
    elif availability == "available" or has_points:
        description = ("Intraday bars are available, but insufficient for the requested analysis." if english
                       else "分足は取得済みですが、要求された分析の条件を満たしていません。" if japanese
                       else "分鐘 K 已取得，但尚不足以支持本次盤中分析。")
        if analysis_usable:
            description = ("Intraday bars support research, but trading decision requirements remain unmet." if english
                           else "分足は分析に利用できますが、売買判断の条件は満たしていません。" if japanese
                           else "分鐘 K 已取得，可供盤中研究，但尚未符合交易決策條件。")
        if freshness in {"delayed", "stale"}:
            description += (" Bars are delayed or stale." if english
                            else "分足に遅延または古いデータが含まれます。" if japanese
                            else "資料存在延遲或已過期。")
        if coverage in {"partial", "sample_only", "insufficient_history"} or intraday_quality.get("usability_status") == "limited":
            description += (" Coverage or usability is limited." if english
                            else "取得範囲または利用条件に制限があります。" if japanese
                            else "資料覆蓋或使用條件仍有限制。")
    else:
        description = ("Intraday bar availability is unconfirmed." if english
                       else "分足の取得状態は未確認です。" if japanese
                       else "分鐘 K 的可用狀態尚未確認。")
    summary = [description, (
        "Daily structure alone cannot establish the current intraday direction." if english
        else "日足の構造だけでは現在のザラ場の方向を判断できません。" if japanese
        else "完成日線結構不足以單獨判斷現在的盤中方向。"
    )]
    if background_date:
        summary.append(
            f"Technical structure dated {background_date} is background only." if english
            else f"{background_date} のテクニカル構造は背景情報です。" if japanese
            else f"技術結構日期 {background_date}，僅供背景參考。"
        )
    answer = {
        "kind": "consumer_market_answer", "style": "intraday_evidence_gap",
        "source": "canonical_intraday_quality", "headline": headline,
        "summary": summary, "detail": "\n".join(summary),
        "stance": "insufficient_data", "confidence": "low",
        "stance_label": stance_label("insufficient_data", response_preferences),
        "confidence_label": confidence_label("low", response_preferences),
        "action_plan": [], "scenarios": [],
        "data_limits": [description],
    }
    answer["text"] = consumer_text(answer, response_preferences=response_preferences)
    return answer


def build_selected_technical_consumer_answer(
    *, target: dict[str, Any], projected_data: dict[str, Any],
    quality: dict[str, Any], response_preferences: dict[str, Any] | None,
) -> dict[str, Any]:
    """Describe selected canonical facts without upgrading research usability."""
    english = response_is_english(response_preferences)
    japanese = response_is_japanese(response_preferences)

    def label(zh: str, en: str, ja: str) -> str:
        return en if english else ja if japanese else zh

    def number(value: Any) -> str | None:
        if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value):
            return f"{value:,.4f}".rstrip("0").rstrip(".")
        return None

    summary: list[str] = []
    limits: list[str] = []
    sources: list[str] = []
    capability_quality = quality.get("capabilities") or {}
    reason_labels = {
        "CORPORATE_ACTION_COVERAGE_INCOMPLETE": label(
            "公司行動覆蓋尚未確認；原始價格指標僅供觀察，不能據此確立交易條件。",
            "Corporate-action coverage is unverified; raw-price indicators cannot establish trading conditions.",
            "企業行動の取得範囲が未確認のため、未調整価格の指標から売買条件は確定できません。"),
        "RELATIVE_STRENGTH_BENCHMARK_NOT_CONFIGURED": label(
            "尚未設定相對強弱基準，無法判定是否跑贏大盤。",
            "No relative-strength benchmark is configured.", "相対強度の比較基準が未設定です。"),
    }
    state_labels = {
        "bullish_stack": label("均線呈多頭排列", "bullish MA stack", "移動平均は上昇配列"),
        "below_ma20": label("收盤低於 MA20", "close below MA20", "終値はMA20を下回る"),
        "ma_consolidation": label("均線整理", "MA consolidation", "移動平均は持ち合い"),
        "upside_breakout": label("收盤突破前期高點", "close above prior high", "終値は前期高値を上回る"),
        "downside_breakdown": label("收盤跌破前期低點", "close below prior low", "終値は前期安値を下回る"),
        "inside_range": label("仍在前期區間內", "inside prior range", "前期の値幅内"),
        "insufficient": label("資料不足", "insufficient data", "データ不足"),
    }
    for capability in ("technical.indicators", "technical.structure"):
        evidence = projected_data.get(capability)
        resolved = capability_quality.get(capability) or {}
        if not isinstance(evidence, dict) or resolved.get("facts_usable") is not True:
            continue
        sources.append(capability)
        temporal = resolved.get("temporal") or {}
        daily_snapshot = (evidence.get("timeframes") or {}).get("daily") or {}
        current = evidence.get("current") or daily_snapshot.get("completed") or {}
        date_label = current.get("time") or evidence.get("as_of") or temporal.get("latest_date") or "?"
        summary.append(
            f"{label('資料日期', 'Data date', 'データ日付')}: {date_label}; "
            f"{label('價格基準', 'Price basis', '価格基準')}: {evidence.get('price_basis') or '?'}"
        )
        if capability == "technical.indicators":
            close = number(current.get("close"))
            if close is not None:
                summary.append(f"{label('日線收盤', 'Daily close', '日足終値')}: {close}; "
                               f"{label('計算樣本', 'Input bars', '計算本数')}: {evidence.get('bar_count', daily_snapshot.get('completed_bars', '?'))}")
            for group in ("moving_averages", "rsi", "macd", "atr", "kd"):
                values = current.get(group) or (current.get("ma") if group == "moving_averages" else {}) or {}
                rendered = [f"{key.upper()} {number(value)}" for key, value in values.items()
                            if number(value) is not None]
                if rendered:
                    group_label = label("均線", "Moving averages", "移動平均") if group == "moving_averages" else group.upper()
                    summary.append(f"{group_label}: " + " / ".join(rendered))
            volume_change = number(current.get("volume_vs_ma20_pct"))
            if volume_change is not None:
                summary.append(label("成交量相對 20 日均量", "Volume vs 20-day average", "20日平均出来高比")
                               + f": {volume_change}%")
            elif daily_snapshot:
                volume, average = number(current.get("volume")), number((current.get("volume_ma") or {}).get("volume_ma20"))
                if volume is not None:
                    summary.append(label("成交量", "Volume", "出来高") + f": {volume} ({current.get('volume_unit') or '?'})")
                if average is not None:
                    summary.append(label("20 日均量", "20-day average volume", "20日平均出来高") + f": {average}")
            corporate = daily_snapshot.get("corporate_action") or {}
            if corporate.get("adjustment_applied") is False and corporate.get("affected_dates"):
                limits.append(label("計算區間含公司行動，價格尚未還原權息。",
                                    "The input window includes corporate actions and prices remain unadjusted.",
                                    "計算期間内に企業行動があり、価格は未調整です。"))
            forming = daily_snapshot.get("current_partial") or {}
            if forming:
                limits.append(label("另有未收盤投影；上述日線指標使用已收盤資料，不能把投影當成正式收盤。",
                                    "A forming projection is available; the daily indicators above use completed bars, not a confirmed close for today.",
                                    "未確定の推計は別に存在します。上記の日足指標は確定足を使用し、当日の確定終値ではありません。"))
                if (forming.get("corporate_action") or {}).get("coverage_status") in {"partial", "unknown", "missing"}:
                    limits.append(label("未收盤投影：", "Forming projection: ", "未確定の推計：")
                                  + reason_labels["CORPORATE_ACTION_COVERAGE_INCOMPLETE"])
            for timeframe, period_label in (
                ("weekly", label("週線", "Weekly", "週足")),
                ("monthly", label("月線", "Monthly", "月足")),
            ):
                period = (evidence.get("timeframes") or {}).get(timeframe) or {}
                if period.get("decision_usable") is False:
                    limits.append(period_label + label("資料仍受暖機或使用資格限制。",
                        " evidence remains subject to warmup or usability limits.", "には計算期間または利用条件の制限があります。"))
        else:
            summary.append(label("結構觀測", "Observed structure", "構造の観測")
                           + ": " + " / ".join(state_labels.get(evidence.get(key), "?")
                                              for key in ("trend_state", "breakout_state")))
            levels = evidence.get("levels") or {}
            observed_range = [f"{key}: {number(levels.get(key))}" for key in ("support", "resistance")
                              if number(levels.get(key)) is not None]
            if observed_range:
                summary.append(label("歷史區間邊界", "Observed historical range", "過去の値幅境界")
                               + "; " + " / ".join(observed_range))
            for code in evidence.get("counter_evidence") or []:
                limits.append(label("反向證據", "Counter-evidence", "反証") + f": {code}")
        reasons = [*(resolved.get("reason_codes") or []), *(evidence.get("limitations") or [])]
        for reason in reasons:
            limits.append(reason_labels.get(reason) or str(reason))
        if resolved.get("decision_usable") is not True:
            limits.append(label("以上是已取得的技術事實，尚不足以形成進出場或停損建議。",
                                "These technical facts do not establish entry, exit, or stop conditions.",
                                "取得済みの指標だけでは売買・損切り条件は確定できません。"))
        if resolved.get("fallback_used") is True:
            limits.append(label("採用備援資料", "Fallback evidence", "代替データ")
                          + f": {resolved.get('selected_source') or '?'}")
    if not sources:
        return {}
    quote = projected_data.get("quote.snapshot") or {}
    quote_quality = capability_quality.get("quote.snapshot") or {}
    if isinstance(quote, dict) and quote_quality.get("facts_usable") is True:
        price = number(quote.get("price", quote.get("last_price")))
        if price is not None:
            quote_time = quote.get("event_time") or quote.get("quote_time") or quote.get("last_trade_time") or "?"
            quote_state = quote_quality.get("freshness_status") or quote.get("status") or "unknown"
            summary.insert(0, label("報價觀測", "Quote observation", "価格観測")
                + f": {price}; {quote_time}; {quote_state}")
            sources.append("quote.snapshot")
    summary = list(dict.fromkeys(summary))
    answer = {
        "kind": "consumer_market_answer", "style": "selected_technical_facts",
        "source": "canonical_selected_evidence", "source_capabilities": sources,
        "headline": f"{target.get('id') or target.get('label') or ''} "
                    + label("技術資料與限制", "technical facts and limits", "テクニカル情報と制限"),
        "summary": summary, "data_limits": list(dict.fromkeys(limits)),
        "action_plan": [], "scenarios": [], "risks": [], "counter_evidence": [],
        "confidence": "low" if limits else "medium", "detail": "\n".join(summary),
    }
    answer["text"] = consumer_text(answer, summary_limit=len(summary), response_preferences=response_preferences)
    return answer


def build_selected_market_consumer_answer(
    *,
    target: dict[str, Any],
    projected_data: dict[str, Any],
    quality: dict[str, Any],
    response_preferences: dict[str, Any] | None,
    auction_intent: bool = False,
) -> dict[str, Any]:
    """Render the selected canonical snapshot without another read or aggregation."""
    english = response_is_english(response_preferences)
    japanese = response_is_japanese(response_preferences)
    summary: list[str] = []
    limits: list[str] = []
    sources: list[str] = []
    breadth = projected_data.get("market.breadth")
    if isinstance(breadth, dict) and (auction_intent or breadth.get("status") == "pending" or any(
        breadth.get(key) is not None for key in ("advance_count", "decline_count", "unchanged_count")
    )):
        breadth_answer = build_market_breadth_consumer_answer(
            target=target, analysis_digest={"breadth": breadth}, missing=[], warnings=[],
            summary_limit=3, response_preferences=response_preferences,
            auction_intent=auction_intent,
        )
        summary.extend(breadth_answer["summary"])
        limits.extend(breadth_answer["data_limits"])
        observed_at = None if auction_intent else breadth.get("as_of") or breadth.get("trade_date")
        if observed_at:
            summary.append(f"as_of: {observed_at}")
        sources.append("market.breadth")

    indices = projected_data.get("market.indices")
    if isinstance(indices, dict):
        index_count = 0
        for item in indices.get("items") or []:
            if not isinstance(item, dict) or item.get("close") is None:
                continue
            summary.append(
                f"{item.get('name') or item.get('index_id')}: {item['close']} "
                f"({item.get('quote_semantics') or 'unknown'}; "
                f"as_of: {item.get('as_of') or item.get('event_time') or item.get('trade_date') or '?'})"
            )
            index_count += 1
        if index_count:
            sources.append("market.indices")

    ranking = projected_data.get("screening.intraday")
    if isinstance(ranking, dict) and ranking.get("rows"):
        metric = str(ranking.get("metric") or "?")
        unit = "%" if ranking.get("unit") == "percent" else str(ranking.get("unit") or "?")
        coverage = ranking.get("coverage") if isinstance(ranking.get("coverage"), dict) else {}
        eligible = coverage.get("ranking_eligible_count")
        universe = coverage.get("universe_count")
        def count(value: Any) -> str:
            return f"{value:,}" if isinstance(value, int) and not isinstance(value, bool) else "?"
        scope = "Limited sample ranking" if english else "限定サンプルの順位" if japanese else "有限樣本排名"
        summary.append(
            f"{scope}: {metric}; {count(eligible)} / {count(universe)}; "
            f"as_of: {ranking.get('event_time') or ranking.get('as_of') or '?'}"
        )
        for row in ranking["rows"]:
            if not isinstance(row, dict):
                continue
            value = row.get("value")
            summary.append(
                f"{row.get('rank', '?')}. {row.get('stock_id', '?')} "
                f"{row.get('stock_name') or ''}: {value if value is not None else '?'} {unit}"
            )
        sources.append("screening.intraday")
    hot_groups = projected_data.get("market.hot_groups")
    if isinstance(hot_groups, dict) and hot_groups:
        title = "Sector strength" if english else "業種の強弱" if japanese else "族群強弱"
        ranking_usable = hot_groups.get("facts_usable_for_ranking") is True
        summary.append(f"{title}：" + (
            ("Ranking is available within the covered sample." if english else "取得範囲内で順位を確認できます。" if japanese
             else "可查看已覆蓋樣本的族群表現。") if ranking_usable else
            ("Coverage or freshness is insufficient for sector ranking." if english else "鮮度または取得範囲が不足し、業種順位は利用できません。" if japanese
             else "族群資料的新鮮度或覆蓋不足，暫不宜排名。")
        ))
        if not ranking_usable:
            limits.append(
                "Sector ranking is unavailable; see freshness and coverage limits for each group." if english
                else "業種順位は利用不可です。各業種の鮮度・取得範囲の制限を確認してください。" if japanese
                else "目前無法可靠排列族群強弱；各族群的新鮮度與覆蓋限制如下。"
            )
        for group in hot_groups.get("groups") or []:
            if not isinstance(group, dict):
                continue
            group_usable = ranking_usable and group.get("facts_usable_for_ranking") is True
            coverage_label = "classified" if english else "分類済み" if japanese else "已分類"
            detail = f"{group.get('group_name') or group.get('group_id') or '?'}：{coverage_label} {group.get('classified_count', '?')}/{group.get('member_count', '?')}"
            recency = group.get("last_trade_recency") or hot_groups.get("last_trade_recency")
            if recency in {"stale", "delayed"}:
                detail += ("; trade data is delayed or stale" if english else "；約定データに遅延があります" if japanese else "；成交資料延遲或已過期")
            if group_usable:
                return_label = "mean return" if english else "平均騰落率" if japanese else "平均漲跌幅"
                summary.append(f"{detail}；{return_label} {group.get('mean_return_pct', '?')}%")
            else:
                if "COVERAGE_BELOW_MINIMUM" in (group.get("ranking_ineligibility_reasons") or []):
                    detail += ("; insufficient coverage" if english else "；取得範囲が不足" if japanese else "；覆蓋不足")
                summary.append(detail)
        sources.append("market.hot_groups")
    if any(isinstance(projected_data.get(capability), dict) and projected_data[capability].get("lane") == "indicative"
           for capability in ("screening.intraday", "market.hot_groups")):
        disclaimer = ("Provisional auction indications, not actual trades or official limit-up/down; not usable for trading decisions or execution."
                      if english else "板寄せ参考値は暫定値です。実約定・正式な値幅制限到達・売買判断を示しません。" if japanese
                      else "以下為試搓暫定觀測，並非正式成交或正式漲跌停；不可用於交易決策或執行。")
        summary.insert(0, disclaimer)
        limits.append(disclaimer)
    if not sources:
        return {}
    if quality.get("status") != "ready":
        limits.insert(0, (
            "Evidence is incomplete; these facts do not establish a market-wide trading conclusion."
            if english else "データは不完全です。取得済みの事実だけでは市場全体の売買判断はできません。"
            if japanese else "資料尚不完整；以下已取得的事實不足以形成全市場交易結論。"
        ))
    answer = {
        "kind": "consumer_market_answer", "style": "selected_market_facts",
        "source": "canonical_selected_evidence", "source_capabilities": sources,
        "headline": "Available market facts" if english else "取得済みの市場データ" if japanese else "已取得的市場資料",
        "summary": summary, "data_limits": list(dict.fromkeys(limits)),
        "action_plan": [], "scenarios": [], "risks": [], "counter_evidence": [],
        "confidence": "low" if quality.get("status") != "ready" else "medium",
        "detail": "\n".join(summary),
    }
    answer["text"] = consumer_text(
        answer, summary_limit=len(summary), response_preferences=response_preferences,
    )
    return answer


def build_consumer_human_answer(
    *,
    question_intent: str,
    target: dict[str, Any],
    analysis_digest: dict[str, Any],
    missing: list[Any],
    warnings: list[Any],
    position_decision: dict[str, Any] | None = None,
    llm_report: dict[str, Any] | None = None,
    summary_limit: int = SUMMARY_LIMIT_DEFAULT,
    response_preferences: dict[str, Any] | None = None,
    selected_capabilities: list[str] | tuple[str, ...] | None = None,
    requested_domains: list[str] | tuple[str, ...] | None = None,
) -> dict[str, Any]:
    missing = _selected_answer_gaps(
        missing,
        selected_capabilities=selected_capabilities,
        requested_domains=requested_domains,
    )
    warnings = _selected_answer_gaps(
        warnings,
        selected_capabilities=selected_capabilities,
        requested_domains=requested_domains,
    )
    if question_intent == "quote":
        return build_quote_consumer_answer(
            target=target,
            analysis_digest=analysis_digest,
            missing=missing,
            warnings=warnings,
            summary_limit=summary_limit,
            response_preferences=response_preferences,
        )

    selected = {
        str(value)
        for value in selected_capabilities or ()
        if str(value).strip()
    }
    multi_domain_capabilities = {
        "daily.ohlcv",
        "technical.structure",
        "chips.institutional",
        "chips.margin",
        "ownership.distribution",
    }
    if question_intent == "broker_branch" and (
        selected & multi_domain_capabilities
    ):
        answer = build_multi_domain_stock_consumer_answer(
            target=target,
            analysis_digest=analysis_digest,
            missing=missing,
            warnings=warnings,
            summary_limit=summary_limit,
            response_preferences=response_preferences,
        )
        return append_source_health_data_limits(
            answer,
            analysis_digest=analysis_digest,
            missing=missing,
            warnings=warnings,
            response_preferences=response_preferences,
        )

    if question_intent == "broker_branch":
        answer = build_broker_branch_consumer_answer(
            target=target,
            analysis_digest=analysis_digest,
            missing=missing,
            warnings=warnings,
            summary_limit=summary_limit,
            response_preferences=response_preferences,
        )
        return append_source_health_data_limits(
            answer,
            analysis_digest=analysis_digest,
            missing=missing,
            warnings=warnings,
            response_preferences=response_preferences,
        )

    if question_intent == "market_breadth":
        return build_market_breadth_consumer_answer(
            target=target,
            analysis_digest=analysis_digest,
            missing=missing,
            warnings=warnings,
            summary_limit=summary_limit,
            response_preferences=response_preferences,
        )

    if question_intent == "cross_market":
        answer = build_cross_market_consumer_answer(
            target=target,
            analysis_digest=analysis_digest,
            missing=missing,
            warnings=warnings,
            summary_limit=summary_limit,
            response_preferences=response_preferences,
        )
        return append_source_health_data_limits(
            answer,
            analysis_digest=analysis_digest,
            missing=missing,
            warnings=warnings,
            response_preferences=response_preferences,
        )

    if position_decision:
        answer = build_position_decision_consumer_answer(
            position_decision=position_decision,
            missing=missing,
            warnings=warnings,
            summary_limit=summary_limit,
            response_preferences=response_preferences,
        )
        return append_source_health_data_limits(
            answer,
            analysis_digest=analysis_digest,
            missing=missing,
            warnings=warnings,
            response_preferences=response_preferences,
        )

    if analysis_digest.get("kind") == "tw_futures_digest":
        answer = build_tw_futures_consumer_answer(
            target=target,
            analysis_digest=analysis_digest,
            missing=missing,
            warnings=warnings,
            summary_limit=summary_limit,
            response_preferences=response_preferences,
        )
        return append_source_health_data_limits(
            answer,
            analysis_digest=analysis_digest,
            missing=missing,
            warnings=warnings,
            response_preferences=response_preferences,
        )

    if analysis_digest.get("kind") == "compact_context_status_digest":
        answer = build_compact_context_consumer_answer(
            target=target,
            analysis_digest=analysis_digest,
            missing=missing,
            warnings=warnings,
            summary_limit=summary_limit,
            response_preferences=response_preferences,
        )
        return append_source_health_data_limits(
            answer,
            analysis_digest=analysis_digest,
            missing=missing,
            warnings=warnings,
            response_preferences=response_preferences,
        )

    watchlist_radar_answer = build_watchlist_radar_consumer_answer(
        question_intent=question_intent,
        target=target,
        analysis_digest=analysis_digest,
        missing=missing,
        warnings=warnings,
        summary_limit=summary_limit,
        response_preferences=response_preferences,
    )
    if watchlist_radar_answer and (
        not llm_report
        or question_intent in {"entry_decision", "exit_decision", "risk_check", "trend_view"}
    ):
        return append_source_health_data_limits(
            watchlist_radar_answer,
            analysis_digest=analysis_digest,
            missing=missing,
            warnings=warnings,
            response_preferences=response_preferences,
        )

    question_answer = build_question_aware_consumer_answer(
        question_intent=question_intent,
        target=target,
        analysis_digest=analysis_digest,
        missing=missing,
        warnings=warnings,
        summary_limit=summary_limit,
        response_preferences=response_preferences,
    )
    if question_intent in {"entry_decision", "exit_decision", "trend_view"} and question_answer:
        return append_source_health_data_limits(
            question_answer,
            analysis_digest=analysis_digest,
            missing=missing,
            warnings=warnings,
            response_preferences=response_preferences,
        )

    if llm_report:
        answer = build_llm_consumer_answer(
            report=llm_report,
            target=target,
            analysis_digest=analysis_digest,
            missing=missing,
            warnings=warnings,
            summary_limit=summary_limit,
            response_preferences=response_preferences,
        )
        return append_source_health_data_limits(
            answer,
            analysis_digest=analysis_digest,
            missing=missing,
            warnings=warnings,
            response_preferences=response_preferences,
        )

    human_answer = analysis_digest.get("human_answer") if isinstance(analysis_digest.get("human_answer"), dict) else {}
    if human_answer:
        answer = build_watchlist_consumer_answer(
            human_answer=human_answer,
            overview=analysis_digest,
            missing=missing,
            warnings=warnings,
            summary_limit=summary_limit,
            response_preferences=response_preferences,
        )
        return append_source_health_data_limits(
            answer,
            analysis_digest=analysis_digest,
            missing=missing,
            warnings=warnings,
            response_preferences=response_preferences,
        )

    if question_answer:
        return append_source_health_data_limits(
            question_answer,
            analysis_digest=analysis_digest,
            missing=missing,
            warnings=warnings,
            response_preferences=response_preferences,
        )

    if analysis_digest:
        answer = build_digest_consumer_answer(
            target=target,
            analysis_digest=analysis_digest,
            missing=missing,
            warnings=warnings,
            summary_limit=summary_limit,
            response_preferences=response_preferences,
        )
        return append_source_health_data_limits(
            answer,
            analysis_digest=analysis_digest,
            missing=missing,
            warnings=warnings,
            response_preferences=response_preferences,
        )

    return {}
