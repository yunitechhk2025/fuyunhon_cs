"""Only the product-specific batch register can supply individual factory records."""
import re
from datetime import date
from typing import Optional

_WIDTH = str.maketrans({i: i - 0xFEE0 for i in range(0xFF01, 0xFF5F)})
_ASCII_CASE = str.maketrans("abcdefghijklmnopqrstuvwxyz", "ABCDEFGHIJKLMNOPQRSTUVWXYZ")
_SPLIT_CODE = re.compile(r"(?<![A-Z0-9])(?:[0-9]{2,}\s+[A-Z]{1,3}|[A-Z]{1,2}\s+[0-9]{2,})(?![A-Z0-9])")
_LABEL = re.compile(r"批[号號次码碼]|生[产產]批|出[厂廠][记記][录錄]|(?<![A-Z])(?:LOT|BATCH)(?![A-Z])")
_TOKEN = re.compile(r"[A-Z0-9]+(?:[-_./][A-Z0-9]+)*")
_MEASURE = re.compile(r"\d+(?:\.\d+)?(?:MG|G|KG|ML|L|CM|MM|H|HR|MIN|PCS|PPM)")
_PH = re.compile(r"PH\d+(?:\.\d+)?(?:-\d+(?:\.\d+)?)?")
_NUMBERED_LABEL = re.compile(r"(?:批(?:次[号號]?|[号號码碼])|(?<![A-Z])(?:LOT|BATCH))\s*(?:NO(?:\.|\s+))?\s*(?:为|為|是|[:#])?\s*([A-Z0-9-]*\d[A-Z0-9-]*)")
_OTHER_PRODUCT = {
    "azelaic_cream": re.compile(r"手霜|尿素|HAND CREAM|UREA"),
    "urea_hand_cream": re.compile(r"杜[鹃鵑]花酸|壬二酸|乳霜|AZELAIC"),
}


def canonical(text: str) -> str:
    return text.translate(_WIDTH).strip().translate(_ASCII_CASE)


def valid_code(code: str) -> bool:
    return bool(re.fullmatch(r"[A-Z0-9]{3,32}", code)
                and re.search("[0-9]", code) and re.search("[A-Z]", code)
                and not _MEASURE.fullmatch(code) and not _PH.fullmatch(code))


def codes(text: str) -> set[str]:
    text = canonical(text)
    result = set(_NUMBERED_LABEL.findall(text))
    for fragment in _SPLIT_CODE.findall(text):
        compact = "".join(fragment.split())
        if not _MEASURE.fullmatch(compact) and not _PH.fullmatch(compact):
            result.add(fragment)
    for token in _TOKEN.findall(text):
        if not re.search("[0-9]", token) or not re.search("[A-Z]", token):
            continue
        if _MEASURE.fullmatch(token) or _PH.fullmatch(token) or len(token) < 3:
            continue
        result.add(token)
    return result


def batch_query(text: str) -> bool:
    return bool(_LABEL.search(canonical(text)) or codes(text))


def exact_code(product: str, question: str) -> Optional[str]:
    text = canonical(question)
    if product not in _OTHER_PRODUCT or _OTHER_PRODUCT[product].search(text):
        return None
    found = codes(text)
    if len(found) != 1:
        return None
    code = next(iter(found))
    if not valid_code(code) or re.search(rf"[-_./‐‑–—]{code}|{code}[-_/‐‑–—]|{code}\s+[A-Z](?![A-Z])", text):
        return None
    remainder = text.replace(code, "")
    if re.search(r"[0-9]", re.sub(r"(?:10%尿素|20%壬二酸)", "", remainder)):
        return None
    return code


def faq_blocked(question: str, answer: str) -> bool:
    return bool(codes(question) or codes(answer))


def factory_reply(record) -> str:
    made = date.fromisoformat(record["made_on"])
    expires = date.fromisoformat(record["expires_on"])
    if expires <= made or not valid_code(record["code"]):
        raise ValueError("无效的批次资料")
    return (f"批号{record['code']}出厂记录：生产日期为{made.isoformat()}，"
            f"有效日期为{expires.isoformat()}。仅凭批号无法确认产品真伪。")


def standard_record(product: str, question: str, answer: str):
    """Read only the exact factory-record format in the original product spreadsheet."""
    code = exact_code(product, question)
    if not code or codes(answer) != {code}:
        return None
    match = re.fullmatch(
        rf"批号{code}出厂记录：生产日期为(\d{{4}})年(\d{{1,2}})月(\d{{1,2}})日，"
        r"有效日期为(\d{4})年(\d{1,2})月(\d{1,2})日。", answer)
    if not match:
        return None
    parts = list(map(int, match.groups()))
    try:
        made = date(*parts[:3])
        expires = date(*parts[3:])
    except ValueError:
        return None
    return (code, made.isoformat(), expires.isoformat()) if made < expires else None
