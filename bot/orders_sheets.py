"""Дзеркало замовлень у Google Sheet «Заказы» (18 колонок).

SQLite лишається джерелом правди; лист — для людей (склад / облік).
1 позиція кошика = 1 рядок. Баланс у Sheet не читаємо.

Залізне правило: ніколи не писати поверх чужого №, не зсувати і не
переміщати рядки (ніяких insert_rows / delete_rows / INSERT_ROWS).
"""

from __future__ import annotations

import logging
import re
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

import gspread

from bot.accounts import AppStorage
from bot.google_creds import SHEETS_SCOPES, load_google_credentials

logger = logging.getLogger(__name__)

KYIV = ZoneInfo("Europe/Kyiv")

ORDER_SHEET_HEADERS = [
    "Дата",
    "№ Заказа",
    "Оплата",
    "Служба доставки",
    "Название товара",
    "Код",
    "Цвет/модель",
    "Кол-во",
    "Цена продажи, грн",
    "Дроп цена, грн",
    "Источник заказа",
    "Данные клиента",
    "ТТН",
    "Статус",
    "Примечание",
    "Чек",
    "Рассчет с дроппером",
    "Расположение товара на складе",
]

# Колонки 1-based для точкових update
COL_DATE = 1
COL_ORDER_NO = 2
COL_TTN = 13
COL_STATUS = 14
COL_NOTE = 15
COL_RECEIPT = 16
COL_SETTLEMENT = 17
COL_LOCATION = 18
COL_QTY = 8
SHEET_COL_COUNT = len(ORDER_SHEET_HEADERS)
SETTLEMENT_ARCHIVED_LABEL = "РОЗРАХОВАНІ"
RETURN_PICKED_NOTE = "ПОВЕРНЕННЯ ЗАБРАЛИ"
RETURN_PICKED_RED = {"red": 0.918, "green": 0.263, "blue": 0.208}  # #EA4335

TTN_STATUS_LABELS = {
    "none": "немає ТТН",
    "pending_create": "очікує створення ТТН",
    "create_error": "помилка створення ТТН",
    "created": "ТТН створено",
    "provided": "ТТН створено дропером",
    "in_transit": "в дорозі",
    "at_warehouse": "на відділенні",
    "received": "отримано",
    "refused": "відмова",
    "returned": "повернення",
    "return_at_warehouse": "повернення на складі",
    "cancelled": "скасовано",
    "failed": "помилка",
}


def _fmt_money(value: Any) -> str:
    """Суми для Sheet: десятковий роздільник — кома (напр. 510,23)."""
    if value is None or isinstance(value, bool):
        return ""
    if isinstance(value, dict):
        for key in ("amount", "value", "cost", "price", "sum"):
            found = _fmt_money(value.get(key))
            if found:
                return found
        return ""
    raw = str(value).replace("\u00a0", " ").strip()
    if not raw:
        return ""
    match = re.search(r"(\d[\d\s]*([,\.]\d{1,2})?)", raw)
    if not match:
        return ""
    try:
        n = float(match.group(1).replace(" ", "").replace(",", "."))
    except (TypeError, ValueError):
        return ""
    if abs(n) < 1e-9:
        return ""
    # завжди 2 знаки після коми — як у зразку листа (660,00)
    return f"{n:.2f}".replace(".", ",")


def _money_number(value: Any) -> float | None:
    text = _fmt_money(value)
    if not text:
        return None
    try:
        return float(text.replace(" ", "").replace(",", "."))
    except (TypeError, ValueError):
        return None


def _line_total_money(unit: Any, qty: int) -> str:
    """Ціна рядка = ціна за 1 шт × кількість."""
    n = _money_number(unit)
    if n is None:
        return ""
    return _fmt_money(n * max(1, int(qty)))


def _qty_int(value: Any) -> int:
    raw = str(value or "").strip().replace(" ", "").replace(",", ".")
    if not raw:
        return 0
    try:
        return max(0, int(float(raw)))
    except (TypeError, ValueError):
        return 0


def _norm_text(value: str) -> str:
    return " ".join(str(value or "").casefold().split())


_COLOR_WORD_RE = re.compile(r"[a-zа-яёіїєґ]+", re.IGNORECASE)
# Довші основи першими: бежевий ≠ білий, сиренєвий ≠ синій.
_COLOR_STEMS: tuple[tuple[str, str], ...] = (
    ("світло-сір", "gray"),
    ("светло-сер", "gray"),
    ("темно-син", "navy"),
    ("тёмно-син", "navy"),
    ("сирен", "lilac"),
    ("бузков", "lilac"),
    ("фіолет", "purple"),
    ("фиолет", "purple"),
    ("коричн", "brown"),
    ("рожев", "pink"),
    ("розов", "pink"),
    ("помаранч", "orange"),
    ("оранж", "orange"),
    ("жовтий", "yellow"),
    ("жовта", "yellow"),
    ("жовте", "yellow"),
    ("желт", "yellow"),
    ("зелен", "green"),
    ("блакитн", "blue"),
    ("голуб", "blue"),
    ("синій", "blue"),
    ("синя", "blue"),
    ("синє", "blue"),
    ("синий", "blue"),
    ("синяя", "blue"),
    ("синее", "blue"),
    ("червон", "red"),
    ("красн", "red"),
    ("бежев", "beige"),
    ("білий", "white"),
    ("біла", "white"),
    ("біле", "white"),
    ("белый", "white"),
    ("белая", "white"),
    ("белое", "white"),
    ("сірий", "gray"),
    ("сіра", "gray"),
    ("сіре", "gray"),
    ("серый", "gray"),
    ("серая", "gray"),
    ("серое", "gray"),
    ("чорн", "black"),
    ("черн", "black"),
    ("black", "black"),
    ("brown", "brown"),
    ("white", "white"),
    ("beige", "beige"),
    ("gray", "gray"),
    ("grey", "gray"),
    ("green", "green"),
    ("yellow", "yellow"),
    ("orange", "orange"),
    ("purple", "purple"),
    ("pink", "pink"),
    ("blue", "blue"),
    ("red", "red"),
    ("беж", "beige"),
)


def _color_canon_tokens(text: str) -> set[str]:
    """Канонічні кольори з поля або з назви товару (чорна → black, коричневий → brown)."""
    folded = _norm_text(text)
    if not folded:
        return set()
    out: set[str] = set()
    stems = sorted(_COLOR_STEMS, key=lambda item: -len(item[0]))
    for word in _COLOR_WORD_RE.findall(folded):
        w = word.casefold()
        for stem, canon in stems:
            if w == stem or w.startswith(stem):
                out.add(canon)
                break
    return out


OWN_TTN_STATUS_LABEL = "ТТН створено дропером"


def sheet_status_label(order: dict[str, Any]) -> str:
    from bot.ukrposhta_tracking import ukrposhta_still_packing

    if ukrposhta_still_packing(order):
        return OWN_TTN_STATUS_LABEL
    payload = order.get("payload") or {}
    own_ttn = bool(order.get("own_ttn") or payload.get("own_ttn"))
    np_text = str(payload.get("np_status_text") or "").strip()
    if np_text:
        return np_text

    if str(order.get("status") or "") == "cancelled":
        return "скасовано"
    ret = payload.get("dropper_return") if isinstance(payload.get("dropper_return"), dict) else None
    if ret and str(ret.get("status") or "") == "accepted":
        return "повернення підтверджено"
    if ret and str(ret.get("status") or ""):
        st = str(ret.get("status") or "")
        if st == "awaiting_receipt":
            return "повернення: очікує отримання"
        if st == "awaiting_confirm":
            return "повернення: очікує підтвердження"
    if payload.get("np_error") and not str(order.get("ttn_number") or payload.get("ttn_number") or "").strip():
        return "помилка створення ТТН"
    ttn = str(order.get("ttn_status") or "").strip()
    has_ttn = bool(str(order.get("ttn_number") or payload.get("ttn_number") or "").strip())
    if own_ttn and has_ttn and ttn in {"", "none", "provided", "created", "pending_create"}:
        return OWN_TTN_STATUS_LABEL
    return TTN_STATUS_LABELS.get(ttn, ttn or "—")


def sheet_payment_label(order: dict[str, Any]) -> str:
    method = str(order.get("payment_method") or "").strip().lower()
    prepay = float(order.get("prepay") or 0)
    mapping = {
        "balance": "БАЛАНС",
        "requisites": "РЕКВІЗИТИ",
        "cod": "НАЛОЖКА",
    }
    base = mapping.get(method, method.upper() or "—")
    if method == "cod" and prepay > 0:
        return f"{base} + передплата {_fmt_money(prepay)}"
    if method == "requisites" and prepay > 0:
        return f"{base} {_fmt_money(prepay)}"
    return base


def sheet_carrier_label(order: dict[str, Any]) -> str:
    payload = order.get("payload") or {}
    if order.get("own_ttn") or payload.get("own_ttn"):
        carrier = str(payload.get("own_ttn_carrier") or "").strip().lower()
        from bot.ukrposhta_tracking import is_ukrposhta_carrier

        if is_ukrposhta_carrier(carrier):
            return "Укрпошта"
        if carrier == "rozetka":
            return "Rozetka"
    return "НП"


def _sheet_phone_display(raw: str) -> str:
    digits = AppStorage.normalize_client_phone(raw)
    if digits:
        return f"+{digits}"
    return str(raw or "").strip()


def sheet_client_line(order: dict[str, Any]) -> str:
    payload = order.get("payload") or {}
    recipient = payload.get("recipient") or {}
    delivery = payload.get("delivery") or {}
    name = " ".join(
        x
        for x in (
            recipient.get("last_name"),
            recipient.get("first_name"),
            recipient.get("patronymic"),
        )
        if str(x or "").strip()
    ).strip()
    phone = _sheet_phone_display(str(recipient.get("phone") or "").strip())
    own_ttn = bool(order.get("own_ttn") or payload.get("own_ttn"))
    if own_ttn:
        return " ".join(p for p in ("ТТН власна", name, phone) if p)
    city = str(delivery.get("city") or "").strip()
    if str(delivery.get("method") or "") in {"np_courier", "courier"}:
        addr = " ".join(
            x
            for x in (
                delivery.get("street"),
                delivery.get("house"),
                f"кв.{delivery['apartment']}" if delivery.get("apartment") else "",
            )
            if str(x or "").strip()
        ).strip()
        place = f"{city} {addr}".strip()
    else:
        wh = str(delivery.get("warehouse") or "").strip()
        place = f"{city} {wh}".strip()
    parts = [p for p in (place, name, phone) if p]
    return " ".join(parts)


def sheet_note(order: dict[str, Any]) -> str:
    payload = order.get("payload") or {}
    if order_return_picked(order):
        return RETURN_PICKED_NOTE
    bits: list[str] = []
    comment = str(payload.get("comment") or "").strip()
    if comment:
        bits.append(comment)
    if order.get("own_ttn") or payload.get("own_ttn"):
        bits.append("власна ТТН")
    if payload.get("ttn_pdf_hold"):
        bits.append("hold PDF")
    return " · ".join(bits)


def order_return_picked(order: dict[str, Any] | None) -> bool:
    if not order:
        return False
    payload = order.get("payload") if isinstance(order.get("payload"), dict) else {}
    if payload.get("return_settled"):
        return True
    ret = payload.get("dropper_return")
    if not isinstance(ret, dict):
        return False
    st = str(ret.get("status") or "").strip().lower()
    return st in {"accepted", "closed"}


def _is_return_picked_note(value: Any) -> bool:
    return str(value or "").strip().upper() == RETURN_PICKED_NOTE


def sheet_receipt_label(order: dict[str, Any]) -> str:
    payload = order.get("payload") or {}
    payment = payload.get("payment") or {}
    name = str(payment.get("receipt_name") or "").strip()
    if name:
        return name
    return ""


def sheet_settlement_label(storage: AppStorage, order: dict[str, Any]) -> str:
    if str(order.get("status") or "") == "cancelled":
        return "—"
    payload = order.get("payload") or {}
    if payload.get("owner_archived"):
        return SETTLEMENT_ARCHIVED_LABEL
    if payload.get("return_settled"):
        notes = []
        if payload.get("return_goods_credited"):
            amt = _fmt_money(payload.get("return_goods_amount"))
            notes.append(f"повернення товару +{amt}" if amt else "повернення товару")
        return "; ".join(notes) if notes else "повернення"
    order_no = str(order.get("order_number") or "")
    parts: list[str] = []
    if payload.get("goods_debited"):
        amt = _fmt_money(payload.get("goods_debit_amount") or order.get("total"))
        parts.append(f"списано дроп {amt}".strip() if amt else "списано дроп")
    if payload.get("profit_credited"):
        p = _fmt_money(payload.get("profit_amount"))
        parts.append(f"прибуток +{p}" if p else "прибуток")
    else:
        dropper_id = int(order.get("dropper_id") or 0)
        if dropper_id and order_no:
            for row in storage.list_ledger(
                dropper_id, entry_type="cod_profit_credit", limit=200
            ):
                if str(row.get("related_order_id") or "") == order_no:
                    profit = float(row.get("amount") or 0)
                    if profit > 0:
                        p = _fmt_money(profit)
                        parts.append(f"прибуток +{p}" if p else "прибуток")
                    break
    if payload.get("prepay_overage_posted"):
        parts.append("передплата понад дроп")
    if parts:
        return "; ".join(parts)
    ttn = str(order.get("ttn_status") or "")
    if ttn in {"received", "returned", "return_at_warehouse"}:
        return "очікує разноски"
    return "очікує"


def _digits_only(code: str) -> str:
    """Только цифры без ведущих нулей для нечеткого сопоставления кодов."""
    digits = re.sub(r"\D+", "", str(code or ""))
    return digits.lstrip("0") or digits


def _norm_product_id(value: Any) -> str:
    """ID Prom зі Sheet: 1430223923, 1430223923.0 або 1.430223923e9 → однакові."""
    raw = str(value or "").strip().replace("\u00a0", "").replace(" ", "")
    if not raw:
        return ""
    m = re.fullmatch(r"(\d+)\.0+", raw)
    if m:
        return m.group(1)
    if re.fullmatch(r"[-+]?\d+(\.\d+)?[eE][-+]?\d+", raw):
        try:
            n = float(raw)
            if n.is_integer() and n > 0:
                return str(int(n))
        except (ValueError, OverflowError):
            pass
    return raw


def _product_ids_equal(left: Any, right: Any) -> bool:
    a = _norm_product_id(left)
    b = _norm_product_id(right)
    return bool(a and b and a == b)


def _is_generic_sheet_color(color: str) -> bool:
    key = _norm_text(color)
    if not key:
        return True
    return any(
        key.startswith(p)
        for p in (
            "разн",
            "різн",
            "микс",
            "мікс",
            "mix",
            "асортимент",
            "ассортимент",
            "разноцвет",
            "різнокольор",
        )
    )


def _fold_article_code(code: str) -> str:
    """Латиниця, схожа на кирилицю (1911EM → 1911ЕМ), плюс D→Д як у суфіксах складу."""
    text = str(code or "").strip().lstrip("'").casefold()
    return text.translate(
        str.maketrans(
            {
                "a": "а",
                "b": "в",
                "c": "с",
                "e": "е",
                "h": "н",
                "k": "к",
                "m": "м",
                "o": "о",
                "p": "р",
                "t": "т",
                "x": "х",
                "y": "у",
                "d": "д",
            }
        )
    )


def _codes_match_lenient(v_code: str, query_code: str, catalog: Any = None) -> bool:
    """Сопоставление кодов: точное, без ведущих нулей или только цифры (игнорируя буквы)."""
    v_s = str(v_code or "").strip()
    q_s = str(query_code or "").strip()
    if not v_s or not q_s:
        return False
    if _norm_text(v_s) == _norm_text(q_s):
        return True
    if _fold_article_code(v_s) == _fold_article_code(q_s):
        return True
    if v_s.lstrip("0") == q_s.lstrip("0"):
        return True
    if catalog is not None:
        try:
            if catalog._codes_equal(v_s, q_s):
                return True
        except Exception:
            pass
    # Сопоставление по цифрам (буквы игнорируются)
    v_digits = _digits_only(v_s)
    q_digits = _digits_only(q_s)
    if v_digits and q_digits and v_digits == q_digits:
        return True
    return False


def _find_catalog_variants(
    catalog: Any, code: str, color: str = "", product_id: str = ""
) -> list[Any]:
    """Рядки наявності: спочатку Prom ID (стовпець A), інакше складський код (B)."""
    if catalog is None:
        return []
    try:
        variants = catalog.all_variants()
    except Exception:
        logger.exception("catalog all_variants failed for sheet enrich")
        return []
    matches: list[Any] = []
    pid = str(product_id or "").strip()
    if pid:
        matches = [
            v for v in variants if _product_ids_equal(getattr(v, "product_id", ""), pid)
        ]
    query = str(code or "").strip()
    if not matches and query:
        matches = [
            v
            for v in variants
            if _codes_match_lenient(getattr(v, "code", ""), query, catalog)
        ]
        folded_q = _fold_article_code(query)
        tight = [
            v
            for v in matches
            if _fold_article_code(getattr(v, "code", "")) == folded_q
            or _norm_text(getattr(v, "code", "")) == _norm_text(query)
        ]
        if tight:
            matches = tight
    if not matches and query:
        matches = [
            v
            for v in variants
            if _product_ids_equal(getattr(v, "product_id", ""), query)
        ]
    if not matches:
        return []
    color_n = _norm_text(color)
    if color_n:
        by_color = [v for v in matches if _norm_text(getattr(v, "color", "")) == color_n]
        if not by_color:
            want = _color_canon_tokens(color)
            if len(want) == 1:
                syn = [
                    v
                    for v in matches
                    if want & _color_canon_tokens(str(getattr(v, "color", "") or ""))
                ]
                uniq = {
                    _norm_text(str(getattr(v, "color", "") or ""))
                    for v in syn
                    if str(getattr(v, "color", "") or "").strip()
                }
                if len(uniq) == 1:
                    by_color = syn
        if by_color:
            matches = by_color
    elif pid and len(matches) > 1:
        specific = [
            v
            for v in matches
            if str(getattr(v, "color", "") or "").strip()
            and not _is_generic_sheet_color(str(getattr(v, "color", "") or ""))
        ]
        if specific:
            matches = specific
    return matches


def _lookup_variant_meta(
    catalog: Any, code: str, color: str, product_id: str = ""
) -> tuple[str, str, str, str]:
    """Повертає (retail_price, location, name, drop_price).

    Назва для листа «Заказы» — стовпець D таблиці наявності, інакше C.
    """
    if catalog is None or (
        not str(code or "").strip() and not str(product_id or "").strip()
    ):
        return "", "", "", ""
    matches = _find_catalog_variants(catalog, code, color, product_id)
    if not matches:
        return "", "", "", ""
    v = matches[0]
    sheet_name = str(getattr(v, "warehouse_name", "") or "").strip() or str(
        getattr(v, "name", "") or ""
    ).strip()
    return (
        str(getattr(v, "retail_price", "") or ""),
        str(getattr(v, "location", "") or ""),
        sheet_name,
        str(getattr(v, "drop_price", "") or ""),
    )


def _catalog_colors_for_code(
    catalog: Any, code: str, product_id: str = ""
) -> list[str]:
    colors: list[str] = []
    seen: set[str] = set()
    for v in _find_catalog_variants(catalog, code, "", product_id):
        raw = str(getattr(v, "color", "") or "").strip()
        if not raw:
            continue
        key = _norm_text(raw)
        if not key or key in seen or _is_generic_sheet_color(raw):
            continue
        seen.add(key)
        colors.append(raw)
    return colors


def _lookup_unique_catalog_color(
    catalog: Any, code: str, product_id: str = ""
) -> str:
    """Колір з наявності, якщо за кодом/ID Prom є рівно один конкретний варіант."""
    colors = _catalog_colors_for_code(catalog, code, product_id)
    return colors[0] if len(colors) == 1 else ""


def _match_catalog_color(
    catalog: Any, code: str, candidates: list[Any], product_id: str = ""
) -> str:
    """Підібрати колір з наявності за значеннями характеристик майданчика."""
    colors = _catalog_colors_for_code(catalog, code, product_id)
    if not colors:
        return ""
    indexed = [(_norm_text(c), c) for c in colors]
    texts: list[str] = []
    for raw in candidates or []:
        text = _norm_text(str(raw or ""))
        if text and text not in texts:
            texts.append(text)
    for text in texts:
        for key, orig in indexed:
            if text == key:
                return orig
    catalog_toks = [(orig, _color_canon_tokens(orig)) for orig in colors]

    def _unique_canon_hit(cands: list[str]) -> str:
        hits: list[str] = []
        for text in cands:
            toks = _color_canon_tokens(text)
            if not toks:
                continue
            matched = [orig for orig, ct in catalog_toks if ct and (ct & toks)]
            for orig in matched:
                if orig not in hits:
                    hits.append(orig)
        return hits[0] if len(hits) == 1 else ""

    # Назва товару («… чорна (10724)») надійніша за помилковий/порожній атрибут.
    names = [t for t in texts if " " in t or len(t) > 24]
    shorts = [t for t in texts if t not in names]
    return (
        _unique_canon_hit(names)
        or _unique_canon_hit(shorts)
        or _unique_canon_hit(texts)
    )


def build_sheet_rows(
    storage: AppStorage,
    order: dict[str, Any],
    *,
    catalog: Any = None,
    dropper: Any = None,
) -> list[list[Any]]:
    payload = order.get("payload") or {}
    cart = payload.get("cart") if isinstance(payload.get("cart"), list) else []
    if not cart:
        cart = [
            {
                "name": "",
                "code": "",
                "color": "",
                "qty": 1,
                "drop_price": order.get("total") or "",
            }
        ]

    if dropper is None and order.get("dropper_id"):
        dropper = storage.get_dropper_by_id(int(order["dropper_id"]))

    source = ""
    if dropper is not None:
        source = str(getattr(dropper, "company_name", "") or "").strip()

    created = str(order.get("created_at") or "")
    try:
        dt = datetime.fromisoformat(created.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=KYIV)
        date_s = dt.astimezone(KYIV).strftime("%d.%m.%Y")
    except ValueError:
        date_s = created[:10] if created else datetime.now(KYIV).strftime("%d.%m.%Y")

    payment = sheet_payment_label(order)
    carrier = sheet_carrier_label(order)
    client = sheet_client_line(order)
    ttn = str(order.get("ttn_number") or payload.get("ttn_number") or "").strip()
    status = sheet_status_label(order)
    note = sheet_note(order)
    receipt = sheet_receipt_label(order)
    settlement = sheet_settlement_label(storage, order)
    order_no = str(order.get("order_number") or "")

    rows: list[list[Any]] = []
    for item in cart:
        if not isinstance(item, dict):
            continue
        code = str(item.get("code") or "").strip()
        color = str(item.get("color") or "").strip()
        name = str(item.get("name") or "").strip()
        retail = str(item.get("retail_price") or "").strip()
        location = str(item.get("location") or "").strip()

        r2, loc2, name2, _drop2 = _lookup_variant_meta(
            catalog, code, color, product_id=str(item.get("product_id") or "").strip()
        )
        retail = retail or r2
        location = location or loc2
        if name2:
            name = name2

        qty = max(1, _qty_int(item.get("qty")) or 1)
        drop = _line_total_money(item.get("drop_price"), qty)
        retail_s = _line_total_money(retail, qty) if retail else ""
        rows.append(
            [
                date_s,
                order_no,
                payment,
                carrier,
                name,
                code,
                color,
                qty,
                retail_s,
                drop,
                source,
                client,
                ttn,
                status,
                note,
                receipt,
                settlement,
                location,
            ]
        )
    return rows


def _open_orders_worksheet(storage: AppStorage) -> gspread.Worksheet:
    settings = storage.get_general_settings()
    sheet_id = str(settings.get("orders_spreadsheet_id") or "").strip()
    title = str(settings.get("orders_sheet_title") or "Заказы").strip() or "Заказы"
    if not sheet_id:
        raise RuntimeError("orders_spreadsheet_id не задано в налаштуваннях")
    client = gspread.authorize(load_google_credentials(SHEETS_SCOPES))
    sh = client.open_by_key(sheet_id)
    try:
        return sh.worksheet(title)
    except gspread.WorksheetNotFound:
        return sh.sheet1


def _parse_updated_range_start_row(updated_range: str) -> int | None:
    # 'Заказы'!A5:R7 or A5:R7
    text = str(updated_range or "")
    match = re.search(r"![A-Z]+(\d+)", text) or re.search(r"^([A-Z]+)(\d+)", text)
    if not match:
        match = re.search(r"(\d+)", text)
        if not match:
            return None
        return int(match.group(1))
    # group with row
    for g in match.groups():
        if g and str(g).isdigit():
            return int(g)
    return None


def _order_no_by_sheet_row(ws: gspread.Worksheet) -> dict[int, str]:
    col = ws.col_values(COL_ORDER_NO)
    return {idx + 1: str(value or "").strip() for idx, value in enumerate(col) if idx >= 1}


def _sheet_ttn_key(raw: str) -> str:
    return (
        str(raw or "")
        .strip()
        .upper()
        .replace(" ", "")
        .replace("\u00a0", "")
    )


def find_sheet_rows_by_order_and_ttn(
    ws: gspread.Worksheet,
    order_number: str,
    ttn: str = "",
) -> list[int]:
    """Рядки цього № в B; якщо є ТТН — спочатку ті, де M збігається."""
    wanted = str(order_number or "").strip()
    if not wanted:
        return []
    rows = [
        row
        for row, no in _order_no_by_sheet_row(ws).items()
        if no == wanted
    ]
    ttn_key = _sheet_ttn_key(ttn)
    if not ttn_key or not rows:
        return rows
    ttn_col = ws.col_values(COL_TTN)
    matched: list[int] = []
    for row in rows:
        cell = ttn_col[row - 1] if row - 1 < len(ttn_col) else ""
        if _sheet_ttn_key(cell) == ttn_key:
            matched.append(row)
    return matched if matched else rows


def find_sheet_rows_by_order_number(
    ws: gspread.Worksheet, order_number: str
) -> list[int]:
    order_number = str(order_number or "").strip()
    if not order_number:
        return []
    return [
        row
        for row, no in _order_no_by_sheet_row(ws).items()
        if no == order_number
    ]


def owned_sheet_rows(
    ws: gspread.Worksheet,
    order_number: str,
    candidates: list[int] | None = None,
) -> list[int]:
    """Лише рядки, де колонка B = цей №. Чужі кандидати відкидаємо."""
    wanted = str(order_number or "").strip()
    if not wanted:
        return []
    by_row = _order_no_by_sheet_row(ws)
    if candidates is None:
        return [row for row, no in by_row.items() if no == wanted]
    owned: list[int] = []
    for raw in candidates:
        try:
            row = int(raw)
        except (TypeError, ValueError):
            continue
        have = by_row.get(row, "")
        if have == wanted:
            owned.append(row)
            continue
        if have:
            logger.error(
                "orders sheet skip overwrite row=%s has %s want %s",
                row,
                have,
                wanted,
            )
    return owned


def _next_empty_block_start(ws: gspread.Worksheet, count: int) -> int:
    """Перший вільний блок у кінці листа (колонка B порожня). Без зсуву."""
    need = max(1, int(count or 1))
    start = max(2, _sheet_last_data_row(ws) + 1)
    by_row = _order_no_by_sheet_row(ws)
    while True:
        clash = False
        for offset in range(need):
            row = start + offset
            if by_row.get(row):
                clash = True
                start = row + 1
                break
        if not clash:
            return start


def delete_sheet_rows_for_order_numbers(
    storage: AppStorage, order_numbers: list[str]
) -> dict[str, Any]:
    """Очистити комірки своїх рядків (без delete_rows — інакше зсуне інші замовлення)."""
    wanted = {str(n or "").strip() for n in order_numbers if str(n or "").strip()}
    if not wanted:
        return {"deleted_rows": 0, "row_numbers": []}
    ws = _open_orders_worksheet(storage)
    by_row = _order_no_by_sheet_row(ws)
    rows = [row for row, no in by_row.items() if no in wanted]
    if rows:
        ws.batch_update(
            [
                {"range": f"A{row}:R{row}", "values": [[""] * SHEET_COL_COUNT]}
                for row in rows
            ],
            value_input_option="USER_ENTERED",
        )
    logger.info(
        "orders sheet cleared rows=%s for orders=%s (no row shift)",
        rows,
        sorted(wanted),
    )
    return {"deleted_rows": len(rows), "row_numbers": rows}


def _save_sheet_meta(
    storage: AppStorage,
    order: dict[str, Any],
    *,
    sheet_rows: list[dict[str, Any]],
    sync_status: str,
) -> dict[str, Any] | None:
    from datetime import datetime as dt

    patch = {
        "sheets_rows": sheet_rows,
        "sheets_synced_at": dt.now(KYIV).isoformat(timespec="seconds"),
    }
    saved = storage.merge_order_payload(int(order["id"]), patch)
    storage.update_order_flags(int(order["id"]), sheets_sync_status=sync_status)
    return storage.get_order(int(order["id"])) or saved


def _sheet_last_data_row(ws: gspread.Worksheet) -> int:
    """Останній рядок з будь-яким вмістом (фільтри / «ОСТАТКИ» не збивають позицію)."""
    values = ws.get_all_values()
    return max(1, len(values))


def append_order_rows(
    ws: gspread.Worksheet,
    rows: list[list[Any]],
    storage: AppStorage | None = None,
) -> list[int]:
    if not rows:
        return []
    # Лише вільний кінець листа. Ніякого insert / зсуву чужих рядків.
    start = _next_empty_block_start(ws, len(rows))
    payload = []
    for i, row in enumerate(rows):
        padded = list(row) + [""] * SHEET_COL_COUNT
        payload.append(
            {
                "range": f"A{start + i}:R{start + i}",
                "values": [padded[:SHEET_COL_COUNT]],
            }
        )
    ws.batch_update(payload, value_input_option="USER_ENTERED")
    written = list(range(start, start + len(rows)))
    _paint_rows_white(ws, written)
    paint_status_n_cells(
        ws,
        [
            (row_num, str(rows[i][13] if len(rows[i]) > 13 else ""))
            for i, row_num in enumerate(written)
        ],
    )
    paint_qty_highlight_cells(
        ws,
        [
            (row_num, rows[i][7] if len(rows[i]) > 7 else 1)
            for i, row_num in enumerate(written)
        ],
    )
    paint_multi_item_ttn_cells(ws, _multi_item_ttn_flags(written, rows))
    paint_settlement_q_cells(
        ws,
        [
            (row_num, str(rows[i][16] if len(rows[i]) > 16 else ""))
            for i, row_num in enumerate(written)
        ],
    )
    picked = [
        written[i]
        for i, row in enumerate(rows)
        if i < len(written) and _is_return_picked_note(row[14] if len(row) > 14 else "")
    ]
    paint_return_picked_rows(ws, picked)
    if storage is not None:
        from bot.warehouse import remember_sheet_entered_at

        remember_sheet_entered_at(
            storage,
            [str(row[1]).strip() for row in rows if len(row) > 1],
        )
    return written


DAY_SEPARATOR_BLUE = {
    "red": 0.25882354,
    "green": 0.52156866,
    "blue": 0.95686275,
}
# Порожні: C D F H I J K L M N (0-based). Дата лишається в A B E G O P Q R.
DAY_SEPARATOR_EMPTY_COLS = (2, 3, 5, 7, 8, 9, 10, 11, 12, 13)


def _parse_sheet_date(raw: str):
    text = str(raw or "").strip()
    try:
        return datetime.strptime(text, "%d.%m.%Y").date()
    except ValueError:
        return None


def day_separator_exists(ws: gspread.Worksheet, date_s: str) -> bool:
    """Чи вже є синій роздільник з цією датою (не чіпати чужі рядки)."""
    wanted = str(date_s or "").strip()
    if not wanted:
        return False
    for row in ws.get_all_values()[1:]:
        a = str(row[0]).strip() if row else ""
        b = str(row[1]).strip() if len(row) > 1 else ""
        if a == wanted and b == wanted:
            return True
    return False


def is_day_separator_row_values(row: list[Any] | None) -> bool:
    if not row:
        return False
    a = str(row[0]).strip() if row else ""
    b = str(row[1]).strip() if len(row) > 1 else ""
    return bool(a and a == b and _parse_sheet_date(a))


def list_day_separator_rows(ws: gspread.Worksheet) -> list[int]:
    """Рядки-роздільники (A=B=дата), 1-based."""
    out: list[int] = []
    for idx, row in enumerate(ws.get_all_values()[1:], start=2):
        if is_day_separator_row_values(row):
            out.append(idx)
    return out


def latest_day_separator_date(ws: gspread.Worksheet) -> str:
    """Остання дата синього роздільника (A=B=дд.мм.рррр)."""
    latest = ""
    latest_d = None
    for row in ws.get_all_values()[1:]:
        a = str(row[0]).strip() if row else ""
        b = str(row[1]).strip() if len(row) > 1 else ""
        if not a or a != b:
            continue
        parsed = _parse_sheet_date(a)
        if parsed is None:
            continue
        if latest_d is None or parsed > latest_d:
            latest_d = parsed
            latest = a
    return latest


def paint_day_separator_rows(ws: gspread.Worksheet, row_numbers: list[int]) -> int:
    """Повернути синю заливку A:R на рядки-роздільники."""
    nums = sorted({int(n) for n in row_numbers if n and int(n) >= 2})
    if not nums:
        return 0
    requests = [
        {
            "repeatCell": {
                "range": {
                    "sheetId": ws.id,
                    "startRowIndex": start - 1,
                    "endRowIndex": end,
                    "startColumnIndex": 0,
                    "endColumnIndex": SHEET_COL_COUNT,
                },
                "cell": {
                    "userEnteredFormat": {
                        "backgroundColor": DAY_SEPARATOR_BLUE,
                        "horizontalAlignment": "CENTER",
                        "textFormat": {"bold": True},
                    }
                },
                "fields": (
                    "userEnteredFormat.backgroundColor,"
                    "userEnteredFormat.horizontalAlignment,"
                    "userEnteredFormat.textFormat.bold"
                ),
            }
        }
        for start, end in _consecutive_row_spans(nums)
    ]
    try:
        chunk = 80
        for i in range(0, len(requests), chunk):
            ws.spreadsheet.batch_update({"requests": requests[i : i + chunk]})
    except Exception:
        logger.exception("failed to paint day separator rows %s", nums)
        return 0
    return len(nums)


def append_day_separator_row(ws: gspread.Worksheet, date_s: str) -> int:
    """Дописати в кінець синій рядок-роздільник (без зсуву інших замовлень)."""
    wanted = str(date_s or "").strip()
    if not wanted:
        return 0
    if day_separator_exists(ws, wanted):
        return 0
    start = _next_empty_block_start(ws, 1)
    values = [wanted] * SHEET_COL_COUNT
    for i in DAY_SEPARATOR_EMPTY_COLS:
        values[i] = ""
    ws.batch_update(
        [{"range": f"A{start}:R{start}", "values": [values]}],
        value_input_option="USER_ENTERED",
    )
    paint_day_separator_rows(ws, [start])
    logger.info("orders sheet day separator row=%s date=%s", start, wanted)
    return start


def _consecutive_row_spans(row_numbers: list[int]) -> list[tuple[int, int]]:
    """Inclusive 1-based (start, end) spans of consecutive rows."""
    nums = sorted({int(n) for n in row_numbers if int(n) >= 2})
    if not nums:
        return []
    spans: list[tuple[int, int]] = []
    start = prev = nums[0]
    for n in nums[1:]:
        if n == prev + 1:
            prev = n
            continue
        spans.append((start, prev))
        start = prev = n
    spans.append((start, prev))
    return spans


def _exclude_separator_rows(
    ws: gspread.Worksheet, row_numbers: list[int]
) -> list[int]:
    skip = set(list_day_separator_rows(ws))
    out: list[int] = []
    for raw in row_numbers or []:
        try:
            n = int(raw)
        except (TypeError, ValueError):
            continue
        if n not in skip:
            out.append(n)
    return out


def _paint_rows_white(ws: gspread.Worksheet, row_numbers: list[int]) -> None:
    """Нові рядки без заливки з рядка вище — завжди білий фон A:R."""
    spans = _consecutive_row_spans(_exclude_separator_rows(ws, row_numbers))
    if not spans:
        return
    requests = [
        {
            "repeatCell": {
                "range": {
                    "sheetId": ws.id,
                    "startRowIndex": start - 1,
                    "endRowIndex": end,
                    "startColumnIndex": 0,
                    "endColumnIndex": SHEET_COL_COUNT,
                },
                "cell": {
                    "userEnteredFormat": {
                        "backgroundColor": {"red": 1, "green": 1, "blue": 1}
                    }
                },
                "fields": "userEnteredFormat.backgroundColor",
            }
        }
        for start, end in spans
    ]
    try:
        ws.spreadsheet.batch_update({"requests": requests})
    except Exception:
        logger.exception("failed to paint new order rows white")


def paint_rows_red(ws: gspread.Worksheet, row_numbers: list[int]) -> None:
    """Червона заливка A:R. Чужі рядки не чіпає, рядки не зсуває."""
    paint_return_picked_rows(ws, row_numbers)


def blank_deleted_order_rows(
    storage: AppStorage, order: dict[str, Any] | None
) -> list[int]:
    """Очистити A:R рядків цього № (без зсуву) і залити червоним. B теж порожній."""
    if not order:
        return []
    if str(order.get("sheets_sync_status") or "").strip() == "skip_sheet":
        return []
    order_no = str(order.get("order_number") or "").strip()
    if not order_no:
        return []
    try:
        ws = _open_orders_worksheet(storage)
        row_numbers = owned_sheet_rows(ws, order_no)
        if not row_numbers:
            return []
        empty = [""] * SHEET_COL_COUNT
        ws.batch_update(
            [
                {"range": f"A{n}:R{n}", "values": [empty]}
                for n in row_numbers
            ],
            value_input_option="USER_ENTERED",
        )
        paint_rows_red(ws, row_numbers)
        logger.info(
            "orders sheet blank deleted order=%s rows=%s",
            order_no,
            row_numbers,
        )
        return row_numbers
    except Exception:
        logger.exception(
            "orders sheet blank deleted failed order=%s",
            order.get("order_number"),
        )
        return []


def restore_blanked_order_rows(
    storage: AppStorage,
    order: dict[str, Any] | None,
    *,
    catalog: Any = None,
    preferred_rows: list[int] | None = None,
) -> list[int]:
    """Записати замовлення назад: у збережені порожні рядки, інакше в кінець."""
    if not order or not order.get("id"):
        return []
    order_no = str(order.get("order_number") or "").strip()
    if not order_no:
        return []
    try:
        ws = _open_orders_worksheet(storage)
        built = build_sheet_rows(storage, order, catalog=catalog)
        if not built:
            return []
        by_row = _order_no_by_sheet_row(ws)
        reusable: list[int] = []
        for raw in preferred_rows or []:
            try:
                row = int(raw)
            except (TypeError, ValueError):
                continue
            have = str(by_row.get(row) or "").strip()
            if have and have != order_no:
                logger.error(
                    "orders sheet skip restore overwrite row=%s has %s want %s",
                    row,
                    have,
                    order_no,
                )
                continue
            reusable.append(row)
        owned = owned_sheet_rows(ws, order_no)
        for row in owned:
            if row not in reusable:
                reusable.append(row)
        need = len(built)
        take = reusable[:need]
        extra: list[int] = []
        if len(take) < need:
            extra = append_order_rows(ws, built[len(take) :], storage=storage)
            take = [*take, *extra]
        prefix = take[: need - len(extra)] if extra else take
        if prefix:
            # B може бути порожнім після blank — не через update_rows_values (там потрібен № в B).
            prefix_rows = [
                built[i] if i < len(built) else [""] * SHEET_COL_COUNT
                for i in range(len(prefix))
            ]
            ws.batch_update(
                [
                    {
                        "range": f"A{row_num}:R{row_num}",
                        "values": [prefix_rows[i]],
                    }
                    for i, row_num in enumerate(prefix)
                ],
                value_input_option="USER_ENTERED",
            )
            _paint_rows_white(ws, prefix)
            paint_qty_highlight_cells(
                ws,
                [
                    (row_num, prefix_rows[i][7] if len(prefix_rows[i]) > 7 else 1)
                    for i, row_num in enumerate(prefix)
                ],
            )
            paint_multi_item_ttn_cells(
                ws, _multi_item_ttn_flags(prefix, prefix_rows)
            )
            paint_status_n_cells(
                ws,
                [
                    (row_num, str(prefix_rows[i][13] if len(prefix_rows[i]) > 13 else ""))
                    for i, row_num in enumerate(prefix)
                ],
            )
            paint_settlement_q_cells(
                ws,
                [
                    (row_num, str(prefix_rows[i][16] if len(prefix_rows[i]) > 16 else ""))
                    for i, row_num in enumerate(prefix)
                ],
            )
        if take:
            paint_multi_item_ttn_cells(
                ws, [(row_num, len(built) > 1) for row_num in take]
            )
        logger.info(
            "orders sheet restore deleted order=%s rows=%s",
            order_no,
            take,
        )
        return take
    except Exception:
        logger.exception(
            "orders sheet restore deleted failed order=%s",
            order.get("order_number"),
        )
        return []


def paint_return_picked_rows(ws: gspread.Worksheet, row_numbers: list[int]) -> None:
    """Червона заливка A:R для рядків «ПОВЕРНЕННЯ ЗАБРАЛИ». Чужі рядки не чіпає."""
    spans = _consecutive_row_spans(_exclude_separator_rows(ws, row_numbers))
    if not spans:
        return
    requests = [
        {
            "repeatCell": {
                "range": {
                    "sheetId": ws.id,
                    "startRowIndex": start - 1,
                    "endRowIndex": end,
                    "startColumnIndex": 0,
                    "endColumnIndex": SHEET_COL_COUNT,
                },
                "cell": {
                    "userEnteredFormat": {
                        "backgroundColor": RETURN_PICKED_RED
                    }
                },
                "fields": "userEnteredFormat.backgroundColor",
            }
        }
        for start, end in spans
    ]
    try:
        chunk = 80
        for i in range(0, len(requests), chunk):
            ws.spreadsheet.batch_update({"requests": requests[i : i + chunk]})
    except Exception:
        logger.exception("failed to paint return-picked rows red")


def paint_return_picked_rows_matching_note(
    ws: gspread.Worksheet, row_numbers: list[int] | None = None
) -> int:
    wanted = {int(n) for n in (row_numbers or []) if n}
    notes = ws.col_values(COL_NOTE)
    rows = [
        idx
        for idx, val in enumerate(notes[1:], start=2)
        if _is_return_picked_note(val) and (not wanted or idx in wanted)
    ]
    paint_return_picked_rows(ws, rows)
    return len(rows)


_STATUS_N_GREEN = (0.776, 0.937, 0.808)  # #C6EFCE
_STATUS_N_RED = (1.0, 0.78, 0.808)  # #FFC7CE
_STATUS_N_WHITE = (1.0, 1.0, 1.0)
_STATUS_N_GREEN_MARKERS = (
    "в дорозі",
    "у дорозі",
    "в дороге",
    "на відділен",
    "на отделен",
    "у відділен",
    "прибув на",
    "прибыл на",
    "передано перевізнику",
    "передано кур",
    "видано кур",
    "прямує до",
    "у місті",
    "в городе",
    "на шляху",
    "на пути",
    "відправлення прийнято",
    "отправление принято",
    "доставляється",
    "передано до служби",
    "очікує в пункті",
    "видано одержувачу",
    "отриман",
    "получен",
    "виконан",
    "вручен",
    "прийняте у відділенні",
    "надходжен",
    "відправлено до",
    "відправлення посилки",
)


def status_n_fill_rgb(status: str) -> tuple[float, float, float]:
    """Колір заливки стовпця N: зелений = у дорозі, червоний = видалено."""
    st = str(status or "").casefold().strip()
    if not st:
        return _STATUS_N_WHITE
    if "видален" in st or "удален" in st:
        return _STATUS_N_RED
    if ("очікує" in st or "ожидает" in st) and ("отриман" in st or "получ" in st):
        return _STATUS_N_WHITE
    if any(word in st for word in _STATUS_N_GREEN_MARKERS):
        return _STATUS_N_GREEN
    return _STATUS_N_WHITE


def paint_status_n_cells(
    ws: gspread.Worksheet, row_statuses: list[tuple[int, str]]
) -> None:
    """Залити лише комірки N за статусом (зелений / червоний / білий)."""
    buckets: dict[tuple[float, float, float], list[int]] = {}
    for row_num, status in row_statuses:
        try:
            n = int(row_num)
        except (TypeError, ValueError):
            continue
        if n < 2:
            continue
        buckets.setdefault(status_n_fill_rgb(status), []).append(n)
    requests: list[dict[str, Any]] = []
    for (red, green, blue), rows in buckets.items():
        for start, end in _consecutive_row_spans(rows):
            requests.append(
                {
                    "repeatCell": {
                        "range": {
                            "sheetId": ws.id,
                            "startRowIndex": start - 1,
                            "endRowIndex": end,
                            "startColumnIndex": COL_STATUS - 1,
                            "endColumnIndex": COL_STATUS,
                        },
                        "cell": {
                            "userEnteredFormat": {
                                "backgroundColor": {
                                    "red": red,
                                    "green": green,
                                    "blue": blue,
                                }
                            }
                        },
                        "fields": "userEnteredFormat.backgroundColor",
                    }
                }
            )
    if not requests:
        return
    try:
        chunk = 80
        for i in range(0, len(requests), chunk):
            ws.spreadsheet.batch_update({"requests": requests[i : i + chunk]})
    except Exception:
        logger.exception("failed to paint status column N")


_QTY_YELLOW = (1.0, 0.937, 0.4)  # жовтий, якщо в замовленні більше 1 шт
_QTY_WHITE = (1.0, 1.0, 1.0)


def paint_qty_highlight_cells(
    ws: gspread.Worksheet, row_qtys: list[tuple[int, Any]]
) -> None:
    """Залити комірку «Кол-во» (H) жовтим, якщо кількість > 1."""
    yellow: list[int] = []
    white: list[int] = []
    for row_num, qty in row_qtys:
        try:
            n = int(row_num)
        except (TypeError, ValueError):
            continue
        if n < 2:
            continue
        if _qty_int(qty) > 1:
            yellow.append(n)
        else:
            white.append(n)
    requests: list[dict[str, Any]] = []
    for (red, green, blue), rows in (
        (_QTY_YELLOW, yellow),
        (_QTY_WHITE, white),
    ):
        for start, end in _consecutive_row_spans(rows):
            requests.append(
                {
                    "repeatCell": {
                        "range": {
                            "sheetId": ws.id,
                            "startRowIndex": start - 1,
                            "endRowIndex": end,
                            "startColumnIndex": COL_QTY - 1,
                            "endColumnIndex": COL_QTY,
                        },
                        "cell": {
                            "userEnteredFormat": {
                                "backgroundColor": {
                                    "red": red,
                                    "green": green,
                                    "blue": blue,
                                }
                            }
                        },
                        "fields": "userEnteredFormat.backgroundColor",
                    }
                }
            )
    if not requests:
        return
    try:
        chunk = 80
        for i in range(0, len(requests), chunk):
            ws.spreadsheet.batch_update({"requests": requests[i : i + chunk]})
    except Exception:
        logger.exception("failed to paint qty column H")


# Голубий для комірки ТТН, коли в одному номері замовлення кілька товарів.
_TTN_MULTI_BLUE = (0.643, 0.784, 0.941)
_TTN_MULTI_WHITE = (1.0, 1.0, 1.0)


def _multi_item_ttn_flags(
    row_numbers: list[int], rows: list[list[Any]]
) -> list[tuple[int, bool]]:
    """True, якщо цей рядок входить у замовлення з більш ніж одним товаром."""
    counts: dict[str, int] = {}
    keys: list[str] = []
    for row in rows:
        key = str(row[1] if len(row) > 1 else "").strip()
        keys.append(key)
        if key:
            counts[key] = counts.get(key, 0) + 1
    flags: list[tuple[int, bool]] = []
    for row_num, key in zip(row_numbers, keys):
        flags.append((row_num, bool(key) and counts.get(key, 0) > 1))
    return flags


def paint_multi_item_ttn_cells(
    ws: gspread.Worksheet, row_flags: list[tuple[int, bool]]
) -> None:
    """Залити «ТТН» (M) голубим, якщо в замовленні більше одного товару."""
    blue: list[int] = []
    white: list[int] = []
    for row_num, multi in row_flags:
        try:
            n = int(row_num)
        except (TypeError, ValueError):
            continue
        if n < 2:
            continue
        if multi:
            blue.append(n)
        else:
            white.append(n)
    requests: list[dict[str, Any]] = []
    for (red, green, blue_c), rows in (
        (_TTN_MULTI_BLUE, blue),
        (_TTN_MULTI_WHITE, white),
    ):
        for start, end in _consecutive_row_spans(rows):
            requests.append(
                {
                    "repeatCell": {
                        "range": {
                            "sheetId": ws.id,
                            "startRowIndex": start - 1,
                            "endRowIndex": end,
                            "startColumnIndex": COL_TTN - 1,
                            "endColumnIndex": COL_TTN,
                        },
                        "cell": {
                            "userEnteredFormat": {
                                "backgroundColor": {
                                    "red": red,
                                    "green": green,
                                    "blue": blue_c,
                                }
                            }
                        },
                        "fields": "userEnteredFormat.backgroundColor",
                    }
                }
            )
    if not requests:
        return
    try:
        chunk = 80
        for i in range(0, len(requests), chunk):
            ws.spreadsheet.batch_update({"requests": requests[i : i + chunk]})
    except Exception:
        logger.exception("failed to paint multi-item TTN column M")


def paint_multi_item_ttn_from_sheet(ws: gspread.Worksheet) -> int:
    """Підсвітити ТТН у вже записаних замовленнях з кількома товарами."""
    values = ws.get_all_values()
    groups: dict[str, list[int]] = {}
    for idx, row in enumerate(values[1:], start=2):
        if is_day_separator_row_values(row):
            continue
        order_no = str(row[1] if len(row) > 1 else "").strip()
        if not order_no:
            continue
        groups.setdefault(order_no, []).append(idx)
    flags = [
        (row_num, True)
        for rows in groups.values()
        if len(rows) > 1
        for row_num in rows
    ]
    paint_multi_item_ttn_cells(ws, flags)
    return len(flags)


def settlement_q_fill_rgb(text: str) -> tuple[float, float, float]:
    if str(text or "").strip().upper() == SETTLEMENT_ARCHIVED_LABEL:
        return (
            DAY_SEPARATOR_BLUE["red"],
            DAY_SEPARATOR_BLUE["green"],
            DAY_SEPARATOR_BLUE["blue"],
        )
    return (1.0, 1.0, 1.0)


def paint_settlement_q_cells(
    ws: gspread.Worksheet, row_texts: list[tuple[int, str]]
) -> None:
    """Синя заливка Q лише для «РОЗРАХОВАНІ»; інакше біла."""
    buckets: dict[tuple[float, float, float], list[int]] = {}
    for row_num, text in row_texts:
        try:
            n = int(row_num)
        except (TypeError, ValueError):
            continue
        if n < 2:
            continue
        buckets.setdefault(settlement_q_fill_rgb(text), []).append(n)
    requests: list[dict[str, Any]] = []
    for (red, green, blue), rows in buckets.items():
        for start, end in _consecutive_row_spans(rows):
            requests.append(
                {
                    "repeatCell": {
                        "range": {
                            "sheetId": ws.id,
                            "startRowIndex": start - 1,
                            "endRowIndex": end,
                            "startColumnIndex": COL_SETTLEMENT - 1,
                            "endColumnIndex": COL_SETTLEMENT,
                        },
                        "cell": {
                            "userEnteredFormat": {
                                "backgroundColor": {
                                    "red": red,
                                    "green": green,
                                    "blue": blue,
                                }
                            }
                        },
                        "fields": "userEnteredFormat.backgroundColor",
                    }
                }
            )
    if not requests:
        return
    try:
        chunk = 80
        for i in range(0, len(requests), chunk):
            ws.spreadsheet.batch_update({"requests": requests[i : i + chunk]})
    except Exception:
        logger.exception("failed to paint settlement column Q")


def paint_qty_column_from_sheet(ws: gspread.Worksheet) -> int:
    """Підсвітити всі наявні комірки H з кількістю > 1. Повертає їх число."""
    values = ws.col_values(COL_QTY)
    pairs = [
        (i + 1, v)
        for i, v in enumerate(values)
        if i >= 1 and _qty_int(v) > 1
    ]
    paint_qty_highlight_cells(ws, pairs)
    return len(pairs)


def update_rows_values(
    ws: gspread.Worksheet,
    row_numbers: list[int],
    rows: list[list[Any]],
    *,
    order_number: str = "",
) -> None:
    if not row_numbers or not rows:
        return
    wanted = str(order_number or "").strip()
    if not wanted and rows and len(rows[0]) > 1:
        wanted = str(rows[0][1] or "").strip()
    safe_rows = owned_sheet_rows(ws, wanted, row_numbers) if wanted else []
    if not safe_rows:
        logger.error(
            "orders sheet refuse update: no owned rows for %s candidates=%s",
            wanted,
            row_numbers,
        )
        return
    data = []
    for row_num, values in zip(safe_rows, rows):
        data.append(
            {
                "range": f"A{row_num}:R{row_num}",
                "values": [values],
            }
        )
    leftover = safe_rows[len(rows) :]
    for row_num in leftover:
        data.append(
            {
                "range": f"E{row_num}:J{row_num}",
                "values": [["", "", "", "", "", ""]],
            }
        )
        data.append(
            {
                "range": f"O{row_num}",
                "values": [["видалено з замовлення"]],
            }
        )
    ws.batch_update(data, value_input_option="USER_ENTERED")
    qty_pairs: list[tuple[int, Any]] = []
    for row_num, values in zip(safe_rows, rows):
        qty_pairs.append((row_num, values[7] if len(values) > 7 else 1))
    qty_pairs.extend((row_num, 0) for row_num in leftover)
    paint_qty_highlight_cells(ws, qty_pairs)
    paint_multi_item_ttn_cells(ws, _multi_item_ttn_flags(safe_rows, rows))
    paint_multi_item_ttn_cells(ws, [(row_num, False) for row_num in leftover])
    paint_settlement_q_cells(
        ws,
        [
            (row_num, str(values[16] if len(values) > 16 else ""))
            for row_num, values in zip(safe_rows, rows)
        ],
    )
    picked = [
        row_num
        for row_num, values in zip(safe_rows, rows)
        if _is_return_picked_note(values[14] if len(values) > 14 else "")
    ]
    paint_return_picked_rows(ws, picked)


def replace_order_rows(
    ws: gspread.Worksheet,
    existing: list[int],
    rows: list[list[Any]],
) -> list[int]:
    """Перезаписати замовлення в тих самих рядках таблиці.

    Колонки J / P / Q (дроп-ціна, чек, розрахунок) зберігаємо, якщо вже заповнені.
    Якщо позицій стало більше — зайві рядки в кінець листа.
    Якщо менше — зайві старі рядки очищаємо повністю.
    """
    if not rows:
        return []
    order_no = str(rows[0][1] if rows and len(rows[0]) > 1 else "").strip()
    existing = owned_sheet_rows(ws, order_no, [int(n) for n in existing if n])
    if not existing:
        return append_order_rows(ws, rows)
    patched = [list(r) for r in rows]
    for r in patched:
        while len(r) < 18:
            r.append("")

    keep = min(len(existing), len(patched))
    if keep:
        fetched = ws.batch_get([f"A{n}:R{n}" for n in existing[:keep]])
        for i, block in enumerate(fetched):
            old = block[0] if block else []
            while len(old) < 18:
                old.append("")
            for col in (9, 15, 16):
                new_s = str(patched[i][col] or "").strip()
                old_s = str(old[col] or "").strip()
                if col == 16 and (
                    new_s == SETTLEMENT_ARCHIVED_LABEL
                    or old_s == SETTLEMENT_ARCHIVED_LABEL
                ):
                    continue
                if old_s:
                    patched[i][col] = old[col]

    written: list[int] = []
    if existing:
        update_rows_values(
            ws, existing[:keep], patched[:keep], order_number=order_no
        )
        written.extend(existing[:keep])
        paint_status_n_cells(
            ws,
            [(existing[i], str(patched[i][13] or "")) for i in range(keep)],
        )
        paint_return_picked_rows(
            ws,
            [
                existing[i]
                for i in range(keep)
                if _is_return_picked_note(
                    patched[i][14] if len(patched[i]) > 14 else ""
                )
            ],
        )
        leftover = owned_sheet_rows(ws, order_no, existing[keep:])
        if leftover:
            ws.batch_update(
                [
                    {"range": f"A{n}:R{n}", "values": [[""] * 18]}
                    for n in leftover
                ],
                value_input_option="USER_ENTERED",
            )
            paint_qty_highlight_cells(ws, [(n, 0) for n in leftover])
            paint_multi_item_ttn_cells(ws, [(n, False) for n in leftover])
            paint_settlement_q_cells(ws, [(n, "") for n in leftover])
    if len(patched) > keep:
        written.extend(append_order_rows(ws, patched[keep:]))
    if written:
        paint_multi_item_ttn_cells(
            ws, [(row_num, len(patched) > 1) for row_num in written]
        )
    return written


def update_lifecycle_columns(
    ws: gspread.Worksheet,
    row_numbers: list[int],
    *,
    ttn: str,
    status: str,
    note: str,
    settlement: str,
    order_number: str = "",
) -> None:
    if not row_numbers:
        return
    wanted = str(order_number or "").strip()
    if wanted:
        row_numbers = owned_sheet_rows(ws, wanted, row_numbers)
    if not row_numbers:
        logger.error(
            "orders sheet refuse lifecycle update for %s",
            wanted or "(empty)",
        )
        return
    data = []
    for row_num in row_numbers:
        data.extend(
            [
                {"range": f"M{row_num}", "values": [[ttn]]},
                {"range": f"N{row_num}", "values": [[status]]},
                {"range": f"O{row_num}", "values": [[note]]},
                {"range": f"Q{row_num}", "values": [[settlement]]},
            ]
        )
    ws.batch_update(data, value_input_option="USER_ENTERED")
    paint_status_n_cells(ws, [(n, status) for n in row_numbers])
    paint_settlement_q_cells(ws, [(n, settlement) for n in row_numbers])
    if _is_return_picked_note(note):
        paint_return_picked_rows(ws, row_numbers)


def sync_archived_settlement_to_sheet(
    storage: AppStorage,
    order: dict[str, Any] | None,
    *,
    archived: bool,
) -> None:
    """Лише Q цього №/ТТН: «РОЗРАХОВАНІ» + синя заливка. Новий рядок не створює."""
    if order:
        sync_archived_settlements_batch(storage, [order], archived=archived)


def sync_archived_settlements_batch(
    storage: AppStorage,
    orders: list[dict[str, Any]],
    *,
    archived: bool,
) -> int:
    """Один прохід по листу: Q для всіх переданих замовлень. Нові рядки не створює."""
    todo: list[tuple[str, str, str]] = []
    for order in orders or []:
        if not order:
            continue
        if str(order.get("sheets_sync_status") or "").strip() == "skip_sheet":
            continue
        order_no = str(order.get("order_number") or "").strip()
        if not order_no:
            continue
        payload = order.get("payload") if isinstance(order.get("payload"), dict) else {}
        ttn = str(order.get("ttn_number") or payload.get("ttn_number") or "").strip()
        text = (
            SETTLEMENT_ARCHIVED_LABEL
            if archived
            else sheet_settlement_label(storage, order)
        )
        todo.append((order_no, ttn, text))
    if not todo:
        return 0
    try:
        ws = _open_orders_worksheet(storage)
        index = _order_no_by_sheet_row(ws)
        ttn_col = ws.col_values(COL_TTN)
        row_texts: list[tuple[int, str]] = []
        seen: set[int] = set()
        for order_no, ttn, text in todo:
            rows = [row for row, no in index.items() if no == order_no]
            ttn_key = _sheet_ttn_key(ttn)
            if ttn_key and rows:
                matched = []
                for row in rows:
                    cell = ttn_col[row - 1] if row - 1 < len(ttn_col) else ""
                    if _sheet_ttn_key(cell) == ttn_key:
                        matched.append(row)
                rows = matched or rows
            if not rows:
                logger.warning(
                    "orders sheet skip archive Q: no B/M row order=%s ttn=%s",
                    order_no,
                    ttn,
                )
                continue
            for row in rows:
                if row in seen:
                    continue
                seen.add(row)
                row_texts.append((row, text))
        if not row_texts:
            return 0
        ws.batch_update(
            [{"range": f"Q{n}", "values": [[text]]} for n, text in row_texts],
            value_input_option="USER_ENTERED",
        )
        paint_settlement_q_cells(ws, row_texts)
        paint_return_picked_rows_matching_note(
            ws, [n for n, _ in row_texts]
        )
        logger.info(
            "orders sheet archive Q batch rows=%s orders=%s archived=%s",
            [n for n, _ in row_texts],
            len(todo),
            archived,
        )
        return len(row_texts)
    except Exception:
        logger.exception("orders sheet archive Q batch failed")
        return 0


def mark_sheet_return_picked(storage: AppStorage, order_number: str) -> int:
    """O = «ПОВЕРНЕННЯ ЗАБРАЛИ» для рядка таблиці. Баланс і склад не чіпає."""
    order_no = str(order_number or "").strip()
    if not order_no or len(order_no) > 64:
        return 0
    try:
        ws = _open_orders_worksheet(storage)
        row_numbers = find_sheet_rows_by_order_number(ws, order_no)
        if not row_numbers:
            return 0
        ws.batch_update(
            [
                {"range": f"O{n}", "values": [[RETURN_PICKED_NOTE]]}
                for n in row_numbers
            ],
            value_input_option="USER_ENTERED",
        )
        paint_return_picked_rows(ws, row_numbers)
        logger.info(
            "orders sheet archive return order=%s rows=%s",
            order_no,
            row_numbers,
        )
        return len(row_numbers)
    except Exception:
        logger.exception("orders sheet archive return failed order=%s", order_no)
        return 0


def sync_return_picked_to_sheet(
    storage: AppStorage,
    order: dict[str, Any] | None,
) -> int:
    """O = «ПОВЕРНЕННЯ ЗАБРАЛИ» + червоний рядок. Новий рядок не створює."""
    if not order or not order_return_picked(order):
        return 0
    if str(order.get("sheets_sync_status") or "").strip() == "skip_sheet":
        return 0
    order_no = str(order.get("order_number") or "").strip()
    if not order_no:
        return 0
    payload = order.get("payload") if isinstance(order.get("payload"), dict) else {}
    ttn = str(order.get("ttn_number") or payload.get("ttn_number") or "").strip()
    try:
        ws = _open_orders_worksheet(storage)
        row_numbers = find_sheet_rows_by_order_and_ttn(ws, order_no, ttn)
        if not row_numbers:
            logger.warning(
                "orders sheet skip return picked: no B/M row order=%s ttn=%s",
                order_no,
                ttn,
            )
            return 0
        ws.batch_update(
            [
                {"range": f"O{n}", "values": [[RETURN_PICKED_NOTE]]}
                for n in row_numbers
            ],
            value_input_option="USER_ENTERED",
        )
        paint_return_picked_rows(ws, row_numbers)
        logger.info(
            "orders sheet return picked order=%s rows=%s",
            order_no,
            row_numbers,
        )
        return len(row_numbers)
    except Exception:
        logger.exception(
            "orders sheet return picked failed order=%s", order.get("order_number")
        )
        return 0


def backfill_archived_settlements_to_sheet(
    storage: AppStorage, *, limit: int = 500
) -> dict[str, int]:
    """Дописати Q «РОЗРАХОВАНІ» для вже архівованих (без нових рядків)."""
    orders = storage.list_orders_owner_archived(limit=limit)
    written = sync_archived_settlements_batch(storage, orders, archived=True)
    return {"orders": len(orders), "rows": written}


def sync_order_to_sheet(
    storage: AppStorage,
    order: dict[str, Any] | None,
    *,
    catalog: Any = None,
    full: bool = False,
) -> dict[str, Any] | None:
    """
    Записати / оновити замовлення в Sheet.
    full=True — перезаписати всі 18 колонок (create / edit cart).
    full=False — якщо рядки вже є, оновити ТТН/статус/примітку/розрахунок.
    """
    if not order or not order.get("id"):
        return order
    sync_flag = str(order.get("sheets_sync_status") or "pending").strip()
    if sync_flag == "skip_sheet":
        logger.info(
            "orders sheet skip %s order=%s",
            sync_flag,
            order.get("order_number"),
        )
        return order

    payload = order.get("payload") or {}
    existing_meta = payload.get("sheets_rows") if isinstance(payload.get("sheets_rows"), list) else []
    stored_rows = [
        int(x.get("row"))
        for x in existing_meta
        if isinstance(x, dict) and str(x.get("row") or "").isdigit()
    ]

    try:
        ws = _open_orders_worksheet(storage)
        built = build_sheet_rows(storage, order, catalog=catalog)
        if not built:
            storage.update_order_flags(int(order["id"]), sheets_sync_status="synced")
            return order

        # Тільки рядки з цим № у колонці B. sheets_rows — ніколи як адреса запису.
        order_no = str(order.get("order_number") or "")
        row_numbers = owned_sheet_rows(ws, order_no)
        if stored_rows and set(stored_rows) != set(row_numbers):
            logger.warning(
                "orders sheet ignore stale cache order=%s stored=%s live=%s",
                order_no,
                stored_rows,
                row_numbers,
            )

        if not row_numbers:
            if not full:
                logger.warning(
                    "orders sheet skip resurrect order=%s (no B row, lifecycle only)",
                    order_no,
                )
                return order
            row_numbers = append_order_rows(ws, built, storage=storage)
            meta = []
            cart = (order.get("payload") or {}).get("cart") or []
            for i, row_num in enumerate(row_numbers):
                item = cart[i] if i < len(cart) and isinstance(cart[i], dict) else {}
                code = str(item.get("code") or "")
                color = str(item.get("color") or "")
                if not code and i < len(built):
                    code = str(built[i][5] or "")
                if not color and i < len(built):
                    color = str(built[i][6] or "")
                meta.append({"row": row_num, "code": code, "color": color})
            order = _save_sheet_meta(
                storage, order, sheet_rows=meta, sync_status="synced"
            )
            logger.info(
                "orders sheet append order=%s rows=%s",
                order.get("order_number") if order else "",
                row_numbers,
            )
            return order

        if full or len(row_numbers) != len(built):
            # дописуємо зайві рядки кошика; зайві старі — чистимо в update_rows_values
            if len(built) > len(row_numbers):
                extra = append_order_rows(ws, built[len(row_numbers) :], storage=storage)
                row_numbers = [*row_numbers, *extra]
            update_rows_values(ws, row_numbers, built, order_number=order_no)
        else:
            update_lifecycle_columns(
                ws,
                row_numbers,
                ttn=str(built[0][12] if built else ""),
                status=str(built[0][13] if built else ""),
                note=str(built[0][14] if built else ""),
                settlement=str(built[0][16] if built else ""),
                order_number=order_no,
            )

        cart = (order.get("payload") or {}).get("cart") or []
        meta = []
        usable = row_numbers[: max(len(built), 1)]
        for i, row_num in enumerate(usable):
            item = cart[i] if i < len(cart) and isinstance(cart[i], dict) else {}
            code = str(item.get("code") or "")
            color = str(item.get("color") or "")
            if not code and i < len(built):
                code = str(built[i][5] or "")
            if not color and i < len(built):
                color = str(built[i][6] or "")
            meta.append({"row": row_num, "code": code, "color": color})
        order = _save_sheet_meta(
            storage, order, sheet_rows=meta, sync_status="synced"
        )
        logger.info(
            "orders sheet update order=%s rows=%s full=%s",
            order.get("order_number") if order else "",
            row_numbers,
            full,
        )
        return order
    except Exception:
        logger.exception(
            "orders sheet sync failed order=%s", order.get("order_number")
        )
        try:
            storage.update_order_flags(int(order["id"]), sheets_sync_status="pending")
        except Exception:
            pass
        return storage.get_order(int(order["id"])) or order


def sync_order_by_id(
    storage: AppStorage,
    order_id: int,
    *,
    catalog: Any = None,
    full: bool = False,
) -> dict[str, Any] | None:
    order = storage.get_order(int(order_id))
    if not order:
        return None
    return sync_order_to_sheet(storage, order, catalog=catalog, full=full)


def run_pending_orders_sheet_sync(
    storage: AppStorage,
    *,
    catalog: Any = None,
    limit: int = 40,
) -> dict[str, int]:
    """Ретрай для sheets_sync_status=pending і старих hold_pdf."""
    pending = storage.list_orders_by_sheets_sync_status("pending", limit=limit)
    held = storage.list_orders_by_sheets_sync_status("hold_pdf", limit=limit)
    orders = list(pending) + list(held)
    stats = {"checked": len(orders), "synced": 0, "errors": 0, "skipped": 0}
    for order in orders:
        if str(order.get("sheets_sync_status") or "") == "hold_pdf":
            storage.merge_order_payload(
                int(order["id"]),
                {
                    "ttn_pdf_hold": False,
                    "ttn_pdf_ok": True,
                    "ttn_pdf_check_message": "OK",
                },
            )
            storage.update_order_flags(int(order["id"]), sheets_sync_status="pending")
            order = storage.get_order(int(order["id"])) or order
        before = str(order.get("sheets_sync_status") or "")
        saved = sync_order_to_sheet(storage, order, catalog=catalog, full=True)
        after = str((saved or order).get("sheets_sync_status") or "")
        if after == "synced":
            stats["synced"] += 1
        elif after == before:
            stats["errors"] += 1
    return stats
