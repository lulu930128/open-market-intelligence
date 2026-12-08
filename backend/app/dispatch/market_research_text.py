"""Discord presentation only. Eligibility, order and scenario wording belong to their owners."""
from datetime import date, datetime
from zoneinfo import ZoneInfo


def _pct(value):
    return f"{value:+.2f}%" if isinstance(value, (int, float)) else "漲跌待核"


def _clock(value):
    try:
        stamp = datetime.fromisoformat(str(value))
        if stamp.tzinfo:
            return stamp.astimezone(ZoneInfo("Asia/Taipei")).strftime("%H:%M")
    except ValueError:
        pass
    return "時間待核"


def _name(row):
    return row["symbol"] + " " + (row.get("name") or "")


def _size(text):
    return len(text.encode("utf-16-le")) // 2


_SIDE = {"long": "多", "short": "空", "neutral": "觀察"}
_CHANGE = {"initial": "當前追蹤", "new_research": "新收錄研究", "added": "本次新增列入", "updated": "研究更新", "revised": "研究改版",
           "closed": "停止沿用", "moved": "位置改變", "basis_changed": "比較基準不同",
           "restored": "資料恢復", "lost": "暫失資料", "availability": "可比狀態改變", "unchanged": "狀態未變", "unresolved": "兩次不可比",
           "inactive": "歷史情境", "scheduled": "未生效"}
_POSITION = {"WAIT_EDGE": "未到邊界", "AT_EDGE": "到邊界", "LOCAL_ONLY": "越局部價",
             "AT_TRIGGER": "碰完整門檻", "CROSSED_WAIT_CLOSE": "越門檻待收盤",
             "ADVERSE_CROSS": "逆向越界待核", "OBSERVED": "追蹤中", "NO_QUOTE": "缺成交",
             "NOT_COMPARABLE": "基準不可比", "DATA_UNKNOWN": "資料待核",
             "INVALIDATED": "已失效", "EXPIRED": "已到期", "SCHEDULED": "未生效"}
_PRIORITY = {"closed": 0, "moved": 1, "revised": 2, "updated": 2, "new_research": 3, "added": 3, "basis_changed": 4, "availability": 5, "restored": 5, "lost": 5}


def _brief_state(s):
    side = s["direction"]
    edge = "上緣" if side == "long" else "下緣"
    observed = {
        "reversal": "守低待回升" if side == "long" else "壓高待轉弱",
        "range": "待脫離整理再看回測", "event": "續看事件後量價",
    }.get(s.get("watch_kind"), "續核原條件")
    level = s.get("reference_level")
    if level is not None and s.get("watch_kind") == "reversal":
        observed += f"（原確認位 {level:g}）"
    return {
        "WAIT_EDGE": f"待測{edge}", "AT_EDGE": f"到{edge}待確認",
        "LOCAL_ONLY": "越局部價，待完整窗口", "AT_TRIGGER": "碰門檻待越過",
        "CROSSED_WAIT_CLOSE": "越門檻待核收盤與量能", "ADVERSE_CROSS": "逆向越界，核對失效條件",
        "OBSERVED": observed, "NO_QUOTE": "待成交", "NOT_COMPARABLE": "待對齊基準",
        "DATA_UNKNOWN": "待核資料", "INVALIDATED": "失效停用", "EXPIRED": "到期停用",
    }.get(s["state"], "狀態待核")


def _brief_quote(q):
    price = (q.get("evidence") or {}).get("value")
    if price is None or not q.get("trade_at"):
        return q.get("label") or "缺成交"
    day = str(q.get("trade_date") or "")[5:].replace("-", "/")
    delay = "，延遲" if q.get("delayed") else ""
    return f"{price}（{day} {_clock(q['trade_at'])}{delay}）"


def _highlights(research, post_day=None):
    """Rank the full set before the three-stock presentation limit. Keep both active sides."""
    baseline = (research.get("comparison") or {}).get("baseline")
    # Only the journal's latest-events projection selects live highlights.
    # The fixed roster can also contain older heads with different collapse keys.
    by_symbol = {g["symbol"]: (g, g["scenarios"]) for g in research["groups"] if g["scenarios"]}
    ranked = []
    for order, (symbol, (group, scenarios)) in enumerate(by_symbol.items()):
        active = [s for s in scenarios if s["state"] not in {"INVALIDATED", "EXPIRED", "SCHEDULED"}]
        def key(s):
            kind = s.get("change", {}).get("kind")
            return (_PRIORITY.get(kind, 9), bool(post_day and s["basis_date"] != post_day),
                    {"CROSSED_WAIT_CLOSE": 0, "ADVERSE_CROSS": 1, "AT_TRIGGER": 2,
                     "LOCAL_ONLY": 3, "AT_EDGE": 4}.get(s["state"], 5),
                    not bool(group.get("quote")), s["state"] in {"NO_QUOTE", "NOT_COMPARABLE", "DATA_UNKNOWN"},
                    -date.fromisoformat(s["basis_date"]).toordinal(),
                    not bool((s.get("price_map") or {}).get("usable")))
        eligible = ([s for s in scenarios if s.get("change", {}).get("kind") in _PRIORITY]
                    if baseline else active)
        if not eligible:
            continue
        lead = min(eligible, key=key)
        sides = {s["direction"] for s in active}
        multi = {"long", "short"} <= sides
        chosen = [lead]
        for side in ("long", "short"):
            options = [s for s in active if s["direction"] == side]
            if options and lead not in options:
                chosen.append(min(options, key=key))
        parts = []
        for s in chosen:
            change = s.get("change", {})
            kind = change.get("kind")
            state = _brief_state(s)
            if kind == "moved":
                state = _POSITION.get(change["previous_state"], change["previous_state"]) + "→" + state
            elif kind in _PRIORITY:
                state = _CHANGE[kind] + " " + state
            if s.get("map_demand") == "input_unresolved":
                state += "，資料待核"
            if post_day and s["basis_date"] != post_day:
                state += f"（基準 {s['basis_date'][5:]}）"
            parts.append(f"{_SIDE[s['direction']]}方{state}")
        label = "多空並存 · " if multi else ""
        quote = _brief_quote(group.get("quote") or {})
        line = f"**{_name(group)}**｜{label}{' ／ '.join(parts)}｜{quote}"
        ranked.append(((*key(lead), not multi, order), symbol, line))
    return sorted(ranked), len(by_symbol)


def research_text(model, *, test=False, displayed=None):
    selected = model.phase_selection
    research = selected["research_summary"]
    phase = model.phase
    pre = phase == "preopen"
    post = phase == "postclose"
    lane = "試撮，非成交" if pre else "收盤" if post else "盤中"
    basis = selected["daily_sample_cap"]
    mode = "重播 · 依可見快取重建" if model.evidence_axes["evidence_time_mode"] == "replay" else "台北"
    title = {"preopen": "開盤前觀察", "intraday": "盤中研究追蹤", "postclose": "收盤回顧與下次開盤觀察"}[phase]
    lines = [f"**{'測試派報 · ' if test else ''}{title}**　{model.report_date} {_clock(research['checked_at'])}（{mode}）"]
    for row in model.indices.get("items", []):
        label = {"TAIEX": "加權", "TPEX": "櫃買"}.get(row["index_id"], row["index_id"])
        value = row.get("value", row.get("close"))
        if isinstance(value, (float, int)):
            stamp = f"{basis} 昨收參考" if pre else _clock(row.get("event_time") or row.get("as_of"))
            lines.append(f"{label} {value:,.2f}　{_pct(row.get('change_pct'))} · {stamp}")
    references = model.indices.get("delayed_references", []) if phase == "intraday" else []
    for row in references:
        label = {"TAIEX": "加權", "TPEX": "櫃買"}.get(row["index_id"], row["index_id"])
        source = {"fugle_http_index_quote": "Fugle"}.get(row["source"], row["source"])
        stamp = datetime.fromisoformat(row["event_time"]).strftime("%H:%M:%S")
        lines.append(f"{label} {row['value']:,.2f} · {stamp} {source} · 延遲參考，非目前值")
    if len(model.indices.get("items", [])) + len(references) < 2:
        lines.append("部分指數尚無符合本時段的資料。")
    b = model.breadth
    counts = [b.get(k) for k in ("advance_count", "decline_count", "unchanged_count")]
    if all(isinstance(v, int) for v in counts):
        span = f" · 可分類 {sum(counts)}/{b['universe_count']}" if b.get("universe_count") else ""
        lines.append(f"{lane}廣度 {_clock(b.get('as_of'))}　漲 {counts[0]}／跌 {counts[1]}／平 {counts[2]}{span}")
    elif not pre:
        lines.append("廣度資料不足，無法判讀全市場漲跌。")
    v = model.volume
    amount = v.get("current_cumulative_trade_value")
    if not pre and v.get("trade_value_complete") and isinstance(amount, (float, int)):
        ratios = []
        for days in (5, 20):
            baseline = v.get(f"same_time_baseline_{days}d") or {}
            ratio = baseline.get("pace_ratio")
            if baseline.get("decision_usable") and isinstance(ratio, (float, int)):
                ratios.append(f"{days}日 {ratio:.2f} 倍")
        lines.append(f"兩市成交額 {_clock(v.get('as_of'))}　{amount / 1e8:,.0f} 億元 · " +
                     ("同時點中位數比較 " + "／".join(ratios) if ratios else "同時點量比待核"))
    elif not pre:
        lines.append("兩市成交額尚未對齊，暫不比較量能。")
    if pre:
        overseas = [f"{r.get('label')} {r.get('price')} {_pct(r.get('change_pct'))}（{str(r.get('as_of'))[:10]}）"
                    for r in model.cross_market_strip.get("promoted", []) if r.get("price") is not None]
        lines.append("隔夜參考 · " + ("、".join(overseas[:3]) or "缺可核對的海外資料"))
    if pre or post:
        sectors = model.strong_sectors
        sample_day = model.report_date if post else basis
        lines.append(f"\n**產業 · {sample_day} 日線樣本**")
        lines.append("、".join(f"{s.get('industry')} {_pct(s.get('average_change_pct'))}" for s in sectors[:3])
                     or "該日產業樣本尚未齊備。")
    if not post:
        groups = selected["groups"].get("groups", [])
        lines.append(f"\n**{lane}族群** · 依已覆蓋成員，群組可能重疊")
        unmapped = selected["groups"].get("coverage", {}).get("unmapped_industry_member_count")
        if unmapped:
            lines.append(f"另有 {unmapped} 檔產業代碼未對應，保留市場統計，不列產業排行。")
        def group_label(g):
            name = str(g.get("group_name") or "未命名")
            if _size(name) > 80:
                name = name[:36] + "…"
            return (f"{name} 平均 {_pct(g.get('mean_return_pct'))}／中位 {_pct(g.get('median_return_pct'))}"
                    f"（{g.get('classified_count', '待核')}/{g.get('member_count', '待核')}）")
        lines.append("、".join(group_label(g) for g in groups[:3]) or "此時段缺合格族群樣本")
    rows = research["groups"]
    highlights, total = _highlights(research, str(model.report_date) if post else None)
    comparison = research.get("comparison") or {}
    previous = comparison.get("baseline")
    if previous:
        heading = f"與 {_clock(previous['checked_at'])} 已送報告比較 · {len(highlights)} 檔追蹤狀態有變"
        if comparison["counts"].get("unresolved") or comparison.get("absent_from_scope"):
            heading += "，另有不可比或本次未列情境"
        if not highlights:
            heading += ("。可比範圍無新增變化" if comparison["counts"].get("unchanged")
                        else "。無可確認變化的情境")
    else:
        heading = "本日此時段無可比已送報告，以下為當前追蹤狀態"
    if not rows:
        heading += "。研究清單未列出情境"
    if post and not any(s["basis_date"] == str(model.report_date) for g in rows for s in g["scenarios"]):
        heading += "。尚無本日收盤研究，沿用原基準"
    # Put the research ahead of secondary market details on narrow screens.
    title = "下次開盤追蹤" if post else "開盤觀察" if pre else "候選進展"
    tail = lines[1:]
    roster = research["fixed"]
    tail.append(f"日線基準 {basis} · 固定觀察 {len(roster)} 檔 · 缺成交 {len(research['missing_quotes'])} 檔")
    if model.evidence_axes["evidence_time_mode"] == "replay":
        tail.append("固定名單依目前設定，情境只採當時已知版本。")
    preparation = research.get("preparation", {}).get("status")
    if preparation == "failed":
        tail.append("準備失敗，僅採同日可讀快取。")
    elif preparation == "not_requested":
        tail.append("依指定時點整理，未另行補抓。")
    elif preparation not in (None, "ready"):
        tail.append("部分資料待補，依各筆時間判讀。")
    tail.append("完整研究與固定名單見 TXT、CSV，含舊版與失效情境。延遲價僅供定位，需收盤確認者仍待核對。")
    shown = []
    def compose():
        return "\n".join([lines[0], heading, f"**{title} · 本則 {len(shown)}／研究庫 {total} 檔**",
                          *shown, "", *tail])
    for _, symbol, line in highlights[:3]:
        shown.append(line)
        if _size(compose()) > 2000:
            shown.pop()
            break
        if displayed is not None:
            displayed.append(symbol)
    content = compose()
    if _size(content) > 2000:
        raise ValueError("Discord content exceeds 2000 UTF-16 units")
    return content


def _rows(research):
    # The fixed roster overlaps the journal. Preserve fixed-only scenarios and
    # explicit roster entries with no scenario, without counting a revision twice.
    fixed = {g["symbol"] for g in research["fixed"]}
    seen = set()
    for group in research["groups"] + research["fixed"]:
        for s in group["scenarios"] or [None]:
            key = group["symbol"], s["revision_id"] if s else None
            if key not in seen:
                seen.add(key)
                yield group, s or {}, group["symbol"] in fixed


def _detail(group, s, fixed):
    q = group["quote"]
    price_map = s.get("price_map") or {}
    side = {"long": "多方", "short": "空方", "neutral": "方向未定", None: "無情境"}[s.get("direction")]
    if s.get("state") == "INVALIDATED":
        status = "已失效"
    elif s.get("state") == "EXPIRED":
        status = "已到期"
    elif s.get("state") == "SCHEDULED":
        status = "尚未生效"
    else:
        status = {"NO_QUOTE": "缺成交", "NOT_COMPARABLE": "基準不可比", "DATA_UNKNOWN": "定位資料不足",
                  "ADVERSE_CROSS": "逆向越界待核", "CROSSED_WAIT_CLOSE": "越過門檻待收盤"}.get(
                      s.get("state"), "研究追蹤" if s else "名單無情境")
        if s.get("map_demand") == "input_unresolved":
            status = "研究輸入待核"
    zones = "、".join(price_map.get("zones", ()))
    if zones:
        zones = ("提案保存 " if price_map.get("scope") == "frozen_nomination" else "基準日 ") + zones
    delta = s.get("change") or {}
    return {"代碼": group["symbol"], "名稱": group.get("name"), "固定觀察": "是" if fixed else "否",
            "狀態": status, "方向": side, "研究基準": s.get("basis_date"),
            "基準狀態": s.get("basis_state"), "情境狀態": s.get("state"),
            "研究記錄時間": s.get("journal_recorded_at"), "研究版次": s.get("journal_revision"),
            "相較前報": _CHANGE.get(delta.get("kind")), "前報位置": delta.get("previous_position"),
            "前報成交時間": delta.get("previous_trade_at"), "前報版本": delta.get("previous_revision"),
            "成交價": (q.get("evidence") or {}).get("value"), "成交時間": q.get("trade_at"),
            "行情來源": q.get("source_label") or q.get("source"), "來源代碼": q.get("source"), "時效": ("延遲參考" if q.get("delayed") else "成交") if q else "缺成交",
            "入選原因": s.get("why"), "位置": s.get("position"), "下一條件": s.get("next_condition"),
            "價區": zones, "價區版本": price_map.get("revision"), "原研究原因碼": "、".join(s.get("input_reasons", ())),
            "限制": "、".join(s.get("limitations", ())),
            "creation_id": s.get("creation_id"), "revision_id": s.get("revision_id")}


def _plain(row):
    fields = [f"{row['代碼']} {row['名稱'] or ''} · {row['狀態']} · {row['方向']}"
              + (" · 固定觀察" if row["固定觀察"] == "是" else "")]
    if row["成交時間"]:
        fields.append(f"成交 {row['成交價']} · {row['成交時間']} · {row['行情來源']} · {row['時效']}")
    else:
        fields.append("缺可核對的成交")
    if row["revision_id"]:
        fields.append(f"{row['研究基準']} {row['入選原因']}")
        fields.extend(f"{key}　{row[key]}" for key in ("研究範圍", "同股追蹤", "研究記錄時間", "研究版次", "相較前報", "前報位置", "前報成交時間", "前報版本", "位置", "下一條件", "價區", "價區版本", "限制", "原研究原因碼") if row[key])
        fields.append(f"研究 {row['creation_id']} / 版本 {row['revision_id']}")
    return "\n".join(fields) + "\n\n"


def _csv_line(values):
    import csv
    from io import StringIO
    stream = StringIO(newline="")
    def cell(value):
        text = "" if value is None else str(value)
        return "'" + text if text.lstrip().startswith(("=", "+", "-", "@")) else text
    csv.writer(stream).writerow([cell(v) for v in values])
    return stream.getvalue()


def _parts(stem, extension, mime, header, blocks):
    from .discord_sender import DiscordAttachment, MAX_ATTACHMENT_BYTES
    prefix = header.encode("utf-8-sig")
    parts = []
    part = bytearray(prefix)
    for block in blocks:
        data = block.encode()
        if len(part) + len(data) > MAX_ATTACHMENT_BYTES and len(part) > len(prefix):
            parts.append(bytes(part))
            part = bytearray(prefix)
        part.extend(data)
    parts.append(bytes(part))
    return [DiscordAttachment(stem + (f"_{i:02d}" if len(parts) > 1 else "") + extension, data, mime)
            for i, data in enumerate(parts, 1)]


def research_attachments(model, content):
    """Export only public research fields. Keep raw receipts in the local delivery snapshot."""
    research = model.phase_selection["research_summary"]
    rows = [_detail(*item) for item in _rows(research)]
    comparison = research.get("comparison") or {}
    baseline = comparison.get("baseline") or {}
    journal = {(g["symbol"], s["revision_id"]) for g in research["groups"] for s in g["scenarios"]}
    directions = {}
    for row in rows:
        included = (row["代碼"], row["revision_id"]) in journal
        row["研究範圍"] = "本次候選清單" if included else "僅固定名單，未列入本次候選"
        if included and row["情境狀態"] not in {None, "SCHEDULED", "INVALIDATED", "EXPIRED"}:
            directions.setdefault(row["代碼"], set()).add(row["方向"])
    for row in rows:
        sides = directions.get(row["代碼"], set())
        row["同股追蹤"] = "多空並存" if {"多方", "空方"} <= sides else "、".join(sorted(sides))
        row.update(前報讀取時間=baseline.get("checked_at"), 前報識別=baseline.get("delivery_id"))
    count = sum(bool(row["revision_id"]) for row in rows)
    header = (content.replace("**", "") + f"\n\n研究明細 · {count} 個不同版本的情境，含已失效與到期紀錄。\n"
              "依派報時點整理，價區依基準日位置標示，不隨盤中價格重排。延遲價格只供定位。\n"
              "固定名單與研究清單重疊的情境只列一次。研究條件不代表執行資格。\n\n")
    if baseline:
        header += f"比較前報 {baseline['checked_at']} · {baseline['delivery_id']}。位置變化只比較兩次可見成交。\n"
        header += f"前報有 {comparison['absent_from_scope']} 個情境本次未列，不據此判定失效。\n\n"
    attachments = _parts("full_report", ".txt", "text/plain; charset=utf-8", header, map(_plain, rows))
    if rows:
        attachments.extend(_parts("research", ".csv", "text/csv; charset=utf-8",
            _csv_line(["報告讀取時間", *rows[0]]),
            (_csv_line([research["checked_at"], *row.values()]) for row in rows)))
    return attachments
