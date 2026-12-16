"""Shared rules and public board for the card guessing game."""

from __future__ import annotations

import asyncio
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
import logging
import random
import re
from time import monotonic
import unicodedata
from typing import Mapping
from weakref import WeakValueDictionary

from .guess_card_data import (
    CARD_TYPES,
    MONSTER,
    CardSearch,
    GuessCard,
    GuessCardCatalog,
    GuessCardCatalogSource,
    normalize_name,
)


ROUND_SECONDS = 10 * 60
MODE_NAMES = {"预选": "预选", "全随机": "全随机", "featured": "预选", "random": "全随机"}
LEVEL_COLUMNS = {"": "星/阶/LINK", "星": "等级", "阶": "阶级", "LINK": "LINK值"}
ART_CLUE = "卡图线索。看看这张卡的插画局部。"
Scope = tuple[str, str, str]


@dataclass(frozen=True, slots=True)
class GuessCardSettings:
    timeout_minutes: int = ROUND_SECONDS // 60
    max_guesses: int = 8
    default_mode: str = "预选"
    show_card_image: bool = True
    agent_feedback: bool = False
    database_path: str = ""

    @classmethod
    def from_mapping(cls, values: Mapping) -> GuessCardSettings:
        if set(values) - cls.__dataclass_fields__.keys():
            raise ValueError("猜卡设置包含未知字段。")
        settings = cls(**values)
        if type(settings.timeout_minutes) is not int or not 1 <= settings.timeout_minutes <= 60:
            raise ValueError("超时时长须为 1–60 分钟的整数。")
        if type(settings.max_guesses) is not int or not 1 <= settings.max_guesses <= 20:
            raise ValueError("猜测次数须为 1–20 的整数。")
        if settings.default_mode not in ("预选", "全随机"):
            raise ValueError("默认题库须为预选或全随机。")
        if type(settings.show_card_image) is not bool or type(settings.agent_feedback) is not bool:
            raise ValueError("卡图和主智能体配文须为开关值。")
        if not isinstance(settings.database_path, str) or "\0" in settings.database_path:
            raise ValueError("猜卡数据库路径须为有效文本。")
        return cls(**{**values, "database_path": settings.database_path.strip()})


@dataclass(frozen=True, slots=True)
class Cell:
    value: str
    comparison: str = ""

    def as_text(self) -> str:
        return " ".join(part for part in (self.value, self.comparison) if part)


EMPTY_CELL = Cell("—")


@dataclass(frozen=True, slots=True)
class GuessBoard:
    mode: str
    columns: tuple[str, ...]
    rows: tuple[tuple[Cell, ...], ...]
    remaining: int
    finished: bool

    @property
    def title(self) -> str:
        status = "本局结束" if self.finished else f"还可猜 {self.remaining} 次"
        return f"游戏王猜卡 · {self.mode} · {status}"

    def as_text(self) -> str:
        return "\n".join((self.title, "｜".join(self.columns),
                          *("｜".join(cell.as_text() for cell in row) for row in self.rows)))


@dataclass(frozen=True, slots=True)
class GuessArtHint:
    card_id: int
    pendulum: bool


@dataclass(frozen=True, slots=True)
class GuessResult:
    text: str
    board: GuessBoard | None = None
    allow_agent_feedback: bool = False
    revealed_card_id: int | None = None
    art_hint: GuessArtHint | None = None


@dataclass(frozen=True, slots=True)
class _Clue:
    text: str
    column: str | None = None


@dataclass(slots=True)
class _Round:
    catalog: GuessCardCatalog
    answer: GuessCard
    mode: str
    owner: str
    deadline: float
    max_guesses: int
    guesses: list[GuessCard] = field(default_factory=list)
    type_unlocked: bool = False
    hints: list[str] = field(default_factory=list)
    clues: tuple[_Clue, ...] = ()
    next_clue: int = 0

    @property
    def revealed_answer(self) -> str:
        return f"答案是「{self.answer.name}」（{self.answer.id:08d}）。"

    def timeout_result(self) -> GuessResult:
        return GuessResult(f"本局已超时。{self.revealed_answer}", self.board(finished=True),
                           revealed_card_id=self.answer.id)

    def board(self, *, finished: bool = False) -> GuessBoard:
        columns = ("猜测", "类型")
        level_kind = ""
        if self.type_unlocked:
            if self.answer.kind == MONSTER:
                # A matching guess makes the kind of numeric stat public.
                answer_kind = self.answer.level_kind
                if finished or any(guess.level_kind == answer_kind for guess in self.guesses):
                    level_kind = answer_kind
                columns += ("子类", "属性", "种族", LEVEL_COLUMNS[level_kind], "ATK")
                if level_kind in ("星", "阶"):
                    columns += ("DEF",)
                columns += ("字段",)
                if any(guess.scale is not None for guess in self.guesses):
                    columns += ("灵摆",)
            else:
                columns += ("子类", "字段", "效果标签")
        return GuessBoard(
            self.mode,
            columns,
            tuple(self._row(guess, columns) for guess in self.guesses),
            self.max_guesses - len(self.guesses),
            finished,
        )

    def _row(self, guess: GuessCard, columns: tuple[str, ...]) -> tuple[Cell, ...]:
        answer = self.answer
        same_type = guess.kind == answer.kind
        first_cells = (Cell(guess.name, "✓" if guess.id == answer.id else ""),
                       Cell(CARD_TYPES[guess.kind], "✓" if same_type else "×"))
        if not self.type_unlocked or not same_type:
            return first_cells + (EMPTY_CELL,) * (len(columns) - len(first_cells))

        subtype = _label_cell(guess.subtypes, answer.subtypes)
        series = self._series_cell(guess)
        if answer.kind != MONSTER:
            return first_cells + (subtype, series, _label_cell(guess.effect_tags, answer.effect_tags))

        level = Cell("", "×")
        if guess.level_kind == answer.level_kind:
            level = _number_cell(guess.level, answer.level, _format_level(guess))
        monster_cells = first_cells + (
            subtype, _label_cell(guess.attribute, answer.attribute), _label_cell(guess.race, answer.race),
            level, _number_cell(guess.attack, answer.attack),
        )
        if "DEF" in columns:
            monster_cells += (_number_cell(guess.defense, answer.defense),)
        monster_cells += (series,)
        if "灵摆" in columns:
            if guess.scale is None:
                return monster_cells + (EMPTY_CELL,)
            scale = "/".join(str(value) for value in guess.scale)
            return monster_cells + (Cell(scale, "✓" if guess.scale == answer.scale else "×"),)
        return monster_cells

    def _series_cell(self, guess: GuessCard) -> Cell:
        value = "／".join(self.catalog.series_label(code) for code in sorted(guess.series)) or EMPTY_CELL.value
        answer_series = self.answer.series
        if guess.series == answer_series:
            return Cell(value, "✓")
        # Series and subseries use the same low 12 bits.
        guess_families = {code & 0xFFF for code in guess.series}
        answer_families = {code & 0xFFF for code in answer_series}
        return Cell(value, "≈" if guess_families & answer_families else "×")


def _format_level(card: GuessCard) -> str:
    if card.level is None:
        return "—"
    if card.level_kind == "LINK":
        return f"LINK-{card.level}"
    return f"{card.level}{card.level_kind}"


def _number_cell(guess: int | None, answer: int | None, label: str | None = None) -> Cell:
    if guess is None:
        return EMPTY_CELL
    value = label if label is not None else "?" if guess < 0 else str(guess)
    if guess < 0 or answer is None or answer < 0:
        return Cell(value)
    if guess == answer:
        return Cell(value, "✓")
    return Cell(value, "↑" if answer > guess else "↓")


def _label_cell(guess: tuple[str, ...], answer: tuple[str, ...]) -> Cell:
    if not guess:
        return EMPTY_CELL
    value = "／".join(guess)
    if not answer:
        return Cell(value)
    if guess == answer:
        return Cell(value, "✓")
    return Cell(value, "≈" if set(guess).intersection(answer) else "×")


def _make_hints(round_: _Round) -> tuple[_Clue, ...]:
    answer = round_.answer
    names = sorted(round_.catalog.spellings[answer.id], key=len, reverse=True)
    # Match through punctuation and spacing so a differently formatted self-mention is masked as well.
    separators = r"[\W_]*"
    patterns = [separators.join(map(re.escape, normalize_name(name))) for name in names]
    patterns.extend((rf"(?<!\d){answer.id}(?!\d)", rf"(?<!\d){answer.id:08d}(?!\d)"))
    mask = re.compile("|".join(patterns), re.IGNORECASE)
    description = mask.sub("【卡名】", unicodedata.normalize("NFKC", answer.description))
    clues = []
    for fragment in re.split(r"[。！？!?\r\n]", description):
        text = " ".join(fragment.split())
        if len(text.replace("【卡名】", "")) < 12 or text.startswith(("这个卡名", "此卡名", "这张卡名")):
            continue
        if len(text) > 54:
            text = text[:54] + "…"
        clues.append(_Clue(f"卡文线索「{text}」"))
    length = len(normalize_name(answer.name))
    clues.append(_Clue(f"卡名线索。库内卡名包含 {length} 个文字或数字。"))
    series = tuple(round_.catalog.series_names[code] for code in sorted(answer.series)
                   if round_.catalog.series_names.get(code))
    for label, values in (("子类", answer.subtypes), ("属性", answer.attribute),
                          ("种族", answer.race), ("效果标签", answer.effect_tags), ("字段", series)):
        masked = (mask.sub("【卡名】", unicodedata.normalize("NFKC", value)) for value in values)
        visible = "／".join(dict.fromkeys(value for value in masked if value != "【卡名】"))
        if visible:
            clues.append(_Clue(f"{label}线索。{visible}。", column=label))
    if answer.attack is not None:
        clues.append(_Clue(f"攻击力线索。{'?' if answer.attack < 0 else answer.attack}。", column="ATK"))
    clues = list(dict.fromkeys([*clues, _Clue(ART_CLUE)]))
    random.shuffle(clues)
    return tuple(clues)


class GuessCardGame:
    def __init__(self, source: GuessCardCatalogSource, settings: GuessCardSettings | None = None,
                 *, search_card: CardSearch | None = None):
        self.source = source
        self.settings = settings or GuessCardSettings()
        self.search_card = search_card
        self._rounds: dict[Scope, _Round] = {}
        self._timers: dict[Scope, asyncio.Task] = {}
        self._locks: WeakValueDictionary[Scope, asyncio.Lock] = WeakValueDictionary()
        self._messages: OrderedDict[tuple[Scope, str], float] = OrderedDict()

    def turn_lock(self, scope: Scope) -> asyncio.Lock:
        lock = self._locks.get(scope)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[scope] = lock
        return lock

    def _end_round(self, scope: Scope) -> None:
        self._rounds.pop(scope, None)
        timer = self._timers.pop(scope, None)
        if timer is not None and timer is not asyncio.current_task():
            timer.cancel()

    async def close(self) -> None:
        timers = tuple(self._timers.values())
        self._timers.clear()
        self._rounds.clear()
        for timer in timers:
            timer.cancel()
        await asyncio.gather(*timers, return_exceptions=True)

    async def _wait_for_timeout(
        self, scope: Scope, round_: _Round, notify: Callable[[GuessResult], Awaitable[None]],
    ) -> None:
        try:
            await asyncio.sleep(max(0, round_.deadline - monotonic()))
            async with self.turn_lock(scope):
                if self._rounds.get(scope) is not round_:
                    return
                try:
                    await notify(round_.timeout_result())
                except Exception as error:
                    # Keep the expired answer available for the next command in this session.
                    logging.getLogger(__name__).warning("猜卡超时通知失败，等待下次指令揭晓: %s", type(error).__name__)
                else:
                    self._end_round(scope)
        finally:
            if self._timers.get(scope) is asyncio.current_task():
                self._timers.pop(scope)

    def accept_message(self, scope: Scope, message_id: str) -> bool:
        if not message_id:
            return True
        now = monotonic()
        while self._messages and (len(self._messages) >= 2048 or next(iter(self._messages.values())) <= now):
            self._messages.popitem(last=False)
        key = (scope, message_id)
        if key in self._messages:
            return False
        self._messages[key] = now + ROUND_SECONDS
        return True

    def mentions_answer(self, scope: Scope, text: str) -> bool:
        round_ = self._rounds.get(scope)
        if round_ is None:
            return False
        normalized = normalize_name(text)
        if any(normalize_name(name) in normalized for name in round_.catalog.spellings[round_.answer.id]):
            return True
        return bool(re.search(rf"(?<!\d)0*{round_.answer.id}(?!\d)", text))

    async def play(
        self, scope: Scope, actor: str, action: str, *, guess: str = "", mode: str = "",
        is_admin: bool = False, actor_name: str = "",
        on_timeout: Callable[[GuessResult], Awaitable[None]] | None = None,
    ) -> GuessResult:
        now = monotonic()
        round_ = self._rounds.get(scope)
        expired = round_ if round_ is not None and round_.deadline <= now else None
        if expired is not None:
            round_ = None
        if action == "start":
            return await self._start(scope, actor, mode, round_, expired, on_timeout)
        if expired is not None:
            self._end_round(scope)
            return expired.timeout_result()
        if round_ is None:
            return GuessResult("当前没有进行中的猜卡。发送 /猜卡 开局 开始。")
        if action == "guess":
            return await self._guess(scope, round_, guess, actor_name)
        if action == "status":
            remaining = max(1, int(round_.deadline - now + 0.999))
            text = f"本局剩余约 {remaining} 秒。"
            if round_.hints:
                text += "\n" + "\n".join(round_.hints)
            return GuessResult(text, round_.board())
        if action == "hint":
            return self._hint(round_)
        if action == "give_up":
            if actor != round_.owner and not is_admin:
                return GuessResult("开局者或 AstrBot 管理员可以结束并揭晓本局。")
            self._end_round(scope)
            return GuessResult(f"本局已结束。{round_.revealed_answer}", round_.board(finished=True),
                               revealed_card_id=round_.answer.id)
        return GuessResult("可用操作为开局、答、提示、状态和放弃。")

    def _hint(self, round_: _Round) -> GuessResult:
        reveal_type = not round_.type_unlocked
        round_.type_unlocked = True
        board = round_.board()
        if reveal_type:
            text = f"类型线索。这是一张{CARD_TYPES[round_.answer.kind]}卡。"
        else:
            if not round_.clues:
                round_.clues = _make_hints(round_)
            confirmed = {column for row in board.rows for column, cell in zip(board.columns, row)
                         if cell.comparison == "✓"}
            for _ in round_.clues:
                clue = round_.clues[round_.next_clue % len(round_.clues)]
                round_.next_clue += 1
                if clue.column not in confirmed:
                    text = clue.text
                    break
            else:
                return GuessResult("当前没有可用的额外线索。", board)
        new_clue = text not in round_.hints
        if new_clue and text != ART_CLUE:
            round_.hints.append(text)
        art_hint = GuessArtHint(round_.answer.id, round_.answer.scale is not None) if text == ART_CLUE else None
        return GuessResult(text if new_clue else f"回看线索。{text}", board,
                           allow_agent_feedback=new_clue, art_hint=art_hint)

    def mark_art_shown(self, scope: Scope, hint: GuessArtHint) -> None:
        round_ = self._rounds.get(scope)
        if round_ is not None and round_.answer.id == hint.card_id and ART_CLUE not in round_.hints:
            round_.hints.append(ART_CLUE)

    async def _start(
        self, scope: Scope, actor: str, mode: str, round_: _Round | None, expired: _Round | None,
        on_timeout: Callable[[GuessResult], Awaitable[None]] | None,
    ) -> GuessResult:
        if round_ is not None:
            return GuessResult("当前已有一局猜卡。用 /猜卡 <卡名/卡密> 答题。", round_.board())
        settings = self.settings
        mode_name = MODE_NAMES.get(mode.strip().casefold() or settings.default_mode)
        if mode_name is None:
            return GuessResult("请选择预选或全随机。例如 /猜卡 开局 全随机。")
        catalog = await self.source.load()
        pool = catalog.featured_pool if mode_name == "预选" else catalog.full_pool
        if not pool:
            return GuessResult("当前卡库中找不到预选名单里的卡。请检查卡库，或选择全随机。")
        answer = catalog.cards[random.choice(pool)]
        round_ = _Round(catalog, answer, mode_name, actor, monotonic() + settings.timeout_minutes * 60,
                        settings.max_guesses)
        if expired is not None:
            self._end_round(scope)
        self._rounds[scope] = round_
        if on_timeout is not None:
            self._timers[scope] = asyncio.create_task(self._wait_for_timeout(scope, round_, on_timeout))
        intro = "用 /猜卡 <卡名/卡密> 答题，发送 /猜卡 提示 获取线索。确认卡片大类后会解锁更多列。"
        if expired is not None:
            intro = f"上一局超时。{expired.revealed_answer}\n" + intro
        return GuessResult(intro, round_.board(), revealed_card_id=expired.answer.id if expired else None)

    async def _guess(self, scope: Scope, round_: _Round, guess: str, actor_name: str) -> GuessResult:
        if not guess.strip() or len(guess) > 120:
            return GuessResult("请在猜卡指令后输入一个卡名或卡密，例如 /猜卡 青眼白龙。")
        candidates = await round_.catalog.search(guess, self.search_card)
        if not candidates:
            return GuessResult("卡库里没有找到对应卡片，请试试完整卡名或卡密。")
        if len(candidates) > 1:
            options = "\n".join(f"• {card.name}　{card.id:08d}" for card in candidates[:5])
            return GuessResult(f"可能是以下卡片。用 /猜卡 卡密 提交对应候选。\n{options}")
        card = candidates[0]
        if card in round_.guesses:
            return GuessResult(f"「{card.name}」本局已经猜过。", round_.board())

        round_.guesses.append(card)
        matched = card.kind == round_.answer.kind
        unlocked = not round_.type_unlocked and (
            matched or len(CARD_TYPES.keys() - {guess.kind for guess in round_.guesses}) == 1
        )
        round_.type_unlocked |= unlocked
        if card.id == round_.answer.id:
            self._end_round(scope)
            winner = " ".join(actor_name.split())[:40]
            text = f"{winner}猜中了！" if winner else "猜中了！"
            return GuessResult(text + round_.revealed_answer, round_.board(finished=True),
                               allow_agent_feedback=True, revealed_card_id=card.id)
        if len(round_.guesses) == round_.max_guesses:
            self._end_round(scope)
            return GuessResult(f"本局机会用完了。{round_.revealed_answer}", round_.board(finished=True),
                               allow_agent_feedback=True, revealed_card_id=round_.answer.id)
        text = "未猜中。"
        if unlocked:
            reason = "猜对了大类" if matched else "已排除另外两类"
            text += f"{reason}，已展开{CARD_TYPES[round_.answer.kind]}的比对列。"
        return GuessResult(text, round_.board(), allow_agent_feedback=True)
