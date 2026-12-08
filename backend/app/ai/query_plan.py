from __future__ import annotations

from dataclasses import asdict, dataclass
import re
from typing import Any

from app.ai import capability_contract
from app.ai.market_date_request import requested_tw_close_date, requested_tw_session_date
from app.ai.capability_resolution_registry import compile_tw_stock_read_plan
from app.ai.market_payload_contract import PAYLOAD_LEVELS
from app.ai.question_capabilities import has_market_hot_group_intent
from app.ai.schemas import AiAskRequest


DIAGNOSTICS_LEVELS = {"none", "basic", "debug"}
CANONICAL_RESPONSE_MODES = {"data_only", "brief", "full"}
LEGACY_MODE_ALIASES = {
    "auto": "brief",
    "analysis": "full",
    "report": "full",
}

QUOTE_ONLY_REQUIRED_CAPABILITIES = (
    "target_identity",
    "quote_snapshot",
    "quote_freshness",
    "market_daily_price",
)
QUOTE_ONLY_EXCLUDED_CAPABILITIES = (
    "live_intraday_bars",
    "daily_ohlc_chart",
    "technical_decision_evidence",
    "tw_chips_and_flows",
    "tw_fundamentals",
    "broker_branch",
    "cross_market_context",
    "news_and_event_context",
)
QUOTE_ONLY_EXCLUDED_READERS = (
    "get_latest_stock_institutional_trade",
    "get_latest_stock_margin_trade",
    "get_latest_stock_monthly_revenue",
    "get_latest_stock_financial_metric",
    "list_latest_stock_shareholding_distribution",
    "list_stock_monthly_revenue_history",
    "list_stock_financial_metric_history",
    "list_stock_ohlc_chart_data",
    "get_broker_branch_trade_summary",
    "build_stock_technical_report",
    "build_us_overnight_impact_report",
    "read_taiwan_bars",
    "read_taiwan_quote_evidence",
)
BROKER_BRANCH_REQUIRED_CAPABILITIES = (
    "target_identity",
    "broker_branch",
    "broker_branch_trade_daily",
)
BROKER_BRANCH_EXCLUDED_CAPABILITIES = (
    "live_intraday_bars",
    "daily_ohlc_chart",
    "technical_decision_evidence",
    "institutional_flow",
    "margin_trading",
    "shareholding_distribution",
    "tw_fundamentals",
    "cross_market_context",
)
BROKER_BRANCH_EXCLUDED_READERS = tuple(
    reader
    for reader in QUOTE_ONLY_EXCLUDED_READERS
    if reader != "get_broker_branch_trade_summary"
)
EVENT_ONLY_PUBLIC_CAPABILITIES = frozenset(
    {
        "events.upcoming",
        "events.history",
        "corporate.actions",
        "regulation.disposition",
        "regulation.trading_restrictions",
    }
)
EVENT_ONLY_EXCLUDED_CAPABILITIES = (
    "live_intraday_bars",
    "daily_ohlc_chart",
    "technical_decision_evidence",
    "tw_chips_and_flows",
    "tw_fundamentals",
    "broker_branch",
    "cross_market_context",
)
EVENT_ONLY_EXCLUDED_READERS = (
    "read_taiwan_latest_daily_evidence",
    *QUOTE_ONLY_EXCLUDED_READERS,
)
DOMAIN_HINTS = {
    "chart": ("日K", "日 K", "日線", "K線", "K 線", "daily chart", "daily ohlcv", "ohlcv"),
    "technical": (
        "技術面",
        "技術分析",
        "均線",
        "支撐",
        "壓力",
        "technical",
        "support",
        "resistance",
    ),
    "quote": ("即時報價", "即時價", "報價", "現價", "股價", "quote", "latest price"),
    "intraday": ("分k", "分 k", "盤中", "intraday", "realtime", "real-time"),
    "chips": ("法人", "籌碼", "融資", "融券", "chips"),
    "fundamentals": ("營收", "財報", "基本面", "revenue", "fundamental"),
    "broker_branch": ("分點", "券商分點", "broker branch"),
    "cross_market": ("跨市場", "美股影響", "cross market"),
    "volume": (
        "成交值",
        "成交金額",
        "量能速度",
        "量能",
        "market volume",
        "trade value",
    ),
    "breadth": (
        "市場廣度",
        "上漲家數",
        "下跌家數",
        "advance decline",
        "market breadth",
    ),
    "indices": (
        "市場指數",
        "美股指數",
        "大盤",
        "指數",
        "market indices",
        "market index",
        "indices",
        "index",
    ),
    "sample_ranking": (
        "排行",
        "漲幅榜",
        "跌幅榜",
        "產業排行",
        "top gainers",
        "top losers",
    ),
    "regulation": (
        "處置股",
        "處置期間",
        "撮合方式",
        "撮合間隔",
        "分盤交易",
        "全額交割",
        "預收款券",
        "交易限制",
        "限制交易",
        "disposition",
        "trading restriction",
    ),
}
SCOPE_DOMAIN_HINTS = {
    "tw_futures": {
        "intraday": (
            "夜盤",
            "夜間盤",
            "after hours",
            "after-hours",
            "after_hours",
            "overnight",
        ),
        "volume": (
            "成交量",
            "交易量",
            "volume",
        ),
    },
}
NEGATION_TERMS = ("不查", "不刷新", "不需要", "不要", "排除", "without", "except")
NEGATION_PRESERVING_TERMS = (
    "不要省略",
    "不要排除",
    "不要忽略",
    "不要漏掉",
    "不可省略",
    "不可排除",
    "do not omit",
    "don't omit",
    "do not exclude",
    "don't exclude",
    "not omit",
)
RESTRICTIVE_CAPABILITY_TERMS = (
    "只查",
    "只要",
    "僅查",
    "僅要",
    "不要其他",
    "only",
    "just",
)
NEGATED_RESTRICTIVE_TERMS = ("不只", "不僅", "not only")


DOMAIN_HINTS["chips"] = (
    *DOMAIN_HINTS["chips"],
    "法人",
    "融資",
    "融券",
    "institutional",
    "margin",
)

CAPABILITY_HINTS = {
    "market.indices": ("大盤", "市場指數"),
    "market.index_contributions": ("指數貢獻", "大盤貢獻", "index contributions"),
    "market.sectors": ("產業分布", "產業分佈", "類股分布", "sector distribution"),
    "market.breadth": ("漲跌家數", "上漲家數", "下跌家數", "市場廣度"),
    "market.volume_state": ("量能", "市場成交金額"),
    "quote.snapshot": ("最後成交",),
    "technical.structure": ("技術結構",),
    "quote.order_book": (
        "五檔", "買五", "賣五", "委買", "委賣", "order book", "depth",
    ),
    "quote.auction": (
        "試撮", "試搓", "auction", "indicative",
    ),
    "technical.indicators": (
        "rsi",
        "macd",
        "ema",
        "kdj",
        "kd",
        "kd 指標",
        "kd值",
        "kd 值",
        "atr",
        "adx",
        "dmi",
        "mfi",
        "roc",
        "bollinger",
        "布林",
        "pvo",
        "均線數值",
        "均線",
        "moving average",
        "ma5",
        "ma20",
        "ma60",
    ),
    "technical.fibonacci": (
        "fibonacci",
        "fib 位階",
        "費波",
        "斐波",
    ),
    "technical.divergence": (
        "divergence",
        "背離",
    ),
    "technical.breakout": (
        "breakout",
        "突破",
        "假突破",
        "retest",
        "回測突破",
    ),
    "technical.volume_profile": (
        "volume profile",
        "poc",
        "value area",
        "成本區",
        "價值區",
    ),
    "technical.anchored_vwap": (
        "anchored vwap",
        "avwap",
        "錨定 vwap",
        "錨定vwap",
    ),
    "technical.relative_strength": (
        "relative strength",
        "相對強弱",
        "相對大盤",
    ),
    "technical.price_map": (
        "price map",
        "price-map",
        "價位地圖",
        "價格地圖",
        "支撐壓力地圖",
    ),
    "quote.official_close": (
        "正式收盤價",
        "正式收盤",
        "official close",
        "official closing price",
    ),
    "quote.session_close": (
        "今日收盤",
        "今日的收盤",
        "今天收盤",
        "今天的收盤",
        "當日收盤",
        "盤後收盤",
        "session close",
        "completed session close",
        "today's close",
    ),
    "chips.institutional": (
        "三大法人",
        "法人",
        "外資",
        "投信",
        "自營商",
        "institutional flow",
        "institutional",
    ),
    "chips.margin": (
        "融資券",
        "融資",
        "融券",
        "信用交易",
        "借券",
        "margin trading",
        "margin",
    ),
    "ownership.distribution": (
        "股權分級",
        "持股分級",
        "股權分散",
        "持股分布",
        "集保",
        "tdcc",
        "集保股權",
        "shareholding distribution",
        "ownership distribution",
    ),
}

# Ambiguous session words are interpreted in the target market, before
# capability selection. Explicit auction terminology retains its own meaning.
PREMARKET_HINTS = ("盤前", "pre-market", "premarket", "pre market")
MARKET_CAPABILITY_HINTS = {
    "TW": {"quote.auction": PREMARKET_HINTS},
    "US": {
        "market.hot_groups": ("熱門族群", "強勢產業", "類股排行", "sector leaders"),
        "market.sectors": ("類股強弱", "強勢產業", "類股排行", "sector performance"),
        "quote.snapshot": PREMARKET_HINTS,
        "intraday.bars": PREMARKET_HINTS,
        "daily.ohlcv": ("日k", "日線", "daily technical", "daily chart"),
        "technical.structure": ("日k技術", "技術結構", "technical structure"),
        "technical.indicators": ("technical", "技術面", "技術分析"),
    },
}

# These are semantic alternatives only. Target eligibility remains owned by the
# executable capability registry; the NLP planner selects the first compatible
# candidate and never teaches a stock capability to accept a market target.
CAPABILITY_SCOPE_ALTERNATIVES = {
    "technical.breakout": (
        "technical.breakout",
        "technical.structure",
    ),
    "chips.institutional": (
        "market.institutional_flow",
        "chips.institutional",
    ),
    "chips.margin": (
        "market.margin_short",
        "chips.margin",
    ),
}

TW_SCREENING_METRIC_HINTS = {
    "foreign_investor_net_shares": (
        "外資",
        "foreign investor",
        "foreign institutional investor",
    ),
    "investment_trust_net_shares": (
        "投信",
        "investment trust",
    ),
    "margin_balance_change_pct": (
        "融資餘額",
        "融資增減",
        "融資增加",
        "融資減少",
        "margin balance",
    ),
}
TW_SCREENING_ASCENDING_HINTS = (
    "賣超",
    "減少",
    "減幅",
    "下降",
    "bottom",
)
TW_SCREENING_WINDOW_VALUES = frozenset({1, 5, 10, 20})
TW_INTRADAY_SCREENING_METRIC_HINTS = {
    "estimated_trade_value": (
        "成交值",
        "成交金額",
        "turnover ranking",
    ),
    "cumulative_volume_lots": (
        "成交量",
        "爆量排行",
        "volume ranking",
    ),
    "distance_from_high_pct": (
        "高點回落",
        "離高點",
        "pullback from high",
    ),
    "rebound_from_low_pct": (
        "低點反彈",
        "離低點",
        "rebound from low",
    ),
    "five_minute_return": (
        "5分鐘",
        "5 分鐘",
        "五分鐘",
        "急拉",
        "急殺",
        "5-minute",
    ),
    "fifteen_minute_return": (
        "15分鐘",
        "15 分鐘",
        "十五分鐘",
        "15-minute",
    ),
    "intraday_range_pct": (
        "盤中振幅",
        "intraday range",
    ),
    "vwap_deviation_pct": (
        "vwap乖離",
        "vwap 乖離",
        "vwap deviation",
    ),
    "order_book_imbalance": (
        "委買賣失衡",
        "委買賣不平衡",
        "order book imbalance",
    ),
    "change_pct": (
        "漲幅",
        "跌幅",
        "盤中漲幅",
        "盤中跌幅",
        "今日漲幅",
        "今日跌幅",
        "漲幅排行",
        "跌幅排行",
        "top gainers",
        "top losers",
        "上漲",
        "下跌",
    ),
}
_CHINESE_DIGITS = {
    "零": 0,
    "〇": 0,
    "一": 1,
    "二": 2,
    "兩": 2,
    "三": 3,
    "四": 4,
    "五": 5,
    "六": 6,
    "七": 7,
    "八": 8,
    "九": 9,
}

INTENT_DOMAINS = {
    "quote": ("quote",),
    "regulation": ("regulation",),
    "broker_branch": ("broker_branch",),
    "cross_market": ("cross_market",),
    "market_breadth": ("breadth",),
    "trend_view": ("chart", "technical"),
    "entry_decision": ("quote", "chart", "technical"),
    "exit_decision": ("quote", "chart", "technical"),
    "risk_check": ("quote", "chart", "technical"),
    "position_risk_decision": ("quote", "chart", "technical"),
    "data_freshness": ("freshness",),
}


@dataclass(frozen=True)
class QueryPlan:
    intent: str
    intents: tuple[str, ...]
    target_type: str
    response_mode: str
    reader_profile: str
    payload_level: str
    diagnostics_level: str
    required_capabilities: tuple[str, ...]
    optional_capabilities: tuple[str, ...]
    excluded_capabilities: tuple[str, ...]
    required_readers: tuple[str, ...]
    excluded_readers: tuple[str, ...]
    freshness_scope: tuple[str, ...]
    external_refresh_allowed: bool
    requested_domains: tuple[str, ...]
    excluded_domains: tuple[str, ...]
    matched_positive_terms: tuple[str, ...]
    matched_negative_terms: tuple[str, ...]
    capability_selection_mode: str
    selected_action_reason: str
    requested_provider: str | None
    strict_provider: bool
    selection: dict[str, Any]
    selected_capabilities: tuple[str, ...]
    optional_selected_capabilities: tuple[str, ...]
    max_response_bytes: int
    realtime_policy: str
    inferred_session_scope: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


def normalized_payload_level(payload: AiAskRequest) -> str:
    explicit = payload.payload_level
    if explicit is None and isinstance(payload.market_data_params, dict):
        explicit = payload.market_data_params.get("payload_level")
    value = str(explicit or "compact").strip().lower()
    return value if value in PAYLOAD_LEVELS else "compact"


def canonical_response_mode(effective_mode: str) -> str:
    if effective_mode in CANONICAL_RESPONSE_MODES:
        return effective_mode
    return LEGACY_MODE_ALIASES.get(effective_mode, "brief")


def _list_param(params: dict[str, Any], key: str) -> tuple[str, ...]:
    raw = params.get(key)
    if not isinstance(raw, (list, tuple, set)):
        return ()
    return tuple(
        dict.fromkeys(
            str(value).strip().lower()
            for value in raw
            if str(value).strip()
        )
    )


def _selection_question(question: str, *, positive_only: bool = False) -> str:
    """Substitution constraints do not request or exclude either evidence kind."""
    clauses = re.split(r"[，,。；;!?！？\r\n]|但是|但要|但保留", question.casefold())
    selected = []
    for clause in clauses:
        clause = re.sub(
            r"(?:不要|不可|不能|不應)(?:把|用|以).{0,80}?(?:冒充|替代|代替|當成|當作|當).*$",
            "", clause,
        )
        if positive_only and any(term in clause for term in NEGATION_TERMS):
            if not any(term in clause for term in NEGATION_PRESERVING_TERMS):
                continue
        selected.append(clause)
    return "，".join(selected)


def has_auction_intent(question: str, *, market: str | None = None) -> bool:
    """Ambiguous pre-market words require a Taiwan target, even in answers."""
    positive = _selection_question(question, positive_only=True)
    hints = (*CAPABILITY_HINTS["quote.auction"], *MARKET_CAPABILITY_HINTS.get(str(market or "").upper(), {}).get("quote.auction", ()))
    return any(hint in positive for hint in hints)


def _hint_negation(question: str, hint: str) -> str | None:
    """Return an exclusion marker only when every mention is actually negated."""

    matched_negations: list[str] = []
    for clause in re.split(r"[，,。；;!?！？\r\n]", question):
        if hint not in clause:
            continue
        if any(
            re.search(
                rf"{re.escape(term.casefold())}[^，,。；;!?！？\r\n]{{0,40}}{re.escape(hint)}",
                clause,
            )
            for term in NEGATION_PRESERVING_TERMS
        ):
            return None
        negation = next(
            (
                term
                for term in NEGATION_TERMS
                if re.search(
                    rf"{re.escape(term.casefold())}[^，,。；;!?！？\r\n]{{0,40}}{re.escape(hint)}",
                    clause,
                )
            ),
            None,
        )
        if negation is None:
            return None
        matched_negations.append(negation)
    return matched_negations[0] if matched_negations else None


def _query_domains(
    payload: AiAskRequest,
    question_intent: str,
    *,
    scope_type: str,
) -> tuple[
    tuple[str, ...],
    tuple[str, ...],
    tuple[str, ...],
    tuple[str, ...],
]:
    params = payload.market_data_params if isinstance(payload.market_data_params, dict) else {}
    explicit_requested = _list_param(params, "refresh_domains") or _list_param(params, "requested_domains")
    explicit_excluded = _list_param(params, "excluded_domains")
    question = _selection_question(payload.question)
    positive_terms: list[str] = []
    negative_terms: list[str] = []
    requested: list[str] = list(explicit_requested)
    excluded: list[str] = list(explicit_excluded)

    scoped_domain_hints = SCOPE_DOMAIN_HINTS.get(scope_type, {})
    domain_hints = {
        domain: tuple(
            dict.fromkeys(
                (
                    *DOMAIN_HINTS.get(domain, ()),
                    *scoped_domain_hints.get(domain, ()),
                )
            )
        )
        for domain in dict.fromkeys((*DOMAIN_HINTS, *scoped_domain_hints))
    }
    for domain, hints in domain_hints.items():
        for hint in hints:
            normalized_hint = hint.casefold()
            if normalized_hint not in question:
                continue
            negated = _hint_negation(question, normalized_hint)
            if negated:
                excluded.append(domain)
                negative_terms.append(f"{negated}:{hint}")
            else:
                requested.append(domain)
                positive_terms.append(hint)

    if question_intent == "quote" and "quote" not in requested:
        requested.insert(0, "quote")
    requested = [domain for domain in requested if domain not in set(excluded)]
    return (
        tuple(dict.fromkeys(requested)),
        tuple(dict.fromkeys(excluded)),
        tuple(dict.fromkeys(positive_terms)),
        tuple(dict.fromkeys(negative_terms)),
    )


def _query_capabilities(
    payload: AiAskRequest,
    *,
    scope_type: str,
    target_market: str | None = None,
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    question = _selection_question(payload.question)
    requested: list[str] = []
    excluded: list[str] = []
    market = str(target_market or ("US" if scope_type == "us_stock" else "TW" if scope_type == "stock" else "")).upper()
    scoped_hints = MARKET_CAPABILITY_HINTS.get(market, {})
    for capability_id in dict.fromkeys((*CAPABILITY_HINTS, *scoped_hints)):
        hints = (*CAPABILITY_HINTS.get(capability_id, ()), *scoped_hints.get(capability_id, ()))
        if capability_id.startswith("market.") and scope_type != "market":
            continue
        for hint in hints:
            normalized_hint = hint.casefold()
            if normalized_hint not in question:
                continue
            negated = _hint_negation(question, normalized_hint)
            candidates = CAPABILITY_SCOPE_ALTERNATIVES.get(
                capability_id,
                (capability_id,),
            )
            resolved_capability = next(
                (
                    candidate
                    for candidate in candidates
                    if capability_contract.capability_supported_for_target(
                        candidate,
                        scope_type=scope_type,
                        target_market=target_market,
                    )
                ),
                capability_id,
            )
            if negated:
                excluded.append(resolved_capability)
            else:
                requested.append(resolved_capability)
    excluded_set = set(excluded)
    return (
        tuple(
            capability_id
            for capability_id in dict.fromkeys(requested)
            if capability_id not in excluded_set
        ),
        tuple(dict.fromkeys(excluded)),
    )


def _parse_natural_number(value: str) -> int | None:
    normalized = value.strip()
    if not normalized:
        return None
    if normalized.isdigit():
        return int(normalized)
    if any(
        character not in {*_CHINESE_DIGITS, "十", "百"}
        for character in normalized
    ):
        return None

    total = 0
    remainder = normalized
    if "百" in remainder:
        hundred_text, remainder = remainder.split("百", 1)
        hundred = _CHINESE_DIGITS.get(hundred_text or "一")
        if hundred is None:
            return None
        total += hundred * 100
        remainder = remainder.lstrip("零〇")
    if "十" in remainder:
        tens_text, ones_text = remainder.split("十", 1)
        tens = _CHINESE_DIGITS.get(tens_text or "一")
        if tens is None:
            return None
        total += tens * 10
        remainder = ones_text.lstrip("零〇")
    if remainder:
        if len(remainder) != 1 or remainder not in _CHINESE_DIGITS:
            return None
        total += _CHINESE_DIGITS[remainder]
    return total


def _infer_tw_screening_selection(
    payload: AiAskRequest,
    *,
    scope_type: str,
    target_market: str | None,
) -> dict[str, Any] | None:
    normalized_market = str(target_market or "TW").strip().upper()
    if (
        scope_type != "market"
        or normalized_market not in {"TW", "TWSE", "TPEX", "TAIWAN"}
    ):
        return None

    question = _selection_question(payload.question, positive_only=True)
    ranking_requested = bool(
        any(
            hint in question
            for hint in ("排行", "排名", "排行榜", "ranking", "rank by", "top ", "bottom ")
        )
        or re.search(
            r"[前後]\s*(?:\d{1,3}|[零〇一二兩三四五六七八九十百]+)\s*名",
            question,
        )
    )
    if not ranking_requested:
        return None

    metric = next(
        (
            metric_id
            for metric_id, hints in TW_SCREENING_METRIC_HINTS.items()
            if any(hint.casefold() in question for hint in hints)
        ),
        None,
    )
    if metric is None:
        return None

    parameters: dict[str, Any] = {
        "metric": metric,
        "sort_order": (
            "asc"
            if any(hint.casefold() in question for hint in TW_SCREENING_ASCENDING_HINTS)
            or re.search(
                r"後\s*(?:\d{1,3}|[零〇一二兩三四五六七八九十百]+)\s*名",
                question,
            )
            else "desc"
        ),
        "offset": 0,
    }

    if any(term in question for term in ("今日", "今天", "當日", "單日")):
        parameters["window"] = 1
    else:
        window_match = re.search(
            r"(?:近|最近|過去)?\s*"
            r"(?P<window>\d{1,3}|[零〇一二兩三四五六七八九十百]+)"
            r"\s*(?:個)?(?:交易)?(?:日|天)",
            question,
        )
        if window_match:
            window = _parse_natural_number(window_match.group("window"))
            if window not in TW_SCREENING_WINDOW_VALUES:
                raise ValueError(
                    "Taiwan screening window inferred from the question must be "
                    "one of 1, 5, 10, or 20 trading days."
                )
            parameters["window"] = window

    limit_match = re.search(
        r"(?:前|後)\s*"
        r"(?P<limit>\d{1,3}|[零〇一二兩三四五六七八九十百]+)"
        r"\s*名",
        question,
    ) or re.search(
        r"(?:top|bottom)\s*(?P<limit>\d{1,3})",
        question,
    )
    if limit_match:
        limit = _parse_natural_number(limit_match.group("limit"))
        if limit is None or not 1 <= limit <= 200:
            raise ValueError(
                "Taiwan screening result limit inferred from the question must "
                "be between 1 and 200."
            )
        parameters["limit"] = limit

    raw_parameters = (
        payload.selection.get("parameters")
        if isinstance(payload.selection, dict)
        and isinstance(payload.selection.get("parameters"), dict)
        else {}
    )
    explicit_ranking_parameters = raw_parameters.get("screening.ranking")
    if isinstance(explicit_ranking_parameters, dict):
        parameters.update(explicit_ranking_parameters)

    return {
        "include": ["screening.ranking", "screening.coverage"],
        "parameters": {
            **raw_parameters,
            "screening.ranking": parameters,
        },
    }


def _infer_tw_price_map_screening_selection(payload: AiAskRequest, *, scope_type: str, target_market: str | None) -> dict[str, Any] | None:
    if scope_type != "market" or str(target_market or "TW").upper() not in {"TW", "TWSE", "TPEX", "TAIWAN"}:
        return None
    question = _selection_question(payload.question, positive_only=True)
    if not any(term in question for term in ("支撐", "壓力", "price map", "price-map", "價位帶", "zone")):
        return None
    if not any(term in question for term in ("哪些", "篩", "掃描", "排行", "scanner", "screen", "stocks", "名單")):
        return None
    relation = next((value for hints, value in (
        (("突破回測", "breakout retest"), "breakout_retest"),
        (("跌破回測", "breakdown retest"), "breakdown_retest"),
        (("支撐反應", "支撐反彈", "support reaction"), "support_reaction"),
        (("壓力反應", "壓力回落", "resistance reaction"), "resistance_reaction"),
        (("觸及", "touch"), "touching"),
        (("站上", "高於", "above"), "above_zone"),
        (("低於", "below"), "below_zone"),
    ) if any(hint in question for hint in hints)), "near_zone")
    timeframe = "monthly" if any(term in question for term in ("月線", "monthly")) else "weekly" if any(term in question for term in ("週線", "weekly")) else "daily"
    parameters = {"relation": relation, "timeframe": timeframe,
                  "zone_side": "downside" if "支撐" in question and "壓力" not in question else "upside" if "壓力" in question and "支撐" not in question else "any",
                  "lane": "indicative" if any(term in question for term in ("試撮", "試搓", "盤前", "indicative", "preopen")) else
                          "completed_daily" if any(term in question for term in ("盤後", "收盤", "completed daily", "completed-daily", "completed_daily")) else "actual"}
    limit_match = re.search(r"(?:前|top)[ ]*([0-9]{1,3})", question)
    if limit_match:
        parameters["limit"] = int(limit_match.group(1))
    explicit = (payload.selection or {}).get("parameters", {}).get("screening.price_map", {})
    if isinstance(explicit, dict):
        parameters.update(explicit)
    return {"include": ["screening.price_map"], "parameters": {"screening.price_map": parameters}}


def _infer_tw_intraday_screening_selection(
    payload: AiAskRequest,
    *,
    scope_type: str,
    target_market: str | None,
) -> dict[str, Any] | None:
    normalized_market = str(target_market or "TW").strip().upper()
    if (
        scope_type != "market"
        or normalized_market not in {"TW", "TWSE", "TPEX", "TAIWAN"}
    ):
        return None

    question = _selection_question(payload.question, positive_only=True)
    hot_groups_requested = has_market_hot_group_intent(question) or (
        has_auction_intent(payload.question, market="TW") and "族群" in question
    )
    metric = next(
        (
            metric_id
            for metric_id, hints in TW_INTRADAY_SCREENING_METRIC_HINTS.items()
            if any(hint.casefold() in question for hint in hints)
        ),
        None,
    )
    limit_match = re.search(
        r"(?:前|後)\s*(?P<limit>\d{1,3}|[零〇一二兩三四五六七八九十百]+)\s*(?:名|檔)?",
        question,
    ) or re.search(r"(?:top|bottom)\s*(?P<limit>\d{1,3})", question)
    daily_ranking_requested = bool(
        any(term in question for term in ("昨天", "昨日", "日線", "收盤", "上週", "上周"))
        or re.search(r"(?:近|過去|最近)\s*(?:\d+|[一二兩三四五六七八九十百]+)\s*(?:個)?(?:交易)?[日天]", question)
    )
    intraday_ranking_requested = metric is not None and not daily_ranking_requested and (limit_match is not None or any(
        hint in question
        for hint in (
            "排行",
            "排名",
            "最多",
            "最強",
            "最弱",
            "急拉",
            "急殺",
            "ranking",
            "top ",
            "bottom ",
        )
    ))
    auction_ranking = has_auction_intent(payload.question, market="TW") and not daily_ranking_requested and any(
        hint in question for hint in ("強勢", "偏強", "偏弱", "漲幅", "跌幅", "漲停", "跌停", "strong", "ranking")
    )
    intraday_ranking_requested = intraday_ranking_requested or (auction_ranking and not hot_groups_requested) or (auction_ranking and "股票" in question)
    if not hot_groups_requested and not intraday_ranking_requested:
        return None

    limit = 20
    if limit_match:
        limit = _parse_natural_number(limit_match.group("limit"))
        if limit is None or not 1 <= limit <= 200:
            raise ValueError(
                "Taiwan intraday screening result limit inferred from the "
                "question must be between 1 and 200."
            )

    raw_parameters = (
        payload.selection.get("parameters")
        if isinstance(payload.selection, dict)
        and isinstance(payload.selection.get("parameters"), dict)
        else {}
    )
    include: list[str] = []
    parameters = dict(raw_parameters)
    if intraday_ranking_requested:
        include.append("screening.intraday")
        intraday_parameters = {
            "metric": metric or "change_pct",
            "sort_order": (
                "asc"
                if any(
                    hint in question
                    for hint in (
                        "跌幅",
                        "下跌",
                        "跌最多",
                        "最弱",
                        "急殺",
                        "高點回落",
                        "bottom ",
                        "top losers",
                    )
                )
                else "desc"
            ),
            "limit": limit,
            "offset": 0,
        }
        if has_auction_intent(payload.question, market="TW"):
            intraday_parameters["lane"] = "indicative"
        explicit_parameters = raw_parameters.get("screening.intraday")
        if isinstance(explicit_parameters, dict):
            intraday_parameters.update(explicit_parameters)
        parameters["screening.intraday"] = intraday_parameters
    if hot_groups_requested:
        include.append("market.hot_groups")
        hot_group_parameters = {"limit": min(limit, 100)}
        if has_auction_intent(payload.question, market="TW"):
            hot_group_parameters["lane"] = "indicative"
        explicit_parameters = raw_parameters.get("market.hot_groups")
        if isinstance(explicit_parameters, dict):
            hot_group_parameters.update(explicit_parameters)
        parameters["market.hot_groups"] = hot_group_parameters

    return {
        "include": include,
        "parameters": parameters,
    }


def _domains_for_intents(intents: tuple[str, ...]) -> tuple[str, ...]:
    return tuple(
        dict.fromkeys(
            domain
            for intent in intents
            for domain in INTENT_DOMAINS.get(intent, ())
        )
    )


def _is_pure_fast_path(
    *,
    intents: tuple[str, ...],
    requested_domains: tuple[str, ...],
    selection: dict[str, Any],
    allowed_intents: set[str],
    allowed_domains: set[str],
    allowed_capabilities: set[str],
) -> bool:
    selected_capabilities = set(selection.get("required") or ()) | set(
        selection.get("optional") or ()
    )
    return bool(
        set(intents) <= allowed_intents
        and set(requested_domains) <= allowed_domains
        and selected_capabilities <= allowed_capabilities
    )


def build_query_plan(
    *,
    payload: AiAskRequest,
    scope_type: str,
    question_intent: str,
    effective_mode: str,
    target_market: str | None = None,
) -> QueryPlan:
    response_mode = canonical_response_mode(effective_mode)
    payload_level = normalized_payload_level(payload)
    diagnostics_level = payload.diagnostics_level
    params = payload.market_data_params if isinstance(payload.market_data_params, dict) else {}
    requested_domains, excluded_domains, positive_terms, negative_terms = _query_domains(
        payload,
        question_intent,
        scope_type=scope_type,
    )
    raw_selection = payload.selection if isinstance(payload.selection, dict) else {}
    pure_quote_request = False
    # Automatic supplements (for example Atlas optional evidence) must retain
    # NLP planning, matching normalize_selection's explicit-selection lock.
    has_explicit_capability_selection = raw_selection.get("auto_planning") is not True and any(
        key in raw_selection
        for key in ("required", "include", "optional", "exclude")
    )
    close_date = (
        requested_tw_close_date(payload.question, explicit_value=params.get("trade_date"))
        if scope_type == "stock" and not has_explicit_capability_selection else None
    )
    inferred_screening_selection = (
        None
        if has_explicit_capability_selection
        else (
            _infer_tw_price_map_screening_selection(
                payload, scope_type=scope_type, target_market=target_market,
            )
            or _infer_tw_intraday_screening_selection(
                payload,
                scope_type=scope_type,
                target_market=target_market,
            )
            or _infer_tw_screening_selection(
                payload,
                scope_type=scope_type,
                target_market=target_market,
            )
        )
    )
    if has_explicit_capability_selection:
        requested_capabilities: tuple[str, ...] = ()
        excluded_selection_capabilities: tuple[str, ...] = ()
        capability_selection_mode = "explicit"
    elif inferred_screening_selection is not None:
        requested_capabilities, excluded_selection_capabilities = _query_capabilities(
            payload, scope_type=scope_type, target_market=target_market,
        )
        # Ranking metric hints (for example foreign institutional flow) are
        # already consumed by the typed scanner, not separate aggregate requests.
        market_facts = {"market.indices", "market.breadth", "market.volume_state"}
        inferred_screening_selection["include"] = list(dict.fromkeys([
            *inferred_screening_selection["include"],
            *(cap for cap in requested_capabilities if cap in market_facts),
        ]))
        inferred_screening_selection["exclude"] = list(dict.fromkeys([
            *(raw_selection.get("exclude") or []), *excluded_selection_capabilities,
        ]))
        capability_selection_mode = "inferred"
        requested_domains = tuple(
            dict.fromkeys(
                (
                    *(
                        domain
                        for domain in requested_domains
                        if domain not in {"chips", "sample_ranking"}
                    ),
                    "screening",
                )
            )
        )
    else:
        (
            requested_capabilities,
            excluded_selection_capabilities,
        ) = _query_capabilities(
            payload,
            scope_type=scope_type,
            target_market=target_market,
        )
        if close_date and any(
            cap.startswith(("technical.", "research.", "screening.", "chips.", "fundamentals.", "intraday."))
            for cap in requested_capabilities
        ):
            close_date = None
        if close_date:
            close_capabilities = ("quote.session_close", "daily.ohlcv")
            requested_capabilities = tuple(dict.fromkeys((
                *(cap for cap in requested_capabilities if cap not in {"quote.official_close", "quote.snapshot"}),
                *close_capabilities,
            )))
        normalized_question = payload.question.casefold()
        tw_market_research = scope_type == "market" and str(target_market or "TW").upper() == "TW"
        market_overview = (
            tw_market_research
            and set(requested_capabilities) <= {"market.indices"}
            and set(requested_domains) <= {"indices"}
            and not any(word in normalized_question for word in ("指數", "只", "僅"))
            and any(phrase in normalized_question for phrase in ("怎麼看", "如何看", "走勢如何", "盤勢如何"))
        )
        if market_overview:
            requested_capabilities = ("market.indices",)
        matched_market_domains = {capability_contract.CAPABILITIES[cap].domain for cap in requested_capabilities}
        if "market.index_contributions" in requested_capabilities:
            matched_market_domains.add("indices")
        specific_market_facts = (
            tw_market_research and not market_overview and bool(requested_capabilities)
            and all(cap.startswith("market.") for cap in requested_capabilities)
            and set(requested_domains) <= matched_market_domains
        )
        pure_quote_request = bool(
            scope_type == "stock"
            and any(capability.startswith("quote.") for capability in requested_capabilities)
            and all(capability.startswith("quote.") or capability in {
                "target.identity", "data.freshness", "intraday.bars",
            } for capability in requested_capabilities)
            and not (set(requested_domains) - {"quote", "intraday", "freshness"})
        )
        restrictive = bool(
            requested_capabilities
            and (any(
                term.casefold() in normalized_question
                for term in RESTRICTIVE_CAPABILITY_TERMS
            ) or pure_quote_request or specific_market_facts or close_date is not None)
            and not any(
                term.casefold() in normalized_question
                for term in NEGATED_RESTRICTIVE_TERMS
            )
        )
        capability_selection_mode = (
            "restrictive"
            if restrictive
            else "additive"
            if requested_capabilities
            else "default"
        )
    intents = tuple(
        dict.fromkeys(
            [
                *(
                    str(value).strip()
                    for value in payload.intents
                    if str(value).strip()
                ),
                question_intent,
            ]
        )
    )
    requested_domains = tuple(
        domain
        for domain in dict.fromkeys(
            (*requested_domains, *_domains_for_intents(intents))
        )
        if domain not in set(excluded_domains)
    )
    request_domains_before_selection = requested_domains
    selection_input = payload.selection
    if (
        (scope_type == "us_stock" or (
            scope_type == "tw_index"
            and ("technical.indicators" in requested_capabilities
                 or "chart" in request_domains_before_selection)
        ))
        and not has_explicit_capability_selection
        and (requested_capabilities or request_domains_before_selection)
    ):
        # Seed identity for specific research questions; normalization still
        # expands requested domains and preserves automatic optional evidence.
        # An index indicator/chart question does not require unrelated breadth.
        selection_input = {
            **raw_selection,
            "required": list(dict.fromkeys([
                "target.identity", *(raw_selection.get("required") or raw_selection.get("include") or []),
            ])),
            "auto_planning": True,
        }
    if scope_type == "us_watchlist" and not payload.target.get("id") and not has_explicit_capability_selection:
        selection_input = {**raw_selection, "include": ["watchlist.groups"]}
        selection_input.pop("auto_planning", None)
    elif capability_selection_mode == "restrictive":
        selection_input = {
            **raw_selection,
            "include": list(requested_capabilities),
            "exclude": list(dict.fromkeys([
                *(raw_selection.get("exclude") or []), *excluded_selection_capabilities,
            ])),
        }
        if pure_quote_request and raw_selection.get("auto_planning") is True:
            # Automatic supplements must not widen a bounded factual quote
            # question. Explicit caller selections and mixed requests retain
            # their capabilities through the normal selection path.
            selection_input["optional"] = [capability for capability in raw_selection.get("optional", [])
                                           if capability in requested_capabilities]
    elif inferred_screening_selection is not None:
        selection_input = {
            **raw_selection,
            **inferred_screening_selection,
        }
    if capability_selection_mode == "restrictive" or inferred_screening_selection is not None:
        # NLP has now produced a bounded selection. Consume the automatic
        # planning hint so normalization does not expand broad legacy domains
        # back into unrelated capabilities; optional supplements stay intact.
        selection_input.pop("auto_planning", None)
    selection = capability_contract.normalize_selection(
        selection=selection_input,
        output=payload.output,
        realtime_policy=payload.realtime_policy,
        payload_level=payload_level,
        scope_type=scope_type,
        question_intent=question_intent,
        target_market=target_market,
        requested_domains=requested_domains,
        excluded_domains=excluded_domains,
        requested_capabilities=requested_capabilities,
        excluded_capabilities=excluded_selection_capabilities,
    )
    selection["capability_selection_mode"] = capability_selection_mode
    if scope_type == "us_watchlist" and "market_limit" in payload.model_fields_set:
        selected = set(selection["required"]) | set(selection["optional"])
        for capability in selected.intersection({"watchlist.ranking", "watchlist.radar"}):
            selection["limits"].setdefault(capability, payload.market_limit)
            selection["requested_limits"].setdefault(capability, payload.market_limit)
    if scope_type in {"market", "stock", "tw_index"} and str(target_market or "TW").upper() in {"TW", "TWSE", "TPEX"}:
        session_day = requested_tw_session_date(payload.question, explicit_value=params.get("trade_date"))
        if session_day is not None:
            selection["requested_session_date"] = session_day.isoformat()
    if has_explicit_capability_selection and scope_type == "stock" and (
        set(selection["required"]) - {"target.identity", "data.freshness"} == {"daily.ohlcv"}
    ):
        close_date = requested_tw_close_date(payload.question, explicit_value=params.get("trade_date"))
    if close_date and inferred_screening_selection is None:
        selection["close_trade_date"] = close_date.isoformat()
        selection["official_close_required"] = any(
            term in payload.question.casefold() for term in ("正式", "官方", "最終", "official", "final")
        )
    if has_explicit_capability_selection and scope_type == "stock" and "quote.session_close" in selection["required"]:
        strict_day = requested_tw_close_date(
            payload.question if not params.get("trade_date") else "收盤",
            explicit_value=params.get("trade_date"),
        )
        if strict_day is not None:
            selection["session_close_trade_date"] = strict_day.isoformat()
    if not has_explicit_capability_selection:
        for capability in requested_capabilities:
            origin = selection.get("capability_origins", {}).get(capability)
            if origin is not None and capability in selection["required"]:
                origin.update(origin="nlp_inferred", requested_as="required")
    selected_capabilities = {
        *list(selection.get("required") or []),
        *list(selection.get("optional") or []),
    }
    legacy_intraday_limit = params.get("intraday_limit")
    selection_limits = dict(selection.get("limits") or {})
    if (
        legacy_intraday_limit is not None
        and "intraday.bars" in selected_capabilities
        and "intraday.bars" not in selection_limits
        and "intraday.points" not in selection_limits
    ):
        if (
            isinstance(legacy_intraday_limit, bool)
            or not isinstance(legacy_intraday_limit, int)
        ):
            raise ValueError(
                "market_data_params.intraday_limit must be an integer."
            )
        selection_limits["intraday.bars"] = max(
            1,
            min(legacy_intraday_limit, 500),
        )
        selection["limits"] = selection_limits
    selection_domains = capability_contract.domains_for_selection(selection)
    requested_domains = tuple(
        dict.fromkeys((*requested_domains, *selection_domains))
    )
    providers = params.get("providers") if isinstance(params.get("providers"), list) else []
    requested_provider = str(params.get("provider") or (providers[0] if providers else "")).strip() or None
    strict_provider = params.get("strict_provider") is True

    selected_capability_set = {
        *selection.get("required", ()),
        *selection.get("optional", ()),
    }
    readonly_tw_research = scope_type == "market" and target_market == "TW" and bool(selected_capability_set & {
        "research.trade_setup", "research.trade_eligibility",
    })
    if scope_type == "stock" and (
        payload.contract_version == "omi.decision.v4" or has_explicit_capability_selection
    ):
        # v4 projects structure_v2 first. Explicit field projections, full
        # payloads and legacy report consumers retain the original graph.
        defer_structure_reports = (
            payload.contract_version == "omi.decision.v4" and has_explicit_capability_selection
            and payload_level != "full" and not (selection.get("fields") or {}).get("technical.structure")
        )
        return QueryPlan(
            intent=question_intent, intents=intents, target_type="tw_stock",
            response_mode=response_mode, reader_profile="capability_graph",
            payload_level=payload_level, diagnostics_level=diagnostics_level,
            required_capabilities=(), optional_capabilities=(), excluded_capabilities=(),
            required_readers=compile_tw_stock_read_plan(selected_capability_set, defer_structure_reports=defer_structure_reports),
            excluded_readers=(), freshness_scope=tuple(sorted(selected_capability_set)),
            external_refresh_allowed=effective_mode != "data_only", requested_domains=requested_domains,
            excluded_domains=excluded_domains, matched_positive_terms=positive_terms,
            matched_negative_terms=negative_terms, capability_selection_mode=capability_selection_mode,
            selected_action_reason="Taiwan stock selection compiles to deduplicated canonical read nodes.",
            requested_provider=requested_provider, strict_provider=strict_provider,
            selection=selection, selected_capabilities=tuple(selection["required"]),
            optional_selected_capabilities=tuple(selection["optional"]),
            max_response_bytes=int(selection["max_response_bytes"]),
            realtime_policy=str(selection["realtime_policy"]),
        )
    if (
        scope_type == "stock"
        and (
            has_explicit_capability_selection
            or question_intent == "regulation"
        )
        and bool(
            selected_capability_set & EVENT_ONLY_PUBLIC_CAPABILITIES
        )
        and selected_capability_set
        <= {
            "target.identity",
            "data.freshness",
            *EVENT_ONLY_PUBLIC_CAPABILITIES,
        }
    ):
        event_required_readers = ["get_stock"]
        event_required_capabilities = ["stock_master"]
        if "events.upcoming" in selected_capability_set:
            event_required_readers.append(
                "get_taiwan_stock_event_summary"
            )
            event_required_capabilities.append(
                "taiwan_corporate_events"
            )
        if selected_capability_set & {
            "events.history",
            "corporate.actions",
        }:
            event_required_readers.append(
                "get_taiwan_stock_event_history"
            )
            event_required_capabilities.append(
                "taiwan_corporate_event_history"
            )
        if selected_capability_set & {
            "regulation.disposition",
            "regulation.trading_restrictions",
        }:
            event_required_readers.append(
                "get_taiwan_disposition_status"
            )
            event_required_capabilities.append(
                "taiwan_disposition"
            )
        return QueryPlan(
            intent=question_intent,
            intents=intents,
            target_type="tw_stock",
            response_mode=response_mode,
            reader_profile="event_only",
            payload_level=payload_level,
            diagnostics_level=diagnostics_level,
            required_capabilities=tuple(event_required_capabilities),
            optional_capabilities=(),
            excluded_capabilities=EVENT_ONLY_EXCLUDED_CAPABILITIES,
            required_readers=tuple(event_required_readers),
            excluded_readers=EVENT_ONLY_EXCLUDED_READERS,
            freshness_scope=tuple(event_required_capabilities),
            external_refresh_allowed=False,
            requested_domains=requested_domains,
            excluded_domains=excluded_domains,
            matched_positive_terms=positive_terms,
            matched_negative_terms=negative_terms,
            capability_selection_mode=capability_selection_mode,
            selected_action_reason=(
                "Explicit Taiwan event/regulation capabilities use the "
                "cache-only stock event reader and exclude price, chart, "
                "technical, chip, fundamental, and broker-branch domains."
            ),
            requested_provider=requested_provider,
            strict_provider=strict_provider,
            selection=selection,
            selected_capabilities=tuple(selection["required"]),
            optional_selected_capabilities=tuple(selection["optional"]),
            max_response_bytes=int(selection["max_response_bytes"]),
            realtime_policy=str(selection["realtime_policy"]),
        )

    profile_only_selection = bool(
        scope_type == "stock"
        and has_explicit_capability_selection
        and selected_capability_set
        <= {
            "target.identity",
            "company.profile",
            "data.freshness",
        }
        and "company.profile" in selected_capability_set
    )
    quote_intraday_only_selection = bool(
        scope_type == "stock"
        and selected_capability_set
        & {
            "quote.snapshot",
            "quote.order_book",
            "quote.auction",
            "quote.session_close",
            "quote.official_close",
            "intraday.bars",
        }
        and selected_capability_set
        <= {
            "target.identity",
            "quote.snapshot",
            "quote.order_book",
            "quote.auction",
            "quote.session_close",
            "quote.official_close",
            "intraday.bars",
            "data.freshness",
        }
    )
    if (
        scope_type == "stock"
        and (
            profile_only_selection
            or quote_intraday_only_selection
            or (
                question_intent == "quote"
                and _is_pure_fast_path(
                    intents=intents,
                    requested_domains=request_domains_before_selection,
                    selection=selection,
                    allowed_intents={"quote", "data_freshness"},
                    allowed_domains={"quote", "intraday", "freshness"},
                    allowed_capabilities={
                        "target.identity",
                        "quote.snapshot",
                        "quote.order_book",
                        "quote.auction",
                        "quote.session_close",
                        "quote.official_close",
                        "intraday.bars",
                        "data.freshness",
                    },
                )
            )
        )
    ):
        required_capabilities = list(QUOTE_ONLY_REQUIRED_CAPABILITIES)
        excluded_capabilities = list(QUOTE_ONLY_EXCLUDED_CAPABILITIES)
        required_readers = ["get_stock", "read_taiwan_latest_daily_evidence"]
        excluded_readers = list(QUOTE_ONLY_EXCLUDED_READERS)
        freshness_scope = ["stock_master", "market_daily_price"]
        domain_reader_contract = {
            "quote": ("quote_snapshot", "read_taiwan_quote_evidence"),
            "intraday": ("live_intraday_bars", "read_taiwan_bars"),
        }
        for domain in requested_domains:
            contract = domain_reader_contract.get(domain)
            if contract is None:
                continue
            capability, reader = contract
            if capability not in required_capabilities:
                required_capabilities.append(capability)
            if capability in excluded_capabilities:
                excluded_capabilities.remove(capability)
            if reader not in required_readers:
                required_readers.append(reader)
            if reader in excluded_readers:
                excluded_readers.remove(reader)
            if domain not in freshness_scope:
                freshness_scope.append(domain)
        return QueryPlan(
            intent=question_intent,
            intents=intents,
            target_type="tw_stock",
            response_mode=response_mode,
            reader_profile="quote_only",
            payload_level=payload_level,
            diagnostics_level=diagnostics_level,
            required_capabilities=tuple(required_capabilities),
            optional_capabilities=(),
            excluded_capabilities=tuple(excluded_capabilities),
            required_readers=tuple(required_readers),
            excluded_readers=tuple(excluded_readers),
            freshness_scope=tuple(freshness_scope),
            external_refresh_allowed=False,
            requested_domains=requested_domains,
            excluded_domains=excluded_domains,
            matched_positive_terms=positive_terms,
            matched_negative_terms=negative_terms,
            capability_selection_mode=capability_selection_mode,
            selected_action_reason="Selected Taiwan quote/intraday evidence uses the bounded reader path and excludes unrelated refresh domains.",
            requested_provider=requested_provider,
            strict_provider=strict_provider,
            selection=selection,
            selected_capabilities=tuple(selection["required"]),
            optional_selected_capabilities=tuple(selection["optional"]),
            max_response_bytes=int(selection["max_response_bytes"]),
            realtime_policy=str(selection["realtime_policy"]),
        )

    identity_only_selection = bool(
        scope_type == "stock"
        and has_explicit_capability_selection
        and bool({"target.identity", "news.company_documents"} & selected_capability_set)
        and selected_capability_set
        <= {"target.identity", "data.freshness", "news.events", "news.company_documents"}
    )
    if identity_only_selection:
        return QueryPlan(
            intent=question_intent,
            intents=intents,
            target_type="tw_stock",
            response_mode=response_mode,
            reader_profile="identity_only",
            payload_level=payload_level,
            diagnostics_level=diagnostics_level,
            required_capabilities=("stock_master",),
            optional_capabilities=(),
            excluded_capabilities=(),
            required_readers=("get_stock",),
            excluded_readers=(
                "list_stock_ohlc_chart_data",
                "read_cross_market_context",
                "read_market_chips_context",
                "build_stock_technical_report",
                "get_broker_branch_trade_summary",
                "read_taiwan_source_health",
                "read_fundamentals",
            ),
            freshness_scope=("stock_master",),
            external_refresh_allowed=False,
            requested_domains=requested_domains,
            excluded_domains=excluded_domains,
            matched_positive_terms=positive_terms,
            matched_negative_terms=negative_terms,
            capability_selection_mode=capability_selection_mode,
            selected_action_reason=(
                "Explicit Taiwan identity selection executes only the stock "
                "master reader; selected external evidence is attached by its "
                "own outward projection."
            ),
            requested_provider=requested_provider,
            strict_provider=strict_provider,
            selection=selection,
            selected_capabilities=tuple(selection["required"]),
            optional_selected_capabilities=tuple(selection["optional"]),
            max_response_bytes=int(selection["max_response_bytes"]),
            realtime_policy=str(selection["realtime_policy"]),
        )

    technical_capabilities = {
        "technical.structure",
        "technical.indicators",
        "technical.swings",
        "technical.fibonacci",
        "technical.divergence",
        "technical.breakout",
        "technical.volume_profile",
        "technical.anchored_vwap",
        "technical.relative_strength",
        "technical.price_map",
    }
    technical_only_selection = bool(
        scope_type == "stock"
        and has_explicit_capability_selection
        and bool(selected_capability_set & technical_capabilities)
        and selected_capability_set
        <= {
            "target.identity",
            "daily.ohlcv",
            "data.freshness",
            *technical_capabilities,
        }
    )
    if technical_only_selection:
        price_map_only = "technical.price_map" in selected_capability_set and selected_capability_set <= {
            "target.identity", "technical.price_map", "data.freshness",
        }
        return QueryPlan(
            intent=question_intent,
            intents=intents,
            target_type="tw_stock",
            response_mode=response_mode,
            reader_profile="technical_only",
            payload_level=payload_level,
            diagnostics_level=diagnostics_level,
            required_capabilities=("stock_master", "market_daily_price"),
            optional_capabilities=(),
            excluded_capabilities=(),
            required_readers=("get_stock", "build_tw_stock_price_map") if price_map_only else (
                "get_stock",
                "list_stock_ohlc_chart_data",
                "build_stock_technical_report",
                "build_tw_stock_technical_evidence",
            ),
            excluded_readers=(
                "read_cross_market_context",
                "read_market_chips_context",
                "get_broker_branch_trade_summary",
                "read_taiwan_source_health",
                "read_fundamentals",
            ),
            freshness_scope=("stock_master", "market_daily_price"),
            external_refresh_allowed=False,
            requested_domains=requested_domains,
            excluded_domains=excluded_domains,
            matched_positive_terms=positive_terms,
            matched_negative_terms=negative_terms,
            capability_selection_mode=capability_selection_mode,
            selected_action_reason=(
                "Explicit Price Map selection delegates bars, indicators and corporate actions to the canonical map reader."
                if price_map_only else
                "Explicit Taiwan technical selection executes only identity, "
                "released daily bars, technical derivation, and freshness dependencies."
            ),
            requested_provider=requested_provider,
            strict_provider=strict_provider,
            selection=selection,
            selected_capabilities=tuple(selection["required"]),
            optional_selected_capabilities=tuple(selection["optional"]),
            max_response_bytes=int(selection["max_response_bytes"]),
            realtime_policy=str(selection["realtime_policy"]),
        )

    daily_only_selection = bool(
        scope_type == "stock"
        and has_explicit_capability_selection
        and "daily.ohlcv" in selected_capability_set
        and selected_capability_set
        <= {
            "target.identity",
            "daily.ohlcv",
            "data.freshness",
        }
    )
    if daily_only_selection:
        return QueryPlan(
            intent=question_intent,
            intents=intents,
            target_type="tw_stock",
            response_mode=response_mode,
            reader_profile="daily_only",
            payload_level=payload_level,
            diagnostics_level=diagnostics_level,
            required_capabilities=("stock_master", "market_daily_price"),
            optional_capabilities=(),
            excluded_capabilities=(),
            required_readers=("get_stock", "list_stock_ohlc_chart_data"),
            excluded_readers=(
                "read_cross_market_context",
                "read_market_chips_context",
                "build_stock_technical_report",
                "get_broker_branch_trade_summary",
                "read_taiwan_source_health",
                "read_fundamentals",
            ),
            freshness_scope=("stock_master", "market_daily_price"),
            external_refresh_allowed=False,
            requested_domains=requested_domains,
            excluded_domains=excluded_domains,
            matched_positive_terms=positive_terms,
            matched_negative_terms=negative_terms,
            capability_selection_mode=capability_selection_mode,
            selected_action_reason=(
                "Explicit Taiwan daily selection executes only identity, "
                "canonical daily bars, and freshness dependencies."
            ),
            requested_provider=requested_provider,
            strict_provider=strict_provider,
            selection=selection,
            selected_capabilities=tuple(selection["required"]),
            optional_selected_capabilities=tuple(selection["optional"]),
            max_response_bytes=int(selection["max_response_bytes"]),
            realtime_policy=str(selection["realtime_policy"]),
        )

    if (
        scope_type == "stock"
        and question_intent == "broker_branch"
        and _is_pure_fast_path(
            intents=intents,
            requested_domains=request_domains_before_selection,
            selection=selection,
            allowed_intents={"broker_branch", "data_freshness"},
            allowed_domains={"broker_branch", "freshness"},
            allowed_capabilities={
                "target.identity",
                "quote.snapshot",
                "broker_branch.summary",
                "data.freshness",
            },
        )
    ):
        return QueryPlan(
            intent=question_intent,
            intents=intents,
            target_type="tw_stock",
            response_mode=response_mode,
            reader_profile="broker_branch_only",
            payload_level=payload_level,
            diagnostics_level=diagnostics_level,
            required_capabilities=BROKER_BRANCH_REQUIRED_CAPABILITIES,
            optional_capabilities=(),
            excluded_capabilities=BROKER_BRANCH_EXCLUDED_CAPABILITIES,
            required_readers=("get_stock", "get_broker_branch_trade_summary"),
            excluded_readers=BROKER_BRANCH_EXCLUDED_READERS,
            freshness_scope=("stock_master", "broker_branch_trade_daily"),
            external_refresh_allowed=False,
            requested_domains=requested_domains,
            excluded_domains=excluded_domains,
            matched_positive_terms=positive_terms,
            matched_negative_terms=negative_terms,
            capability_selection_mode=capability_selection_mode,
            selected_action_reason="Broker-branch intent explicitly requested broker-branch evidence.",
            requested_provider=requested_provider,
            strict_provider=strict_provider,
            selection=selection,
            selected_capabilities=tuple(selection["required"]),
            optional_selected_capabilities=tuple(selection["optional"]),
            max_response_bytes=int(selection["max_response_bytes"]),
            realtime_policy=str(selection["realtime_policy"]),
        )

    return QueryPlan(
        intent=question_intent,
        intents=intents,
        target_type=scope_type,
        response_mode=response_mode,
        reader_profile="standard",
        payload_level=payload_level,
        diagnostics_level=diagnostics_level,
        required_capabilities=(),
        optional_capabilities=(),
        excluded_capabilities=(),
        required_readers=(),
        excluded_readers=(),
        freshness_scope=(),
        external_refresh_allowed=inferred_screening_selection is None and not readonly_tw_research,
        requested_domains=requested_domains,
        excluded_domains=excluded_domains,
        matched_positive_terms=positive_terms,
        matched_negative_terms=negative_terms,
        capability_selection_mode=capability_selection_mode,
        selected_action_reason=(
            "A Taiwan market ranking question uses the cache-only screening "
            "capabilities with backend-validated typed parameters."
            if inferred_screening_selection is not None
            else "General intent uses the standard capability planner."
        ),
        requested_provider=requested_provider,
        strict_provider=strict_provider,
        selection=selection,
        selected_capabilities=tuple(selection["required"]),
        optional_selected_capabilities=tuple(selection["optional"]),
        max_response_bytes=int(selection["max_response_bytes"]),
        realtime_policy=str(selection["realtime_policy"]),
        inferred_session_scope=(
            "extended"
            if scope_type == "us_stock"
            and "intraday.bars" in selected_capabilities
            and any(
                hint in _selection_question(payload.question, positive_only=True)
                for hint in PREMARKET_HINTS
            )
            else None
        ),
    )


def diagnostics_projection(
    *,
    level: str,
    query_plan: dict[str, Any],
    tool_plan: dict[str, Any],
    tool_runs: list[dict[str, Any]],
) -> dict[str, Any]:
    if level == "none":
        return {}
    output: dict[str, Any] = {
        "level": level,
        "query_scope": {
            "intent": query_plan.get("intent"),
            "required_capabilities": query_plan.get("required_capabilities") or [],
            "excluded_capabilities": query_plan.get("excluded_capabilities") or [],
            "freshness_scope": query_plan.get("freshness_scope") or [],
            "requested_domains": query_plan.get("requested_domains") or [],
            "excluded_domains": query_plan.get("excluded_domains") or [],
            "matched_positive_terms": query_plan.get("matched_positive_terms") or [],
            "matched_negative_terms": query_plan.get("matched_negative_terms") or [],
            "selected_action_reason": query_plan.get("selected_action_reason"),
        },
        "tool_run_counts": {
            "total": len(tool_runs),
            "failed": sum(
                1
                for run in tool_runs
                if str(run.get("status") or "").lower()
                in {"error", "failed", "timeout", "blocked"}
            ),
        },
    }
    if level == "debug":
        output["query_plan"] = query_plan
        output["tool_plan"] = tool_plan
        output["tool_runs"] = tool_runs
    return output
