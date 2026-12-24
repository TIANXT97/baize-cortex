"""Issue #130 phase 3:同卡同属性取值冲突与可变状态判别(纯函数,不碰数据库与模型)。"""
import re
import unicodedata
from typing import Iterable, List, Optional, Sequence, Set, Tuple

Claim = Tuple[str, str]

_ANCHOR_RE = re.compile(r"^[\s\[\(【「《\"'“‘`]*proj:[A-Za-z0-9_\-㐀-鿿]+[\s\]\)】」》\"'”’`]*")
_URL_RE = re.compile(r"(?:https?|ftp)://[A-Za-z0-9._~:/?#\[\]@!$&'()*+,;=%\-]+", re.I)
_CLAUSE_SPLIT_RE = re.compile(r"[。；;，,\n]+")
_QUESTION_RE = re.compile(r"[?？]")
_ASCII_KV_RE = re.compile(
    r"(?<![A-Za-z0-9_])(?P<attr>[A-Za-z_][A-Za-z0-9_.\-]{0,40})\s*[:=]\s*"
    r"(?P<val>[^\s,;，；。]+(?:\s+[^\s,;，；。]+){0,2})"
)
_CJK_KV_RE = re.compile(
    r"(?P<attr>[一-鿿A-Za-z_][一-鿿A-Za-z0-9_.\-]{0,30})\s*[:=]\s*"
    r"(?P<val>[^\s,;，；。]+(?:\s+[^\s,;，；。]+){0,2})"
)
_MARKERS = sorted({
    "已限制为", "限制为", "已调整为", "调整为", "已更新为", "更新为", "已修改为", "修改为",
    "已设置为", "设置为", "已设为", "设为", "已改为", "改为", "已改成", "改成", "配置为", "配置成",
    "设定为", "保持为", "当前为", "现为", "等于", "运行在", "部署在", "监听在", "绑定在", "绑定到",
    "切换为", "切换到", "替换为", "替换成", "升级为", "升级到", "限制在", "换成",
    "使用", "采用", "选用", "限制", "上限", "为", "是",
}, key=len, reverse=True)
_MARKER_RE = re.compile("|".join(re.escape(marker) for marker in _MARKERS))
_MARKER_ATTR_OVERRIDE = {
    "使用": "模型", "采用": "模型", "选用": "模型",
    "运行在": "地址", "部署在": "地址", "监听在": "地址", "绑定在": "地址", "绑定到": "地址",
    "切换为": "模型", "切换到": "模型", "替换为": "模型", "替换成": "模型", "升级为": "模型",
    "升级到": "模型", "换成": "模型",
}
_ALWAYS_SEMANTIC_MARKERS = frozenset({"使用", "采用", "选用"})
_MARKER_FALLBACK_ATTR = {
    "限制": "限制", "限制为": "限制", "上限": "上限", "为": "配置", "是": "配置",
}
_EN_COPULA_RE = re.compile(
    r"(?P<attr>[A-Za-z][A-Za-z0-9_.\- ]{1,40}?)\s+(?:is|are|uses?|set to|changed to|now|becomes?)\s+"
    r"(?P<val>[^\s,;.]+(?:\s+[^\s,;.]+){0,2})",
    re.I,
)
_ASCII_WORD_RE = re.compile(r"^[a-z0-9_.\-]+$")
_EDGE_PUNCT = " \t\r\n:：,，。.;；!！?？\"'“”‘’`()（）[]【】{}「」《》、-—"
_NON_VALUES = frozenset({
    "已记录", "已确认", "已定", "已发布", "已完成", "已改", "完成", "待定", "未知", "无", "none", "null",
})
_MUTABLE_RE = re.compile(
    r"模型|端口|配置|参数|阈值|上限|大小|版本|开关|地址|路径|设置|速率|并发|超时|限额|配额|"
    r"默认|当前|目前|使用|采用|启用|关闭|开启|改用|改为|改成|调整|指向|绑定|运行中|状态|限制|内存|磁盘|cpu|gpu"
)


def _fold(text: object) -> str:
    return unicodedata.normalize("NFKC", text or "").casefold()


def _strip_known_names(text: str, names: Iterable[str]) -> str:
    cleaned = text
    folded_names = sorted({_fold(name) for name in names if isinstance(name, str) and name.strip()},
                          key=len, reverse=True)
    for name in folded_names:
        cleaned = cleaned.replace(name, " ")
    return cleaned


def _normalize_attr(raw: object, names: Iterable[str] = ()) -> str:
    text = _strip_known_names(_fold(raw), names)
    text = re.sub(r"[\s\"'“”‘’`()（）\[\]【】{}「」《》]+", "", text)
    if "的" in text:
        text = text.rsplit("的", 1)[-1]
    text = text.strip(_EDGE_PUNCT)
    if not text or len(text) > 40:
        return ""
    if _ASCII_WORD_RE.match(text) and text in {"proj", "http", "https"}:
        return ""
    return text


def _normalize_value(raw: object) -> str:
    text = _fold(raw).strip(_EDGE_PUNCT)
    text = re.sub(r"\s+", "", text)
    if not text or len(text) > 80 or text in _NON_VALUES:
        return ""
    if _QUESTION_RE.search(text):
        return ""
    return text


def normalize_claim(attribute: object, value: object, names: Iterable[str] = ()) -> Optional[Claim]:
    attr = _normalize_attr(attribute, names)
    val = _normalize_value(value)
    return (attr, val) if attr and val else None


def _valid_marker(clause: str, match: "re.Match[str]") -> bool:
    marker = match.group(0)
    before = clause[match.start() - 1] if match.start() > 0 else ""
    if marker == "为" and before in "因作行认以成视称更作":
        return False
    if marker == "是" and before in "但可只还若要总于由如即也不":
        return False
    return True


def extract_claims(text: object, known_names: Iterable[str] = ()) -> List[Claim]:
    raw = unicodedata.normalize("NFKC", text if isinstance(text, str) else "")
    raw = _ANCHOR_RE.sub("", raw, count=1)
    raw = _URL_RE.sub(" ", raw)
    claims: List[Claim] = []
    seen: Set[Claim] = set()

    def add(attribute: object, value: object) -> None:
        claim = normalize_claim(attribute, value, known_names)
        if claim and claim not in seen:
            seen.add(claim)
            claims.append(claim)

    for clause in _CLAUSE_SPLIT_RE.split(raw):
        clause = clause.strip()
        if not clause or _QUESTION_RE.search(clause):
            continue
        for regex in (_ASCII_KV_RE, _CJK_KV_RE):
            for match in regex.finditer(clause):
                add(match.group("attr"), match.group("val"))
        for match in _EN_COPULA_RE.finditer(clause):
            add(match.group("attr"), match.group("val"))
        markers = [match for match in _MARKER_RE.finditer(clause) if _valid_marker(clause, match)]
        for match in reversed(markers):
            marker = match.group(0)
            attr = clause[:match.start()]
            value = clause[match.end():]
            if not value.strip():
                continue
            override = _MARKER_ATTR_OVERRIDE.get(marker)
            if marker in _ALWAYS_SEMANTIC_MARKERS:
                claim = normalize_claim(override, value)
            elif override and not _normalize_attr(attr, known_names):
                claim = normalize_claim(override, value)
            else:
                claim = normalize_claim(attr, value, known_names)
                if not claim and _MARKER_FALLBACK_ATTR.get(marker):
                    claim = normalize_claim(_MARKER_FALLBACK_ATTR[marker], value)
            if claim:
                if claim not in seen:
                    seen.add(claim)
                    claims.append(claim)
                break
    return claims


def claims_from_fact(fact: object, known_names: Iterable[str] = ()) -> List[Claim]:
    if not isinstance(fact, dict):
        return []
    value = fact.get("value")
    for key in ("attribute", "attr"):
        if isinstance(fact.get(key), str) and value is not None:
            claim = normalize_claim(fact[key], value, known_names)
            if claim:
                return [claim]
    text = fact.get("text")
    return extract_claims(text, known_names) if isinstance(text, str) else []


def attributes_match(left: str, right: str) -> bool:
    if not left or not right:
        return False
    if left == right:
        return True
    short, long = sorted((left, right), key=len)
    return len(short) >= 2 and short in long


def claims_conflict(left: Sequence[Claim], right: Sequence[Claim]) -> bool:
    if not left or not right:
        return False
    for left_attr, left_value in left:
        for right_attr, right_value in right:
            if attributes_match(left_attr, right_attr) and left_value != right_value:
                return True
    return False


def is_mutable_state(text: object, known_names: Iterable[str] = ()) -> bool:
    if not isinstance(text, str):
        return False
    return bool(extract_claims(text, known_names)) or bool(_MUTABLE_RE.search(_fold(text)))
