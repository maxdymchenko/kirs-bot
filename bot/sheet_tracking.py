"""Модуль відстеження статусів ТТН у Google Sheet «Закази» (10:00 та 21:00 Київ).

Перевіряє всі активні (не фінальні) ТТН у таблиці через API перевізників
(Нова Пошта, Розетка, Укрпошта) і записує актуальний статус доставки
безпосередньо у стовпець N («Статус»).
Замовлення зі статусами отримання або відмови повторно не опитуються.
"""

from __future__ import annotations

import logging
import re
from datetime import datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import gspread

from bot.accounts import AppStorage
from bot.google_creds import SHEETS_SCOPES, load_google_credentials
from bot.novaposhta import NovaPoshtaClient

logger = logging.getLogger(__name__)

KYIV = ZoneInfo("Europe/Kyiv")
TRACKING_HOURS = (10, 21)

# Регулярний вираз для перевірки ТТН Нової Пошти (11-14 цифр)
_NP_TTN_RE = re.compile(r"^\d{11,14}$")


def _is_rozetka_ttn(raw: str) -> bool:
    text = str(raw or "").strip().upper()
    return text.startswith("RMP-") or text.startswith("PRM-")


def _is_np_ttn(raw: str) -> bool:
    digits = re.sub(r"\D+", "", str(raw or ""))
    if not (11 <= len(digits) <= 14):
        return False
    return (
        digits.startswith(
            (
                "204",
                "205",
                "206",
                "207",
                "208",
                "590",
                "591",
                "100",
                "200",
                "500",
            )
        )
        or len(digits) in (13, 14)
    )


def is_terminal_sheet_status(status: str) -> bool:
    """Перевіряє, чи є статус у таблиці фінальним (отримано / відмова / повернення / скасовано)."""
    st = str(status or "").casefold().strip()
    if not st:
        return False
    # «Очікує отримання від продавця» — ще на складі, не «Отримано» клієнтом.
    awaiting_handover = ("очікує" in st or "ожидает" in st) and (
        "отриман" in st or "получ" in st
    )
    # Отримано / виконано
    if not awaiting_handover and any(
        w in st
        for w in (
            "отриман",
            "получен",
            "выполнен",
            "виконан",
            "вручен",
            "успішно",
        )
    ):
        return True
    # Відмова / повернення / скасування
    if any(
        w in st
        for w in (
            "відмов",
            "отказ",
            "повернен",
            "повернут",
            "возврат",
            "не прийшов",
            "не пришел",
            "скасован",
            "отменен",
            "видален",
            "удален",
        )
    ):
        return True
    return False


def seconds_until_next_tracking_slot(
    *,
    now: datetime | None = None,
    allow_current_hour: bool = False,
) -> tuple[float, int]:
    """Розрахунок затримки до наступного слоту відстеження (10:00 або 21:00 за Києвом)."""
    dt = now or datetime.now(KYIV)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=KYIV)
    else:
        dt = dt.astimezone(KYIV)

    if allow_current_hour and dt.hour in TRACKING_HOURS:
        return 0.0, dt.hour

    candidates: list[tuple[datetime, int]] = []
    for day_offset in (0, 1, 2):
        day = dt.date() + timedelta(days=day_offset)
        for hour in TRACKING_HOURS:
            target = datetime.combine(day, time(hour, 0), tzinfo=KYIV)
            if target > dt:
                candidates.append((target, hour))
    candidates.sort(key=lambda x: x[0])
    target, hour = candidates[0]
    return max(30.0, (target - dt).total_seconds()), hour


def _clean_ttn(raw: str) -> str:
    return str(raw or "").strip()


def _open_orders_sheet(storage: AppStorage) -> gspread.Worksheet | None:
    settings = storage.get_general_settings()
    sheet_id = str(settings.get("orders_spreadsheet_id") or "").strip()
    if not sheet_id:
        from bot.orders_sheets import DEFAULT_ORDERS_SHEET_ID

        sheet_id = DEFAULT_ORDERS_SHEET_ID
    if not sheet_id:
        return None
    sheet_title = str(settings.get("orders_sheet_title") or "Заказы").strip() or "Заказы"
    try:
        creds = load_google_credentials(SHEETS_SCOPES)
        gc = gspread.authorize(creds)
        sh = gc.open_by_key(sheet_id)
        try:
            return sh.worksheet(sheet_title)
        except gspread.WorksheetNotFound:
            return sh.sheet1
    except Exception:
        logger.exception("Failed to open orders worksheet for tracking sync")
        return None


def _np_clients_for_tracking(storage: AppStorage) -> list[NovaPoshtaClient]:
    """list_np_clients повертає (label, client, is_primary), не dict."""
    from bot.np_fulfillment import list_np_clients

    out: list[NovaPoshtaClient] = []
    for entry in list_np_clients(storage) or []:
        client = None
        if isinstance(entry, dict):
            client = entry.get("client")
        elif isinstance(entry, (tuple, list)) and len(entry) >= 2:
            client = entry[1]
        if client is not None:
            out.append(client)
    if not out:
        fallback = NovaPoshtaClient()
        if fallback.configured():
            out.append(fallback)
    return out


def fetch_np_tracking_statuses(
    storage: AppStorage, ttns: list[str]
) -> dict[str, dict[str, Any]]:
    """Пакетний запит статусів до Нової Пошти для списку ТТН.

    Повертає словник {ttn: {"status": str, "status_code": str, "raw": dict}}.
    """
    clean_ttns = list(dict.fromkeys(re.sub(r"\D+", "", t) for t in ttns if _is_np_ttn(t)))
    if not clean_ttns:
        return {}

    clients = _np_clients_for_tracking(storage)
    if not clients:
        logger.warning("NP tracking skipped: no Nova Poshta API clients")
        return {}

    results: dict[str, dict[str, Any]] = {}
    chunk_size = 80

    for i in range(0, len(clean_ttns), chunk_size):
        chunk = clean_ttns[i : i + chunk_size]
        docs = [{"DocumentNumber": ttn} for ttn in chunk]
        last_exc: Exception | None = None
        data: list[dict[str, Any]] = []

        for client in clients:
            try:
                data = client.get_status_documents(docs)
                if data:
                    break
            except Exception as exc:
                last_exc = exc
                continue

        if not data and last_exc:
            logger.warning("NP tracking batch failed for chunk of %d ttns: %s", len(chunk), last_exc)

        for row in data:
            if not isinstance(row, dict):
                continue
            number = re.sub(r"\D+", "", str(row.get("Number") or ""))
            status_text = str(row.get("Status") or "").strip()
            status_code = str(row.get("StatusCode") or "").strip()
            if number and (status_text or status_code):
                results[number] = {
                    "status": status_text,
                    "status_code": status_code,
                    "raw": row,
                }

    return results


def lookup_single_ttn_status(storage: AppStorage, ttn: str) -> str:
    """Швидка перевірка статусу однієї ТТН від перевізника."""
    return str(lookup_ttn_details(storage, ttn).get("status") or "").strip()


def lookup_ttn_details(storage: AppStorage, ttn: str) -> dict[str, Any]:
    """Дані отримувача та статус з трекінгу НП (для ручного запису за готовою ТТН)."""
    clean = re.sub(r"\s+", "", str(ttn or "").strip())
    digits = re.sub(r"\D+", "", clean)

    def _empty() -> dict[str, Any]:
        return {
            "ttn": digits or clean,
            "found": False,
            "status": "",
            "name": "",
            "phone": "",
            "city": "",
            "warehouse": "",
            "client": "",
        }

    if not digits or not _is_np_ttn(digits):
        return _empty()

    res = fetch_np_tracking_statuses(storage, [digits])
    info = res.get(digits) or {}
    raw = info.get("raw") if isinstance(info.get("raw"), dict) else {}

    def _pick(*keys: str) -> str:
        for key in keys:
            text = str((raw or {}).get(key) or "").strip()
            if text:
                return text
        return ""

    name = _pick(
        "RecipientFullName",
        "RecipientContactPerson",
        "RecipientName",
        "RecipientFullNameEW",
        "RecipientContactPersonEW",
    )
    phone = _pick("PhoneRecipient", "Phone")
    city = _pick("CityRecipient", "CityRecipientDescription", "RecipientCityName")
    warehouse = _pick(
        "WarehouseRecipient",
        "RecipientAddressName",
        "RecipientAddress",
        "WarehouseRecipientNumber",
    )
    status = str(info.get("status") or _pick("Status") or "").strip()
    client = " ".join(p for p in (city, warehouse, name, phone) if p)
    found = bool(status or name or city or warehouse)
    return {
        "ttn": digits,
        "found": found,
        "status": status,
        "name": name,
        "phone": phone,
        "city": city,
        "warehouse": warehouse,
        "client": client,
    }


def _is_cancelled_sheet_status(status: str) -> bool:
    st = str(status or "").casefold()
    return any(w in st for w in ("скасов", "отмен"))


def _rozetka_return_label(data: dict[str, Any] | None) -> str:
    """Статус повернення для колонки N, якщо посилка Rozetka їде назад або вже повернулась."""
    from bot.returns import (
        STATUS_AWAITING_RECEIPT,
        sheet_return_status,
        sheet_text_is_return,
    )
    from bot.rmp_tracking import map_rmp_status

    if not isinstance(data, dict):
        return ""
    text = str(data.get("last_status_name") or "").strip()
    mapped = map_rmp_status(data.get("last_status"), text)
    return_type = str(data.get("return_type") or "").strip().casefold()
    is_return = mapped in {"refused", "returned", "return_at_warehouse"} or (
        "return" in return_type and mapped not in {"failed", "received"}
    )
    if not is_return:
        return ""
    for label in (text, f"Повернення: {text}" if text else ""):
        if (
            label
            and sheet_text_is_return(label)
            and is_terminal_sheet_status(label)
            and sheet_return_status(label) == STATUS_AWAITING_RECEIPT
        ):
            return label
    return "Повернення"


def _cancelled_rozetka_returns(
    storage: AppStorage, rows: list[list[str]], pending: dict[int, str]
) -> dict[int, str]:
    """Скасовані замовлення маркетплейсу, посилка яких за трекінгом повертається.

    Кабінет Rozetka може показати «Скасовано» і для вже відправленої посилки.
    Повертає {номер рядка: новий статус}.
    """
    from bot.returns import SHEET_RETURN_OPEN_DAYS, _parse_sheet_return_dt
    from bot.rmp_tracking import fetch_rmp_status_with_retry

    now = datetime.now(KYIV).replace(tzinfo=None)
    checked: dict[str, str] = {}
    found: dict[int, str] = {}
    for idx, row in enumerate(rows[1:], start=2):
        row = list(row) + [""] * 14
        order_no = str(row[1] or "").strip()
        ttn = _clean_ttn(row[12]).upper()
        status = pending.get(idx) or str(row[13] or "")
        if not order_no or not _is_rozetka_ttn(ttn):
            continue
        if not _is_cancelled_sheet_status(status):
            continue
        created = _parse_sheet_return_dt(row[0])
        if created is None or (now - created).days > SHEET_RETURN_OPEN_DAYS:
            continue
        # Замовлення дропперів із Mini App ведуться окремо.
        if storage.get_order_by_number(order_no):
            continue
        if ttn not in checked:
            try:
                checked[ttn] = _rozetka_return_label(fetch_rmp_status_with_retry(ttn))
            except Exception as exc:
                logger.warning("Rozetka return check failed %s: %s", ttn, exc)
                checked[ttn] = ""
        if checked[ttn]:
            found[idx] = checked[ttn]
    return found


def run_sheet_tracking_sync(storage: AppStorage) -> dict[str, Any]:
    """Прохід оновлення статусів у Google Sheet «Заказы».

    Пропускає рядки, де статус уже є фінальним (отримано або відмова/повернення).
    """
    ws = _open_orders_sheet(storage)
    if not ws:
        return {"ok": False, "error": "Не вдалося відкрити Google Sheet"}

    all_rows = ws.get_all_values()
    if len(all_rows) < 2:
        return {"ok": True, "rows": 0, "updated": 0}

    # Збираємо рядки для перевірки
    # Стовпець B: № Замовлення (index 1)
    # Стовпець D: Служба доставки (index 3)
    # Стовпець M: ТТН (index 12)
    # Стовпець N: Статус (index 13)
    np_ttns_to_check: list[str] = []
    rows_meta: list[dict[str, Any]] = []
    skipped_terminal = 0
    skipped_paint: list[tuple[int, str]] = []

    for idx, row in enumerate(all_rows[1:], start=2):
        while len(row) < 18:
            row.append("")
        order_no = str(row[1] or "").strip()
        carrier = str(row[3] or "").strip()
        source = str(row[10] or "").strip()
        ttn_raw = str(row[12] or "").strip()
        current_status = str(row[13] or "").strip()
        carrier_l = carrier.casefold()
        source_l = source.casefold()
        is_rmp = _is_rozetka_ttn(ttn_raw)
        from bot.ukrposhta_tracking import (
            is_plausible_ukrposhta_barcode,
            sanitize_ukrposhta_barcode,
            sheet_row_is_ukrposhta,
        )

        is_up_row = sheet_row_is_ukrposhta(carrier, ttn_raw)
        is_rozetka_row = (not is_up_row) and (
            is_rmp
            or any(
                mark in carrier_l or mark in source_l
                for mark in ("розет", "rozetka")
            )
        )

        if not ttn_raw and not is_rozetka_row:
            continue

        # Якщо статус уже фінальний (отримано / відмова / повернення) — не опитуємо повторно
        if is_terminal_sheet_status(current_status):
            skipped_terminal += 1
            skipped_paint.append((idx, current_status))
            continue

        digits_ttn = re.sub(r"\D+", "", ttn_raw)
        up_barcode = sanitize_ukrposhta_barcode(ttn_raw) if is_up_row else ""
        is_np = (not is_rmp) and (not is_up_row) and (
            _is_np_ttn(ttn_raw)
            or carrier.upper() in {"НП", "НОВА ПОШТА", "NOVA POSHTA"}
        )

        if is_np and (11 <= len(digits_ttn) <= 14):
            np_ttns_to_check.append(digits_ttn)

        rows_meta.append(
            {
                "row": idx,
                "order_no": order_no,
                "carrier": carrier,
                "ttn_raw": ttn_raw,
                "digits_ttn": digits_ttn,
                "up_barcode": up_barcode if is_plausible_ukrposhta_barcode(up_barcode) else "",
                "current_status": current_status,
                "is_np": is_np,
                "is_rozetka": is_rozetka_row,
                "is_up": is_up_row,
            }
        )

    # Опитуємо Нову Пошту
    np_statuses = fetch_np_tracking_statuses(storage, np_ttns_to_check)
    rozetka_ids = [
        str(meta["order_no"] or "").strip()
        for meta in rows_meta
        if meta.get("is_rozetka") and str(meta.get("order_no") or "").strip()
    ]
    rozetka_statuses: dict[str, str] = {}
    if rozetka_ids:
        try:
            from bot.marketplace_ext import fetch_rozetka_status_labels

            rozetka_statuses = fetch_rozetka_status_labels(rozetka_ids)
        except Exception:
            logger.exception("Rozetka tracking batch failed")

    up_statuses: dict[str, dict[str, Any]] = {}

    updates: list[dict[str, Any]] = []
    updated_count = 0
    paint_pairs: list[tuple[int, str]] = []

    for meta in rows_meta:
        row_num = meta["row"]
        current_status = meta["current_status"]
        new_status = ""

        if meta["digits_ttn"] in np_statuses:
            info = np_statuses[meta["digits_ttn"]]
            new_status = str(info.get("status") or "").strip()
        elif meta.get("is_rozetka"):
            new_status = str(rozetka_statuses.get(str(meta.get("order_no") or "")) or "").strip()
        elif meta.get("is_up"):
            new_status = ""

        if new_status and new_status != current_status:
            updates.append({"range": f"N{row_num}", "values": [[new_status]]})
            updated_count += 1
        paint_pairs.append((row_num, new_status or current_status))

    paint_pairs.extend(skipped_paint)

    pending = {int(u["range"][1:]): u["values"][0][0] for u in updates}
    try:
        cancelled_returns = _cancelled_rozetka_returns(storage, all_rows, pending)
        if cancelled_returns:
            # Пишемо лише в рядок, де досі той самий № замовлення.
            numbers = ws.col_values(2)
            cancelled_returns = {
                idx: label
                for idx, label in cancelled_returns.items()
                if idx <= len(numbers)
                and str(numbers[idx - 1]).strip() == str(all_rows[idx - 1][1]).strip()
            }
    except Exception:
        logger.exception("Cancelled Rozetka returns check failed")
        cancelled_returns = {}
    if cancelled_returns:
        updates = [u for u in updates if int(u["range"][1:]) not in cancelled_returns]
        updates.extend(
            {"range": f"N{idx}", "values": [[label]]}
            for idx, label in cancelled_returns.items()
        )
        updated_count = len(updates)
        paint_pairs = [
            (idx, cancelled_returns.get(idx, status)) for idx, status in paint_pairs
        ]

    if updates:
        # Пакетний запис у Google Sheet чанками по 80 комірок
        chunk_size = 80
        for i in range(0, len(updates), chunk_size):
            chunk = updates[i : i + chunk_size]
            ws.batch_update(chunk, value_input_option="USER_ENTERED")
        logger.info(
            "Sheet tracking sync: оновлено %d статусів у таблиці Закази (пропущено завершених: %d)",
            updated_count,
            skipped_terminal,
        )

    from bot.orders_sheets import (
        list_day_separator_rows,
        paint_day_separator_rows,
        paint_return_picked_rows_matching_note,
        paint_status_n_cells,
    )

    if paint_pairs:
        paint_status_n_cells(ws, paint_pairs)
        paint_return_picked_rows_matching_note(
            ws, [row for row, _ in paint_pairs]
        )
    paint_day_separator_rows(ws, list_day_separator_rows(ws))

    return {
        "ok": True,
        "total_rows": len(all_rows) - 1,
        "checked_ttns": len(rows_meta),
        "skipped_terminal": skipped_terminal,
        "np_tracked": len(np_statuses),
        "rozetka_tracked": len(rozetka_statuses),
        "ukrposhta_tracked": len(up_statuses),
        "cancelled_rozetka_returns": len(cancelled_returns),
        "updated_statuses": updated_count,
    }
