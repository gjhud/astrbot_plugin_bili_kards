
import aiofiles
from aiofiles import os as aios
import asyncio
import base64
import json
import os
import re
import secrets
import string
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

import aiohttp

from astrbot.api import llm_tool, logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.star import Star, register
from astrbot.core.message.components import Image, Plain
from astrbot.core.star.filter.command import GreedyStr

from . import bili_fetch as bf
from . import data_paths, deck_code, deck_image, diy_card, manual_deck, web_api
from . import dynamic_fetch as df
from . import dynamic_render as dr
from . import card_adversarial_search as cas
from .media_cache import ImageCache

COOLDOWN = 3.0
PENDING_IMPORT_TTL = 60
SEARCH_PAGE_SIZE = 15
SEARCH_PAGE_TTL = 300
_last = {}
# 卡图对抗检索器单例（全库特征常驻内存）
_art_searcher = {}
# 识图用的图片暂存：key 为 (session_id, sender_id)，value 为 (本地路径, 时间戳)
# 用户常把图和文字分成两条发，工具调用时本条消息里没有图，就回这里找最近一张
_art_recent_images: dict[str, tuple[str, float]] = {}
ART_RECENT_TTL = 180.0
# 「kards art / #art」先发命令后补图的等待状态：
# key 同 _art_recent_images，value 为到期时间戳。等待期内该用户发图即自动识别
_art_awaiting_image: dict[str, float] = {}
ART_AWAIT_TTL = 60.0
# kardsamiya 出题自动应答的暂存答案：
# key 同 _art_recent_images，value 为 (卡名, 相似度, 判定, 时间戳)
# 机器人自动认了但绝不抢答，等人主动求助时再从 _run_challenge_answer 之外揭示
_challenge_answers: dict[str, tuple[str, float, str, float]] = {}
CHALLENGE_TTL = 600.0
# kardsamiya 出题模板：@机器人 + 固定话术。命中即自动识图但不抢答
CHALLENGE_TRIGGER_RE = re.compile(
    r"来自CIA的特工朋友们搞到了一些加密情报.*请回复本消息或@并回答卡牌名称",
    re.DOTALL,
)
# Persist the "command then image" state so a plugin reload cannot silently
# swallow the card images the user sends afterwards.
PENDING_IMPORT_FILE = data_paths.PENDING_IMPORT_FILE


def _load_pending_imports() -> dict[str, tuple[str, float, str]]:
    """Read pending card imports left over from a previous plugin process."""
    try:
        data = json.loads(PENDING_IMPORT_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    result: dict[str, tuple[str, float, str]] = {}
    for key, item in data.items():
        if isinstance(item, list) and len(item) in (2, 3):
            try:
                result[str(key)] = (
                    str(item[0]),
                    float(item[1]),
                    str(item[2]) if len(item) == 3 else "",
                )
            except (TypeError, ValueError):
                continue
    return result


@dataclass
class SearchPage:
    """One paged card search kept per sender."""

    query: str
    ids: list[str] = field(default_factory=list)
    page: int = 1
    expires_at: float = 0.0

    @property
    def pages(self) -> int:
        return max(1, (len(self.ids) + SEARCH_PAGE_SIZE - 1) // SEARCH_PAGE_SIZE)


# session_id -> (card_id, expires_at, sender_id) for the "command then image" flow.
_pending_import: dict[str, tuple[str, float, str]] = _load_pending_imports()
# sender_id -> paged search results, advanced by sending `#`.
_search_pages: dict[str, SearchPage] = {}
# sender_id -> import id of the most recently imported/recognized card.
_last_import: dict[str, str] = {}
# session+sender -> DIY mode.  A mode stays active until `kards diy exit`.
_diy_mode: dict[str, dict] = {}
DIY_MODE_EXIT_ALIASES = {"exit", "quit", "退出", "退出diy", "结束", "bye", "bye diy"}
DIY_MODE_TIP = "已进入 DIY 模式，后续每条消息都修改并保存这张卡；单独发「退出」或 kards diy exit 退出"
# A wake prefix (`#`, `/`, `??`) may precede the command; anything else is art text.
_DIY_COMMAND_RE = re.compile(r"^\s*(?:[#/??]\s*)?kards\b", re.IGNORECASE)


def _diy_mode_key(event) -> str:
    """Key DIY mode by both session and sender so group users stay isolated."""
    try:
        session = str(event.get_session_id() or "")
    except Exception:
        session = ""
    try:
        sender = str(event.get_sender_id() or "")
    except Exception:
        sender = ""
    return f"{session}::{sender}" if session else sender


def _diy_next_id(designs: list) -> str:
    """Return the next unused DIY id, even if earlier cards were deleted."""
    used = {str(card.get("id", "")).strip().upper() for card in designs}
    index = 1
    while True:
        candidate = f"DIY-{index:02d}"
        if candidate not in used:
            return candidate
        index += 1


def _diy_save_card(entry: dict) -> None:
    """Upsert one DIY design into diy_cards.json, preserving the other cards."""
    designs = web_api._load_diy_cards()
    card_id = str(entry.get("id") or _diy_next_id(designs))
    saved = {k: v for k, v in entry.items() if k not in ("id", "art")}
    saved["id"] = card_id
    art = str(entry.get("art") or "")
    if art:
        saved["art"] = art
    designs = [
        card for card in designs
        if str(card.get("id", "")).strip().lower() != card_id.strip().lower()
    ]
    designs.append(saved)
    web_api.DIY_CARDS_FILE.write_text(
        json.dumps(designs, ensure_ascii=False, indent=2), encoding="utf-8"
    )


def _diy_enter_mode(event, card_id: str, spec: dict | None = None, art: str = "") -> None:
    """Bind one saved card to this sender/session for iterative editing."""
    _diy_mode[_diy_mode_key(event)] = {
        "id": str(card_id),
        "spec": dict(spec or {}),
        "art": str(art or ""),
        "started_at": time.time(),
    }


def _known_card_ids() -> set[str]:
    """Card art ids and short import ids currently present in the card table."""
    ids: set[str] = set()
    for import_id, row in deck_code.CARDS.items():
        short = str(import_id or "").strip().lower()
        if short:
            ids.add(short)
        if row:
            art_id = str(row[0] or "").strip().lower()
            if art_id:
                ids.add(art_id)
    return ids


def _save_pending_imports() -> None:
    """Write pending card imports atomically."""
    try:
        PENDING_IMPORT_FILE.parent.mkdir(parents=True, exist_ok=True)
        data = {
            key: [card_id, expires, sender]
            for key, (card_id, expires, sender) in _pending_import.items()
        }
        temp = PENDING_IMPORT_FILE.with_suffix(".tmp")
        temp.write_text(
            json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        temp.replace(PENDING_IMPORT_FILE)
    except (OSError, TypeError, ValueError) as exc:
        logger.warning("Failed to save pending card imports: %s", exc)


def _arm_pending(session_key: str, card_id: str, sender: str) -> None:
    """Arm session for card-image recognition for PENDING_IMPORT_TTL seconds.
    
    记录原始卡牌 ID，后续每张图片会生成新的随机两位不重复 base62 短码。
    """
    key = str(session_key or "").strip() or str(sender or "").strip()
    if not key:
        return
    _pending_import[key] = (
        card_id,  # 原始卡牌 ID
        time.time() + PENDING_IMPORT_TTL,
        str(sender or ""),
    )
    _save_pending_imports()


def _get_pending_card_id(pending_id: str, pending_expiry: float, allowed_sender: str, sender: str) -> tuple[str, str]:
    """获取临时的卡牌ID，如果是pending状态，返回生成的新短码和原始卡牌ID"""
    if time.time() > pending_expiry:
        return None, None
    if allowed_sender and allowed_sender != sender:
        return None, None
    # 生成新的随机短码
    new_temp_id = _new_temp_card_id()
    return new_temp_id, pending_id


# sender_id -> {"temp_id": str, "cards": [entry, ...], "created_at": float}
# Recognized cards stay here until the user says 同意 / runs `kards confirm`.
TEMP_DRAFT_FILE = data_paths.TEMP_IMPORT_FILE


def _load_temp_drafts() -> dict[str, dict]:
    """Read card drafts waiting for the user's confirmation."""
    try:
        data = json.loads(TEMP_DRAFT_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    result: dict[str, dict] = {}
    for key, item in data.items():
        if isinstance(item, dict) and isinstance(item.get("cards"), list):
            result[str(key)] = item
    return result


_temp_drafts: dict[str, dict] = _load_temp_drafts()


def _save_temp_drafts() -> None:
    """Persist waiting card drafts atomically."""
    try:
        TEMP_DRAFT_FILE.parent.mkdir(parents=True, exist_ok=True)
        temp = TEMP_DRAFT_FILE.with_suffix(".tmp")
        temp.write_text(
            json.dumps(_temp_drafts, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        temp.replace(TEMP_DRAFT_FILE)
    except (OSError, TypeError, ValueError) as exc:
        logger.warning("Failed to save temporary card drafts: %s", exc)


def _new_temp_card_id() -> str:
    """Return an unused two-character base62 short code."""
    alphabet = string.ascii_letters + string.digits
    reserved = manual_deck.existing_card_ids()
    while True:
        code = "".join(secrets.choice(alphabet) for _ in range(2))
        if code not in reserved:
            return code


# ---------------------------------------------------------------------------
# Admin permission gate and review queue
#
# Operations that can change the shared card table (import / confirm / cancel /
# setid / fix) are restricted to administrators.  Requests from other senders
# are queued here instead of being applied, and an administrator approves or
# rejects them with `kards approve` / `kards reject`.
# ---------------------------------------------------------------------------


def _load_admin_ids() -> set[str]:
    """Read administrator sender ids from AstrBot's global configuration."""
    ids: set[str] = set()
    try:
        config_path = data_paths.DATA_DIR.parent.parent / "cmd_config.json"
        config = json.loads(config_path.read_text(encoding="utf-8-sig"))
        raw = config.get("admins_id") or []
        if isinstance(raw, str):
            raw = [raw]
        for value in raw:
            if value:
                ids.add(str(value))
    except (OSError, ValueError, TypeError) as exc:
        logger.debug("Read admins_id failed: %s", exc)
    return ids


def _is_admin(event: AstrMessageEvent) -> bool:
    """Return True for AstrBot admins or configured administrator sender ids."""
    try:
        if event.is_admin():
            return True
    except Exception:
        pass
    return str(event.get_sender_id()) in _load_admin_ids()


def _load_admin_reviews() -> dict[str, dict]:
    try:
        data = json.loads(data_paths.ADMIN_REVIEW_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {str(key): value for key, value in data.items() if isinstance(value, dict)}


_admin_reviews: dict[str, dict] = _load_admin_reviews()


def _load_bug_reports() -> dict[str, dict]:
    """Load persisted bug reports keyed by report id."""
    try:
        data = json.loads(data_paths.BUG_REPORTS_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {str(key): value for key, value in data.items() if isinstance(value, dict)}


_bug_reports: dict[str, dict] = _load_bug_reports()
_bug_seq_lock = threading.Lock()


def _save_bug_reports() -> None:
    try:
        data_paths.BUG_REPORTS_FILE.parent.mkdir(parents=True, exist_ok=True)
        temp = data_paths.BUG_REPORTS_FILE.with_suffix(".tmp")
        temp.write_text(
            json.dumps(_bug_reports, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        temp.replace(data_paths.BUG_REPORTS_FILE)
    except (OSError, TypeError, ValueError) as exc:
        logger.warning("Failed to save bug reports: %s", exc)


def _next_bug_id() -> str:
    """Generate the next FB-xxxx id based on existing report ids."""
    used = []
    for key in _bug_reports:
        m = re.match(r"^FB-(\d+)$", key.strip().upper())
        if m:
            used.append(int(m.group(1)))
    return f"FB-{(max(used) + 1) if used else 1:04d}"


def _fmt_bug_time(ts: float) -> str:
    try:
        return time.strftime("%Y-%m-%d %H:%M", time.localtime(ts))
    except Exception:
        return str(ts or "")


def _save_admin_reviews() -> None:
    try:
        data_paths.ADMIN_REVIEW_FILE.parent.mkdir(parents=True, exist_ok=True)
        temp = data_paths.ADMIN_REVIEW_FILE.with_suffix(".tmp")
        temp.write_text(
            json.dumps(_admin_reviews, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        temp.replace(data_paths.ADMIN_REVIEW_FILE)
    except (OSError, TypeError, ValueError) as exc:
        logger.warning("Failed to save admin review queue: %s", exc)


def _queue_admin_review(
    event, kind: str, detail: str = "", payload: dict | None = None
) -> str:
    """Queue a non-admin request and return its review id."""
    review_id = "RV-" + secrets.token_hex(3).upper()
    _admin_reviews[review_id] = {
        "id": review_id,
        "kind": kind,
        "sender": str(event.get_sender_id()),
        "session_id": str(event.get_session_id() or ""),
        "detail": str(detail or ""),
        "payload": payload or {},
        "created_at": time.time(),
        "status": "pending",
    }
    _save_admin_reviews()
    return review_id


def _require_admin(
    event, kind: str, detail: str = "", payload: dict | None = None
):
    """Return ``(allowed, review_id)``; queue a review when not allowed."""
    if _is_admin(event):
        return True, ""
    return False, _queue_admin_review(event, kind, detail, payload)


def _find_admin_review(review_id: str):
    """Look up a review id case-insensitively; return ``(key, entry)``."""
    review_id = str(review_id or "").strip()
    entry = _admin_reviews.get(review_id)
    if entry:
        return review_id, entry
    upper = review_id.upper()
    for key, item in _admin_reviews.items():
        if key.upper() == upper:
            return key, item
    return review_id, None


ADMIN_REVIEW_LABELS = {
    "import": "卡牌导入",
    "setid": "设置永久 ID",
    "fix": "修改卡牌字段",
    "confirm": "确认写入卡表",
    "cancel": "放弃卡牌草稿",
}


def _admin_review_notice(review_id: str, kind: str, detail: str = "") -> str:
    label = ADMIN_REVIEW_LABELS.get(kind, kind)
    shown = str(detail or "（无）").strip()
    if len(shown) > 200:
        shown = shown[:200] + "…"
    return (
        f"【管理员审核】{label}需要管理员权限，已提交审核\n"
        f"审核编号：{review_id}\n"
        f"提交内容：{shown}\n"
        f"管理员批准：kards approve {review_id}\n"
        f"管理员驳回：kards reject {review_id}\n"
        "查看待审：kards review"
    )


class _ReviewEvent:
    """Event shim used to replay an approved request with the original sender."""

    def __init__(self, event, sender: str, session_id: str = ""):
        self._event = event
        self._sender = str(sender or "")
        self._session_id = str(session_id or "")
        self.outputs: list[str] = []

    def is_admin(self):
        # An approved replay is executed with the administrator's authority.
        return True

    def get_sender_id(self):
        return self._sender

    def get_session_id(self):
        return self._session_id or self._event.get_session_id()

    def get_messages(self):
        return []

    def plain_result(self, text):
        self.outputs.append(str(text))
        return str(text)

    def chain_result(self, chain):
        self.outputs.append("（图片消息）")
        return None


DEFAULT_UID = "2127596945"
DEFAULT_MAX_ITEMS = 5
DEFAULT_CACHE_TTL = 300
DEFAULT_MAX_PICS = 9

NEWS_ALIASES = {"news", "dyn", "dynamic", "动态"}
NEWS_REFRESH_ALIASES = {"refresh", "刷新", "刷新动态", "更新动态"}
NEWS_LIST_ALIASES = {"动态列表", "newslist", "dynlist", "动态list"}
# Max number of dynamics the list command shows and `kards news n` accepts.
NEWS_LIST_LIMIT = 20
DECK_ALIASES = {
    "deck",
    "deckcode",
    "code",
    "卡组",
    "卡组代码",
    "卡组码",
}
MANUAL_SEARCH_ALIASES = {"s", "ks", "search", "find", "搜索", "查卡"}
MANUAL_ALIAS_ALIASES = {"alias", "aliases", "别名"}
MANUAL_IMPORT_ALIASES = {"import", "cardupdate", "导入卡牌", "更新卡牌"}
MANUAL_UPDATE_ALIASES = {"update", "更新"}
MANUAL_SETID_ALIASES = {"setid", "id", "permanentid", "永久id", "设置id", "设id"}
MANUAL_FIX_ALIASES = {"fix", "correct", "修正", "修改", "改卡", "纠错"}
MANUAL_DECK_ADD_ALIASES = {"add", "加卡", "加入卡组", "卡组加"}
MANUAL_DECK_REMOVE_ALIASES = {"del", "delete", "remove", "删卡", "移除卡", "卡组删"}
MANUAL_DECK_LIST_ALIASES = {"list", "ls", "卡组列表", "查看卡组", "卡组详情"}
MANUAL_DECK_CLEAR_ALIASES = {"clear", "清空", "清空卡组"}
MANUAL_DECK_SHOW_ALIASES = {"show", "render", "卡组图", "生成卡组图"}
MANUAL_DECK_MAIN_ALIASES = {"setmain", "主国", "设置主国"}
MANUAL_DECK_ALLY_ALIASES = {"setally", "盟国", "设置盟国"}
MANUAL_DIY_ALIASES = {"diy", "diycard", "diykards", "自制卡", "diy卡"}
MANUAL_CONFIRM_ALIASES = {"confirm", "确认导入", "同意导入"}
MANUAL_CANCEL_ALIASES = {"cancel", "取消导入"}
MANUAL_REVIEW_ALIASES = {"review", "reviews", "审核", "待审", "审核列表"}
MANUAL_APPROVE_ALIASES = {"approve", "批准", "通过", "审核通过"}
MANUAL_REJECT_ALIASES = {"reject", "驳回", "审核驳回"}
MANUAL_BUG_ALIASES = {"bug", "反馈", "bug反馈", "问题反馈"}
MANUAL_ART_SEARCH_ALIASES = {"art", "识图", "认卡", "卡图识别", "猜卡"}
KB_ALIASES = {"kbadd", "知识库", "添加知识库", "加知识库"}

KB_ALIASES = {"kbadd", "知识库", "添加知识库", "加知识库"}

# 撤销反馈的时限（秒），默认 30 分钟
BUG_UNDO_WINDOW = 30 * 60
# Field definitions live in manual_deck so the chat command and web page share
# the same validation.
FIX_FIELDS = manual_deck.FIX_FIELDS
fix_field_key = manual_deck.fix_field_key

HELP_TEXT = (
    "KARDS 助手\n"
    "动态 kards news｜视频 kards now 词\n"
    "卡组码 kards deck 码\n"
    "搜卡 kards s 词｜认图 发图+识图\n"
    "别名 kards alias 卡名～别名\n"
    "卡组 add/del/list/show/clear\n"
    "DIY kards diy｜反馈 kards bug 描述\n"
    "详情见插件页「手动卡组」"
)

DIY_HELP_TEXT = (
    "KARDS DIY 卡编辑器（一次进模式只编一张卡，每次修改自动保存）\n"
    "kards diy                              新建一张卡并进入模式\n"
    "kards diy new                          强制新建一张卡\n"
    "kards diy last                         继续编辑最近保存的卡\n"
    "kards diy exit                         退出模式（卡片已保存）\n"
    "模式内单独发 退出 / exit / 结束 / quit / bye 也能退出并保存\n"
    "kards diy help                         查看本帮助\n"
    "kards diy list                         列出已保存的 DIY 卡\n"
    "kards diy show <ID>                    渲染并继续编辑这张已保存的卡\n"
    "kards diy load <卡名/ID>               读取本地卡表 JSON 与卡图，存为新 DIY 卡并进入模式\n"
    "kards diy save 字段=值 ...             保存并渲染\n"
    "kards update                           把当前 DIY 卡收录卡表（同 import）；模式外用法同 import\n"
    "kards diy 字段=值 ...                  新建一张卡，保存并渲染后进入模式\n"
    "可带卡图：同一条消息附图，或先发命令再发图\n"
    "字段：名/卡名、英文名、阵营、类型、稀有度、费、行动费用、攻、防、描述、关键词、id\n"
    "排版：字号=11-30、行距=0.8-2.0（按卡保存，只影响这张卡正文）\n"
    "版本：基础/忠诚/战区/突破/军团/世纪大战/战友/冬季战争/秘密行动/血与铁/海战/国土阵线/澳新风暴/同人创作/战火号召（或英文名）\n"
    "插画：插画=x，y~z（左移 x、上移 y、缩放 z，负数反向）\n"
    "  也可只写 插画=x，y 或 插画=~z；独立字段：插画x/左移、插画y/上移、缩放/放缩\n"
    "例：kards diy 名=闪电部队 阵营=德国 类型=坦克 稀有度=精英 费=3 攻=4 防=2 描述=闪击，部署时抽一张牌 版本=海战\n"
    "也可用 JSON：kards diy {\"name\":\"测试卡\",\"faction\":\"USA\",\"cost\":2}\n"
    "完整编辑请在插件页面打开「diy_editor」"
)

DIY_FIELD_ALIASES = {
    "name": "name", "名": "name", "卡名": "name", "名称": "name", "名称中文": "name",
    "name_en": "name_en", "英文名": "name_en", "英文": "name_en",
    "faction": "faction", "阵营": "faction", "国家": "faction",
    "card_type": "card_type", "type": "card_type", "类型": "card_type", "卡类": "card_type",
    "rarity": "rarity", "稀有度": "rarity",
    "cost": "cost", "费": "cost", "费用": "cost",
    "operation_cost": "operation_cost", "operationcost": "operation_cost",
    "行动费用": "operation_cost", "行动花费": "operation_cost", "行动": "operation_cost",
    "op": "operation_cost", "operation": "operation_cost",
    "attack": "attack", "攻": "attack", "攻击": "attack",
    "defense": "defense", "防": "defense", "防御": "defense",
    "description": "description", "描述": "description", "效果": "description", "文本": "description",
    "keywords": "keywords", "关键词": "keywords", "词条": "keywords",
    "bold_text": "bold_text", "加粗": "bold_text", "正文加粗": "bold_text", "描粗": "bold_text",
    "fontsize": "fontsize", "字号": "fontsize", "正文字号": "fontsize",
    "body_fontsize": "fontsize",
    "line_spacing": "line_spacing", "行距": "line_spacing",
    "正文行距": "line_spacing", "linespace": "line_spacing",
    "lineheight": "line_spacing", "spacing": "line_spacing",
    "set": "set", "版本": "set", "套装": "set", "扩展": "set", "系列": "set",
    "id": "id", "编号": "id",
    # Art placement: positive x = left, positive y = up; negatives reverse.
    "art_x": "art_x", "插画x": "art_x", "x": "art_x", "左移": "art_x",
    "art_y": "art_y", "插画y": "art_y", "y": "art_y", "上移": "art_y",
    "art_scale": "art_scale", "缩放": "art_scale", "放缩": "art_scale",
    "插画缩放": "art_scale", "zoom": "art_scale",
    # Compact form: 插画=x，y~z / 插画=x，y / 插画=~z
    "art_pos": "art_pos", "artpos": "art_pos", "artxy": "art_pos",
    "artoffset": "art_pos", "插画": "art_pos", "插画位置": "art_pos",
    "位移": "art_pos", "位置": "art_pos",
}


# Compact art placement: "x，y", "~z" or "x，y~z".  Coordinates may be
# negative; the tilde part is the zoom multiplier (z).
_ART_COMPACT_RE = re.compile(
    r"^\s*(?:([+-]?\d+(?:\.\d+)?)\s*[,，\s]+\s*([+-]?\d+(?:\.\d+)?))?"
    r"(?:\s*~\s*([+-]?\d+(?:\.\d+)?))?\s*$"
)


def _diy_parse_art_pos(value):
    """Expand the compact art placement form into the three numeric fields."""
    text = str(value or "").strip()
    match = _ART_COMPACT_RE.match(text)
    if not match or not any(match.groups()):
        return {}, "插画格式应为 插画=x，y 或 插画=~z 或 插画=x，y~z"
    x, y, z = match.groups()
    if (x is None) != (y is None):
        return {}, "插画坐标必须成对写 x，y"
    result: dict = {}
    if x is not None and y is not None:
        result["art_x"] = float(x)
        result["art_y"] = float(y)
    if z is not None:
        result["art_scale"] = float(z)
    return result, ""


# Common synonyms that are not in deck_code.TYPE_CN.  Without these an
# unknown value falls through to the countermeasure template by accident.
_TYPE_VALUE_ALIASES = {
    "炮兵": "artillery", "炮": "artillery", "火炮": "artillery",
    "火箭炮": "artillery", "自行火炮": "artillery",
    "反坦克炮": "artillery", "榴弹炮": "artillery",
    "歼击机": "fighter", "战斗机": "fighter", "战机": "fighter",
    "轰炸": "bomber", "反制牌": "countermeasure", "指令牌": "order",
}


def _diy_enum_value(value, cn_map, aliases=None):
    """Return the canonical English key for a Chinese label or English key."""
    text = str(value or "").strip()
    if text in cn_map:
        return text
    for key, cn in cn_map.items():
        if text == cn:
            return key
    if aliases and text in aliases:
        return aliases[text]
    return text


def _diy_parse_fields(text):
    """Parse ``kards diy`` arguments into a render spec.

    Supports JSON objects and ``字段=值`` pairs.  Separators are tolerant:
    ``=``, fullwidth ``＝``, ASCII ``:`` and Chinese ``：`` all work, with
    optional spaces around them.  Quoted values may contain spaces; unquoted
    values run until the next recognised field or end of input.
    """
    raw = (text or "").strip()
    if not raw:
        return {}, ""
    if raw.startswith("{"):
        try:
            spec = json.loads(raw)
        except ValueError as exc:
            return {}, "DIY JSON 解析失败：" + str(exc)
        if not isinstance(spec, dict):
            return {}, "DIY JSON 必须是对象"
        return dict(spec), ""

    aliases = sorted(DIY_FIELD_ALIASES, key=len, reverse=True)
    alias_re = "|".join(re.escape(item) for item in aliases)
    pair_re = re.compile(
        r"(?P<key>[^\s=＝:：]+)\s*[=＝:：]\s*"
        r"(?P<value>\"[^\"]*\"|'[^']*'|.*?(?=\s+(?:"
        + alias_re
        + r")\s*[=＝:：]|$))",
        re.IGNORECASE,
    )
    pairs = [(m.group("key"), m.group("value")) for m in pair_re.finditer(raw)]
    if not pairs:
        return {}, "没识别到字段，发送 kards diy 查看用法"
    spec: dict = {}
    for raw_key, raw_value in pairs:
        key = DIY_FIELD_ALIASES.get(str(raw_key).lower(), str(raw_key).lower())
        value = raw_value.strip().strip('"').strip("'")
        if key == "art_pos":
            expanded, pos_error = _diy_parse_art_pos(value)
            if pos_error:
                return {}, pos_error
            spec.update(expanded)
            continue
        if key == "faction":
            value = _diy_enum_value(value, deck_code.FACTION_CN)
        elif key == "card_type":
            value = _diy_enum_value(value, deck_code.TYPE_CN, _TYPE_VALUE_ALIASES)
        elif key == "rarity":
            value = _diy_enum_value(value, deck_code.RARITY_CN)
        elif key in ("cost", "attack", "defense", "operation_cost"):
            try:
                value = int(value)
            except ValueError:
                pass
        elif key == "fontsize":
            try:
                value = int(value)
            except ValueError:
                pass
        elif key in ("art_x", "art_y", "art_scale", "line_spacing"):
            try:
                value = float(value)
            except ValueError:
                pass
        elif key == "keywords":
            value = [item for item in re.split(r"[,，、\s]+", value) if item]
        spec[key] = value
    return spec, ""


def _diy_art_image(art):
    """Decode a data URL or raw base64 string into a PIL image."""
    text = str(art or "").strip()
    if not text:
        return None
    try:
        raw = text.split(",", 1)[1] if text.startswith("data:") else text
        return diy_card.art_from_bytes(base64.b64decode(raw))
    except Exception:
        return None


def fmt_num(n):
    try:
        n = int(n)
    except (TypeError, ValueError):
        return "-"
    if n >= 100000000:
        return "%.1f亿" % (n / 1e8)
    if n >= 10000:
        return "%.1f万" % (n / 1e4)
    return str(n)


def plain(s):
    return str(s).replace('<em class="keyword">', "").replace("</em>", "")


def _int_option(config, key, default, minimum=1):
    """Read a positive integer option from the plugin config."""
    try:
        value = config.get(key, default) if config else default
        return max(minimum, int(value))
    except (TypeError, ValueError):
        return default


_art_name_cache = {}


def _art_name_to_id(webp_name: str) -> str:
    """把缓存文件名（如 1005th_rifles.webp）映射回卡表导入 ID。"""
    if not webp_name:
        return ""
    if webp_name in _art_name_cache:
        return _art_name_cache[webp_name]
    stem = re.sub(r"\.(webp|png|jpe?g)$", "", webp_name, flags=re.IGNORECASE)
    key = stem.lower()
    result = ""
    for cid, info in deck_code.CARDS.items():
        if not isinstance(info, list) or not info:
            continue
        if str(info[0]).lower() == key:
            result = cid
            break
    _art_name_cache[webp_name] = result
    return result


def _chain_with_pics(text, paths):
    """把一段文字和若干本地图片拼成一条消息链。"""
    chain = []
    if text:
        chain.append(Plain(text=text))
    for path in paths:
        try:
            chain.append(Image.fromFileSystem(path))
        except Exception:
            continue
    return chain


def _dynamic_text(index, item):
    """Build one text block for a dynamic: heading, title, body and link.

    Args:
        index: Display number of the dynamic.
        item: Parsed dynamic dictionary.

    Returns:
        A ``(heading, body)`` tuple ready for a single message chain.
    """
    head = f"{index}. 【{item.get('type_label') or '动态'}】"
    if item.get("pub_time"):
        head += " " + item["pub_time"]
    title = (item.get("title") or "").strip()
    body = (item.get("body") or "").strip()
    # B 站 opus 的正文常以标题开头，去掉重复，避免标题出现两次
    if title and body.startswith(title):
        body = body[len(title) :].lstrip()
    paras = dr.split_paragraphs(body)
    if title:
        paras = [title] + paras
    url = (item.get("url") or "").strip()
    if url:
        paras.append("链接: " + url)
    return head, "\n".join(paras)


def _clean_plain(text) -> str:
    value = str(text or "")
    for char in "()[]{}<>【】（）":
        value = value.replace(char, "")
    return value.strip()


def _card_plain(import_id: str, info, catalog=None) -> str:
    info = info or []
    def at(index, default=""):
        return info[index] if len(info) > index and info[index] is not None else default
    faction = deck_code.FACTION_CN.get(at(3), at(3)) or at(3)
    rarity = deck_code.RARITY_CN.get(at(5), at(5)) or at(5)
    card_type = str(at(4, "")).lower()
    is_order = card_type in {"order", "orders", "countermeasure", "countermeasures", "指令", "反制指令"}
    lines = [
        f"效果 {at(10, '')}",
        f"费用 {at(6, '')}",
        f"国家 {faction}",
    ]
    if not is_order:
        lines.extend([
            f"攻击力 {at(8, '')}",
            f"防御力 {at(9, '')}",
            f"行动花费 {at(7, '')}",
        ])
    lines.extend([
        f"中文名 {at(1)}",
        f"ID {import_id}",
        f"稀有度 {rarity}",
    ])
    return _clean_plain("\n".join(str(line) for line in lines))


@register(
    "bilikards",
    "Fma",
    "KARDS B站动态、视频查询与卡组代码图片解析",
    "v2.0.0",
)
class BiliKards(Star):
    def __init__(self, context, config=None):
        super().__init__(context, config)
        self.config = config or {}
        self.sess = None
        self._browser_service = None
        # 获取知识库管理器
        self.kb_mgr = getattr(context, 'kb_manager', None)
        self.dyn = df.DynamicClient(
            uid=self.config.get("kards_uid") or DEFAULT_UID,
            cache_ttl=_int_option(
                self.config, "cache_ttl", DEFAULT_CACHE_TTL, minimum=0
            ),
            proxy=self.config.get("bili_proxy") or None,
            cookie=self.config.get("bili_cookie") or None,
            browser_plugin="bilikards",
        )
        self.dyn.browser_service = self._get_browser_service
        self.images = ImageCache(
            max_images=_int_option(
                self.config, "max_pics_per_item", DEFAULT_MAX_PICS, minimum=0
            ),
        )
        try:
            web_api.register(self.context, self.config)
        except Exception as exc:
            self.logger.warning("Manual deck Web API registration failed: %s", exc)

        # 每 4 小时清扫一次图片缓存，避免长期无人出图时过期文件堆积。
        self._cache_sweeper = asyncio.create_task(
            deck_image.sweep_caches_forever(logger=self.logger)
        )

    def _get_browser_service(self):
        """Lazily locate the PlaywrightTool shared browser service (Star lookup)."""
        if self._browser_service is not None:
            return self._browser_service
        meta = None
        for name in ("PlaywrightTool", "astrbot_plugin_playwright_tools"):
            try:
                meta = self.context.get_registered_star(name)
            except Exception:
                meta = None
            if meta is not None:
                break
        if meta is None or getattr(meta, "star_cls", None) is None:
            self.logger.warning("PlaywrightTool star not found, browser fetch disabled")
            return None
        service = getattr(meta.star_cls, "service", None)
        if service is None:
            self.logger.warning("PlaywrightTool service missing, browser fetch disabled")
            return None
        self._browser_service = service
        return service

    def _send_pics(self):
        value = self.config.get("send_pics", True) if self.config else True
        return value not in (False, 0, "false", "False", "0", "")

    async def sess_get(self):
        if self.sess is None or self.sess.closed:
            self.sess = aiohttp.ClientSession(headers=bf.HEAD)
        return self.sess

    def _deck_user_key(self, event):
        """Return the per-user deck key for a chat event."""
        try:
            platform = event.get_platform_id() or event.get_platform_name()
        except Exception:
            platform = ""
        try:
            sender = event.get_sender_id()
        except Exception:
            sender = ""
        return manual_deck.chat_user_key(platform, sender)

    def _card_label(self, import_id):
        """Render a compact one-line label for a card id."""
        info = deck_code.CARDS.get(import_id)
        if not info:
            return _clean_plain(import_id)
        name = info[1] or info[2] or import_id
        cost = f"{info[6]}指挥点" if info[6] is not None else "费用未知"
        faction = deck_code.FACTION_CN.get(info[3], info[3])
        return _clean_plain(f"{name} · {cost} · {faction}")

    def _parse_card_arg(self, text):
        """Parse ``卡名`` or ``卡名 x2`` into a name and copy count."""
        raw = (text or "").strip()
        match = re.match(r"^(.*?)(?:\s*[x×*]\s*(\d+))?$", raw)
        name = match.group(1).strip() if match else raw
        try:
            count = int(match.group(2)) if match and match.group(2) else 1
        except (TypeError, ValueError):
            count = 1
        return name, max(1, count)

    async def _manual_add(self, event: AstrMessageEvent, kw):
        name, count = self._parse_card_arg(kw)
        if not name:
            yield event.plain_result("用法：kards 加 卡名 [x2]")
            return
        matches = manual_deck.find_cards(name)
        if not matches:
            yield event.plain_result("没找到卡牌：" + name)
            return
        if len(matches) > 1:
            lines = ["找到多张卡牌，请写得更具体："]
            lines.extend("- " + self._card_label(item) for item in matches)
            yield event.plain_result("\n".join(lines))
            return

        import_id = matches[0]
        key = self._deck_user_key(event)
        current = manual_deck.load_deck(key)["cards"].get(import_id, 0)
        try:
            deck = manual_deck.add_to_deck(import_id, count, key)
        except ValueError as exc:
            yield event.plain_result(str(exc))
            return
        new_count = deck["cards"][import_id]
        if new_count <= current:
            yield event.plain_result(
                f"{self._card_label(import_id)} 已经带满 {manual_deck.MAX_COPIES} 张"
            )
            return
        total = sum(deck["cards"].values())
        yield event.plain_result(
            f"已添加 {new_count - current}x {self._card_label(import_id)}\n"
            f"当前 {new_count} 张 · 卡组共 {total} 张"
        )

    async def _manual_remove(self, event: AstrMessageEvent, kw):
        name, count = self._parse_card_arg(kw)
        if not name:
            yield event.plain_result("用法：kards 删 卡名 [x2]")
            return
        matches = manual_deck.find_cards(name)
        if not matches:
            yield event.plain_result("没找到卡牌：" + name)
            return
        if len(matches) > 1:
            lines = ["找到多张卡牌，请写得更具体："]
            lines.extend("- " + self._card_label(item) for item in matches)
            yield event.plain_result("\n".join(lines))
            return

        import_id = matches[0]
        key = self._deck_user_key(event)
        deck = manual_deck.load_deck(key)
        current = deck["cards"].get(import_id, 0)
        if not current:
            yield event.plain_result(f"{self._card_label(import_id)} 不在手动卡组里")
            return
        remaining = max(0, current - count)
        if remaining:
            deck["cards"][import_id] = remaining
        else:
            deck["cards"].pop(import_id, None)
        manual_deck.save_deck(deck, key)
        total = sum(deck["cards"].values())
        yield event.plain_result(
            f"已移除 {current - remaining}x {self._card_label(import_id)}\n"
            f"卡组共 {total} 张"
        )

    async def _manual_list(self, event: AstrMessageEvent):
        deck = manual_deck.load_deck(self._deck_user_key(event))
        if not deck["cards"]:
            yield event.plain_result(
                "手动卡组是空的。\n"
                "用 kards add 卡名 添加，或打开插件页面「手动卡组」编辑。"
            )
            return
        decoded = manual_deck.build_decoded(deck)
        main_cn = deck_code.FACTION_CN.get(decoded.main_faction, decoded.main_faction)
        ally_cn = (
            deck_code.FACTION_CN.get(decoded.ally_faction, decoded.ally_faction)
            if decoded.ally_faction
            else "无"
        )
        yield event.plain_result(
            f"手动卡组 · {main_cn}/{ally_cn} · "
            f"{decoded.total} 张（含 HQ {decoded.total + deck_code.HQ_COUNT} 张）\n\n"
            + deck_code.format_deck(decoded)
        )

    async def _manual_clear(self, event: AstrMessageEvent):
        key = self._deck_user_key(event)
        deck = manual_deck.load_deck(key)
        deck["cards"] = {}
        manual_deck.save_deck(deck, key)
        yield event.plain_result("手动卡组已清空。")

    async def _manual_show(self, event: AstrMessageEvent, kw: str = ""):
        # 带卡组码文本时直接解析生成卡组图，不依赖手动卡组
        kw = (kw or "").strip()
        if kw:
            try:
                deck = deck_code.decode_deck_code(kw)
            except deck_code.DeckCodeError as exc:
                yield event.plain_result("卡组码解析失败：" + str(exc))
                return
            except Exception as exc:
                self.logger.warning("Deck code parse failed: %s", exc)
                yield event.plain_result("卡组码解析失败，请检查代码是否完整")
                return
            async for result in self._deck_reply(event, kw):
                yield result
            return
        deck = manual_deck.load_deck(self._deck_user_key(event))
        try:
            decoded = manual_deck.build_decoded(deck)
        except ValueError as exc:
            yield event.plain_result(str(exc))
            return
        try:
            session_id = str(event.get_session_id() or "")
            cards_path, info_path = await deck_image.render_deck_images(decoded, session_id)
        except Exception as exc:
            self.logger.warning("Manual deck image render failed: %s", exc)
            yield event.plain_result(deck_code.format_deck(decoded))
            return

        main_cn = deck_code.FACTION_CN.get(decoded.main_faction, decoded.main_faction)
        ally_cn = (
            deck_code.FACTION_CN.get(decoded.ally_faction, decoded.ally_faction)
            if decoded.ally_faction
            else "无"
        )
        caption = (
            f"手动卡组 · {main_cn}/{ally_cn} · "
            f"{decoded.total} 张（含 HQ {decoded.total + deck_code.HQ_COUNT} 张）"
            " · 卡图 + 信息图"
        )
        # 附上可复制的卡组码
        try:
            deck_code_text = manual_deck._synthesize_code(
                {card.import_id: card.count for card in decoded.cards},
                decoded.main_faction,
                decoded.ally_faction,
            )
            caption += "\n" + deck_code_text
        except ValueError:
            pass
        yield event.chain_result(
            _chain_with_pics(caption, [str(cards_path), str(info_path)])
        )

    def _search_items(self, ids: list[str]) -> list[dict]:
        """Build render items for a slice of search result ids."""
        items: list[dict] = []
        for import_id in ids:
            info = deck_code.CARDS.get(import_id)
            if not info:
                continue
            items.append(
                {
                    "id": import_id,
                    "card_id": info[0],
                    "name": info[1] or info[2] or import_id,
                    "faction": info[3],
                    "cost": info[6],
                }
            )
        return items

    async def _send_search_page(self, event: AstrMessageEvent, state: SearchPage):
        """Send one page of a paged card search."""
        start = (state.page - 1) * SEARCH_PAGE_SIZE
        ids = state.ids[start : start + SEARCH_PAGE_SIZE]
        lines = []
        for import_id in ids:
            if lines:
                lines.append("")
            info = deck_code.CARDS.get(import_id)
            if info:
                # 只输出费用、中文名称、国家
                cost = f"{info[6]}K"
                name_zh = info[1]
                faction = deck_code.FACTION_CN.get(info[3], info[3]) or info[3]
                lines.append(f"费用 {cost} · {name_zh} · {faction}")
            else:
                lines.append(f"未找到卡牌：{import_id}")
        # 添加分页信息
        page_info = f"第 {state.page} / {state.pages} 页 · 发送 # 翻页"
        text = _clean_plain(page_info + "\n\n" + "\n".join(lines))
        if not self._send_pics():
            yield event.plain_result(text)
            return

        try:
            session_id = str(event.get_session_id() or "")
            items = self._search_items(ids)
            for item in items:
                item["session_id"] = session_id
            path = await asyncio.to_thread(
                deck_image.render_search_grid,
                items,
                state.query,
                SEARCH_PAGE_SIZE,
                state.page,
                len(state.ids),
            )
        except Exception as exc:
            self.logger.warning("Search grid render failed: %s", exc)
            yield event.plain_result(text)
            return

        self.logger.info(
            "Search grid: %s (%d bytes)", path, path.stat().st_size
        )
        # QQ Official C2C 在同一条消息里混排文字和图片时会走富媒体 msg_type=7，
        # 图片可能不显示。文字和卡图分两条发，图片单独发更稳。
        yield event.plain_result(text)
        yield event.chain_result([Image.fromFileSystem(str(path))])

    @staticmethod
    def _collect_tool_text(results) -> str:
        """把 yield 出来的消息链转成文字，供 llm_tool return 给大模型。"""
        texts = []
        for result in results:
            chain = getattr(result, "chain", None) or []
            parts = []
            for comp in chain:
                text = getattr(comp, "text", None)
                if text:
                    parts.append(str(text))
                elif getattr(comp, "type", "") == "image" or hasattr(comp, "file"):
                    parts.append("（图片）")
            block = "\n".join(p for p in parts if p)
            if block:
                texts.append(block)
        return "\n".join(texts).strip()

    async def _manual_search(self, event: AstrMessageEvent, kw):
        name = (kw or "").strip()
        if not name:
            yield event.plain_result(
                "用法：kards s 关键词（也可用 search/搜索）\n"
                "支持空格分隔多条件（如：德国 坦克 6K2/5/4 闪击）\n"
                "费用/行动可用 6K 或 6K2，攻防可用 5/4 或 攻5 防4\n"
                "ID 精确筛选（区分大小写）：kards s :SE:，也可组合 kards s :SE: 步兵\n"
                f"结果超过 {SEARCH_PAGE_SIZE} 张时会自动分页，发送 # 翻页"
            )
            return
        matches = manual_deck.search_cards(name, limit=0)
        if not matches:
            matches = manual_deck.find_cards(name, limit=0, deep=True)
        if not matches:
            _search_pages.pop(str(event.get_sender_id()), None)
            yield event.plain_result("没找到卡牌：" + name)
            return

        state = SearchPage(
            query=name,
            ids=matches,
            page=1,
            expires_at=time.time() + SEARCH_PAGE_TTL,
        )
        _search_pages[str(event.get_sender_id())] = state
        if len(matches) == 1:
            async for result in self._send_single_card(event, state, 1, sole=True):
                yield result
            return
        async for result in self._send_search_page(event, state):
            yield result

    @filter.event_message_type(
        filter.EventMessageType.PRIVATE_MESSAGE | filter.EventMessageType.GROUP_MESSAGE
    )
    @filter.command("ks")
    async def ks_search(self, event: AstrMessageEvent, kw: GreedyStr):
        """独立搜卡指令：#ks 关键词，效果同 kards s。"""
        async for result in self._manual_search(event, (kw or "").strip()):
            yield result
        return

    # ---------- 卡图对抗检索 ----------
    @staticmethod
    def _get_art_searcher():
        """懒加载全库卡图特征检索器，进程内复用。"""
        # 子模块可能因插件重载而残留旧代码，比对版本号后强制刷新
        global cas
        try:
            import importlib

            if getattr(cas, "CACHE_VERSION", None) != importlib.import_module(
                f"{__package__}.card_adversarial_search"
            ).CACHE_VERSION:
                cas = importlib.reload(cas)
        except Exception:
            pass
        searcher = _art_searcher.get("instance")
        if searcher is None or getattr(
            searcher, "cache_version", None
        ) != getattr(cas, "CACHE_VERSION", None):
            cache_dir = str(data_paths.CARD_CACHE_DIR)
            if not os.path.isdir(cache_dir):
                return None
            try:
                searcher = cas.CardSearcher(cache_dir)
                searcher.cache_version = getattr(cas, "CACHE_VERSION", None)
            except Exception as exc:
                logger.warning("卡图检索器初始化失败: %s", exc)
                return None
            _art_searcher["instance"] = searcher
        return searcher

    @staticmethod
    def _art_search_result_text(result) -> str:
        """把检索结果格式化成一段中文说明。"""
        best_name, best_sim = result["best"]
        verdict = result["verdict"]
        top = result.get("top") or []
        if verdict == "reject" or not best_name:
            return "傻福amiya"
        import_id = _art_name_to_id(best_name)
        lines = []
        if verdict == "hit":
            info = deck_code.CARDS.get(import_id) if import_id else None
            title = info[1] if info and len(info) > 1 else import_id
            lines.append(f"认出来了：{title}（{import_id}）")
            lines.append(f"相似度 {best_sim:.1%}")
        else:
            # 候选区：图很可能就是某张卡，但变形太重或不在库里，给候选让人自己认
            lines.append(f"拿不准，最像的几张（相似度 {best_sim:.1%}）")
            for i, (name, sim) in enumerate(top, 1):
                cid = _art_name_to_id(name)
                info = deck_code.CARDS.get(cid) if cid else None
                label = info[1] if info and len(info) > 1 else cid
                lines.append(f"{i}. {label}（{cid}）{sim:.1%}")
            lines.append("确认是哪张可以回复序号，或直接发卡名")
        return "\n".join(lines)

    async def _manual_art_search(self, event: AstrMessageEvent, payload: str):
        """识别卡图：对收到的图片做对抗检索。

        支持反色、裁剪、马赛克、模糊及其组合，纯本地相似度计算。
        """
        images = [item for item in event.get_messages() if isinstance(item, Image)]
        if not images:
            # 没图时武装等待：60 秒内该用户发的下一张图会自动触发识别
            key = self._art_key(event)
            now = time.time()
            for k in list(_art_awaiting_image):
                if now - _art_awaiting_image[k] > ART_AWAIT_TTL:
                    _art_awaiting_image.pop(k, None)
            _art_awaiting_image[key] = time.time() + ART_AWAIT_TTL
            yield event.plain_result(
                "好，发图吧（60 秒内有效），收到就认"
            )
            return

        searcher = self._get_art_searcher()
        if searcher is None:
            yield event.plain_result("卡图库还没准备好，稍后再试")
            return

        local_path = ""
        try:
            local_path = await images[0].convert_to_file_path()
        except Exception as exc:
            logger.warning("卡图下载失败: %s", exc)
            yield event.plain_result("图片下载失败，重发一次试试")
            return
        self._forget_recent_art_image(event)
        async for result in self._run_art_search(event, local_path):
            yield result

    # ---------- 识图辅助 ----------

    @staticmethod
    def _art_key(event: AstrMessageEvent) -> str:
        return f"{event.get_session_id() or ''}|{event.get_sender_id() or ''}"

    def _remember_art_image(self, event: AstrMessageEvent, local_path: str) -> None:
        if not local_path:
            return
        now = time.time()
        for key, (_, ts) in list(_art_recent_images.items()):
            if now - ts > ART_RECENT_TTL:
                _art_recent_images.pop(key, None)
        _art_recent_images[self._art_key(event)] = (local_path, now)

    def _take_recent_art_image(self, event: AstrMessageEvent) -> str:
        key = self._art_key(event)
        item = _art_recent_images.get(key)
        if not item:
            return ""
        path, ts = item
        if time.time() - ts > ART_RECENT_TTL:
            _art_recent_images.pop(key, None)
            return ""
        if not Path(path).exists():
            _art_recent_images.pop(key, None)
            return ""
        return path

    def _forget_recent_art_image(self, event: AstrMessageEvent) -> None:
        _art_recent_images.pop(self._art_key(event), None)

    async def _run_art_search(self, event: AstrMessageEvent, local_path: str):
        searcher = self._get_art_searcher()
        if searcher is None:
            yield event.plain_result("卡图库还没准备好，稍后再试")
            return

        try:
            from PIL import Image as PILImage

            with PILImage.open(local_path) as pil_img:
                pil_img.load()
                query = pil_img.convert("RGB").copy()
        except Exception as exc:
            logger.warning("卡图解析失败: %s", exc)
            yield event.plain_result("这张图解析不了，换一张试试")
            return

        try:
            result = await asyncio.to_thread(searcher.search, query)
        except Exception as exc:
            logger.warning("卡图检索异常: %s", exc)
            yield event.plain_result("检索出错了，稍后再试")
            return

        logger.info(
            "卡图检索: 缓存=%s 变体=%s 结果=%s %.4f",
            os.path.basename(getattr(searcher, "cache_file", "") or ""),
            searcher.grids[0].shape[1] if searcher.grids else "?",
            result.get("best", ("", 0))[0],
            result.get("best", ("", 0))[1],
        )

        text = self._art_search_result_text(result)
        if result["verdict"] == "hit":
            import_id = _art_name_to_id(result["best"][0])
            state = SearchPage(
                query=import_id or "",
                ids=[import_id] if import_id else [],
                page=1,
                expires_at=time.time() + SEARCH_PAGE_TTL,
            )
            if import_id and import_id in deck_code.CARDS:
                _search_pages[str(event.get_sender_id())] = state
                async for chunk in self._send_single_card(event, state, 1, sole=True):
                    yield chunk
                return
        yield event.plain_result(text)

    @filter.event_message_type(
        filter.EventMessageType.PRIVATE_MESSAGE | filter.EventMessageType.GROUP_MESSAGE
    )
    async def remember_art_image(self, event: AstrMessageEvent, *args, **kwargs):
        """Cache the newest image so a later text-only request can still find it.

        Users often send the picture first and then type 「认卡」 separately.
        Images are stored per session+sender for a few minutes.
        """
        images = [item for item in event.get_messages() if isinstance(item, Image)]
        if not images:
            return
        if _diy_mode_key(event) in _diy_mode:
            return
        # 本条消息自身带识图指令时交给指令处理，避免重复响应
        text_now = event.get_message_str() or ""
        if re.search(r"(^|[\s/#])art\b", text_now, re.IGNORECASE) or any(
            word in text_now for word in MANUAL_ART_SEARCH_ALIASES
        ):
            return
        try:
            local_path = await images[-1].convert_to_file_path()
        except Exception as exc:
            self.logger.debug("暂存识图用图片失败: %s", exc)
            return
        # 框架给的可能是临时文件，复制一份到自己目录，避免过期被删
        try:
            cache_dir = Path(__file__).parent / "data" / "art_cache"
            cache_dir.mkdir(parents=True, exist_ok=True)
            for old in cache_dir.glob("*.jpg"):
                if time.time() - old.stat().st_mtime > ART_RECENT_TTL:
                    old.unlink(missing_ok=True)
            target = cache_dir / f"art_{int(time.time() * 1000)}.jpg"
            from PIL import Image as PILImage

            with PILImage.open(local_path) as pil_img:
                pil_img.convert("RGB").save(target, format="JPEG", quality=92)
            local_path = str(target)
        except Exception as exc:
            self.logger.debug("复制识图图片失败，直接用原路径: %s", exc)
        self._remember_art_image(event, local_path)
        self.logger.debug("已暂存识图图片: %s", local_path)

        # 若此前发过 art 并在等待窗口内，直接识别这张图
        key = self._art_key(event)
        expires_at = _art_awaiting_image.pop(key, 0.0)
        if expires_at and time.time() <= expires_at:
            async for result in self._run_art_search(event, local_path):
                yield result
            return

    @filter.event_message_type(
        filter.EventMessageType.PRIVATE_MESSAGE | filter.EventMessageType.GROUP_MESSAGE
    )
    @filter.command("art")
    async def art_search(self, event: AstrMessageEvent, kw: GreedyStr):
        """独立识图指令：#art，配合图片识别卡牌。"""
        async for result in self._manual_art_search(event, (kw or "").strip()):
            yield result
        return

    @filter.event_message_type(
        filter.EventMessageType.PRIVATE_MESSAGE | filter.EventMessageType.GROUP_MESSAGE
    )
    async def search_next_page(self, event: AstrMessageEvent, *args, **kwargs):
        """Advance a paged card search when the user sends ``#``."""
        raw = str(getattr(event.message_obj, "message_str", "") or "").strip()
        # `#` is also an AstrBot wake prefix, so it is removed from the
        # parsed text.  Read the original raw text to recognise it.
        for prefix in ("#", "／", "/"):
            if raw.startswith(prefix):
                raw = raw[len(prefix) :].strip()
        if raw not in {"#", "下一页", "next"}:
            return

        key = str(event.get_sender_id())
        state = _search_pages.get(key)
        if not state:
            return
        if time.time() > state.expires_at:
            _search_pages.pop(key, None)
            yield event.plain_result("搜索结果已过期，请重新发送 kards s 关键词")
            return
        if state.page >= state.pages:
            yield event.plain_result("已经是最后一页，重新搜索可换关键词")
            return
        state.page += 1
        async for result in self._send_search_page(event, state):
            yield result

    async def _send_single_card(
        self, event: AstrMessageEvent, state: SearchPage, number: int, sole: bool = False
    ):
        """Send one card's art and its full JSON metadata."""
        total = len(state.ids)
        start = (state.page - 1) * SEARCH_PAGE_SIZE
        page_ids = state.ids[start : start + SEARCH_PAGE_SIZE]
        if sole and total == 1:
            import_id = state.ids[0]
            scope = "唯一命中"
        elif 1 <= number <= len(page_ids):
            import_id = page_ids[number - 1]
            scope = f"本页第 {number} 个"
        elif 1 <= number <= total:
            import_id = state.ids[number - 1]
            scope = f"全部结果第 {number} 个"
        else:
            yield event.plain_result(
                _clean_plain(f"序号超出范围：搜索 {state.query} 共 {total} 张，本页 {len(page_ids)} 张")
            )
            return

        info = deck_code.CARDS.get(import_id)
        if not info:
            yield event.plain_result(f"未找到卡牌：{import_id}")
            return

        if self._send_pics():
            try:
                session_id = str(event.get_session_id() or "")
                item = self._search_items([import_id])[0]
                item["session_id"] = session_id
                path = await asyncio.to_thread(
                    deck_image.render_single_card,
                    item,
                    state.query,
                    number,
                    total,
                )
                yield event.chain_result([Image.fromFileSystem(str(path))])
            except Exception as exc:
                self.logger.warning("Single card render failed: %s", exc)
                yield event.plain_result("单卡图渲染失败，仅发送文字信息")

        yield event.plain_result(_card_plain(import_id, info))

    @filter.event_message_type(
        filter.EventMessageType.PRIVATE_MESSAGE | filter.EventMessageType.GROUP_MESSAGE
    )
    async def search_pick_card(self, event: AstrMessageEvent, *args, **kwargs):
        """Send a single card image plus JSON when the user types `#第N个`."""
        raw = str(getattr(event.message_obj, "message_str", "") or "").strip()
        # Strip wake prefixes in any order: `#第1个`, `##第1个`, `/#第1个`.
        while True:
            stripped = False
            for prefix in ("#", "／", "/"):
                if raw.startswith(prefix):
                    raw = raw[len(prefix) :].strip()
                    stripped = True
            if not stripped:
                break
        match = re.fullmatch(r"第\s*(\d+)\s*个", raw)
        if not match:
            return

        sender = str(event.get_sender_id())
        state = _search_pages.get(sender)
        if not state:
            return
        if time.time() > state.expires_at:
            _search_pages.pop(sender, None)
            yield event.plain_result("搜索结果已过期，请重新发送 kards s 关键词")
            return
        async for result in self._send_single_card(event, state, int(match.group(1))):
            yield result

    async def _manual_alias(self, event: AstrMessageEvent, kw):
        text = (kw or "").strip()
        # 别名增删需要管理员权限
        allowed = _is_admin(event)
        if not allowed:
            yield event.plain_result("需要管理员权限")
            return
        if not text or text.lower() in {"help", "帮助", "?"}:
            yield event.plain_result(
                "别名用法：\n"
                "kards alias 卡名 ～ 别名   添加别名\n"
                "kards alias list           查看别名库\n"
                "kards alias del 别名       删除别名\n"
                "也可以直接在插件页面「手动卡组」里编辑。"
            )
            return

        lowered = text.lower()
        if lowered in {"list", "ls", "列表"}:
            aliases = manual_deck.load_aliases()
            if not aliases:
                yield event.plain_result(
                    "别名库还是空的。\n"
                    "用 kards alias 卡名 ～ 别名 添加，或在插件页面编辑。"
                )
                return
            items = sorted(
                aliases.items(),
                key=lambda item: (
                    (deck_code.CARDS.get(item[0]) or ["", item[0]])[1] or item[0]
                ),
            )
            lines = [f"别名库（{sum(len(v) for v in aliases.values())} 条）："]
            for import_id, values in items[:30]:
                info = deck_code.CARDS.get(import_id)
                name = (info[1] or info[2] or import_id) if info else import_id
                lines.append(f"- {name}：{'、'.join(values)}")
            if len(items) > 30:
                lines.append(f"……还有 {len(items) - 30} 张卡，请在插件页面查看")
            yield event.plain_result("\n".join(lines))
            return

        for prefix in ("del ", "delete ", "删除 "):
            if lowered.startswith(prefix):
                alias = text[len(prefix) :].strip()
                ok, message = manual_deck.remove_alias("", alias)
                yield event.plain_result(
                    message if ok else f"{message}：{alias or '（空）'}"
                )
                return

        parts = re.split(r"\s*[～~]\s*", text, maxsplit=1)
        if len(parts) != 2:
            yield event.plain_result("用法：kards alias 卡名 ～ 别名")
            return
        left, right = parts[0].strip(), parts[1].strip()
        if not left or not right:
            yield event.plain_result("用法：kards alias 卡名 ～ 别名")
            return

        left_matches = manual_deck.find_cards(left, limit=10)
        right_matches = manual_deck.find_cards(right, limit=10)
        if len(left_matches) == 1:
            import_id, alias = left_matches[0], right
        elif len(right_matches) == 1:
            import_id, alias = right_matches[0], left
        else:
            candidates = left_matches or right_matches
            if candidates:
                lines = ["找到多张卡牌，请写得更具体："]
                lines.extend("- " + self._card_label(item) for item in candidates)
                yield event.plain_result("\n".join(lines))
            else:
                missing = left if not left_matches else right
                yield event.plain_result("没找到卡牌：" + missing)
            return

        ok, message = manual_deck.add_alias(import_id, alias)
        if not ok:
            yield event.plain_result(message)
            return
        yield event.plain_result(f"{message}：{self._card_label(import_id)} ～ {alias}")

    async def _manual_set_id(self, event: AstrMessageEvent, kw):
        text = (kw or "").strip()
        if not text or text.lower() in {"help", "帮助", "?"}:
            yield event.plain_result(
                "用法：kards setid <临时ID或卡名> <永久ID>\n"
                "示例：kards setid DIY-Ab12Cd Xy\n"
                "说明：新导入卡牌默认使用 DIY- 前缀临时 ID，永久 ID 需为 2 位字母/数字。"
            )
            return
        parts = text.rsplit(None, 1)
        if len(parts) != 2:
            yield event.plain_result("用法：kards setid <临时ID或卡名> <永久ID>")
            return
        allowed, review_id = _require_admin(event, "setid", text)
        if not allowed:
            yield event.plain_result(_admin_review_notice(review_id, "setid", text))
            return
        target, new_id = parts[0].strip(), parts[1].strip()
        sender = str(event.get_sender_id())
        draft = _temp_drafts.get(sender)
        if draft and target == draft.get("temp_id") and target not in deck_code.CARDS:
            if not manual_deck._is_valid_permanent_import_id(new_id):
                yield event.plain_result("永久 ID 必须是 2 位字母或数字")
                return
            for entry in draft.get("cards", []):
                if entry.get("importId") == target:
                    entry["importId"] = new_id
                if entry.get("cardId") == target:
                    entry["cardId"] = new_id
            draft["temp_id"] = new_id
            _save_temp_drafts()
            yield event.plain_result(
                f"已将待确认卡牌短码 {target} 改为 {new_id}；"
                "回复“同意”或发送 kards confirm 后同步到正式卡表。"
            )
            return
        try:
            result = manual_deck.set_permanent_id(target, new_id)
        except ValueError as exc:
            yield event.plain_result(str(exc))
            return
        except Exception as exc:
            self.logger.warning("Set permanent card id failed: %s", exc)
            yield event.plain_result("设置永久 ID 失败，请查看 AstrBot 日志")
            return
        yield event.plain_result(
            f"已设置永久 ID：{result['name']}\n{result['old_id']} → {result['new_id']}"
        )

    def _fix_card_id(self, ref):
        """Resolve a card reference to one import id.

        Args:
            ref: Import id, card id, Chinese/English name or alias.

        Returns:
            A ``(import_id, candidates)`` tuple. ``import_id`` is empty when
            the reference is ambiguous or unknown; ``candidates`` holds close
            matches so the caller can ask the user to be more specific.
        """
        text = str(ref or "").strip()
        if not text:
            return "", []
        if text in deck_code.CARDS:
            return text, []
        matches = manual_deck.find_cards(text, limit=2, deep=True)
        if len(matches) == 1:
            return matches[0], []
        return "", matches

    async def _manual_fix(self, event: AstrMessageEvent, kw):
        """Correct one field of an imported card, or list its current fields."""
        # 修改卡牌字段需要管理员权限
        allowed = _is_admin(event)
        if not allowed:
            yield event.plain_result("需要管理员权限")
            return
        text = (kw or "").strip()
        fields = "、".join(item[1] for item in FIX_FIELDS.values())
        if not text or text.lower() in {"help", "帮助", "?"}:
            yield event.plain_result(
                "用法：\n"
                "kards fix <字段> <新值>         修改刚导入的卡牌\n"
                "kards fix <卡牌> <字段> <新值>  修改指定卡牌\n"
                "kards fix <卡牌>                查看卡牌当前字段\n"
                "例：kards fix 攻击 6 / kards fix 费用 5 / kards fix 虎E 稀有度 限定\n"
                f"可用字段：{fields}"
            )
            return

        tokens = text.split(None, 2)
        if fix_field_key(tokens[0]):
            ref = ""
            field_tok = tokens[0]
            value = " ".join(tokens[1:]).strip()
        else:
            ref = tokens[0]
            if len(tokens) < 2:
                import_id, candidates = self._fix_card_id(ref)
                if not import_id:
                    if candidates:
                        lines = ["找到多张卡牌，请写得更具体："]
                        lines.extend(
                            "- " + self._card_label(item) for item in candidates
                        )
                        yield event.plain_result("\n".join(lines))
                    else:
                        yield event.plain_result("没找到卡牌：" + ref)
                    return
                row = deck_code.CARDS.get(import_id) or []
                lines = [f"卡牌：{(row[1] or row[2]) if len(row) > 2 else import_id}"]
                for _, (_, label, index, _) in FIX_FIELDS.items():
                    shown = row[index] if len(row) > index else ""
                    if isinstance(shown, list):
                        shown = "、".join(str(item) for item in shown)
                    lines.append(f"- {label}：{shown}")
                yield event.plain_result("\n".join(lines))
                return
            field_tok = tokens[1]
            value = tokens[2].strip() if len(tokens) > 2 else ""

        field = fix_field_key(field_tok)
        if not field:
            yield event.plain_result(f"未知字段：{field_tok}\n可用字段：{fields}")
            return
        if not value:
            yield event.plain_result("请填写新值。")
            return

        allowed, review_id = _require_admin(event, "fix", text)
        if not allowed:
            yield event.plain_result(_admin_review_notice(review_id, "fix", text))
            return

        if not ref:
            ref = _last_import.get(str(event.get_sender_id()), "")
            if not ref:
                yield event.plain_result(
                    "还没有最近导入的卡牌，请用 kards fix <卡牌> <字段> <新值>"
                )
                return
        import_id, candidates = self._fix_card_id(ref)
        if not import_id:
            if candidates:
                lines = ["找到多张卡牌，请写得更具体："]
                lines.extend("- " + self._card_label(item) for item in candidates)
                yield event.plain_result("\n".join(lines))
            else:
                yield event.plain_result("没找到卡牌：" + ref)
            return

        try:
            result = manual_deck.apply_card_fix(import_id, field, value)
        except ValueError as exc:
            yield event.plain_result("修改失败：" + str(exc))
            return
        except Exception as exc:
            self.logger.warning("Card fix failed: %s", exc)
            yield event.plain_result("修改失败，请查看 AstrBot 日志")
            return

        summary = result["summary"]
        yield event.plain_result(
            f"已修改 {result['name']} 的{result['label']}：{result['value']}\n"
            f"更新 {summary['updated']} · 共 {summary['total']} 张\n"
            f"继续修正可发：kards fix <字段> <新值>"
        )

    async def _manual_import(self, event: AstrMessageEvent, kw):
        text = (kw or "").strip()
        allowed, review_id = _require_admin(event, "import", text)
        if not allowed:
            images = [item for item in event.get_messages() if isinstance(item, Image)]
            if images:
                try:
                    image_path = await images[0].convert_to_file_path()
                    image_data = Path(image_path).read_bytes()
                    if (
                        text
                        and not text.startswith(("[", "{"))
                        and re.fullmatch(r"[0-9A-Za-z_\-]+", text)
                    ):
                        review_card_id = text
                    else:
                        review_card_id = _new_temp_card_id()
                    recognized = await web_api.recognize_card(
                        image_data, review_card_id, commit=False
                    )
                    entries = recognized.get("draft_entries") or []
                    review = _admin_reviews.get(review_id) or {}
                    review.setdefault("payload", {})["preapproved_cards"] = entries
                    review.setdefault("payload", {})["note"] = (
                        f"附图识别 {len(entries)} 张，批准后直接写入卡表"
                    )
                    _admin_reviews[review_id] = review
                    _save_admin_reviews()
                except Exception as exc:
                    self.logger.warning("Review image recognition failed: %s", exc)
            yield event.plain_result(_admin_review_notice(review_id, "import", text))
            return
        # `kards import <card_id>` arms this session for one minute.  Every image
        # from the same sender in the same session during that window is imported.
        if (
            text
            and not text.startswith(("[", "{"))
            and re.fullmatch(r"[0-9A-Za-z_\-]+", text)
        ):
            sender = str(event.get_sender_id())
            session_key = str(event.get_session_id() or "") or sender
            images = [item for item in event.get_messages() if isinstance(item, Image)]
            _arm_pending(session_key, text, sender)
            if images:
                self.logger.info("Card import image in command: id=%s", text)
                async for result in self._import_card_image(event, images[0], text):
                    yield result
                return
            self.logger.info(
                "Card import armed for session %s by %s: %s", session_key, sender, text
            )
            yield event.plain_result(
                f"已记录卡牌 ID：{text}。请在 {PENDING_IMPORT_TTL // 60} 分钟内"
                "于本会话发送完整卡图（含卡名、费用、攻防和描述文本框）；"
                "这段时间内发送的多张图片会按此 ID 逐张识别。"
                "只发卡面插画、手机截图或动图无法识别。"
            )
            return
        if not text:
            # No id supplied: allocate a fresh two-character base62 short code,
            # recognize the following images as a draft, then wait for 同意.
            sender = str(event.get_sender_id())
            session_key = str(event.get_session_id() or "") or sender
            code = _new_temp_card_id()
            _temp_drafts[sender] = {
                "temp_id": code,
                "cards": [],
                "created_at": time.time(),
            }
            _save_temp_drafts()
            _arm_pending(session_key, code, sender)
            images = [item for item in event.get_messages() if isinstance(item, Image)]
            if images:
                self.logger.info("Card import image with generated id=%s", code)
                async for result in self._import_card_image(event, images[0], code):
                    yield result
                return
            yield event.plain_result(
                f"已生成临时短码：{code}。请在 {PENDING_IMPORT_TTL // 60} 分钟内"
                "于本会话发送完整卡图（含卡名、费用、攻防和描述文本框）。"
                "识别后先不写入卡表；回复“同意”或发送 kards confirm 才会同步正式 ID。"
                "临时短码可用 kards setid <短码> <正式ID> 提前指定；"
                "取消请发送 kards cancel。"
            )
            return
        elif text.startswith("[") or text.startswith("{"):
            payload = text
            source = "聊天消息"
        else:
            path = Path(text)
            if not path.is_absolute():
                path = data_paths.DATA_DIR / path
                if not path.exists():
                    legacy_path = data_paths.PLUGIN_DIR / Path(text)
                    if legacy_path.exists():
                        path = legacy_path
            try:
                path = path.resolve()
                allowed_roots = (
                    data_paths.DATA_DIR.resolve(),
                    data_paths.PLUGIN_DIR.resolve(),
                )
                if not any(
                    path == root or root in path.parents for root in allowed_roots
                ):
                    raise ValueError("outside allowed roots")
            except (OSError, ValueError):
                yield event.plain_result("只允许读取数据目录或插件目录内的文件。")
                return
            if not path.is_file():
                yield event.plain_result("文件不存在：" + str(path))
                return
            payload = path.read_text(encoding="utf-8")
            source = str(path)

        try:
            summary = manual_deck.import_cards(payload)
        except ValueError as exc:
            yield event.plain_result("导入失败：" + str(exc))
            return
        except Exception as exc:
            self.logger.warning("Card import failed: %s", exc)
            yield event.plain_result("导入失败，请查看 AstrBot 日志")
            return

        if summary.get("cards"):
            _last_import[str(event.get_sender_id())] = summary["cards"][0]["id"]
        lines = [
            f"卡牌导入完成（{source}）",
            f"新增 {summary['added']} · 更新 {summary['updated']} · "
            f"未变 {summary['unchanged']} · 共 {summary['total']} 张",
        ]
        labels = {"added": "新增", "updated": "更新", "unchanged": "未变"}
        for item in summary["cards"][:12]:
            label = labels.get(item["action"], item["action"])
            lines.append(f"- [{label}] {item['name']}（{item['id']}）")
        if len(summary["cards"]) > 12:
            lines.append(f"……还有 {len(summary['cards']) - 12} 张")
        if summary.get("backup"):
            lines.append("备份：" + summary["backup"])
        lines.append("识别有误可用 kards fix <字段> <新值> 修正")
        yield event.plain_result("\n".join(lines))

    async def _import_card_image(self, event, image, card_id, original_card_id=None):
        """Recognize one image and merge the extracted card into the table.

        Args:
            event: Message event used for the reply.
            image: AstrBot ``Image`` component taken from the message.
            card_id: Card art id for recognition (temporary short code).
            original_card_id: Original card ID from import command (for draft mode).
        """
        try:
            path = await image.convert_to_file_path()
            data = Path(path).read_bytes()
        except Exception as exc:
            self.logger.warning("Card image download failed: %s", exc)
            yield event.plain_result("卡图下载失败，请重新发送。")
            return
        sender = str(event.get_sender_id())
        draft = _temp_drafts.get(sender)
        is_draft = bool(draft and draft.get("temp_id") == card_id)
        # 移除覆盖逻辑，始终使用传入的 card_id 进行识别
        # if original_card_id and not is_draft:
        #     card_id = original_card_id
        try:
            summary = await web_api.recognize_card(data, card_id, commit=not is_draft)
        except web_api.CardImportError as exc:
            yield event.plain_result(f"卡图导入失败：{exc}")
            return
        except Exception as exc:
            self.logger.warning("Card image import failed: %s", exc)
            yield event.plain_result("卡图导入失败，请查看 AstrBot 日志。")
            return

        results = summary.get("results") or [summary]
        imported = [item for item in results if not item.get("error")]
        if imported and imported[0].get("import_id"):
            _last_import[sender] = imported[0]["import_id"]
        if is_draft:
            entries = summary.get("draft_entries") or []
            if entries:
                cards = draft.setdefault("cards", [])
                seen = {
                    (str(item.get("cardId") or ""), str(item.get("name_zh") or ""))
                    for item in cards
                }
                for entry in entries:
                    key = (
                        str(entry.get("cardId") or ""),
                        str(entry.get("name_zh") or ""),
                    )
                    if key not in seen:
                        cards.append(entry)
                        seen.add(key)
                draft.setdefault("created_at", time.time())
                _save_temp_drafts()
        # 在回复中显示临时短码
        display_id = card_id
        lines = [
            (
                f"卡图识别草稿（临时短码 {card_id}）：识别到 {len(results)} 张"
                if is_draft
                else f"卡牌导入完成（临时短码 {display_id}）：识别到 {len(results)} 张"
            ),
            f"新增 {summary['added']} · 更新 {summary['updated']} · "
            f"未变 {summary['unchanged']} · 共 {summary['total']} 张",
        ]
        for item in imported:
            extracted = item.get("extracted") or {}
            name = (
                extracted.get("name_zh")
                or extracted.get("name_en")
                or item.get("card_id", card_id)
            )
            details = []
            for label, key in (
                ("阵营", "faction"),
                ("类型", "type"),
                ("稀有度", "rarity"),
                ("费用", "cost"),
                ("攻击", "attack"),
                ("防御", "defense"),
            ):
                value = extracted.get(key)
                if value not in (None, ""):
                    details.append(f"{label} {value}")
            suffix = " · " + " ".join(details) if details else ""
            lines.append(f"- {name}（{item.get('card_id', card_id)}）{suffix}")
        for error in summary.get("errors") or []:
            lines.append("- 失败：" + str(error))
        if summary.get("backup"):
            lines.append("备份：" + summary["backup"])
        if is_draft:
            lines.append(
                "尚未写入卡表。确认无误请回复“同意”或发送 kards confirm 同步正式 ID；"
                "如需改号发送 kards setid " + card_id + " <正式ID>；放弃发送 kards cancel。"
            )
        else:
            lines.append(
                "识别有误可用 kards fix <字段> <新值> 修正；临时 ID 可用 kards setid 改永久 ID"
            )
        yield event.plain_result("\n".join(lines))

    async def _manual_set_faction(self, event: AstrMessageEvent, kw, ally=False):
        value = (kw or "").strip()
        deck_key = self._deck_user_key(event)
        if ally and value in {"无", "none", "clear", "清除"}:
            deck = manual_deck.load_deck(deck_key)
            deck["ally"] = ""
            manual_deck.save_deck(deck, deck_key)
            yield event.plain_result("已清除盟国设置。")
            return
        english = value if value in deck_code.FACTION_CODE else ""
        if not english:
            for key, chinese in deck_code.FACTION_CN.items():
                if value == chinese:
                    english = key
                    break
        if not english:
            yield event.plain_result(
                "未知国家："
                + value
                + "\n可用："
                + "、".join(deck_code.FACTION_CN.values())
            )
            return

        deck = manual_deck.load_deck(deck_key)
        if ally:
            deck["ally"] = english
            if deck["main"] == english:
                deck["main"] = ""
        else:
            deck["main"] = english
            if deck["ally"] == english:
                deck["ally"] = ""
        manual_deck.save_deck(deck, deck_key)
        label = "盟国" if ally else "主国"
        chinese = deck_code.FACTION_CN.get(english, english)
        yield event.plain_result(f"已设置{label}：{chinese}")

    async def _diy_render(self, event: AstrMessageEvent, spec: dict, art="", caption=""):
        """Render and send a DIY card image, optionally with a text caption."""
        try:
            art_img = _diy_art_image(art)
            png = await asyncio.to_thread(diy_card.render_card_png, spec, art_img)
            cache = data_paths.IMAGE_CACHE_DIR
            cache.mkdir(parents=True, exist_ok=True)
            out = cache / f"diy_{secrets.token_hex(8)}.png"
            out.write_bytes(png)
            parts = []
            if caption:
                parts.append(Plain(caption))
            parts.append(Image.fromFileSystem(str(out)))
            yield event.chain_result(parts)
        except Exception as exc:
            self.logger.warning("DIY card render failed: %s", exc)
            text = "DIY 卡渲染失败，请检查字段是否正确"
            if caption:
                text = caption + "\n" + text
            yield event.plain_result(text)

    async def _diy_art_from_event(self, event: AstrMessageEvent) -> str:
        """Return the first attached image as a data URL, if any."""
        try:
            images = [item for item in event.get_messages() if isinstance(item, Image)]
        except Exception:
            images = []
        if not images:
            return ""
        try:
            path = await images[0].convert_to_file_path()
            raw = Path(path).read_bytes()
            suffix = Path(path).suffix.lower()
            mime = "image/png" if suffix == ".png" else "image/jpeg"
            return f"data:{mime};base64," + base64.b64encode(raw).decode("ascii")
        except Exception as exc:
            self.logger.warning("DIY attached art decode failed: %s", exc)
            return ""

    async def _diy_exit(self, event: AstrMessageEvent):
        """Leave DIY mode after a final defensive save of the bound card."""
        key = _diy_mode_key(event)
        state = _diy_mode.pop(key, None)
        if not state:
            yield event.plain_result("当前不在 DIY 模式")
            return
        entry = dict(state["spec"])
        entry["id"] = state["id"]
        if state.get("art"):
            entry["art"] = state["art"]
        _diy_save_card(entry)
        name = str(
            state["spec"].get("name")
            or state["spec"].get("name_zh")
            or "未命名"
        )
        art_note = "（含卡图）" if state.get("art") else ""
        yield event.plain_result(
            f"已退出 DIY 模式，卡片 {state['id']}「{name}」已保存{art_note}\n"
            f"继续编辑：kards diy show {state['id']} 或 kards diy last\n"
            "新建另一张：kards diy new"
        )

    async def _manual_diy(self, event: AstrMessageEvent, kw):
        """Chat entry point for the DIY card editor.

        One mode session edits exactly one saved card.  Every change is
        written to diy_cards.json immediately so nothing is lost on exit.
        """
        text = (kw or "").strip()
        parts = text.split(None, 1)
        sub = parts[0].lower() if parts else ""
        rest = parts[1].strip() if len(parts) > 1 else ""

        if sub in DIY_MODE_EXIT_ALIASES:
            async for result in self._diy_exit(event):
                yield result
            return

        designs = web_api._load_diy_cards()
        if (not sub and not rest) or sub in {"new", "新建", "create"}:
            card_id = _diy_next_id(designs)
            _diy_save_card({"id": card_id})
            _diy_enter_mode(event, card_id)
            tail = (
                f"继续编辑上次的卡：kards diy last\n" if designs else ""
            )
            yield event.plain_result(
                f"已进入 DIY 模式，正在编辑 {card_id}\n"
                "模式内每条消息只修改这张卡，并自动保存，例如：\n"
                "名=闪电部队 阵营=德国 类型=坦克 费=3 攻=4 防=2 描述=闪击 字号=27 行距=1.2 版本=海战\n"
                "直接附图可当卡图；也可用 JSON：{\"name\":\"测试卡\",\"cost\":2}\n"
                "kards diy help 查看用法 | kards diy list 查看已保存\n"
                + tail
                + "单独发「退出」「exit」「结束」或 kards diy exit 退出模式（卡片保留）"
            )
            return

        if sub in {"last", "最近", "继续", "resume", "上次"}:
            if not designs:
                yield event.plain_result("还没有保存的 DIY 卡，发送 kards diy 新建一张")
                return
            hit = designs[-1]
            card_id = str(hit.get("id") or "")
            spec = {k: v for k, v in hit.items() if k not in ("id", "art")}
            art = str(hit.get("art") or "")
            caption = f"继续编辑：{card_id}\n" + DIY_MODE_TIP
            async for result in self._diy_render(event, spec, art, caption=caption):
                yield result
            _diy_enter_mode(event, card_id, spec, art)
            return

        if sub in {"help", "帮助", "用法", "?"}:
            yield event.plain_result(DIY_HELP_TEXT)
            return

        if sub in {"list", "列表", "ls"}:
            if not designs:
                yield event.plain_result("还没有保存的 DIY 卡，发送 kards diy 查看用法")
                return
            lines = [f"已保存 {len(designs)} 张 DIY 卡："]
            for card in designs:
                name = card.get("name") or "未命名"
                faction = deck_code.FACTION_CN.get(card.get("faction"), card.get("faction", ""))
                kind = deck_code.TYPE_CN.get(card.get("card_type"), card.get("card_type", ""))
                lines.append(f"{card.get('id')} | {name} | {faction} {kind}")
            lines.append("继续编辑某张：kards diy show <ID>")
            yield event.plain_result("\n".join(lines))
            return

        if sub in {"show", "渲染", "查看"} and rest:
            target = rest.strip().strip('"').strip("'")
            hit = next(
                (c for c in designs if str(c.get("id", "")).lower() == target.lower()),
                None,
            )
            if hit is None:
                yield event.plain_result(f"没找到保存的 DIY 卡：{target}")
                return
            card_id = str(hit.get("id") or "")
            spec = {k: v for k, v in hit.items() if k not in ("id", "art")}
            art = str(hit.get("art") or "")
            caption = f"继续编辑：{card_id}\n" + DIY_MODE_TIP
            async for result in self._diy_render(event, spec, art, caption=caption):
                yield result
            _diy_enter_mode(event, card_id, spec, art)
            return

        if sub in {"load", "读取", "载入", "加载", "读卡", "from"} and rest:
            target = rest.strip().strip('"').strip("'")
            loaded = web_api.local_card_design(target)
            if not loaded.get("found"):
                yield event.plain_result(str(loaded.get("error") or "未找到卡牌"))
                return
            source_spec = dict(loaded["spec"])
            card_id = _diy_next_id(designs)
            spec = dict(source_spec)
            spec["id"] = card_id
            art = str(loaded.get("art") or "")
            entry = dict(spec)
            if art:
                entry["art"] = art
            _diy_save_card(entry)
            art_note = (
                f"已附带本地卡图：{loaded['card_id']}"
                if art else "本地卡图不存在，可发一张图片作为插画"
            )
            yield event.plain_result(
                "本地卡表 JSON：\n"
                + json.dumps(loaded["json"], ensure_ascii=False, indent=2)
            )
            caption = (
                f"已从本地卡表载入「{loaded['name']}」（{loaded['import_id']}）"
                f"→ {card_id}\n{art_note}\n" + DIY_MODE_TIP
            )
            async for result in self._diy_render(event, spec, art, caption=caption):
                yield result
            _diy_enter_mode(event, card_id, spec, art)
            return

        save = sub in {"save", "保存", "存"}
        payload = rest if save else text
        spec, error = _diy_parse_fields(payload)
        if error:
            yield event.plain_result(error + "\n" + DIY_HELP_TEXT)
            return
        if not spec:
            yield event.plain_result(DIY_HELP_TEXT)
            return
        card_id = str(spec.pop("id", "") or "").strip()
        art = str(spec.pop("art", "") or "")
        if not art:
            art = await self._diy_art_from_event(event)
        card_id = (card_id if save else "") or _diy_next_id(designs)
        entry = dict(spec)
        entry["id"] = card_id
        if art:
            entry["art"] = art
        _diy_save_card(entry)
        save_note = f"已保存 DIY 卡：{card_id}" if save else f"已新建并保存：{card_id}"
        caption = save_note + "\n" + DIY_MODE_TIP + f" 当前：{card_id}"
        async for result in self._diy_render(event, spec, art, caption=caption):
            yield result
        _diy_enter_mode(event, card_id, spec, art)

    async def _diy_update(self, event: AstrMessageEvent):
        """Import the current DIY card into the local card table.

        In DIY mode ``kards update`` is the same operation as ``kards import``
        with a JSON payload built from the active design.  When a card with the
        same name already exists, ``import_cards`` updates that row instead of
        creating a duplicate.  Outside DIY mode the caller uses the ordinary
        import entry point with its original argument.
        """
        key = _diy_mode_key(event)
        state = _diy_mode.get(key)
        if not state:
            async for result in self._manual_import(event, ""):
                yield result
            return

        spec = dict(state.get("spec") or {})
        card_id = str(state.get("id") or spec.get("id") or "").strip()
        name_zh = str(spec.get("name") or spec.get("name_zh") or "").strip()
        name_en = str(spec.get("name_en") or "").strip()
        if not card_id:
            yield event.plain_result("当前 DIY 卡没有 ID，无法收录。")
            return
        if not name_zh and not name_en:
            yield event.plain_result("当前 DIY 卡没有卡名，无法收录。")
            return

        def as_int(value):
            try:
                return int(value)
            except (TypeError, ValueError):
                return 0

        # Chinese ability labels in DIY designs use the renderer's display
        # names.  Store their canonical keys so searches/tags keep working.
        keyword_keys = {key: name for name, key in deck_code.KEYWORD_CN.items()}
        keyword_keys.update(
            {name: key for name, key in deck_code.KEYWORD_ALIASES.items()}
        )
        keywords: list[str] = []
        for raw_keyword in spec.get("keywords") or []:
            text = str(raw_keyword or "").strip()
            if not text:
                continue
            key = keyword_keys.get(text, text)
            labelled = re.fullmatch(r"(重甲|情报)\s*([123])", key)
            if labelled:
                base = "heavyArmor" if labelled.group(1) == "重甲" else "intel"
                key = f"{base}:{labelled.group(2)}"
            if key not in keywords:
                keywords.append(key)

        from . import card_template

        entry = {
            "importId": card_id,
            "cardId": card_id,
            "nameZh": name_zh,
            "nameEn": name_en,
            "faction": spec.get("faction") or "Neutral",
            "cardType": spec.get("card_type") or "infantry",
            "rarity": spec.get("rarity") or "Standard",
            "kredits": as_int(spec.get("cost")),
            "operationCost": as_int(spec.get("operation_cost")),
            "attack": as_int(spec.get("attack")),
            "defense": as_int(spec.get("defense")),
            "description": card_template._normalize_description(
                spec.get("description")
            ),
            "keywords": keywords,
        }
        if spec.get("tags"):
            entry["tags"] = list(spec["tags"])
        payload = json.dumps([entry], ensure_ascii=False)
        async for result in self._manual_import(event, payload):
            yield result

    async def _deck_reply(self, event: AstrMessageEvent, code):
        """Decode a deck code and yield a caption plus a rendered image."""
        code = (code or "").strip()
        if not code:
            yield event.plain_result(
                "请提供 KARDS 卡组导入码，例如：\n"
                "kards deck %%53|5ucCbn;5W6LctbjdicAbO;6Q7qcEd7ddd4;cy"
            )
            return
        try:
            deck = deck_code.decode_deck_code(code)
        except deck_code.DeckCodeError as exc:
            yield event.plain_result("卡组码解析失败：" + str(exc))
            return
        except Exception as exc:
            self.logger.warning("Deck code parse failed: %s", exc)
            yield event.plain_result("卡组码解析失败，请检查代码是否完整")
            return

        main_cn = deck_code.FACTION_CN.get(deck.main_faction, deck.main_faction)
        ally_cn = (
            deck_code.FACTION_CN.get(deck.ally_faction, deck.ally_faction)
            if deck.ally_faction
            else "无"
        )
        caption = (
            f"KARDS 卡组 · {main_cn}/{ally_cn} · "
            f"{deck.total} 张（含 HQ {deck.total + deck_code.HQ_COUNT} 张）"
        )
        if deck.warnings:
            caption += " · 有校验提示"

        use_image = self.config.get("deck_image", True) if self.config else True
        if not use_image or use_image in (False, 0, "false", "False", "0", ""):
            yield event.plain_result(deck_code.format_deck(deck))
            return

        try:
            session_id = str(event.get_session_id() or "")
            cards_path, info_path = await deck_image.render_deck_images(deck, session_id)
        except Exception as exc:
            self.logger.warning("Deck image render failed: %s", exc)
            yield event.plain_result(deck_code.format_deck(deck))
            return

        yield event.chain_result(
            _chain_with_pics(
                caption + " · 卡图 + 信息图\n" + deck.raw,
                [str(cards_path), str(info_path)],
            )
        )

    @filter.event_message_type(
        filter.EventMessageType.PRIVATE_MESSAGE | filter.EventMessageType.GROUP_MESSAGE
    )
    @filter.command("kardsdeck")
    async def kardsdeck(self, event: AstrMessageEvent, code: GreedyStr):
        async for result in self._deck_reply(event, code):
            yield result

    @filter.event_message_type(
        filter.EventMessageType.PRIVATE_MESSAGE | filter.EventMessageType.GROUP_MESSAGE
    )
    @filter.command("kd")
    async def kd_deck(self, event: AstrMessageEvent, code: GreedyStr):
        """独立卡组码解析指令：#kd 卡组码，效果同 kardsdeck。"""
        async for result in self._deck_reply(event, (code or "").strip()):
            yield result
        return

    @filter.event_message_type(
        filter.EventMessageType.PRIVATE_MESSAGE | filter.EventMessageType.GROUP_MESSAGE
    )
    async def import_pending_card_image(self, event: AstrMessageEvent, *args, **kwargs):
        """Import images sent after ``kards import <id>``.

        A command arms the current session for one minute.  Every image from
        the same sender in that session during the window is imported with the
        same card id.  Without a pending command, only a caption/file name
        containing a *known* card id is accepted; random images and generated
        file names are ignored.

        Args:
            event: Message event carrying the card image.
        """
        sender = str(event.get_sender_id())
        session_key = str(event.get_session_id() or "")
        # In DIY mode every image is card art, never a card-table import.
        if _diy_mode_key(event) in _diy_mode:
            return
        text = (event.get_message_str() or "").strip()
        images = [item for item in event.get_messages() if isinstance(item, Image)]
        if not images:
            return
        # Messages that still carry the command are handled by `kards` itself.
        if re.search(r"\bkards\b", text, re.IGNORECASE):
            return

        self.logger.debug(
            "Card image hook: sender=%s images=%d pending=%s text=%r",
            sender,
            len(images),
            list(_pending_import),
            text[:80],
        )

        card_id = ""
        matched_key = ""
        expires_at = 0.0
        raw_card_id = ""  # 原始卡牌 ID，用于后续确认
        for key in (session_key, sender):
            if not key:
                continue
            pending = _pending_import.get(key)
            if not pending:
                continue
            # 兼容旧格式：2 元组 (card_id, expires, sender)
            if len(pending) == 3:
                pending_id, pending_expiry, allowed_sender = pending
                raw_card_id = pending_id
            else:
                pending_id, pending_expiry, allowed_sender, raw_card_id = pending
            if allowed_sender and allowed_sender != sender:
                continue
            card_id, expires_at, matched_key = pending_id, pending_expiry, key
            break

        if not matched_key:
            # 没有 pending 时，只允许“说明文字/文件名 = 卡表里已有的卡牌 ID”。
            # QQ 随机文件名和机器人生成的拼图名都不在卡表里，会被安全忽略。
            candidates = []
            if re.fullmatch(r"[0-9A-Za-z_\-]{2,}", text):
                candidates.append(text)
            raw_name = str(getattr(images[0], "file", "") or "")
            name = re.sub(r"\.[^.]+$", "", Path(raw_name).name)
            if re.fullmatch(r"[0-9A-Za-z_\-]{2,}", name):
                candidates.append(name)
            known = _known_card_ids()
            for candidate in candidates:
                if candidate.lower() in known:
                    card_id = candidate
                    break
            if not card_id:
                self.logger.debug(
                    "Ignore image without known card id: sender=%s candidates=%s",
                    sender,
                    candidates,
                )
                return
        if matched_key and time.time() > expires_at:
            # `kards import` arms pending image recognition for one minute.
            # Once that window ends, do not inspect/send a reply for images sent
            # afterwards; just clear the stale pending state quietly.
            _pending_import.pop(matched_key, None)
            _save_pending_imports()
            return

        # Keep the pending state until its one-minute expiry so several images
        # sent in the same session can be imported with the same card id.
        self.logger.info(
            "Card image import started: sender=%s session=%s id=%s",
            sender,
            session_key,
            card_id,
        )
        for image in images:
            # 每张图片生成新的随机短码，使用原始卡牌 ID 进行识别
            temp_id = _new_temp_card_id()
            async for result in self._import_card_image(event, image, temp_id, raw_card_id):
                yield result

    @filter.event_message_type(
        filter.EventMessageType.PRIVATE_MESSAGE | filter.EventMessageType.GROUP_MESSAGE
    )
    async def art_search_message(self, event: AstrMessageEvent, *args, **kwargs):
        """发图并带「识图/认卡/猜卡/art」等词时，自动做卡图对抗检索。"""
        text = (event.get_message_str() or "").strip()
        if not text:
            return
        # 命令形式由 kards art / #art 自己处理
        if re.search(r"(^|\s)(kards|#?art)\b", text, re.IGNORECASE):
            return
        # kardsamiya 出题消息由 challenge_auto_answer 接手，避免双响应
        if CHALLENGE_TRIGGER_RE.search(text):
            return
        keywords = MANUAL_ART_SEARCH_ALIASES | {"art"}
        if not any(k in text.lower() for k in keywords):
            return
        images = [item for item in event.get_messages() if isinstance(item, Image)]
        if not images:
            return
        if _diy_mode_key(event) in _diy_mode:
            return
        async for result in self._manual_art_search(event, text):
            yield result

    @filter.event_message_type(
        filter.EventMessageType.PRIVATE_MESSAGE | filter.EventMessageType.GROUP_MESSAGE
    )
    async def challenge_auto_answer(self, event: AstrMessageEvent, *args, **kwargs):
        """kardsamiya 猜卡出题：图片 + 固定话术时自动检索，但不抢答。

        自动触发格式严格为：
          [图片]@name 来自CIA的特工朋友们搞到了一些加密情报，但是这玩意儿加密的有点…你自己看罢
          请回复本消息或@并回答卡牌名称
        只需有图且话术模板命中即自动接题（@name 在模板里是占位，不作为条件）。
        """
        images = [item for item in event.get_messages() if isinstance(item, Image)]
        if not images:
            return
        text = (event.get_message_str() or "").strip()
        # 严格模板匹配，别碰普通聊天
        if not CHALLENGE_TRIGGER_RE.search(text):
            return
        if _diy_mode_key(event) in _diy_mode:
            return
        async for result in self._run_challenge_answer(event, images):
            yield result

    @staticmethod
    def _is_at_me(event: AstrMessageEvent) -> bool:
        """判断本条消息里有没有 @ 到自己。"""
        try:
            from astrbot.api.message_components import At

            self_id = str(event.get_self_id() or "")
            for seg in event.get_messages():
                if isinstance(seg, At):
                    target = str(getattr(seg, "qq", "") or "")
                    if target == "all" or (self_id and target == self_id):
                        return True
        except Exception:
            pass
        return False

    async def _run_challenge_answer(self, event: AstrMessageEvent, images):
        """出题应答流程：自动识图但不抢答，给个含蓄的反应等人求助。

        直接报答案会成为公敌，所以只给模糊反馈：
        - 拿不准：装作被难住，混在人群里
        - 拿得准：暗示认得，等人求助再私发答案
        """
        searcher = self._get_art_searcher()
        if searcher is None:
            return
        local_path = ""
        try:
            local_path = await images[0].convert_to_file_path()
        except Exception as exc:
            logger.warning("出题卡图下载失败: %s", exc)
            return
        try:
            from PIL import Image as PILImage

            with PILImage.open(local_path) as pil_img:
                pil_img.load()
                query = pil_img.convert("RGB").copy()
        except Exception as exc:
            logger.warning("出题卡图解析失败: %s", exc)
            return

        try:
            result = await asyncio.to_thread(searcher.search, query)
        except Exception as exc:
            logger.warning("出题检索异常: %s", exc)
            return

        verdict = result.get("verdict")
        best_name, best_sim = result.get("best", ("", 0.0))
        # 记住本题，等人求助时再揭晓。
        # 按 session 存：出题者发图，求助的是群里别人，sender 不一样
        key = str(event.get_session_id() or "")
        _challenge_answers[key] = (best_name, best_sim, verdict, time.time())
        # 只保留最近 10 分钟
        now = time.time()
        for k, (_, _, _, ts) in list(_challenge_answers.items()):
            if now - ts > CHALLENGE_TTL:
                _challenge_answers.pop(k, None)

        if verdict == "hit" and best_name:
            # 装作若有所思，不揭晓
            yield event.plain_result(
                "这图有点眼熟，让我想想……先不剧透，猜到的朋友加油"
            )
        elif verdict == "candidate" and best_name:
            yield event.plain_result(
                "有点印象但不敢确定，容我再看看"
            )
        else:
            yield event.plain_result(
                "这张真把我难住了，认不出。人类朋友们还得多多指教"
            )

    @filter.event_message_type(
        filter.EventMessageType.PRIVATE_MESSAGE | filter.EventMessageType.GROUP_MESSAGE
    )
    async def challenge_reveal(self, event: AstrMessageEvent, *args, **kwargs):
        """被 @ 我才揭晓答案。

        自动出题时不抢答，等人真的把答案要来。条件严格到三重：
        1 必须 @ 到我（别人 @ 别的 bot 不管）
        2 本条消息不带图（带图的是出题消息本身，走 challenge_auto_answer）
        3 最近 10 分钟内这个 session 出过题，且答案还没给过
        """
        images = [item for item in event.get_messages() if isinstance(item, Image)]
        if images:
            return
        if not self._is_at_me(event):
            return
        item = _challenge_answers.get(str(event.get_session_id() or ""))
        if not item:
            return
        best_name, best_sim, verdict, ts = item
        if not best_name or time.time() - ts > CHALLENGE_TTL:
            return
        import_id = _art_name_to_id(best_name)
        info = deck_code.CARDS.get(import_id) if import_id else None
        title = info[1] if info and len(info) > 1 else import_id or "未知"
        _challenge_answers.pop(str(event.get_session_id() or ""), None)
        yield event.plain_result(
            f"既然都开口了：{title}\n"
            f"相似度 {best_sim * 100:.1f}%，{verdict}。下次自己来哦"
        )

    @filter.event_message_type(
        filter.EventMessageType.PRIVATE_MESSAGE | filter.EventMessageType.GROUP_MESSAGE
    )
    async def diy_mode_message(self, event: AstrMessageEvent, *args, **kwargs):
        """Apply every message to the single card bound to this DIY session."""
        key = _diy_mode_key(event)
        state = _diy_mode.get(key)
        if not state:
            return
        raw = str(getattr(getattr(event, "message_obj", None), "message_str", "") or "")
        text = (raw or str(event.get_message_str() or "")).strip()
        # Wake prefixes may or may not be stripped upstream; accept both forms.
        while True:
            stripped = False
            for prefix in ("#", "／", "/", "?"):
                if text.startswith(prefix):
                    text = text[len(prefix) :].strip()
                    stripped = True
            if not stripped:
                break
        # Commands are handled by the `kards` handler, not as card fields.
        if _DIY_COMMAND_RE.match(text):
            return
        # Standalone exit words leave the mode without a `kards diy` prefix.
        if text.replace(" ", "").replace("\u3000", "").lower() in DIY_MODE_EXIT_ALIASES:
            async for result in self._diy_exit(event):
                yield result
            return
        attached_art = await self._diy_art_from_event(event)
        if not text and not attached_art:
            return
        if text:
            delta, error = _diy_parse_fields(text)
            if error:
                yield event.plain_result(error + "\n" + DIY_HELP_TEXT)
                return
            if not delta and not attached_art:
                yield event.plain_result(DIY_HELP_TEXT)
                return
        else:
            delta = {}
        # The card id is fixed for the whole session; later messages only edit it.
        delta.pop("id", None)
        field_art = str(delta.pop("art", "") or "")
        if attached_art:
            state["art"] = attached_art
        elif field_art:
            state["art"] = field_art
        state["spec"].update(delta)
        entry = dict(state["spec"])
        entry["id"] = state["id"]
        if state["art"]:
            entry["art"] = state["art"]
        _diy_save_card(entry)
        caption = f"已保存并更新：{state['id']}"
        async for result in self._diy_render(
            event, dict(state["spec"]), state["art"], caption=caption
        ):
            yield result

    @filter.event_message_type(
        filter.EventMessageType.PRIVATE_MESSAGE | filter.EventMessageType.GROUP_MESSAGE
    )
    @filter.command("kards")
    async def kards(self, event: AstrMessageEvent, args: GreedyStr):
        parts = (args or "").strip().split(None, 1)
        sub = parts[0].lower() if parts else ""
        kw = parts[1].strip() if len(parts) > 1 else ""

        # Manual deck edits are local and cheap, so they bypass the API cooldown.
        cheap_manual = (
            MANUAL_SEARCH_ALIASES
            | MANUAL_ALIAS_ALIASES
            | MANUAL_IMPORT_ALIASES
            | MANUAL_UPDATE_ALIASES
            | MANUAL_CONFIRM_ALIASES
            | MANUAL_CANCEL_ALIASES
            | MANUAL_REVIEW_ALIASES
            | MANUAL_APPROVE_ALIASES
            | MANUAL_REJECT_ALIASES
            | MANUAL_SETID_ALIASES
            | MANUAL_FIX_ALIASES
            | MANUAL_DECK_ADD_ALIASES
            | MANUAL_DECK_REMOVE_ALIASES
            | MANUAL_DECK_LIST_ALIASES
            | MANUAL_DECK_CLEAR_ALIASES
            | MANUAL_DECK_SHOW_ALIASES
            | MANUAL_DECK_MAIN_ALIASES
            | MANUAL_DECK_ALLY_ALIASES
            | MANUAL_DIY_ALIASES
            | MANUAL_BUG_ALIASES
        )
        if sub not in cheap_manual:
            uid = event.get_sender_id()
            now = time.time()
            if now - _last.get(uid, 0) < COOLDOWN:
                yield event.plain_result("冷却中，稍候再试")
                return
            _last[uid] = now

        if sub in MANUAL_SEARCH_ALIASES:
            async for result in self._manual_search(event, kw):
                yield result
            return

        if sub in MANUAL_ALIAS_ALIASES:
            async for result in self._manual_alias(event, kw):
                yield result
            return

        if sub in MANUAL_IMPORT_ALIASES:
            async for result in self._manual_import(event, kw):
                yield result
            return

        if sub in MANUAL_UPDATE_ALIASES:
            if _diy_mode_key(event) in _diy_mode:
                async for result in self._diy_update(event):
                    yield result
            else:
                async for result in self._manual_import(event, kw):
                    yield result
            return

        if sub in MANUAL_CONFIRM_ALIASES:
            async for result in self._confirm_draft(event):
                yield result
            return

        if sub in MANUAL_CANCEL_ALIASES:
            async for result in self._cancel_draft(event):
                yield result
            return

        if sub in MANUAL_REVIEW_ALIASES:
            async for result in self._manual_review_list(event):
                yield result
            return

        if sub in MANUAL_APPROVE_ALIASES:
            async for result in self._manual_review_approve(event, kw):
                yield result
            return

        if sub in MANUAL_REJECT_ALIASES:
            async for result in self._manual_review_reject(event, kw):
                yield result
            return

        if sub in MANUAL_SETID_ALIASES:
            async for result in self._manual_set_id(event, kw):
                yield result
            return

        if sub in MANUAL_FIX_ALIASES:
            async for result in self._manual_fix(event, kw):
                yield result
            return

        if sub in MANUAL_DECK_ADD_ALIASES:
            async for result in self._manual_add(event, kw):
                yield result
            return

        if sub in MANUAL_DECK_REMOVE_ALIASES:
            async for result in self._manual_remove(event, kw):
                yield result
            return

        if sub in MANUAL_DECK_LIST_ALIASES:
            async for result in self._manual_list(event):
                yield result
            return

        if sub in MANUAL_DECK_CLEAR_ALIASES:
            async for result in self._manual_clear(event):
                yield result
            return

        if sub in MANUAL_DECK_SHOW_ALIASES:
            async for result in self._manual_show(event, kw):
                yield result
            return

        if sub in MANUAL_DECK_MAIN_ALIASES:
            async for result in self._manual_set_faction(event, kw, ally=False):
                yield result
            return

        if sub in MANUAL_DECK_ALLY_ALIASES:
            async for result in self._manual_set_faction(event, kw, ally=True):
                yield result
            return

        if sub in MANUAL_DIY_ALIASES:
            async for result in self._manual_diy(event, kw):
                yield result
            return

        if sub in MANUAL_BUG_ALIASES:
            # 反馈命令需要至少一个描述内容
            if not kw:
                yield event.plain_result("用法：kards bug <反馈内容>\nkards bug undo 撤销自己刚提交的反馈（30 分钟内）\n管理员：kards bug list / kards bug close <编号> / kards bug del <编号>")
                return

        if sub in MANUAL_ART_SEARCH_ALIASES:
            async for result in self._manual_art_search(event, kw):
                yield result
            return

        if sub in KB_ALIASES:
            async for result in self._kb_add(event, kw):
                yield result
            return

        if sub in KB_ALIASES:
            async for result in self._kb_add(event, kw):
                yield result
            return
            kw_parts = kw.split(None, 1)
            kw_sub = kw_parts[0].lower() if kw_parts else ""
            kw_rest = kw_parts[1].strip() if len(kw_parts) > 1 else ""
            # 撤销自己最近提交的反馈
            if kw_sub in {"undo", "撤销", "撤回"}:
                async for result in self._bug_undo(event):
                    yield result
                return
            # 管理员命令
            if kw_sub in {"list", "列表"} and not kw_rest:
                async for result in self._bug_list(event, ""):
                    yield result
                return
            if kw_sub in {"list", "列表"} and kw_rest:
                async for result in self._bug_list(event, kw_rest):
                    yield result
                return
            if kw_sub in {"close", "关闭"}:
                if not kw_rest:
                    yield event.plain_result("用法：kards bug close <编号>")
                    return
                async for result in self._bug_close(event, kw_rest):
                    yield result
                return
            if kw_sub in {"del", "delete", "删除"}:
                if not kw_rest:
                    yield event.plain_result("用法：kards bug del <编号>")
                    return
                async for result in self._bug_delete(event, kw_rest):
                    yield result
                return
            if re.fullmatch(r"FB-\d+", kw.strip(), re.IGNORECASE):
                async for result in self._bug_detail(event, kw):
                    yield result
                return
            # 普通用户提交反馈
            async for result in self._bug_report(event, kw):
                yield result
            return

        if sub in DECK_ALIASES:
            async for result in self._deck_reply(event, kw):
                yield result
            return

        if sub in NEWS_REFRESH_ALIASES:
            self.dyn.clear_cache()
            sub = "news"

        if sub in NEWS_LIST_ALIASES:
            sub, kw = "news", "list"

        if sub in NEWS_ALIASES:
            arg = (kw or "").strip()
            if arg.lower() in {"list", "ls", "列表"}:
                try:
                    items = await self.dyn.fetch(NEWS_LIST_LIMIT)
                except Exception as exc:
                    self.logger.warning("Failed to fetch Bilibili dynamics: %s", exc)
                    items = []
                if not items:
                    yield event.plain_result("官方动态拉取失败，请稍后再试")
                    return
                if arg.lower() in {"json", "json文件", "json 文件"}:
                    import json as _json
                    out = r'C:\Users\Administrator\Documents\默认项目\kards_news_list.json'
                    with open(out, 'w', encoding='utf-8') as fh:
                        _json.dump(items, fh, ensure_ascii=False, indent=2)
                    yield event.file_result(out, 'kards_news_list.json')
                    return
                lines = [f"KARDS 官方动态（最新 {len(items)} 条）："]
                for i, item in enumerate(items, 1):
                    title = re.sub(r"\s+", " ", (item.get("title") or "")).strip()
                    if not title:
                        body = (item.get("body") or "").strip().split("\n", 1)[0]
                        body = re.sub(r"\s+", " ", body).strip()
                        title = body[:28] + ("…" if len(body) > 28 else "")
                    when = item.get("pub_time") or ""
                    label = item.get("type_label") or "动态"
                    suffix = f" · {label}" + (f" · {when}" if when else "")
                    lines.append(f"{i}. {title or '（无文字动态）'}{suffix}")
                lines.append("发送 kards news <序号> 查看对应动态")
                yield event.plain_result("\n".join(lines))
                return

            requested = 0
            if arg:
                if not arg.isdigit() or not 1 <= int(arg) <= NEWS_LIST_LIMIT:
                    yield event.plain_result(
                        f"序号范围是 1-{NEWS_LIST_LIMIT}，例如 kards news 3\n"
                        "想看全部标题请发送 kards news list"
                    )
                    return
                requested = int(arg)

            limit = requested or _int_option(
                self.config, "max_items", DEFAULT_MAX_ITEMS
            )
            try:
                items = await self.dyn.fetch(limit)
            except Exception as exc:
                self.logger.warning("Failed to fetch Bilibili dynamics: %s", exc)
                items = []
            if not items:
                yield event.plain_result("官方动态拉取失败，请稍后再试")
                return
            start_index = 1
            if requested:
                if requested > len(items):
                    yield event.plain_result(
                        f"只拉到 {len(items)} 条动态，没有倒数第 {requested} 条"
                    )
                    return
                # The n-th newest item is the last one in an n-item fetch.
                items = items[requested - 1 : requested]
                start_index = requested

            # 一条动态只发一条消息：正文保持完整，真实配图拼成长图一起发。
            # 不再按 200 字拆成十几条、也不再用纯白占位图凑数，避免刷屏。
            with_pics = self._send_pics()
            sent = 0
            for offset, item in enumerate(items):
                index = start_index + offset
                head, body = _dynamic_text(index, item)
                paths = []
                if with_pics:
                    try:
                        paths = await self.images.cache_item(item)
                    except Exception as exc:
                        self.logger.warning("配图缓存失败: %s", exc)
                        paths = []
                paths = [q for q in paths if q]
                sheets = []
                if paths:
                    try:
                        sheets = self.images.merge_pics(paths)
                    except Exception as exc:
                        self.logger.warning("配图合并失败: %s", exc)
                        sheets = paths
                yield event.chain_result(_chain_with_pics(head + "\n" + body, sheets))
                sent += 1

            if not sent:
                yield event.plain_result("KARDS官方暂无新动态")
                return
            return

        if sub != "now" or not kw:
            yield event.plain_result(HELP_TEXT)
            return

        try:
            s = await self.sess_get()
            res = await bf.search(s, kw)
        except Exception:
            yield event.plain_result("请求失败，稍后再试")
            return

        if not res:
            yield event.plain_result("无结果: " + kw)
            return

        lines = ["kards now " + kw]
        for i, r in enumerate(res[:3], 1):
            lines.append(f"{i} {plain(r.get('title') or '-')}")
            lines.append(f"   {r.get('author') or '-'}  播放 {fmt_num(r.get('play'))}")
        yield event.plain_result("\n".join(lines))

    async def _confirm_draft(self, event: AstrMessageEvent):
        """Commit a recognized draft into the official local card table."""
        sender = str(event.get_sender_id())
        detail = "待确认草稿 " + str((_temp_drafts.get(sender) or {}).get("temp_id", ""))
        allowed, review_id = _require_admin(event, "confirm", detail)
        if not allowed:
            yield event.plain_result(_admin_review_notice(review_id, "confirm", detail))
            return
        draft = _temp_drafts.pop(sender, None)
        if not draft or not draft.get("cards"):
            _save_temp_drafts()
            yield event.plain_result("没有待确认的卡牌草稿。")
            return
        try:
            summary = manual_deck.import_cards(draft["cards"])
        except ValueError as exc:
            _temp_drafts[sender] = draft
            _save_temp_drafts()
            yield event.plain_result("同步卡表失败：" + str(exc))
            return
        except Exception as exc:
            _temp_drafts[sender] = draft
            _save_temp_drafts()
            self.logger.warning("Confirm card draft failed: %s", exc)
            yield event.plain_result("同步卡表失败，请查看 AstrBot 日志")
            return
        _save_temp_drafts()
        if summary.get("cards"):
            _last_import[sender] = summary["cards"][0]["id"]
        lines = [
            f"已同意并同步正式 ID：{draft.get('temp_id', '')}",
            f"新增 {summary['added']} · 更新 {summary['updated']} · "
            f"未变 {summary['unchanged']} · 共 {summary['total']} 张",
        ]
        for item in summary["cards"][:12]:
            lines.append(f"- {item['name']}（{item['id']}）")
        if summary.get("backup"):
            lines.append("备份：" + summary["backup"])
        # 发送文字确认消息
        yield event.plain_result("\n".join(lines))
        
        # 发送卡图
        if self._send_pics() and summary.get("cards"):
            try:
                # 构造卡片列表用于渲染
                cards_for_render = []
                for item in summary["cards"]:
                    card_id = item.get("id")
                    info = deck_code.CARDS.get(card_id)
                    if info:
                        cards_for_render.append({
                            "card_id": card_id,
                            "name": item.get("name", info[1]),
                            "faction": info[3],
                        })
                
                if cards_for_render:
                    # 使用 render_search_grid 渲染所有卡片的网格图
                    path = await asyncio.to_thread(
                        deck_image.render_search_grid,
                        cards_for_render,
                        "确认导入",
                        min(len(cards_for_render), 6),
                        1,
                        len(cards_for_render),
                    )
                    yield event.chain_result([Image.fromFileSystem(str(path))])
            except Exception as exc:
                self.logger.warning("Confirm draft image render failed: %s", exc)

    async def _bug_report(self, event: AstrMessageEvent, desc: str):
        """提交一个 BUG 或反馈。返回 FB-xxxx 编号。"""
        report_id = _next_bug_id()
        entry = {
            "id": report_id,
            "sender": str(event.get_sender_id()),
            "session_id": str(event.get_session_id() or ""),
            "desc": desc.strip(),
            "created_at": time.time(),
            "status": "open",
        }
        _bug_reports[report_id] = entry
        _save_bug_reports()
        yield event.plain_result(
            f"已提交反馈，编号：{report_id}\n"
            f"内容：{entry['desc'][:200]}{'...' if len(entry['desc'])>200 else ''}\n"
            f"撤销：kards bug undo（{BUG_UNDO_WINDOW // 60} 分钟内）"
        )


    async def _kb_add(self, event: AstrMessageEvent, kw: str):
        """添加知识库文档（需要审核或管理员权限）。"""
        text = (kw or "").strip()
        if not text:
            yield event.plain_result("用法：kards kbadd <知识库名称> <文档URL或路径>")
            return
        
        parts = text.split(None, 1)
        if len(parts) < 2:
            yield event.plain_result("用法：kards kbadd <知识库名称> <文档URL或路径>")
            return
        
        kb_name, doc_url = parts[0].strip(), parts[1].strip()
        detail = f"{kb_name} {doc_url}"
        
        # 检查管理员权限
        allowed, review_id = _require_admin(event, "kb_add", detail)
        if not allowed:
            yield event.plain_result(
                f"已向管理员提交知识库添加申请：{review_id}\n"
                f"内容：{detail}"
            )
            return
        
        # 管理员直接执行
        yield event.plain_result(f"正在添加知识库 {kb_name} 的文档...")
        
        # 获取知识库助手
        kb_helper = await self.kb_mgr.get_kb_by_name(kb_name)
        if not kb_helper:
            yield event.plain_result(f"未找到知识库：{kb_name}")
            return
        
        try:
            # 从 URL 上传
            doc = await kb_helper.upload_from_url(
                url=doc_url,
                chunk_size=512,
                chunk_overlap=50,
            )
            yield event.plain_result(f"已添加知识库 {kb_name} 的文档：{doc.doc_name}")
        except Exception as e:
            self.logger.error(f"知识库添加失败：{e}")
            yield event.plain_result(f"添加失败：{e}")



    async def _bug_undo(self, event: AstrMessageEvent):
        """撤销自己最近提交且未关闭的反馈（限时）。"""
        sender = str(event.get_sender_id())
        deadline = time.time() - BUG_UNDO_WINDOW
        mine = sorted(
            (
                (rid, r)
                for rid, r in _bug_reports.items()
                if r.get("sender") == sender and r.get("status") == "open"
            ),
            key=lambda x: x[1].get("created_at", 0),
            reverse=True,
        )
        if not mine:
            yield event.plain_result("没有可撤销的反馈")
            return
        rid, entry = mine[0]
        if entry.get("created_at", 0) < deadline:
            yield event.plain_result(
                f"最近一条 {rid} 已超过 {BUG_UNDO_WINDOW // 60} 分钟，不能撤销了\n"
                "可以联系管理员用 kards bug del 删除"
            )
            return
        del _bug_reports[rid]
        _save_bug_reports()
        yield event.plain_result(f"已撤销反馈：{rid}")

    async def _bug_list(self, event: AstrMessageEvent, kw: str = ""):
        """列出反馈列表（管理员）。"""
        allowed = _is_admin(event)
        if not allowed:
            yield event.plain_result("需要管理员权限")
            return
        if not _bug_reports:
            yield event.plain_result("暂无反馈记录")
            return
        status = kw.strip().lower() if kw else ""
        filtered = [v for v in _bug_reports.values() if status == "" or v.get("status") == status]
        lines = [f"共 {len(filtered)} 条反馈"]
        for r in sorted(filtered, key=lambda x: x.get("created_at", 0), reverse=True):
            rid = r.get("id", "")
            title = r.get("desc", "")[:30] + ("…" if len(r.get("desc",""))>30 else "")
            when = _fmt_bug_time(r.get("created_at", 0))
            status_label = r.get("status", "open")
            lines.append(f"{rid} · {status_label} · {when} · {title}")
        yield event.plain_result("\n".join(lines))

    async def _bug_detail(self, event: AstrMessageEvent, rid: str):
        """显示反馈详情（管理员）。"""
        allowed = _is_admin(event)
        if not allowed:
            yield event.plain_result("需要管理员权限")
            return
        rid = rid.strip().upper()
        entry = _bug_reports.get(rid)
        if not entry:
            for key, val in _bug_reports.items():
                if key.upper() == rid:
                    rid = key
                    entry = val
                    break
        if not entry:
            yield event.plain_result(f"未找到反馈：{rid}")
            return
        when = _fmt_bug_time(entry.get("created_at", 0))
        lines = [
            f"反馈编号：{rid}",
            f"状态：{entry.get('status', 'open')}",
            f"提交时间：{when}",
            f"发送者：{entry.get('sender', '')}",
            f"会话：{entry.get('session_id', '')}",
            "",
            "内容：",
            entry.get("desc", ""),
        ]
        yield event.plain_result("\n".join(lines))

    async def _bug_close(self, event: AstrMessageEvent, rid: str):
        """关闭反馈（管理员）。"""
        allowed = _is_admin(event)
        if not allowed:
            yield event.plain_result("需要管理员权限")
            return
        rid = rid.strip().upper()
        entry = _bug_reports.get(rid)
        if not entry:
            for key, val in _bug_reports.items():
                if key.upper() == rid:
                    rid = key
                    entry = val
                    break
        if not entry:
            yield event.plain_result(f"未找到反馈：{rid}")
            return
        entry["status"] = "closed"
        entry["closed_at"] = time.time()
        _save_bug_reports()
        yield event.plain_result(f"已关闭反馈：{rid}")

    async def _bug_delete(self, event: AstrMessageEvent, rid: str):
        """删除反馈（管理员）。"""
        allowed = _is_admin(event)
        if not allowed:
            yield event.plain_result("需要管理员权限")
            return
        rid = rid.strip().upper()
        entry = _bug_reports.get(rid)
        if not entry:
            for key, val in _bug_reports.items():
                if key.upper() == rid:
                    rid = key
                    entry = val
                    break
        if not entry:
            yield event.plain_result(f"未找到反馈：{rid}")
            return
        del _bug_reports[rid]
        _save_bug_reports()
        yield event.plain_result(f"已删除反馈：{rid}")

    async def _cancel_draft(self, event: AstrMessageEvent):
        """Discard the waiting card draft for this sender."""
        sender = str(event.get_sender_id())
        detail = "待放弃草稿 " + str((_temp_drafts.get(sender) or {}).get("temp_id", ""))
        allowed, review_id = _require_admin(event, "cancel", detail)
        if not allowed:
            yield event.plain_result(_admin_review_notice(review_id, "cancel", detail))
            return
        draft = _temp_drafts.pop(sender, None)
        _save_temp_drafts()
        if not draft:
            yield event.plain_result("没有待确认的卡牌草稿。")
            return
        yield event.plain_result(
            f"已放弃临时短码 {draft.get('temp_id', '')} 的卡牌草稿，卡表未改动。"
        )

    async def _manual_review_list(self, event: AstrMessageEvent):
        """List requests waiting for administrator approval."""
        if not _is_admin(event):
            yield event.plain_result("审核列表仅管理员可用")
            return
        pending = [
            item
            for item in _admin_reviews.values()
            if item.get("status") == "pending"
        ]
        if not pending:
            yield event.plain_result("暂无待审核请求")
            return
        pending.sort(key=lambda item: item.get("created_at", 0))
        lines = [f"待审核 {len(pending)} 条："]
        for item in pending:
            label = ADMIN_REVIEW_LABELS.get(item.get("kind"), item.get("kind"))
            note = (item.get("payload") or {}).get("note") or ""
            suffix = f"（{note}）" if note else ""
            lines.append(
                f"- {item['id']} [{label}] 提交者 {item.get('sender', '')}："
                f"{item.get('detail', '')}{suffix}"
            )
        lines.append("批准：kards approve <编号>；驳回：kards reject <编号>")
        yield event.plain_result("\n".join(lines))

    async def _manual_review_approve(self, event: AstrMessageEvent, kw):
        """Replay an approved request with the original sender's identity."""
        if not _is_admin(event):
            yield event.plain_result("审核操作仅管理员可用")
            return
        review_id, entry = _find_admin_review(kw)
        if not entry:
            yield event.plain_result("审核编号不存在：" + review_id)
            return
        if entry.get("status") != "pending":
            yield event.plain_result(
                f"审核 {review_id} 已处理（{entry.get('status')}）"
            )
            return
        shim = _ReviewEvent(event, entry.get("sender", ""), entry.get("session_id", ""))
        try:
            payload = entry.get("payload") or {}
            preapproved = payload.get("preapproved_cards")
            if preapproved is not None:
                summary = manual_deck.import_cards(preapproved)
                shim.outputs.append(
                    "卡牌导入完成（审核批准）："
                    f"新增 {summary['added']} · 更新 {summary['updated']} · "
                    f"未变 {summary['unchanged']}"
                )
            else:
                kind = entry.get("kind")
                if kind == "confirm":
                    async for _ in self._confirm_draft(shim):
                        pass
                elif kind == "cancel":
                    async for _ in self._cancel_draft(shim):
                        pass
                elif kind == "setid":
                    async for _ in self._manual_set_id(shim, entry.get("detail", "")):
                        pass
                elif kind == "fix":
                    async for _ in self._manual_fix(shim, entry.get("detail", "")):
                        pass
                elif kind == "import":
                    async for _ in self._manual_import(shim, entry.get("detail", "")):
                        pass

                elif kind == "kb_add":
                    # 处理知识库添加
                    detail = entry.get("detail", "")
                    yield event.plain_result(f"正在处理知识库添加：{detail}")
                    try:
                        kb_name, doc_url = detail.split(None, 1)
                        kb_helper = await self.kb_mgr.get_kb_by_name(kb_name)
                        if kb_helper:
                            doc = await kb_helper.upload_from_url(
                                url=doc_url,
                                chunk_size=512,
                                chunk_overlap=50,
                            )
                            shim.outputs.append(f"知识库添加成功：{doc.doc_name}")
                        else:
                            shim.outputs.append(f"未找到知识库：{kb_name}")
                    except Exception as e:
                        shim.outputs.append(f"添加失败：{e}")
                elif kind == "kb_add":
                    # 处理知识库添加
                    detail = entry.get("detail", "")
                    yield event.plain_result(f"正在处理知识库添加：{detail}")
                    try:
                        kb_name, doc_url = detail.split(None, 1)
                        kb_helper = await self.kb_mgr.get_kb_by_name(kb_name)
                        if kb_helper:
                            doc = await kb_helper.upload_from_url(
                                url=doc_url,
                                chunk_size=512,
                                chunk_overlap=50,
                            )
                            shim.outputs.append(f"知识库添加成功：{doc.doc_name}")
                        else:
                            shim.outputs.append(f"未找到知识库：{kb_name}")
                    except Exception as e:
                        shim.outputs.append(f"添加失败：{e}")
                else:
                    yield event.plain_result("未知审核类型：" + str(kind))
                    return
        except Exception as exc:
            self.logger.warning("Approve admin review failed: %s", exc)
            yield event.plain_result("批准失败：" + str(exc))
            return
        entry["status"] = "approved"
        entry["approved_by"] = str(event.get_sender_id())
        entry["resolved_at"] = time.time()
        _save_admin_reviews()
        lines = [f"已批准审核 {review_id}"]
        lines.extend(shim.outputs or ["（无回执）"])
        yield event.plain_result("\n".join(lines))

    async def _manual_review_reject(self, event: AstrMessageEvent, kw):
        """Reject a queued request without touching the card table."""
        if not _is_admin(event):
            yield event.plain_result("审核操作仅管理员可用")
            return
        review_id, entry = _find_admin_review(kw)
        if not entry:
            yield event.plain_result("审核编号不存在：" + review_id)
            return
        if entry.get("status") != "pending":
            yield event.plain_result(
                f"审核 {review_id} 已处理（{entry.get('status')}）"
            )
            return
        entry["status"] = "rejected"
        entry["rejected_by"] = str(event.get_sender_id())
        entry["resolved_at"] = time.time()
        _save_admin_reviews()
        yield event.plain_result(
            f"已驳回审核 {review_id}，卡表与草稿均未改动"
        )

    @filter.event_message_type(
        filter.EventMessageType.PRIVATE_MESSAGE | filter.EventMessageType.GROUP_MESSAGE
    )
    async def confirm_draft_message(self, event: AstrMessageEvent, *args, **kwargs):
        """Accept a plain “同意” after a draft import, or “取消” to discard it."""
        sender = str(event.get_sender_id())
        if sender not in _temp_drafts:
            return
        raw = str(getattr(event.message_obj, "message_str", "") or "").strip()
        for prefix in ("#", "／", "/"):
            if raw.startswith(prefix):
                raw = raw[len(prefix) :].strip()
        if raw in {"同意", "确认", "确认导入", "好的"}:
            async for result in self._confirm_draft(event):
                yield result
        elif raw in {"取消", "撤销", "不要"}:
            async for result in self._cancel_draft(event):
                yield result

    # ---------- LLM tools ----------
    # Every chat command is also exposed as a function-calling tool so the LLM
    # can run the exact same logic without asking the user to type `#kards ...`.

    async def _tool_kards(self, event: AstrMessageEvent, sub: str, kw: str = ""):
        """Internal helper: dispatch a tool call through the normal command path."""
        args = " ".join(part for part in (sub, str(kw or "").strip()) if part)
        async for result in self.kards(event, GreedyStr(args)):
            yield result

    @llm_tool(name="kards_help")
    async def tool_help(self, event: AstrMessageEvent):
        """查看 KARDS 助手支持的全部命令和用法。"""
        return HELP_TEXT

    @llm_tool(name="kards_deck_parse")
    async def tool_deck_parse(self, event: AstrMessageEvent, code: str):
        """解析 KARDS 卡组码，生成卡表、卡图和信息图。

        Args:
            code(string): 卡组码，通常以 %% 开头。
        """
        results = []
        async for result in self._tool_kards(event, "deck", code):
            results.append(result)
        return self._collect_tool_text(results) or "完成"

    @llm_tool(name="kards_news")
    async def tool_news(self, event: AstrMessageEvent, index: str):
        """查看 KARDS 官方 B 站动态；index 为空表示最新若干条。

        Args:
            index(string): 倒数第几条动态（1-20），留空查看最新动态，填 list 查看标题列表。
        """
        texts = []
        async for result in self._tool_kards(event, "news", index):
            chain = getattr(result, "chain", None) or []
            parts = []
            for comp in chain:
                text = getattr(comp, "text", None)
                if text:
                    parts.append(str(text))
                elif getattr(comp, "type", "") == "image" or hasattr(comp, "file"):
                    parts.append("（图片）")
            texts.append("\n".join(parts))
        return "\n".join(t for t in texts if t) or "已直接发送给用户"

    @llm_tool(name="kards_news_refresh")
    async def tool_news_refresh(self, event: AstrMessageEvent):
        """跳过缓存，重新拉取 KARDS 官方 B 站动态。"""
        results = []
        async for result in self._tool_kards(event, "刷新动态"):
            results.append(result)
        return self._collect_tool_text(results) or "完成"

    @llm_tool(name="kards_video_search")
    async def tool_video_search(self, event: AstrMessageEvent, keyword: str):
        """搜索 B 站上的 KARDS 相关视频。

        Args:
            keyword(string): 视频搜索关键词。
        """
        results = []
        async for result in self._tool_kards(event, "now", keyword):
            results.append(result)
        return self._collect_tool_text(results) or "完成"

    @llm_tool(name="kards_card_search")
    async def tool_card_search(self, event: AstrMessageEvent, query: str):
        """搜索本地 KARDS 卡表，支持名称、别名、描述、标签和属性筛选。

        Args:
            query(string): 搜索词，如“德国 坦克 6K2/5/4 闪击”。
        """
        results = []
        async for result in self._manual_search(event, query):
            results.append(result)
        return self._collect_tool_text(results) or "完成"

    @llm_tool(name="kards_art_search")
    async def tool_art_search(
        self, event: AstrMessageEvent, image_path: str = "", hint: str = ""
    ):
        """识别一张卡图，找出是哪张 KARDS 卡。

        纯本地相似度检索，抗反色、裁剪、马赛克、模糊及其组合。
        用户发来卡牌插画、变形图或马赛克图想认卡时调用。
        无法确定时会如实说明，不会硬猜。

        Args:
            image_path(string): 卡图在本地的绝对路径。请先把用户发的图片保存到工作区，再传这个路径；留空则用该用户最近发送的图片。
            hint(string): 可选提示，如卡牌名的一部分、国家等；留空即可。
        """
        path = (image_path or "").strip().strip('"').strip("'")
        if path:
            if not Path(path).exists():
                # 模型可能给了相对路径，尝试在插件目录下解析
                alt = Path(__file__).parent / path
                if alt.exists():
                    path = str(alt)
                else:
                    return f"找不到这张图：{path}"
            return await self._art_tool_reply(event, path)

        images = [item for item in event.get_messages() if isinstance(item, Image)]
        if not images:
            recent = self._take_recent_art_image(event)
            if recent:
                return await self._art_tool_reply(event, recent)
            return "本条消息没有图片，请先把图保存到本地再把路径传进来，或让用户重新发图"

        try:
            local_path = await images[0].convert_to_file_path()
        except Exception as exc:
            logger.warning("卡图下载失败: %s", exc)
            return "图片下载失败，让用户重发一次"
        return await self._art_tool_reply(event, local_path)

    async def _art_tool_reply(self, event: AstrMessageEvent, local_path: str) -> str:
        """跑一次识图并把结果转成工具返回的纯文本。"""
        results = []
        async for result in self._run_art_search(event, local_path):
            results.append(result)
        return self._collect_tool_text(results) or "没认出来"

    @llm_tool(name="kards_alias_add")
    async def tool_alias_add(self, event: AstrMessageEvent, card: str, alias: str):
        """给一张卡牌添加别名。

        Args:
            card(string): 卡牌名称或导入 ID。
            alias(string): 要添加的别名。
        """
        results = []
        async for result in self._manual_alias(event, f"{card} ～ {alias}"):
            results.append(result)
        return self._collect_tool_text(results) or "完成"

    @llm_tool(name="kards_diy")
    async def tool_diy(self, event: AstrMessageEvent, spec: str):
        """渲染 DIY KARDS 卡面；支持字段=值、JSON、list、show、save。

        Args:
            spec(string): 如“名=测试卡 阵营=美国 费=3”；list 列出已保存；show <ID> 渲染；save 字段=值 保存并渲染。
        """
        results = []
        async for result in self._manual_diy(event, spec):
            results.append(result)
        return self._collect_tool_text(results) or "完成"

    @llm_tool(name="kards_alias_list")
    async def tool_alias_list(self, event: AstrMessageEvent):
        """查看当前已保存的全部卡牌别名。"""
        results = []
        async for result in self._manual_alias(event, "list"):
            results.append(result)
        return self._collect_tool_text(results) or "完成"

    @llm_tool(name="kards_alias_delete")
    async def tool_alias_delete(self, event: AstrMessageEvent, alias: str):
        """删除一个卡牌别名。

        Args:
            alias(string): 要删除的别名。
        """
        results = []
        async for result in self._manual_alias(event, f"del {alias}"):
            results.append(result)
        return self._collect_tool_text(results) or "完成"

    @llm_tool(name="kards_import")
    async def tool_import(self, event: AstrMessageEvent, payload: str):
        """导入卡牌数据，或生成两位临时 ID 后等待发送卡图识别。

        Args:
            payload(string): 卡牌 ID、JSON 数组或数据文件名；留空则生成两位 base62 临时 ID。
        """
        results = []
        async for result in self._manual_import(event, payload):
            results.append(result)
        return self._collect_tool_text(results) or "完成"

    @llm_tool(name="kards_update")
    async def tool_update(self, event: AstrMessageEvent, payload: str = ""):
        """双模式更新：DIY 模式内保存并渲染当前卡；模式外更新正式卡表。

        Args:
            payload(string): 模式外与 kards import 相同，可填卡牌 ID、JSON、文件名；留空生成临时短码。
        """
        results = []
        async for result in self._tool_kards(event, "update", payload):
            results.append(result)
        return self._collect_tool_text(results) or "完成"

    @llm_tool(name="kards_setid")
    async def tool_setid(self, event: AstrMessageEvent, target: str, permanent_id: str):
        """把临时卡牌 ID 设置成正式的 2 位字母/数字 ID。

        Args:
            target(string): 临时 ID 或卡牌名称。
            permanent_id(string): 新的 2 位正式 ID。
        """
        results = []
        async for result in self._manual_set_id(event, f"{target} {permanent_id}"):
            results.append(result)
        return self._collect_tool_text(results) or "完成"

    @llm_tool(name="kards_fix")
    async def tool_fix(self, event: AstrMessageEvent, args: str):
        """修正最近识别卡牌或指定卡牌的识别错误字段。

        Args:
            args(string): 如“阵营 德国”或“卡牌名 费用 3”。
        """
        results = []
        async for result in self._manual_fix(event, args):
            results.append(result)
        return self._collect_tool_text(results) or "完成"

    @llm_tool(name="kards_deck_add")
    async def tool_deck_add(self, event: AstrMessageEvent, card: str, count: float = 1):
        """向当前用户的手动卡组添加卡牌。

        Args:
            card(string): 卡牌名称或导入 ID。
            count(number): 添加张数，默认 1。
        """
        amount = max(1, int(count or 1))
        results = []
        async for result in self._manual_add(event, f"{card} x{amount}"):
            results.append(result)
        return self._collect_tool_text(results) or "完成"

    @llm_tool(name="kards_deck_remove")
    async def tool_deck_remove(self, event: AstrMessageEvent, card: str, count: float = 1):
        """从当前用户的手动卡组移除卡牌。

        Args:
            card(string): 卡牌名称或导入 ID。
            count(number): 移除张数，默认 1。
        """
        amount = max(1, int(count or 1))
        results = []
        async for result in self._manual_remove(event, f"{card} x{amount}"):
            results.append(result)
        return self._collect_tool_text(results) or "完成"

    @llm_tool(name="kards_deck_list")
    async def tool_deck_list(self, event: AstrMessageEvent):
        """以文字列出当前用户的手动卡组。"""
        results = []
        async for result in self._manual_list(event):
            results.append(result)
        return self._collect_tool_text(results) or "完成"

    @llm_tool(name="kards_deck_show")
    async def tool_deck_show(self, event: AstrMessageEvent):
        """生成当前用户手动卡组的卡图。"""
        results = []
        async for result in self._manual_show(event):
            results.append(result)
        return self._collect_tool_text(results) or "完成"

    @llm_tool(name="kards_deck_clear")
    async def tool_deck_clear(self, event: AstrMessageEvent):
        """清空当前用户的手动卡组。"""
        results = []
        async for result in self._manual_clear(event):
            results.append(result)
        return self._collect_tool_text(results) or "完成"

    @llm_tool(name="kards_main_faction")
    async def tool_main_faction(self, event: AstrMessageEvent, faction: str):
        """设置当前用户手动卡组的主国。

        Args:
            faction(string): 国家名称，如“德国”。
        """
        results = []
        async for result in self._manual_set_faction(event, faction, ally=False):
            results.append(result)
        return self._collect_tool_text(results) or "完成"

    @llm_tool(name="kards_ally_faction")
    async def tool_ally_faction(self, event: AstrMessageEvent, faction: str):
        """设置当前用户手动卡组的盟国。

        Args:
            faction(string): 国家名称，如“苏联”。
        """
        results = []
        async for result in self._manual_set_faction(event, faction, ally=True):
            results.append(result)
        return self._collect_tool_text(results) or "完成"

    @llm_tool(name="kards_confirm")
    async def tool_confirm(self, event: AstrMessageEvent):
        """同意并写入上次识别后待确认的卡牌到正式卡表。"""
        results = []
        async for result in self._confirm_draft(event):
            results.append(result)
        return self._collect_tool_text(results) or "完成"

    @llm_tool(name="kards_cancel")
    async def tool_cancel(self, event: AstrMessageEvent):
        """取消上次识别后待确认的卡牌草稿。"""
        results = []
        async for result in self._cancel_draft(event):
            results.append(result)
        return self._collect_tool_text(results) or "完成"

    @llm_tool(name="question")
    async def tool_question(self, event: AstrMessageEvent, question: str, options: str = ""):
        """向用户提问并等待回答。做卡/做卡组遇到不确定的细节时用。

        Args:
            question(string): 要问用户的问题，具体明确。
            options(string): 可选的候选项，如 "A 蓝天 / B 薄雾 / C 狂风"，无选项留空。
        """
        text = question.strip()
        opts = (options or "").strip()
        if opts:
            text = f"{text}\n（候选项：{opts}）"
        text = f"[提问] {text}\n回复后我会继续处理"
        yield "问题已发给用户，等待回复中。用户回复后会作为新消息到达，届时直接根据回答继续，无需重复提问。"
        yield event.plain_result(text)

    @llm_tool(name="kards_review")
    async def tool_review(self, event: AstrMessageEvent):
        """管理员查看待审核的卡牌操作请求。"""
        results = []
        async for result in self._manual_review_list(event):
            results.append(result)
        return self._collect_tool_text(results) or "完成"

    @llm_tool(name="kards_approve")
    async def tool_approve(self, event: AstrMessageEvent, review_id: str):
        """管理员批准一条待审核请求，按原提交者身份执行。

        Args:
            review_id(string): 审核编号，如 RV-a1b2c3。
        """
        results = []
        async for result in self._manual_review_approve(event, review_id):
            results.append(result)
        return self._collect_tool_text(results) or "完成"

    @llm_tool(name="kards_reject")
    async def tool_reject(self, event: AstrMessageEvent, review_id: str):
        """管理员驳回一条待审核请求，不改动卡表。

        Args:
            review_id(string): 审核编号，如 RV-a1b2c3。
        """
        results = []
        async for result in self._manual_review_reject(event, review_id):
            results.append(result)
        return self._collect_tool_text(results) or "完成"

    @llm_tool(name="kards_bug_report")
    async def tool_bug_report(self, event: AstrMessageEvent, desc: str):
        """提交一条 KARDS 助手的 BUG 或功能反馈。

        Args:
            desc(string): 反馈内容描述。
        """
        results = []
        async for result in self._bug_report(event, desc):
            results.append(result)
        return self._collect_tool_text(results) or "完成"

    @llm_tool(name="kards_bug_list")
    async def tool_bug_list(self, event: AstrMessageEvent, status: str = ""):
        """管理员查看 BUG 反馈列表。

        Args:
            status(string): 可选，按状态筛选：open 或 closed，留空看全部。
        """
        results = []
        async for result in self._bug_list(event, status):
            results.append(result)
        return self._collect_tool_text(results) or "完成"

    @llm_tool(name="kards_bug_detail")
    async def tool_bug_detail(self, event: AstrMessageEvent, report_id: str):
        """管理员查看某条 BUG 反馈的详情。

        Args:
            report_id(string): 反馈编号，如 FB-0001。
        """
        results = []
        async for result in self._bug_detail(event, report_id):
            results.append(result)
        return self._collect_tool_text(results) or "完成"

    @llm_tool(name="kards_bug_close")
    async def tool_bug_close(self, event: AstrMessageEvent, report_id: str):
        """管理员关闭一条 BUG 反馈（标记为已处理）。

        Args:
            report_id(string): 反馈编号，如 FB-0001。
        """
        results = []
        async for result in self._bug_close(event, report_id):
            results.append(result)
        return self._collect_tool_text(results) or "完成"

    @llm_tool(name="kards_bug_delete")
    async def tool_bug_delete(self, event: AstrMessageEvent, report_id: str):
        """管理员删除一条 BUG 反馈记录。

        Args:
            report_id(string): 反馈编号，如 FB-0001。
        """
        results = []
        async for result in self._bug_delete(event, report_id):
            results.append(result)
        return self._collect_tool_text(results) or "完成"

    @llm_tool(name="kards_bug_undo")
    async def tool_bug_undo(self, event: AstrMessageEvent):
        """撤销自己最近提交且未关闭的 BUG 反馈（30 分钟内有效）。"""
        results = []
        async for result in self._bug_undo(event):
            results.append(result)
        return self._collect_tool_text(results) or "完成"


    @llm_tool(name="kards_kb_search")
    async def tool_kb_search(self, event: AstrMessageEvent, query: str, k: int = 5, min_similarity: float = 0.0, max_similarity: float = 1.0, kb_name: str = "KARD知识"):
        """搜索知识库内容。

        Args:
            kb_name(string): 知识库名称，如"KARD知识"
            query(string): 搜索关键词
            k(int): 返回结果数量，默认5
            min_similarity(float): 最低相似度，0.0-1.0，默认0.0
            max_similarity(float): 最高相似度，0.0-1.0，默认1.0
        """
        from pathlib import Path
        import sqlite3
        import re

        kb_dir = Path(r"C:\Users\Administrator\Documents\默认项目\data\knowledge_base")
        kb_db = kb_dir / "kb.db"

        conn = sqlite3.connect(str(kb_db))
        cur = conn.cursor()
        cur.execute("SELECT kb_id FROM knowledge_bases WHERE kb_name = ?", (kb_name,))
        row = cur.fetchone()
        if not row:
            conn.close()
            return f"未找到知识库：{kb_name}"

        kb_id = row[0]
        doc_db = kb_dir / kb_id / "doc.db"
        conn.close()

        if not doc_db.exists():
            return f"知识库 {kb_name} 的文档数据库不存在"

        conn = sqlite3.connect(str(doc_db))
        cur = conn.cursor()
        cur.execute(
            "SELECT doc_id, text FROM documents WHERE text LIKE ?",
            (f"%{query}%",)
        )
        results = cur.fetchall()
        conn.close()

        if not results:
            return f"在知识库 {kb_name} 中未找到与 '{query}' 相关的内容"

        # 计算相似度
        def calc_similarity(text, query):
            text_lower = text.lower()
            query_lower = query.lower()
            if query_lower in text_lower:
                return 1.0
            text_words = set(re.findall(r'\w+', text_lower))
            query_words = set(re.findall(r'\w+', query_lower))
            if not query_words:
                return 0.0
            overlap = len(text_words & query_words)
            return overlap / len(query_words)

        texts = []
        for doc_id, text in results:
            similarity = calc_similarity(text, query)
            if min_similarity <= similarity <= max_similarity:
                preview = text[:150].replace("\n", " ")
                texts.append(f"ID: {doc_id}\n相似度: {similarity:.2f}\n{preview}...")

        if not texts:
            return f"在知识库 {kb_name} 中未找到与 '{query}' 匹配且相似度在 {min_similarity}-{max_similarity} 范围内的内容"

        return "\n\n".join(texts[:k])

    @llm_tool(name="kards_kb_similar")
    async def tool_kb_similar(self, event: AstrMessageEvent, card: str, k: int = 10, min_similarity: float = 0.3, max_similarity: float = 1.0):
        """联想搜索：由一张卡找到效果相似但名字不同的卡。输入卡名，自动取其效果原文，与全库所有卡的效果算 2-gram 余弦相似度，按分数排序返回最相似的卡。

        Args:
            card(string): 卡牌名称，如"马恩河磐石师"或"磐石师"
            k(int): 返回结果数量，默认10
            min_similarity(float): 最低相似度过滤，0.0-1.0，默认0.3
            max_similarity(float): 最高相似度过滤，0.0-1.0，默认1.0
        """
        from pathlib import Path
        import sqlite3
        import re
        from collections import Counter

        kb_dir = Path(r"C:\Users\Administrator\Documents\默认项目\data\knowledge_base")
        kb_db = kb_dir / "kb.db"

        conn = sqlite3.connect(str(kb_db))
        cur = conn.cursor()
        cur.execute("SELECT kb_id FROM knowledge_bases WHERE kb_name = 'KARD知识'")
        row = cur.fetchone()
        if not row:
            conn.close()
            return "未找到知识库：KARD知识"
        kb_id = row[0]
        conn.close()

        doc_db = kb_dir / kb_id / "doc.db"
        if not doc_db.exists():
            return "知识库文档数据库不存在"

        conn = sqlite3.connect(str(doc_db))
        cur = conn.cursor()
        cur.execute("SELECT doc_id, text FROM documents")
        all_docs = cur.fetchall()
        conn.close()

        def _field(text, key):
            m = re.search(key + r":\s*(.+)", text)
            return m.group(1).strip() if m else ""

        src = None
        for doc_id, text in all_docs:
            name = _field(text, "名称")
            if card == name or card in name or name in card:
                src = (doc_id, text)
                break
        if not src:
            return f"卡表中未找到卡片：{card}"

        src_doc_id, src_text = src
        query_desc = _field(src_text, "描述")
        if not query_desc:
            return f"卡片 {card} 没有效果描述，无法联想"

        def ngrams(s, n=2):
            s = re.sub(r"[，。、；：？！\s]", "", s)
            return Counter(s[i:i+n] for i in range(len(s)-n+1))

        def cosine(a, b, n=2):
            ca, cb = ngrams(a, n), ngrams(b, n)
            if not ca or not cb:
                return 0.0
            dot = sum(ca[g] * cb[g] for g in ca.keys() & cb.keys())
            na = sum(v*v for v in ca.values()) ** 0.5
            nb = sum(v*v for v in cb.values()) ** 0.5
            return dot / (na * nb) if na and nb else 0.0

        scored = []
        for doc_id, text in all_docs:
            if doc_id == src_doc_id:
                continue
            desc = _field(text, "描述")
            if not desc:
                continue
            s = cosine(query_desc, desc)
            if min_similarity <= s <= max_similarity:
                scored.append((s, _field(text, "名称"), desc))

        scored.sort(reverse=True)
        if not scored:
            return f"没有找到与 {card} 效果相似度在 {min_similarity}-{max_similarity} 之间的卡"

        out = [f"与「{_field(src_text, '名称')}」效果最相似的卡（效果：{query_desc[:60]}…）："]
        for s, name, desc in scored[:k]:
            out.append(f"{s:.3f} {name}｜{desc[:70]}")
        return "\n".join(out)

    @llm_tool(name="kards_kb_add")
    async def tool_kb_add(self, event: AstrMessageEvent, kb_name: str, doc_url: str):
        """添加知识库文档（需要审核或管理员权限）。

        Args:
            kb_name(string): 知识库名称
            doc_url(string): 文档URL或路径
        """
        results = []
        async for result in self._kb_add(event, f"{kb_name} {doc_url}"):
            results.append(result)
        return self._collect_tool_text(results) or "完成"

    async def terminate(self):
        sweeper = getattr(self, "_cache_sweeper", None)
        if sweeper is not None and not sweeper.done():
            sweeper.cancel()
            try:
                await asyncio.wait_for(sweeper, timeout=3.0)
            except (asyncio.CancelledError, asyncio.TimeoutError, Exception):
                pass
        # 浏览器页面/HTTP 会话可能属于已终止的其他插件（如全量重载时
        # playwright_tools 先被卸载），对这些资源 close() 会永远挂住，
        # 导致整次 reload 卡死。因此每个关闭操作都加超时兜底。
        async def _safe(coro, name: str):
            try:
                await asyncio.wait_for(asyncio.shield(coro), timeout=5.0)
            except Exception as exc:
                logger.warning("Terminate %s failed (ignored): %s", name, exc)

        if self.sess and not self.sess.closed:
            await _safe(self.sess.close(), "aiohttp session")
        await _safe(self.dyn.close(), "dynamic client")
