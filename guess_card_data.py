"""Local card catalog and the two answer pools for the guessing game."""

from __future__ import annotations

import asyncio
from collections import defaultdict
from collections.abc import Awaitable, Callable, Mapping
from contextlib import closing
from dataclasses import dataclass
from difflib import get_close_matches
import json
from pathlib import Path
import sqlite3
from tempfile import NamedTemporaryFile
import unicodedata


CARD_DB_URL = "https://raw.githubusercontent.com/mycard/ygopro-database/master/locales/zh-CN/cards.cdb"
SERIES_NAMES_URL = "https://raw.githubusercontent.com/mycard/ygopro/master/strings.conf"
MONSTER, SPELL, TRAP = 0x1, 0x2, 0x4
XYZ, PENDULUM, LINK = 0x800000, 0x1000000, 0x4000000
CARD_TYPES = {MONSTER: "怪兽", SPELL: "魔法", TRAP: "陷阱"}
MONSTER_SUBTYPES = (
    (0x40, "融合"), (0x80, "仪式"), (0x2000, "同调"), (XYZ, "超量"),
    (LINK, "连接"), (PENDULUM, "灵摆"), (0x2000000, "特殊召唤"),
    (0x10, "通常"), (0x20, "效果"), (0x1000, "调整"), (0x200, "灵魂"),
    (0x400, "同盟"), (0x800, "二重"), (0x200000, "反转"), (0x400000, "卡通"),
)
SPELL_TRAP_SUBTYPES = {
    SPELL: ((0x80, "仪式"), (0x10000, "速攻"), (0x20000, "永续"),
            (0x40000, "装备"), (0x80000, "场地")),
    TRAP: ((0x20000, "永续"), (0x100000, "反击")),
}
ATTRIBUTES = ("地", "水", "炎", "风", "光", "暗", "神")
RACES = (
    "战士", "魔法师", "天使", "恶魔", "不死", "机械", "水", "炎", "岩石", "鸟兽",
    "植物", "昆虫", "雷", "龙", "兽", "兽战士", "恐龙", "鱼", "海龙", "爬虫类",
    "念动力", "幻神兽", "创造神", "幻龙", "电子界", "幻想魔",
)
# The CDB category bits follow YGOPro's deck editor, in strings 1100–1131.
EFFECT_TAGS = (
    "魔陷破坏", "怪兽破坏", "除外", "送墓", "返回手卡", "返回卡组", "手卡破坏", "卡组破坏",
    "抽卡", "检索", "回收", "变更表示", "控制权", "攻守变化", "贯通", "多次攻击",
    "攻击限制", "直接攻击", "特殊召唤", "衍生物", "种族相关", "属性相关", "LP伤害", "LP回复",
    "破坏抗性", "效果抗性", "指示物", "随机", "融合相关", "同调相关", "超量相关", "效果无效",
)
CARD_ID_MIN, CARD_ID_MAX = 1, 99_999_999
CardSearch = Callable[[str], Awaitable[Mapping]]


class GuessCardDataError(Exception):
    """A catalog problem that can be explained to players."""


def normalize_name(value: str) -> str:
    normalized = unicodedata.normalize("NFKC", value).casefold()
    return "".join(character for character in normalized if character.isalnum())


def bit_labels(bits: int, labels: tuple[str, ...]) -> tuple[str, ...]:
    return tuple(label for index, label in enumerate(labels) if bits & (1 << index))


@dataclass(frozen=True, slots=True)
class GuessCard:
    id: int
    name: str
    description: str
    kind: int
    subtypes: tuple[str, ...]
    series: frozenset[int]
    effect_tags: tuple[str, ...]
    attribute: tuple[str, ...]
    race: tuple[str, ...]
    scale: tuple[int, int] | None
    level: int | None
    level_kind: str
    attack: int | None
    defense: int | None

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> GuessCard:
        card_type = row["type"]
        kind = card_type & 7
        monster = kind == MONSTER
        link = monster and bool(card_type & LINK)
        subtype_flags = MONSTER_SUBTYPES if monster else SPELL_TRAP_SUBTYPES[kind]
        raw_level = row["level"] or 0
        setcode = row["setcode"] or 0
        series = frozenset((setcode >> shift) & 0xFFFF for shift in range(0, 64, 16)) - {0}
        return cls(
            id=row["id"],
            name=row["name"].strip(),
            description=(row["desc"] or "").strip(),
            kind=kind,
            subtypes=tuple(label for flag, label in subtype_flags if flag & card_type) or ("通常",),
            series=series,
            effect_tags=bit_labels(row["category"] or 0, EFFECT_TAGS),
            attribute=bit_labels(row["attribute"] or 0, ATTRIBUTES) if monster else (),
            race=bit_labels(row["race"] or 0, RACES) if monster else (),
            scale=((raw_level >> 24) & 0xFF, (raw_level >> 16) & 0xFF) if monster and card_type & PENDULUM else None,
            level=(raw_level & 0xFF) if monster and row["level"] is not None else None,
            level_kind=("LINK" if link else "阶" if card_type & XYZ else "星") if monster else "",
            attack=row["atk"] if monster else None,
            defense=row["def"] if monster and not link else None,
        )


def read_series_names(path: Path | None) -> dict[int, str]:
    labels = {}
    if path is None:
        return labels
    for line in path.read_text(encoding="utf-8-sig", errors="replace").splitlines():
        if not line.startswith("!setname "):
            continue
        fields = line.split(maxsplit=2)
        if len(fields) != 3:
            continue
        _, code, name = fields
        try:
            labels[int(code, 0)] = name.split("\t", 1)[0].split("|", 1)[0].strip()
        except ValueError:
            continue
    return labels


class GuessCardCatalog:
    def __init__(self, database: Path, pool_file: Path, strings_file: Path | None = None):
        with closing(sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True)) as connection:
            connection.row_factory = sqlite3.Row
            rows = connection.execute(
                """SELECT id, alias, type, level, atk, def, race, attribute, setcode, category, name, desc
                   FROM datas JOIN texts USING(id)
                   WHERE id BETWEEN ? AND ? AND (ot & 3) != 0
                     AND (type & 7) IN (1, 2, 4) AND (type & 0x4000) = 0
                     AND trim(name) <> ''""",
                (CARD_ID_MIN, CARD_ID_MAX),
            )
            by_id = {row["id"]: row for row in rows}
        if not by_id:
            raise GuessCardDataError("卡库中没有可用于猜卡的 OCG／TCG 卡片。")

        self.canonical_ids = self._canonical_ids(by_id)
        self.cards = {code: GuessCard.from_row(row) for code, row in by_id.items()
                      if self.canonical_ids[code] == code}
        self.full_pool = tuple(self.cards)
        self.series_names = read_series_names(strings_file)
        self.names: dict[str, set[int]] = defaultdict(set)
        self.spellings: dict[int, set[str]] = defaultdict(set)
        for code, row in by_id.items():
            self._add_name(row["name"], self.canonical_ids[code])

        pool = json.loads(pool_file.read_text(encoding="utf-8-sig"))
        selected = dict.fromkeys(int(code) for group in pool["groups"].values() for code in group)
        self.featured_pool = tuple(dict.fromkeys(self.canonical_ids[code] for code in selected
                                                 if code in self.canonical_ids))
        for group in pool["groups"].values():
            for code, name in group.items():
                if int(code) in self.canonical_ids:
                    self._add_name(name, self.canonical_ids[int(code)])
        for name, code in pool.get("aliases", {}).items():
            if int(code) in self.canonical_ids:
                self._add_name(name, self.canonical_ids[int(code)])

    @staticmethod
    def _canonical_ids(rows: dict[int, sqlite3.Row]) -> dict[int, int]:
        # The alias field is also used for cards treated as another name by the rules.
        # Collapse it only when the card name, printed text and stats all agree.
        canonical = {code: code for code in rows}
        identity_fields = ("type", "level", "atk", "def", "race", "attribute", "setcode")
        for code, row in rows.items():
            original = rows.get(row["alias"])
            if (original is not None and normalize_name(row["name"]) == normalize_name(original["name"])
                    and " ".join((row["desc"] or "").split()) == " ".join((original["desc"] or "").split())
                    and all(row[field] == original[field] for field in identity_fields)):
                canonical[code] = original["id"]
        for code, parent in canonical.items():
            seen = {code}
            while parent not in seen and canonical[parent] != parent:
                seen.add(parent)
                parent = canonical[parent]
            canonical[code] = min(seen) if parent in seen else parent
        return canonical

    def _add_name(self, name: str, code: int) -> None:
        key = normalize_name(name)
        if key:
            self.names[key].add(code)
            self.spellings[code].add(name.strip())

    def lookup(self, guess: str) -> tuple[GuessCard, ...]:
        normalized = normalize_name(guess)
        if normalized.isascii() and normalized.isdecimal() and len(normalized) <= 8:
            code = self.canonical_ids.get(int(normalized))
            if code is not None:
                return (self.cards[code],)
        return tuple(self.cards[code] for code in sorted(self.names.get(normalized, ())))

    async def search(self, query: str, search_card: CardSearch | None = None) -> tuple[GuessCard, ...]:
        """Resolve local exact matches, then look up the query using the shared card search."""
        matches = self.lookup(query)
        normalized = normalize_name(query)
        if matches or not normalized or normalized.isdecimal():
            return matches
        if search_card is not None:
            try:
                async with asyncio.timeout(3):
                    response = await search_card(query)
            except TimeoutError:
                response = {}
            results = response.get("result") if isinstance(response, Mapping) else None
            if isinstance(results, list):
                codes = {}
                for result in results:
                    if not isinstance(result, Mapping):
                        continue
                    card_id = str(result.get("id", ""))
                    if card_id.isascii() and card_id.isdecimal() and len(card_id) <= 8:
                        code = self.canonical_ids.get(int(card_id))
                        if code is not None:
                            codes[code] = None
                if codes:
                    return tuple(self.cards[code] for code in codes)
        return await asyncio.to_thread(self.suggest, query)

    def suggest(self, guess: str, limit: int = 5) -> tuple[GuessCard, ...]:
        query = normalize_name(guess)
        if not query or query.isdecimal():
            return ()
        names = sorted((name for name in self.names if query in name),
                       key=lambda name: (not name.startswith(query), len(name), name))
        if not names and len(query) >= 3:
            names = get_close_matches(query, self.names, n=limit * 4, cutoff=0.66)
        codes = dict.fromkeys(code for name in names for code in sorted(self.names[name]))
        return tuple(self.cards[code] for code in list(codes)[:limit])

    def series_label(self, code: int) -> str:
        return self.series_names.get(code) or f"0x{code:X}"


class GuessCardCatalogSource:
    def __init__(self, data_dir: Path, pool_file: Path, session, database_path: str = ""):
        self.data_dir = data_dir
        self.pool_file = pool_file
        self.session = session
        self.managed = not database_path
        self.database = Path(database_path).expanduser() if database_path else data_dir / "cards.cdb"
        self.series_cache = data_dir / "strings.conf"
        self._lock = asyncio.Lock()
        self._catalog: GuessCardCatalog | None = None
        self._signature: tuple = ()

    async def load(self) -> GuessCardCatalog:
        async with self._lock:
            try:
                if not self.database.is_file():
                    if not self.managed:
                        raise GuessCardDataError("配置的猜卡数据库不存在，请检查插件设置中的路径。")
                    await self._download_default_catalog()
                strings = self._strings_file()
                signature = tuple((path, path.stat().st_mtime_ns, path.stat().st_size)
                                  for path in (self.database, self.pool_file, strings) if path is not None)
                if self._catalog is None or signature != self._signature:
                    self._catalog = await asyncio.to_thread(GuessCardCatalog, self.database, self.pool_file, strings)
                    self._signature = signature
                return self._catalog
            except (sqlite3.Error, OSError, ValueError, KeyError, TypeError) as error:
                raise GuessCardDataError("猜卡卡库读取失败，请检查 cards.cdb 和预选名单。") from error

    def _strings_file(self) -> Path | None:
        return next((path for path in (self.database.with_name("strings.conf"), self.series_cache)
                     if path.is_file()), None)

    async def _fetch(self, url: str, limit: int, timeout: float) -> bytes:
        payload = bytearray()
        async with self.session.get(url, timeout=timeout) as response:
            response.raise_for_status()
            async for chunk in response.content.iter_chunked(64 * 1024):
                payload.extend(chunk)
                if len(payload) > limit:
                    raise ValueError("download exceeds the size limit")
        return bytes(payload)

    async def _download_default_catalog(self) -> None:
        try:
            cdb = await self._fetch(CARD_DB_URL, 32 * 1024 * 1024, timeout=25)
        except Exception as error:
            raise GuessCardDataError("自动下载卡库失败，可在插件设置中指定本地 cards.cdb。") from error
        if not cdb.startswith(b"SQLite format 3\x00"):
            raise GuessCardDataError("下载内容不是有效的 cards.cdb，请稍后重试或指定本地卡库。")
        await asyncio.to_thread(self._install_bytes, self.database, cdb, validate_database=True)
        if not self.series_cache.is_file():
            try:
                labels = await self._fetch(SERIES_NAMES_URL, 512 * 1024, timeout=5)
                if b"!setname " in labels:
                    await asyncio.to_thread(self._install_bytes, self.series_cache, labels)
            except Exception:
                # Series IDs still work when their display names are unavailable.
                pass

    def _install_bytes(self, destination: Path, payload: bytes, *, validate_database: bool = False) -> None:
        temporary = None
        try:
            with NamedTemporaryFile(dir=destination.parent, prefix=".guess-card-", delete=False) as stream:
                temporary = Path(stream.name)
                stream.write(payload)
            if validate_database:
                GuessCardCatalog(temporary, self.pool_file, self._strings_file())
            if not destination.exists():
                temporary.replace(destination)
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
