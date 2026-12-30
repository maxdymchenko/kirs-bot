"""Звірка номера ТТН/RMP у PDF-етикетці з номером у замовленні."""

from __future__ import annotations

import base64
import io
import logging
import re
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from bot.accounts import AppStorage

logger = logging.getLogger(__name__)

_RMP_RE = re.compile(r"(RMP-\d{6,20})", re.IGNORECASE)
_ROZETKA_PREFIXED_RE = re.compile(r"\b([A-Z]{2,5}-?\d{6,20})\b", re.IGNORECASE)
_ROZETKA_NUMDASH_RE = re.compile(r"(?<!\d)(\d{2,4}-\d{5,20})(?!\d)")
_NP_GROUPED_RE = re.compile(
    r"(?<!\d)(\d{4}(?:[\s\-]+\d{4}){2}[\s\-]+\d{2,4})(?!\d)"
)
_NP_COMPACT_RE = re.compile(r"(?<!\d)(\d{13,14})(?!\d)")
_NP_PREFIXES = ("204", "205", "206", "207", "208", "590", "591")
_DATE_PREFIX_RE = re.compile(r"^20(2[0-9]|3[0-9])(0[1-9]|1[0-2])")
_MEEST_RE = re.compile(r"meest", re.IGNORECASE)
_MAX_PDF_BYTES = 2_500_000


def _digits_only(value: str) -> str:
    return re.sub(r"\D+", "", str(value or ""))


def _looks_like_np_en(digits: str) -> bool:
    raw = _digits_only(digits)
    if not (13 <= len(raw) <= 14):
        return False
    if _DATE_PREFIX_RE.match(raw):
        return False
    return raw.startswith(_NP_PREFIXES)


def decode_pdf_base64(raw: str) -> bytes:
    s = str(raw or "").strip()
    if not s:
        raise ValueError("Порожній PDF")
    if "," in s and s.lower().startswith("data:"):
        s = s.split(",", 1)[1]
    s = re.sub(r"\s+", "", s)
    try:
        data = base64.b64decode(s, validate=False)
    except Exception as exc:
        raise ValueError("Некоректний PDF (base64)") from exc
    if len(data) > _MAX_PDF_BYTES:
        raise ValueError("PDF занадто великий (макс. ~2.5 МБ)")
    if not data.startswith(b"%PDF"):
        raise ValueError("Файл не схожий на PDF")
    return data


def waybill_alnum(value: str) -> str:
    """Лише літери й цифри, без пробілів і дефісів."""
    return re.sub(r"[^A-Za-z0-9]", "", str(value or "")).upper()


def sanitize_rozetka_waybill(value: str) -> str:
    """Як ввів дроппер: літери/цифри/дефіс, без примусового RMP-."""
    compact = re.sub(r"\s+", "", str(value or "")).upper()
    compact = re.sub(r"[^A-Z0-9\-]", "", compact)
    compact = re.sub(r"-{2,}", "-", compact).strip("-")
    return compact


def is_plausible_rozetka_waybill(value: str) -> bool:
    text = sanitize_rozetka_waybill(value)
    digits = _digits_only(text)
    alnum = waybill_alnum(text)
    return 6 <= len(digits) <= 20 and 6 <= len(alnum) <= 28 and bool(text)


def looks_like_rozetka_ttn(value: str) -> bool:
    text = sanitize_rozetka_waybill(value)
    if not text:
        return False
    if text.startswith(("RMP-", "PRM-")):
        return True
    if re.fullmatch(r"[A-Z]{2,5}-?\d{6,20}", text):
        return True
    if re.fullmatch(r"\d{2,4}-\d{5,20}", text):
        return True
    return False


def waybills_match_exact(typed: str, found: str) -> bool:
    """Кожна літера й цифра має збігатися (дефіси/пробіли ігноруємо)."""
    a, b = waybill_alnum(typed), waybill_alnum(found)
    return bool(a) and a == b


def pdf_contains_exact_waybill(
    pdf_bytes: bytes, typed: str, filename: str = ""
) -> bool:
    key = waybill_alnum(typed)
    if len(key) < 6:
        return False
    pattern = r"[^A-Za-z0-9]*".join(re.escape(ch) for ch in key)
    wrapped = re.compile(rf"(?<![A-Za-z0-9]){pattern}(?![A-Za-z0-9])", re.I)
    blobs: list[str] = [str(filename or "")]
    try:
        from pypdf import PdfReader

        reader = PdfReader(io.BytesIO(pdf_bytes))
        for page in reader.pages:
            try:
                blobs.append(page.extract_text() or "")
            except Exception:
                logger.debug("pypdf exact-waybill page failed", exc_info=True)
    except Exception:
        logger.debug("pypdf exact-waybill read failed", exc_info=True)
    try:
        blobs.append(pdf_bytes.decode("latin-1", errors="ignore"))
    except Exception:
        pass
    return any(wrapped.search(blob or "") for blob in blobs)


def _normalize_rozetka_waybill(value: str) -> str:
    return sanitize_rozetka_waybill(value)


def normalize_waybill(value: str, carrier: str = "") -> str:
    raw = str(value or "").strip()
    carrier = str(carrier or "").strip().lower()
    from bot.ukrposhta_tracking import (
        is_s10_barcode,
        is_ukrposhta_carrier,
        sanitize_ukrposhta_barcode,
    )

    if is_ukrposhta_carrier(carrier) or (
        is_s10_barcode(raw) and carrier not in {"rozetka", "nova_poshta", "np"}
    ):
        return sanitize_ukrposhta_barcode(raw)
    if carrier == "rozetka" or looks_like_rozetka_ttn(raw):
        return sanitize_rozetka_waybill(raw)
    digits = _digits_only(raw)
    if len(digits) > 14 and digits.startswith(_NP_PREFIXES):
        return digits[:14]
    if len(digits) >= 14:
        return digits[:14] if len(digits) == 14 else digits[-14:]
    return digits


def _np_label_number(digits: str) -> bool:
    """Окремий номер ЕН на етикетці: рівно 14 цифр, не фрагмент довшого."""
    raw = _digits_only(digits)
    return len(raw) == 14 and _looks_like_np_en(raw)


def _np_numbers_match(expected: str, found: str) -> bool:
    """Усі 14 цифр мають збігатися. Кусок довшого номера — ні."""
    a = _digits_only(expected)
    b = _digits_only(found)
    return _np_label_number(a) and a == b


def _pick_official_np(typed: str, found: list[str]) -> str:
    wanted = _digits_only(typed)
    for item in found:
        if _digits_only(item) == wanted:
            return wanted
    return wanted


def _add_unique(found: list[str], seen: set[str], value: str) -> None:
    val = str(value or "").strip()
    if not val or val in seen:
        return
    seen.add(val)
    found.append(val)


def _remember_np_number(found: list[str], seen: set[str], digits: str) -> None:
    """14 цифр як є, або перші 14, якщо до номера прилипла ще 1–4 цифри."""
    raw = _digits_only(digits)
    if _np_label_number(raw):
        _add_unique(found, seen, raw)
        return
    if 15 <= len(raw) <= 18 and raw.startswith(_NP_PREFIXES):
        head = raw[:14]
        if _np_label_number(head):
            _add_unique(found, seen, head)


def _collect_np_from_text(text: str, found: list[str], seen: set[str]) -> None:
    """Номер ЕН: окремі 14 цифр або початок трохи довшого числа на етикетці.

    pypdf часто склеює номер із сусідньою цифрою («місць», штрихкод).
    Середину довгого числа не беремо.
    """
    for m in _NP_GROUPED_RE.finditer(text):
        _remember_np_number(found, seen, _digits_only(m.group(1)))
    compact = re.sub(r"(?<=\d)[\s\-]+(?=\d)", "", text)
    for m in _NP_COMPACT_RE.finditer(compact):
        _remember_np_number(found, seen, m.group(1))
    for m in re.finditer(r"(?<!\d)(\d{15,18})(?!\d)", compact):
        _remember_np_number(found, seen, m.group(1))


def _collect_np_from_filename(name: str, found: list[str], seen: set[str]) -> None:
    raw = str(name or "").strip()
    if not raw:
        return
    _collect_np_from_text(raw, found, seen)
    digits = _digits_only(raw)
    if _np_label_number(digits):
        _add_unique(found, seen, digits)


def pdf_belongs_to_order(order: dict[str, Any], pdf_bytes: bytes) -> bool:
    """Чи можна віддати цей PDF як етикетку замовлення.

    Закріплений файл звіряємо за контрольною сумою. Для старих файлів без неї
    відхиляємо етикетку, на якій прочитано номер іншої ТТН.
    """
    if not order or not pdf_bytes:
        return False
    payload = order.get("payload") if isinstance(order.get("payload"), dict) else {}
    ttn = str(order.get("ttn_number") or payload.get("ttn_number") or "").strip()
    expected_hash = str(payload.get("ttn_pdf_sha256") or "").strip()
    if expected_hash:
        from bot.accounts import canonical_ttn_key
        from bot.ttn_store import pdf_sha256

        if pdf_sha256(pdf_bytes) != expected_hash:
            return False
        bound_ttn = str(payload.get("ttn_pdf_bound_ttn") or "").strip()
        if not bound_ttn or canonical_ttn_key(bound_ttn) == canonical_ttn_key(ttn):
            return True
    if not ttn:
        return True
    check = verify_ttn_pdf(
        pdf_bytes=pdf_bytes,
        ttn_number=ttn,
        carrier=str(payload.get("own_ttn_carrier") or "").strip(),
    )
    if check.get("ok"):
        return True
    return not check.get("found")


def pdf_has_meest_mark(pdf_bytes: bytes | None) -> bool:
    """Чи етикетка Rozetka з відправкою через склад Meest (текст/URL у PDF)."""
    if not pdf_bytes:
        return False
    texts: list[str] = []
    try:
        from pypdf import PdfReader

        reader = PdfReader(io.BytesIO(pdf_bytes))
        for page in reader.pages:
            try:
                texts.append(page.extract_text() or "")
            except Exception:
                logger.debug("pypdf meest page extract failed", exc_info=True)
    except Exception:
        logger.debug("pypdf meest read failed", exc_info=True)
    blob = "\n".join(texts)
    if blob and _MEEST_RE.search(blob):
        return True
    try:
        raw_blob = pdf_bytes.decode("latin-1", errors="ignore")
    except Exception:
        raw_blob = ""
    return bool(raw_blob and _MEEST_RE.search(raw_blob))


def order_meest_label(order: dict[str, Any] | None) -> bool:
    payload = (order or {}).get("payload") if isinstance((order or {}).get("payload"), dict) else {}
    if payload.get("meest_label") is True:
        return True
    if (order or {}).get("meest_label") is True:
        return True
    return False


def _order_looks_like_rozetka_label(order: dict[str, Any] | None) -> bool:
    row = order or {}
    payload = row.get("payload") if isinstance(row.get("payload"), dict) else {}
    carr = str(payload.get("own_ttn_carrier") or "").strip().lower()
    ttn = str(row.get("ttn_number") or payload.get("ttn_number") or "")
    return carr == "rozetka" or looks_like_rozetka_ttn(ttn)


def maybe_backfill_meest_label(
    storage: "AppStorage",
    order: dict[str, Any],
) -> bool:
    """Якщо флаг ще не записаний — прочитати локальний PDF і зберегти meest_label."""
    payload = order.get("payload") if isinstance(order.get("payload"), dict) else {}
    if "meest_label" in payload:
        marked = bool(payload.get("meest_label"))
        order["meest_label"] = marked
        return marked
    if not _order_looks_like_rozetka_label(order):
        order["meest_label"] = False
        return False
    path = str(payload.get("ttn_pdf_local_abs") or payload.get("ttn_pdf_local_path") or "").strip()
    if not path:
        order["meest_label"] = False
        return False
    try:
        from bot.ttn_store import read_pdf_bytes

        raw = read_pdf_bytes(path)
        marked = pdf_has_meest_mark(raw)
    except Exception:
        logger.debug("meest backfill pdf read failed", exc_info=True)
        order["meest_label"] = False
        return False
    try:
        storage.merge_order_payload(int(order["id"]), {"meest_label": marked})
        payload["meest_label"] = marked
    except Exception:
        logger.debug("meest backfill save failed", exc_info=True)
    order["payload"] = payload
    order["meest_label"] = marked
    return marked


def enrich_orders_meest_label(
    storage: "AppStorage",
    items: list[dict[str, Any]],
    *,
    max_scans: int = 20,
) -> list[dict[str, Any]]:
    """Додати meest_label у список замовлень; за потреби — разово з локального PDF."""
    scans = 0
    out: list[dict[str, Any]] = []
    for row in items:
        item = dict(row)
        payload = item.get("payload") if isinstance(item.get("payload"), dict) else {}
        if "meest_label" not in payload and _order_looks_like_rozetka_label(item):
            path = str(
                payload.get("ttn_pdf_local_abs")
                or payload.get("ttn_pdf_local_path")
                or ""
            ).strip()
            if path and scans < max_scans:
                maybe_backfill_meest_label(storage, item)
                scans += 1
        item["meest_label"] = order_meest_label(item)
        out.append(item)
    return out


def _collect_rozetka_from_text(text: str, found: list[str], seen: set[str]) -> None:
    blob = str(text or "")
    for m in _ROZETKA_PREFIXED_RE.finditer(blob):
        _add_unique(found, seen, sanitize_rozetka_waybill(m.group(1)))
    for m in _ROZETKA_NUMDASH_RE.finditer(blob):
        _add_unique(found, seen, sanitize_rozetka_waybill(m.group(1)))
    for m in _RMP_RE.finditer(blob):
        _add_unique(found, seen, sanitize_rozetka_waybill(m.group(1)))


_UA_PHONE_RE = re.compile(
    r"(?<!\d)(?:\+?\s*38[\s\-()]*)?"
    r"(0[\s\-()]*\d{2}[\s\-()]*\d{3}[\s\-()]*\d{2}[\s\-()]*\d{2})(?!\d)"
)


def _normalize_ua_phone(raw: str) -> str:
    """Телефон клієнта → 380XXXXXXXXX або порожньо."""
    digits = re.sub(r"\D", "", str(raw or ""))
    if not digits:
        return ""
    if digits.startswith("380"):
        body = digits[3:]
        if len(body) >= 9:
            return "380" + body[-9:]
        return ""
    if digits.startswith("0") and len(digits) >= 10:
        return "380" + digits[1:10]
    if len(digits) >= 9:
        return "380" + digits[-9:]
    return ""


def _phones_in_text(text: str) -> list[str]:
    found: list[str] = []
    seen: set[str] = set()
    for match in _UA_PHONE_RE.finditer(str(text or "")):
        normalized = _normalize_ua_phone(match.group(0))
        if not normalized or normalized in seen:
            continue
        seen.add(normalized)
        found.append(normalized)
    return found


def extract_recipient_phones(text: str) -> list[str]:
    """Телефони одержувача з текстового шару етикетки.

    Якщо на етикетці є блок «Одержувач», беремо лише його — телефон
    відправника не підтверджує замовлення. Без заголовка залишаються
    всі телефони, які вдалося прочитати.
    """
    blob = str(text or "")
    headers = list(_RECIPIENT_HEADER_RE.finditer(blob))
    if not headers:
        return _phones_in_text(blob)
    start = headers[0].end()
    end = len(blob)
    for sender in _SENDER_HEADER_RE.finditer(blob):
        if sender.start() > headers[0].start():
            end = sender.start()
            break
    return _phones_in_text(blob[start:end])


def _label_text_has_waybill(text: str, typed: str) -> bool:
    key = waybill_alnum(typed)
    if len(key) < 6:
        return False
    pattern = r"[^A-Za-z0-9]*".join(re.escape(ch) for ch in key)
    wrapped = re.compile(rf"(?<![A-Za-z0-9]){pattern}(?![A-Za-z0-9])", re.I)
    return bool(wrapped.search(str(text or "")))


def _candidates_from_label_text(text: str) -> list[str]:
    """Номери тільки з тексту етикетки, без імені файлу і сирих байтів PDF."""
    found: list[str] = []
    seen: set[str] = set()
    blob = str(text or "")
    _collect_rozetka_from_text(blob, found, seen)
    _collect_np_from_text(blob, found, seen)
    return found


def _format_ua_phone(digits: str) -> str:
    raw = str(digits or "").strip()
    if len(raw) == 12 and raw.startswith("380"):
        return "+" + raw
    return raw or "—"


def _check_label_phone(text: str, phone: str) -> dict[str, Any]:
    expected = _normalize_ua_phone(phone)
    found = extract_recipient_phones(text)
    if not expected:
        return {
            "ok": False,
            "expected": "",
            "found": found,
            "message": "Вкажіть номер телефону клієнта",
        }
    if not found:
        return {
            "ok": False,
            "expected": expected,
            "found": [],
            "message": (
                "Не вдалося прочитати телефон одержувача з етикетки. "
                "Прикріпіть оригінальну етикетку 100×100 (текст/вектор), не скан-фото."
            ),
        }
    if expected in found:
        return {
            "ok": True,
            "expected": expected,
            "found": found,
            "message": "OK",
        }
    preview = ", ".join(_format_ua_phone(item) for item in found[:3])
    return {
        "ok": False,
        "expected": expected,
        "found": found,
        "message": (
            f"Телефон клієнта у замовленні ({_format_ua_phone(expected)}) "
            f"не збігається з телефоном одержувача на етикетці ({preview})."
        ),
    }


def _finish_label_check(
    result: dict[str, Any],
    text: str,
    phone: str,
    *,
    skip_phone: bool = False,
) -> dict[str, Any]:
    done = dict(result)
    done["ttn_ok"] = bool(result.get("ok"))
    if skip_phone:
        # Rozetka: звіряємо лише номер накладної, телефон на етикетці не читаємо.
        done["phone_ok"] = True
        done["phone_expected"] = ""
        done["phone_found"] = []
        done["ok"] = done["ttn_ok"]
        if done["ok"]:
            done["message"] = "OK"
        else:
            done["message"] = str(result.get("message") or "").strip()
        return done
    phone_check = _check_label_phone(text, phone)
    done["phone_ok"] = bool(phone_check.get("ok"))
    done["phone_expected"] = str(phone_check.get("expected") or "")
    done["phone_found"] = list(phone_check.get("found") or [])
    if done["ttn_ok"] and done["phone_ok"]:
        done["ok"] = True
        done["message"] = "OK"
        return done
    parts = []
    if not done["ttn_ok"]:
        parts.append(str(result.get("message") or "").strip())
    if not done["phone_ok"]:
        parts.append(str(phone_check.get("message") or "").strip())
    done["ok"] = False
    done["message"] = "\n".join(part for part in parts if part)
    return done


def extract_waybill_candidates(pdf_bytes: bytes, filename: str = "") -> list[str]:
    """Номери НП та Rozetka (RMP-/PRM-/723-…), без «голих» 12 цифр (телефони)."""
    texts: list[str] = []
    try:
        from pypdf import PdfReader

        reader = PdfReader(io.BytesIO(pdf_bytes))
        for page in reader.pages:
            try:
                texts.append(page.extract_text() or "")
            except Exception:
                logger.debug("pypdf page extract failed", exc_info=True)
    except Exception:
        logger.debug("pypdf read failed", exc_info=True)

    blob = "\n".join(texts)
    found: list[str] = []
    seen: set[str] = set()
    _collect_rozetka_from_text(blob, found, seen)
    _collect_np_from_text(blob, found, seen)

    try:
        raw_blob = pdf_bytes.decode("latin-1", errors="ignore")
    except Exception:
        raw_blob = ""
    if raw_blob:
        _collect_np_from_text(raw_blob, found, seen)
        _collect_rozetka_from_text(raw_blob, found, seen)
    _collect_np_from_filename(filename, found, seen)
    _collect_rozetka_from_text(filename, found, seen)
    return found


def _np_numbers_from_label_text(text: str) -> list[str]:
    """Номери ЕН Нової Пошти з тексту етикетки, включно з групами на кшталт «20 4514 …»."""
    found: list[str] = []
    seen: set[str] = set()
    blob = str(text or "")
    _collect_np_from_text(blob, found, seen)
    for match in re.finditer(r"(?<!\d)(\d{2}(?:[\s\-]+\d{4}){3})(?!\d)", blob):
        _remember_np_number(found, seen, match.group(1))
    compact = re.sub(r"(?<=\d)[\s\-]+(?=\d)", "", blob)
    for match in re.finditer(r"(?<!\d)(\d{14})(?!\d)", compact):
        _remember_np_number(found, seen, match.group(1))
    return found


def _ttn_check_result(
    *,
    ok: bool,
    expected: str,
    found: list[str],
    message: str,
    official: str = "",
) -> dict[str, Any]:
    return {
        "ok": bool(ok),
        "ttn_ok": bool(ok),
        "phone_ok": True,
        "expected": expected,
        "found": list(found or []),
        "official": official,
        "phone_expected": "",
        "phone_found": [],
        "message": message,
    }


def verify_ttn_pdf(
    *,
    pdf_bytes: bytes,
    ttn_number: str,
    carrier: str = "",
    filename: str = "",
    phone: str = "",
) -> dict[str, Any]:
    """Звіряє номер ТТН з текстом самої етикетки.

    Ім'я файлу не підтверджує номер: інакше чужа етикетка з правильною
    назвою файлу проходить перевірку. Телефон з PDF не звіряємо.
    """
    del filename, phone
    carrier_l = str(carrier or "").strip().lower()
    typed_raw = str(ttn_number or "").strip()
    label_text = extract_pdf_plaintext(pdf_bytes)
    unread_message = (
        "Не вдалося прочитати номер накладної з етикетки. "
        "Прикріпіть оригінальну етикетку 100×100 (текст/вектор), не скан-фото."
    )

    if carrier_l == "rozetka" or looks_like_rozetka_ttn(typed_raw):
        expected = sanitize_rozetka_waybill(typed_raw)
        if not is_plausible_rozetka_waybill(expected):
            return _ttn_check_result(
                ok=False,
                expected=expected,
                found=[],
                message="Вкажіть коректний номер накладної",
            )
        if not str(label_text or "").strip():
            return _ttn_check_result(
                ok=False,
                expected=expected,
                found=[],
                message=unread_message,
            )
        found = _candidates_from_label_text(label_text)
        rz_found = [
            item
            for item in found
            if looks_like_rozetka_ttn(item) or waybills_match_exact(expected, item)
        ]
        match = any(waybills_match_exact(expected, item) for item in found)
        if not match and _label_text_has_waybill(label_text, expected):
            match = True
            if expected not in found:
                found.append(expected)
                rz_found.append(expected)
        if match:
            return _ttn_check_result(
                ok=True,
                expected=expected,
                found=found or [expected],
                message="OK",
            )
        if not rz_found:
            return _ttn_check_result(
                ok=False,
                expected=expected,
                found=[],
                message=unread_message,
            )
        preview = ", ".join(rz_found[:3])
        return _ttn_check_result(
            ok=False,
            expected=expected,
            found=rz_found,
            message=(
                f"Номер у замовленні ({expected}) не збігається з номером на етикетці "
                f"({preview}). Кожна літера й цифра має збігатися."
            ),
        )

    from bot.ukrposhta_tracking import (
        is_plausible_ukrposhta_barcode,
        is_s10_barcode,
        is_ukrposhta_carrier,
        sanitize_ukrposhta_barcode,
    )

    if is_ukrposhta_carrier(carrier_l) or (
        is_s10_barcode(typed_raw) and carrier_l not in {"nova_poshta", "np"}
    ):
        expected = sanitize_ukrposhta_barcode(typed_raw)
        if not is_plausible_ukrposhta_barcode(expected):
            return _ttn_check_result(
                ok=False,
                expected=expected,
                found=[],
                message=(
                    "Вкажіть ШКІ Укрпошти: 13 цифр або міжнародний номер "
                    "на кшталт RA123456785UA"
                ),
            )
        if not str(label_text or "").strip():
            return _ttn_check_result(
                ok=False,
                expected=expected,
                found=[],
                message=unread_message,
            )
        if _label_text_has_waybill(label_text, expected):
            return _ttn_check_result(
                ok=True,
                expected=expected,
                found=[expected],
                message="OK",
            )
        found = _candidates_from_label_text(label_text)
        for match in re.finditer(
            r"(?<![A-Z0-9])([A-Z]{2}\d{9}[A-Z]{2})(?![A-Z0-9])",
            label_text.upper(),
        ):
            if match.group(1) not in found:
                found.append(match.group(1))
        for match in re.finditer(r"(?<!\d)(\d{13})(?!\d)", label_text):
            if match.group(1) not in found:
                found.append(match.group(1))
        if not found:
            return _ttn_check_result(
                ok=False,
                expected=expected,
                found=[],
                message=unread_message,
            )
        preview = ", ".join(found[:3])
        return _ttn_check_result(
            ok=False,
            expected=expected,
            found=found,
            message=(
                f"Номер у замовленні ({expected}) не збігається з номером на етикетці "
                f"({preview}). Кожна літера й цифра має збігатися."
            ),
        )

    expected = _digits_only(typed_raw)
    if len(expected) < 10:
        return _ttn_check_result(
            ok=False,
            expected=expected,
            found=[],
            message="Вкажіть повний номер ТТН",
        )
    if not str(label_text or "").strip():
        return _ttn_check_result(
            ok=False,
            expected=expected,
            found=[],
            message=unread_message,
        )
    found = _np_numbers_from_label_text(label_text)
    match = any(_digits_only(item) == expected for item in found)
    if not match and _label_text_has_waybill(label_text, expected):
        match = True
        if expected not in found:
            found.append(expected)
    if match:
        return _ttn_check_result(
            ok=True,
            expected=expected,
            found=found or [expected],
            message="OK",
            official=expected,
        )
    if not found:
        return _ttn_check_result(
            ok=False,
            expected=expected,
            found=[],
            message=unread_message,
        )
    preview = ", ".join(found[:3])
    return _ttn_check_result(
        ok=False,
        expected=expected,
        found=found,
        message=(
            f"Номер у замовленні ({expected}) не збігається з номером на етикетці "
            f"({preview})."
        ),
    )



_RECIPIENT_HEADER_RE = re.compile(
    r"(одержувач|отримувач|получател[ья]?|recipient)\b",
    re.IGNORECASE,
)
_SENDER_HEADER_RE = re.compile(
    r"(відправник|отправитель|sender)\b",
    re.IGNORECASE,
)
_NAME_STOP_RE = re.compile(
    r"(телефон|тел\.|phone|адреса|місто|город|відділення|отделение|"
    r"поштомат|почтомат|nova\s*poshta|нова\s*пошта|накладна|barcode|"
    r"вага|weight|\bкг\b|грн|область|район|вулиця|\bвул\.|"
    r"оціночн|объявлен|declared)",
    re.IGNORECASE,
)
_NAME_WORD_RE = re.compile(
    r"^[A-ZА-ЯІЇЄҐЁ][A-Za-zА-Яа-яІЇЄҐёЁ'’\-]*$",
)


def extract_pdf_plaintext(pdf_bytes: bytes) -> str:
    texts: list[str] = []
    try:
        from pypdf import PdfReader

        reader = PdfReader(io.BytesIO(pdf_bytes))
        for page in reader.pages:
            try:
                texts.append(page.extract_text() or "")
            except Exception:
                logger.debug("pypdf page extract failed", exc_info=True)
    except Exception:
        logger.debug("pypdf read failed", exc_info=True)
    return "\n".join(texts)


def _clean_name_line(raw: str) -> str:
    return " ".join(str(raw or "").replace("\u00a0", " ").split()).strip(" :-–—")


def _looks_like_person_name(line: str) -> bool:
    text = _clean_name_line(line)
    if len(text) < 5 or len(text) > 80:
        return False
    if _NAME_STOP_RE.search(text):
        return False
    if _RECIPIENT_HEADER_RE.search(text) or _SENDER_HEADER_RE.search(text):
        return False
    if re.search(r"\d", text):
        return False
    words = text.split()
    if not (2 <= len(words) <= 4):
        return False
    return all(_NAME_WORD_RE.match(word) for word in words)


def split_person_name(full: str) -> dict[str, str]:
    words = [w for w in re.split(r"\s+", _clean_name_line(full)) if w]
    if not words:
        return {"last_name": "", "first_name": "", "patronymic": ""}
    if len(words) == 1:
        return {"last_name": words[0], "first_name": "", "patronymic": ""}
    if len(words) == 2:
        return {"last_name": words[0], "first_name": words[1], "patronymic": ""}
    return {
        "last_name": words[0],
        "first_name": words[1],
        "patronymic": " ".join(words[2:]),
    }


def _name_tokens(text: str) -> set[str]:
    return {
        w.casefold()
        for w in re.split(r"[\s,.;]+", _clean_name_line(text))
        if len(w) > 1
    }


def name_matches_dropper(full: str, dropper: Any = None) -> bool:
    """True, якщо ПІБ з етикетки/НП збігається з дропером (відправником)."""
    words = [w for w in re.split(r"\s+", _clean_name_line(full)) if w]
    if len(words) < 2 or dropper is None:
        return False
    blob = " ".join(
        str(x or "")
        for x in (
            getattr(dropper, "owner_title", ""),
            getattr(dropper, "company_name", ""),
            getattr(dropper, "contact_name", ""),
        )
    )
    tokens = _name_tokens(blob)
    if not tokens:
        return False
    last, first = words[0].casefold(), words[1].casefold()
    return last in tokens and first in tokens


def _norm_person_name(full: str) -> str:
    return " ".join(_clean_name_line(full).casefold().split())


def extract_recipient_name_from_lines(lines: list[str]) -> str:
    """ПІБ одержувача з рядків етикетки; імена з блоку «Відправник» ігноруємо."""
    rec_block: list[str] = []
    sen_block: list[str] = []
    mode = ""
    for line in lines:
        rec_m = _RECIPIENT_HEADER_RE.search(line)
        sen_m = _SENDER_HEADER_RE.search(line)
        if rec_m and sen_m:
            if rec_m.start() < sen_m.start():
                rec_rest = _clean_name_line(line[rec_m.end() : sen_m.start()])
                sen_rest = _clean_name_line(line[sen_m.end() :])
            else:
                sen_rest = _clean_name_line(line[sen_m.end() : rec_m.start()])
                rec_rest = _clean_name_line(line[rec_m.end() :])
            if rec_rest:
                rec_block.append(rec_rest)
            if sen_rest:
                sen_block.append(sen_rest)
            mode = ""
            continue
        if rec_m:
            mode = "recipient"
            rest = _clean_name_line(line[rec_m.end() :])
            if rest:
                rec_block.append(rest)
            continue
        if sen_m:
            mode = "sender"
            rest = _clean_name_line(line[sen_m.end() :])
            if rest:
                sen_block.append(rest)
            continue
        if mode == "recipient":
            rec_block.append(line)
        elif mode == "sender":
            sen_block.append(line)

    rec_names = [ln for ln in rec_block if _looks_like_person_name(ln)]
    sen_keys = {
        _norm_person_name(ln) for ln in sen_block if _looks_like_person_name(ln)
    }
    for name in rec_names:
        if _norm_person_name(name) not in sen_keys:
            return name
    if rec_names:
        return rec_names[0]
    return ""


def extract_recipient_name_from_pdf(pdf_bytes: bytes) -> str:
    """ПІБ одержувача з текстового шару етикетки НП / Rozetka (не зі скану-фото)."""
    blob = extract_pdf_plaintext(pdf_bytes)
    if not str(blob or "").strip():
        return ""
    lines = [_clean_name_line(ln) for ln in str(blob).splitlines()]
    lines = [ln for ln in lines if ln]
    return extract_recipient_name_from_lines(lines)


def fill_own_ttn_recipient(
    storage: "AppStorage",
    order: dict[str, Any],
    *,
    pdf_bytes: bytes | None = None,
) -> dict[str, Any]:
    """Дописати прізвище/імʼя одержувача з трекінгу НП, інакше з PDF.

    Імʼя відправника (дропера) з етикетки відкидаємо.
    """
    if not order or not order.get("id"):
        return order
    payload = dict(order.get("payload") or {})
    if not (order.get("own_ttn") or payload.get("own_ttn")):
        return order
    recipient = dict(payload.get("recipient") or {})
    already = " ".join(
        str(recipient.get(k) or "").strip()
        for k in ("last_name", "first_name", "patronymic")
    ).strip()
    dropper = None
    try:
        did = int(order.get("dropper_id") or 0)
    except (TypeError, ValueError):
        did = 0
    if did:
        try:
            dropper = storage.get_dropper_by_id(did)
        except Exception:
            dropper = None
    if already and not name_matches_dropper(already, dropper):
        return order

    def _usable(full: str) -> str:
        text = _clean_name_line(full)
        if not text or name_matches_dropper(text, dropper):
            return ""
        return text

    full = ""
    carrier = str(payload.get("own_ttn_carrier") or "").strip().lower()
    from bot.ukrposhta_tracking import is_ukrposhta_carrier

    if carrier != "rozetka" and not is_ukrposhta_carrier(carrier):
        try:
            from bot.sheet_tracking import lookup_ttn_details

            ttn = str(order.get("ttn_number") or payload.get("ttn_number") or "")
            details = lookup_ttn_details(storage, ttn)
            full = _usable(str(details.get("name") or ""))
        except Exception:
            logger.debug("own ttn NP name lookup failed", exc_info=True)
            full = ""
    if not full and pdf_bytes:
        try:
            full = _usable(extract_recipient_name_from_pdf(pdf_bytes))
        except Exception:
            logger.debug("own ttn pdf name extract failed", exc_info=True)
            full = ""
    if not full:
        if already and name_matches_dropper(already, dropper):
            recipient["last_name"] = ""
            recipient["first_name"] = ""
            recipient["patronymic"] = ""
            saved = storage.merge_order_payload(
                int(order["id"]), {"recipient": recipient}
            )
            return saved or order
        return order
    parts = split_person_name(full)
    recipient["last_name"] = parts["last_name"]
    recipient["first_name"] = parts["first_name"]
    recipient["patronymic"] = parts["patronymic"]
    saved = storage.merge_order_payload(int(order["id"]), {"recipient": recipient})
    return saved or order


def verify_ttn_pdf_base64(
    *,
    pdf_b64: str,
    ttn_number: str,
    carrier: str = "",
    filename: str = "",
    phone: str = "",
) -> dict[str, Any]:
    try:
        pdf_bytes = decode_pdf_base64(pdf_b64)
    except ValueError as exc:
        return {
            "ok": False,
            "expected": normalize_waybill(ttn_number, carrier),
            "found": [],
            "message": str(exc),
        }
    return verify_ttn_pdf(
        pdf_bytes=pdf_bytes,
        ttn_number=ttn_number,
        carrier=carrier,
        filename=filename,
        phone=phone,
    )


def apply_ttn_pdf_check(
    storage: "AppStorage",
    order: dict[str, Any],
    *,
    pdf_b64: str,
    ttn_number: str | None = None,
    carrier: str | None = None,
    filename: str | None = None,
    phone: str | None = None,
) -> dict[str, Any]:
    """
    Зберегти прапорці етикетки після звірки номера ТТН з PDF.
    Якщо номер не збігся або етикетку не прочитано — hold, на упаковку не йде.
    """
    from datetime import datetime, timezone

    payload = order.get("payload") if isinstance(order.get("payload"), dict) else {}
    number = str(ttn_number if ttn_number is not None else order.get("ttn_number") or "")
    carr = str(
        carrier
        if carrier is not None
        else (payload.get("own_ttn_carrier") or "")
    )
    pdf_name = str(
        filename
        if filename is not None
        else (payload.get("ttn_pdf_name") or "")
    )
    recipient = payload.get("recipient") if isinstance(payload.get("recipient"), dict) else {}
    client_phone = str(
        phone if phone is not None else (recipient.get("phone") or "")
    )
    pdf_bytes: bytes | None = None
    try:
        pdf_bytes = decode_pdf_base64(pdf_b64)
        check = verify_ttn_pdf(
            pdf_bytes=pdf_bytes,
            ttn_number=number,
            carrier=carr,
            filename=pdf_name,
            phone=client_phone,
        )
    except ValueError as exc:
        check = {
            "ok": False,
            "expected": normalize_waybill(number, carr),
            "found": [],
            "message": str(exc),
        }
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    ok = bool(check.get("ok"))
    patch = {
        "ttn_pdf_ok": ok,
        "ttn_pdf_hold": not ok,
        "ttn_pdf_check_message": str(check.get("message") or ""),
        "ttn_pdf_expected": str(check.get("expected") or ""),
        "ttn_pdf_found": list(check.get("found") or [])[:5],
        "ttn_pdf_phone_expected": str(check.get("phone_expected") or ""),
        "ttn_pdf_phone_found": list(check.get("phone_found") or [])[:5],
        "ttn_pdf_checked_at": now,
    }
    official = str(check.get("official") or "").strip()
    is_rmp = str(carr or "").strip().lower() == "rozetka" or looks_like_rozetka_ttn(
        number
    )
    if ok and official and not is_rmp:
        patch["ttn_number"] = official
    if pdf_bytes and is_rmp:
        patch["meest_label"] = pdf_has_meest_mark(pdf_bytes)
    saved = storage.merge_order_payload(int(order["id"]), patch)
    if ok:
        flags: dict[str, Any] = {"sheets_sync_status": "pending"}
        if official and not is_rmp:
            flags["ttn_number"] = official
        storage.update_order_flags(int(order["id"]), **flags)
    else:
        storage.update_order_flags(int(order["id"]), sheets_sync_status="hold_pdf")
    latest = storage.get_order(int(order["id"])) or saved or order
    try:
        latest = fill_own_ttn_recipient(storage, latest, pdf_bytes=pdf_bytes)
    except Exception:
        logger.debug("own ttn recipient fill failed", exc_info=True)
    return {
        "ok": ok,
        "check": check,
        "order": storage.get_order(int(order["id"])) or latest or order,
    }


def format_ttn_pdf_reject_message(
    check: dict[str, Any], *, ttn_number: str = ""
) -> str:
    """Замовлення ще не створене: етикетка не збіглась, передачу відхилено."""
    lines = ["❌ Замовлення не прийнято", ""]
    ttn_failed = check.get("ttn_ok") is False
    phone_failed = check.get("phone_ok") is False
    if ttn_failed and phone_failed:
        lines.append("Причина: номер ТТН і телефон на етикетці не збігаються з формою.")
    elif phone_failed and not ttn_failed:
        lines.append("Причина: телефон одержувача на етикетці не збігається з формою.")
    else:
        lines.append("Причина: номер ТТН не збігається з етикеткою PDF.")
    lines.append("")
    expected = str(check.get("expected") or ttn_number or "—")
    found = check.get("found") or []
    found_s = (
        ", ".join(str(x) for x in found[:3]) if found else "не знайдено на етикетці"
    )
    lines.append(f"Номер у формі: {expected}")
    lines.append(f"На етикетці: {found_s}")
    lines.append("")
    if phone_failed:
        expected_phone = _format_ua_phone(str(check.get("phone_expected") or ""))
        phones = check.get("phone_found") or []
        found_phone = (
            ", ".join(_format_ua_phone(str(x)) for x in phones[:3])
            if phones
            else "не знайдено на етикетці"
        )
        lines.append(f"Телефон у формі: {expected_phone}")
        lines.append(f"Телефон одержувача на етикетці: {found_phone}")
        lines.append("")
    detail = str(check.get("message") or "").strip()
    if detail and detail not in {"OK"}:
        lines.append(detail)
        lines.append("")
    lines.append(
        "Виправте номер ТТН або прикріпіть правильний PDF 100×100 "
        "і надішліть замовлення ще раз."
    )
    return "\n".join(lines)


def format_ttn_pdf_mismatch_message(order: dict[str, Any], check: dict[str, Any]) -> str:
    order_no = str(order.get("order_number") or "")
    lines = [f"⚠️ Перевірте накладну · {order_no}", ""]
    if check.get("ttn_ok") is False:
        expected = str(check.get("expected") or order.get("ttn_number") or "—")
        found = check.get("found") or []
        found_s = ", ".join(str(x) for x in found[:3]) if found else "не знайдено на етикетці"
        lines.append(f"Номер у замовленні: {expected}")
        lines.append(f"На етикетці: {found_s}")
        lines.append("")
    if check.get("phone_ok") is False:
        expected_phone = _format_ua_phone(str(check.get("phone_expected") or ""))
        phones = check.get("phone_found") or []
        found_phone = (
            ", ".join(_format_ua_phone(str(x)) for x in phones[:3])
            if phones
            else "не знайдено на етикетці"
        )
        lines.append(f"Телефон у замовленні: {expected_phone}")
        lines.append(f"Телефон одержувача на етикетці: {found_phone}")
        lines.append("")
    if check.get("ttn_ok") is not False and check.get("phone_ok") is not False:
        expected = str(check.get("expected") or order.get("ttn_number") or "—")
        found = check.get("found") or []
        found_s = ", ".join(str(x) for x in found[:3]) if found else "не знайдено в PDF"
        lines.append(f"Номер у замовленні: {expected}")
        lines.append(f"У PDF: {found_s}")
        lines.append("")
    detail = str(check.get("message") or "").strip()
    if detail:
        lines.append(detail)
        lines.append("")
    lines.append(
        "Виправте номер ТТН, телефон або прикріпіть правильний PDF у «Історії». "
        "Поки це не виправлено, замовлення не піде кладовщику на упаковку."
    )
    return "\n".join(lines)


def release_ttn_pdf_hold(
    storage: "AppStorage",
    order: dict[str, Any],
    *,
    actor_user_id: str = "",
    actor_label: str = "Власник",
) -> dict[str, Any]:
    """Власник підтвердив маркировку вручну: зняти hold і пустити в упаковку."""
    from datetime import datetime
    from zoneinfo import ZoneInfo

    if not order or not order.get("id"):
        raise ValueError("Немає замовлення")
    payload = order.get("payload") if isinstance(order.get("payload"), dict) else {}
    if not payload.get("ttn_pdf_hold"):
        return order
    now = datetime.now(ZoneInfo("Europe/Kyiv")).isoformat(timespec="seconds")
    saved = storage.merge_order_payload(
        int(order["id"]),
        {
            "ttn_pdf_hold": False,
            "ttn_pdf_ok": True,
            "ttn_pdf_override": True,
            "ttn_pdf_overridden_at": now,
            "ttn_pdf_overridden_by": str(actor_label or "Власник"),
            "ttn_pdf_check_message": "Власник підтвердив маркировку вручну",
        },
    )
    storage.update_order_flags(int(order["id"]), sheets_sync_status="pending")
    latest = storage.get_order(int(order["id"])) or saved or order
    try:
        storage.add_order_change(
            order_id=int(order["id"]),
            order_number=str(latest.get("order_number") or ""),
            actor_role="owner",
            actor_user_id=str(actor_user_id or "").strip(),
            actor_label=str(actor_label or "Власник"),
            change_type="ttn",
            summary="Власник підтвердив маркировку — hold знято, на упаковку",
            diff=[
                {
                    "field": "ttn_pdf_hold",
                    "old": True,
                    "new": False,
                }
            ],
        )
    except Exception:
        logger.exception("ttn pdf override log failed for %s", order.get("order_number"))
    try:
        from bot.ukrposhta_tracking import sync_ukrposhta_settlement

        settled = sync_ukrposhta_settlement(storage, latest)
        if settled:
            latest = settled
    except Exception:
        logger.exception(
            "ukrposhta settlement after pdf override failed for %s",
            latest.get("order_number"),
        )
    try:
        from bot.orders_sheets import sync_order_to_sheet

        synced = sync_order_to_sheet(storage, latest, full=True)
        if synced:
            latest = synced
    except Exception:
        logger.exception(
            "ttn pdf override sheet sync failed for %s", latest.get("order_number")
        )
    return storage.get_order(int(order["id"])) or latest

