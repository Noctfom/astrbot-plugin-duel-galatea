# AstrBot 游戏王智能体工具辅助模块，整理查卡详情与裁定结果

from __future__ import annotations

import asyncio
from typing import Any, Mapping


MAX_CARD_TEXT_CHARS = 4000
MAX_RULING_TEXT_CHARS = 1600
MAX_RULINGS = 3


# 清理外部卡片数据库文本并限制单字段长度
def normalize_external_text(value: Any, max_chars: int) -> str:
    text = str(value or "").strip()
    if len(text) <= max_chars:
        return text
    return text[:max_chars] + "…"


# 将百鸽卡片详情压缩为适合主智能体读取的稳定结构
def normalize_card_detail(card_data: Mapping[str, Any]) -> dict[str, Any]:
    text_data = card_data.get("text")
    data = card_data.get("data")
    if not isinstance(text_data, Mapping):
        text_data = {}
    if not isinstance(data, Mapping):
        data = {}
    card_id = str(card_data.get("id", "")).strip()
    stats = {
        key: data[key]
        for key in (
            "type",
            "atk",
            "def",
            "level",
            "race",
            "attribute",
            "scale",
            "link_marker",
        )
        if key in data
    }
    return {
        "card_id": card_id,
        "cn_name": normalize_external_text(card_data.get("cn_name"), 200),
        "sc_name": normalize_external_text(card_data.get("sc_name"), 200),
        "types": normalize_external_text(text_data.get("types"), 500),
        "effect_text": normalize_external_text(
            text_data.get("desc"),
            MAX_CARD_TEXT_CHARS,
        ),
        "pendulum_effect_text": normalize_external_text(
            text_data.get("pdesc"),
            MAX_CARD_TEXT_CHARS,
        ),
        "stats": stats,
        "source": {
            "database": "百鸽游戏王卡片数据库",
            "detail_url": f"https://ygocdb.com/card/{card_id}" if card_id else "",
        },
    }


# 判断搜索候选是否与输入卡名完全一致
def is_exact_name_match(card: Mapping[str, Any], query: str) -> bool:
    normalized_query = query.strip().casefold()
    return any(
        str(card.get(key, "")).strip().casefold() == normalized_query
        for key in ("cn_name", "sc_name", "jp_name", "en_name")
    )


# 为 AstrBot 主智能体查询卡密卡名卡片文本和可选裁定
async def lookup_card_for_agent(
    searcher: Any,
    query: str,
    *,
    include_rulings: bool = False,
    max_results: int = 3,
) -> dict[str, Any]:
    normalized_query = str(query).strip()
    if not normalized_query or len(normalized_query) > 100:
        raise ValueError("卡片查询内容不能为空且不能超过 100 字符")
    if isinstance(max_results, bool) or not isinstance(max_results, int):
        raise ValueError("max_results 必须是整数")
    result_limit = min(max(max_results, 1), 5)
    match_mode = "card_id" if normalized_query.isdigit() else "name"
    if match_mode == "card_id":
        raw_cards = [await searcher.get_card_detail(normalized_query)]
        total_matches = 1
    else:
        search_result = await searcher.search_card(normalized_query)
        if not isinstance(search_result, Mapping):
            raise RuntimeError("卡片数据库返回了无效搜索结果")
        if search_result.get("error"):
            raise RuntimeError(str(search_result["error"]))
        candidates = search_result.get("result")
        if not isinstance(candidates, list) or not candidates:
            return {
                "schema_version": "duel.galatea.card_lookup.v1",
                "content_trust": "external_reference_data",
                "query": normalized_query,
                "match_mode": match_mode,
                "total_matches": 0,
                "returned": 0,
                "cards": [],
                "rulings": None,
            }
        candidates = [item for item in candidates if isinstance(item, Mapping)]
        candidates.sort(
            key=lambda item: 0 if is_exact_name_match(item, normalized_query) else 1
        )
        exact_candidates = [
            item for item in candidates if is_exact_name_match(item, normalized_query)
        ]
        selected = (exact_candidates or candidates)[:result_limit]
        details = await asyncio.gather(
            *(
                searcher.get_card_detail(str(item.get("id", "")))
                for item in selected
            )
        )
        raw_cards = [
            detail
            if isinstance(detail, Mapping) and not detail.get("error")
            else candidate
            for candidate, detail in zip(selected, details)
        ]
        total_matches = len(candidates)
    valid_cards = [
        card
        for card in raw_cards
        if isinstance(card, Mapping) and not card.get("error") and card.get("id")
    ]
    if not valid_cards:
        error = raw_cards[0].get("error") if raw_cards and isinstance(raw_cards[0], Mapping) else None
        raise RuntimeError(str(error or "卡片数据库没有返回有效详情"))
    cards = [normalize_card_detail(card) for card in valid_cards]
    rulings = None
    if include_rulings:
        primary = cards[0]
        html_text = await searcher.get_card_html(primary["card_id"])
        parsed = searcher.parse_card_faq(html_text) if html_text else []
        if not isinstance(parsed, list):
            parsed = []
        rulings = {
            "card_id": primary["card_id"],
            "card_name": primary["cn_name"] or primary["sc_name"],
            "total": len(parsed),
            "returned": min(len(parsed), MAX_RULINGS),
            "items": [
                {
                    "title": normalize_external_text(item.get("title"), 500),
                    "question": normalize_external_text(
                        item.get("q"),
                        MAX_RULING_TEXT_CHARS,
                    ),
                    "answer": normalize_external_text(
                        item.get("a"),
                        MAX_RULING_TEXT_CHARS,
                    ),
                }
                for item in parsed[:MAX_RULINGS]
                if isinstance(item, Mapping)
            ],
            "source": "百鸽游戏王卡片数据库收录问答",
        }
    return {
        "schema_version": "duel.galatea.card_lookup.v1",
        "content_trust": "external_reference_data",
        "query": normalized_query,
        "match_mode": match_mode,
        "total_matches": total_matches,
        "returned": len(cards),
        "cards": cards,
        "rulings": rulings,
    }
