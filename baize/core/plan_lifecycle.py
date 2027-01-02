"""同卡后续记录能否证明当前待办已经完成。只判定是否暂缓，不推断取代关系。"""
import re
import unicodedata
from typing import Iterable, Sequence

from baize.core.fact_conflicts import attributes_match
from baize.core.fact_router import is_exploratory


_CLAUSE = re.compile(r"[,。;!\n]+")
_PLAN = re.compile(r"计划(?!书|表)|打算|准备(?!好|工作|就绪)|待办|下一步要|还没(?:有)?做|尚未做")
_NOT_CURRENT = re.compile(
    r"此前|先前|当时|当初|曾经?|原本|原先|原来|原计划|过去|回顾|(?:计划|打算|准备)过|"
    r"(?:没(?:有)?|不再?|无)(?:计划|打算|准备)|取消|放弃"
)
_UNCERTAIN = re.compile(r"是否|能否|可否|要不要|有没有|可能|也许|或许|吗\s*$|[?？]")
_FINISHED = re.compile(r"已(?:经)?(?:完成|做完|搞定|上线|修复)|做完了|搞定了|完成了|验收完成|上线了|修复了")
_NOT_DONE = re.compile(
    r"尚未|还没|没有|[未没]能|[未没]搞定|无法|不能|并非|不是|不算|并未|"
    r"明天|后天|下周|下个月|即将|预计|有望|争取|一半|部分|完成了?\s*\d{1,2}%"
)
_FILLER = re.compile(
    r"昨天|今天|明天|后天|[本上这下]周[一二三四五六日天末]?|周[一二三四五六日天末]|下个月|月底|"
    r"已经|已|完成|做完|搞定|进行|[的了把将做]|[\s:、()\[\]【】「」《》“”]+"
)
_ACTION = re.compile(r"上线|修复|验收")
_IDENTIFIER = re.compile(r"[a-z][a-z0-9_-]*")


def _fold(text: str) -> str:
    return unicodedata.normalize("NFKC", text).casefold()


def _topic(clause: str, names: Sequence[str]) -> str:
    # 卡名本身不算任务。动作统一放在末尾（修复上传错误 / 上传错误已修复）。
    for name in names:
        clause = clause.replace("proj:" + name, "").replace(name, "")
    content = _FILLER.sub("", _PLAN.sub("", clause))
    return _ACTION.sub("", content) + "".join(_ACTION.findall(content))


def _same_topic(plan: str, done: str) -> bool:
    if min(len(plan), len(done)) < 2 or not attributes_match(plan, done):
        return False
    # 同一属性可能属于不同的具名对象，不能把 RiverLab 的完成记录算给 FileBox。
    return _IDENTIFIER.findall(plan) == _IDENTIFIER.findall(done)


def plan_completed_later(text: str, card_names: Sequence[str], later_texts: Iterable[object]) -> bool:
    """只比较各自带计划或完成措辞的分句，避免把相邻任务的进度算到本条。"""
    text = _fold(text)
    marker = _PLAN.search(text)
    if not marker or "之前" in text[:marker.start()] or _NOT_CURRENT.search(text) or is_exploratory(text):
        return False
    names = sorted((_fold(name) for name in card_names), key=len, reverse=True)
    topics = [
        _topic(clause, names) for clause in _CLAUSE.split(text)
        if _PLAN.search(clause) and not _UNCERTAIN.search(clause) and not _FINISHED.search(clause)
    ]
    if not topics:
        return False
    for later in later_texts:
        if not isinstance(later, str) or is_exploratory(later):
            continue
        for clause in _CLAUSE.split(_fold(later)):
            # “计划搞定”仍是待办。单独的“搞定”也要排除将来、否定和疑问语气。
            if not (_FINISHED.search(clause) or "搞定" in clause):
                continue
            if _PLAN.search(clause) or _UNCERTAIN.search(clause) or _NOT_DONE.search(clause):
                continue
            done = _topic(clause, names)
            if any(_same_topic(topic, done) for topic in topics):
                return True
    return False
