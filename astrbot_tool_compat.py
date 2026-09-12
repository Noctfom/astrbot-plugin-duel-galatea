# AstrBot 工具集兼容模块，负责跨版本安全筛选主智能体工具

from __future__ import annotations

import json
from typing import Any, Iterable, Mapping


LLM_FAILURE_TEXT_PREFIXES = (
    "all chat models failed",
    "all available chat models are unavailable",
)


# 判断 AstrBot 是否返回了不应转发给游戏玩家的模型错误
def is_llm_failure_response(role: Any, text: Any) -> bool:
    normalized_role = str(role or "").strip().lower()
    normalized_text = " ".join(str(text or "").split()).strip().lower()
    if normalized_role in {"err", "error"}:
        return True
    return any(
        normalized_text.startswith(prefix)
        for prefix in LLM_FAILURE_TEXT_PREFIXES
    )


# 从 AstrBot 多模态内容中提取可安全复用的纯文本
def extract_plain_context_text(content: Any) -> str:
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, Mapping):
        text = content.get("text")
        return str(text).strip() if isinstance(text, str) else ""
    if not isinstance(content, list):
        return ""
    parts = []
    for item in content:
        if not isinstance(item, Mapping):
            continue
        if str(item.get("type") or "") not in {
            "text",
            "input_text",
            "output_text",
        }:
            continue
        text = item.get("text")
        if isinstance(text, str) and text.strip():
            parts.append(text.strip())
    return "\n".join(parts)


# 将 AstrBot 会话历史降为不含悬空工具调用的有界纯文本上下文
def build_plain_chat_context(
    history: Any,
    *,
    max_messages: int = 6,
    max_chars: int = 4000,
) -> list[dict[str, str]]:
    if not isinstance(history, list):
        return []
    selected = []
    character_count = 0
    for item in reversed(history):
        if not isinstance(item, Mapping):
            continue
        role = str(item.get("role") or "").strip().lower()
        if role not in {"user", "assistant"}:
            continue
        content = extract_plain_context_text(item.get("content"))
        if not content or is_llm_failure_response("", content):
            continue
        message = {"role": role, "content": content}
        serialized_size = len(
            json.dumps(message, ensure_ascii=False, separators=(",", ":"))
        )
        if serialized_size > max_chars:
            continue
        if selected and character_count + serialized_size > max_chars:
            break
        selected.append(message)
        character_count += serialized_size
        if len(selected) >= max_messages:
            break
    selected.reverse()
    return selected


# 按名称构建工具子集并优先保留新版权限代理
def build_named_tool_set(
    tool_manager: Any,
    tool_set_type: type,
    names: Iterable[str],
) -> Any:
    requested = tuple(dict.fromkeys(str(name).strip() for name in names if str(name).strip()))
    selected = tool_set_type()
    full_set_factory = getattr(tool_manager, "get_full_tool_set", None)
    if callable(full_set_factory):
        full_set = full_set_factory()
        for name in requested:
            tool = full_set.get_tool(name)
            if tool is not None:
                selected.add_tool(tool)
    else:
        resolver = getattr(tool_manager, "get_func", None)
        if not callable(resolver):
            resolver = getattr(tool_manager, "get_tool", None)
        if not callable(resolver):
            raise RuntimeError("当前 AstrBot 工具管理器缺少可用的工具查询接口")
        for name in requested:
            tool = resolver(name)
            if tool is not None:
                selected.add_tool(tool)
    missing = [name for name in requested if selected.get_tool(name) is None]
    if missing:
        raise RuntimeError(f"AstrBot 缺少远程决策工具: {', '.join(missing)}")
    return selected
