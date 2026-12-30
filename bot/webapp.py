"""HTTP API + статика Mini App."""

from __future__ import annotations

import asyncio
import logging
import os
import re
from pathlib import Path

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from bot.accounts import AppStorage
from bot.catalog import CatalogService, InsufficientStockError
from bot.core import DropperConfig, Settings
from bot.novaposhta import NovaPoshtaClient, NovaPoshtaError
from bot.roles import is_owner, is_owner_chat, resolve_session

logger = logging.getLogger(__name__)

MINIAPP_DIR = Path(__file__).resolve().parent.parent / "miniapp"
_USERNAME_RE = re.compile(r"^[A-Za-z0-9_]{5,32}$")


def _norm_tg_username(raw: str) -> str:
    value = str(raw or "").strip()
    if value.startswith("@"):
        value = value[1:]
    return value.strip()


_DARYA_FIRST_NAMES = ("дарья", "даря", "дария", "дарія")
_DARYA_PATRONYMICS = ("дмитриевна", "дмитрівна")


def _fold_person_name(value: str) -> str:
    text = str(value or "").casefold().replace("ё", "е")
    for mark in ("'", "’", "ʼ", "`"):
        text = text.replace(mark, "")
    return re.sub(r"[^0-9a-zа-яіїєґ]+", " ", text)


def _dropper_is_darya_dmitrievna(dropper: object) -> bool:
    """Ручний реферальний баланс — лише цей дроппер, за ім'ям у картці."""
    blob = _fold_person_name(
        " ".join(
            str(getattr(dropper, field, "") or "")
            for field in ("company_name", "owner_title", "contact_name")
        )
    )
    return any(name in blob for name in _DARYA_FIRST_NAMES) and any(
        patronymic in blob for patronymic in _DARYA_PATRONYMICS
    )


def _own_ttn_carrier_and_number(carrier_raw: str, ttn_raw: str) -> tuple[str, str]:
    """Канонічний перевізник і номер власної ТТН. ValueError — текст для дроппера."""
    from bot.ukrposhta_tracking import is_ukrposhta_carrier, take_ukrposhta_number

    carrier = str(carrier_raw or "nova_poshta").strip().lower()
    if is_ukrposhta_carrier(carrier):
        return "ukrposhta", take_ukrposhta_number(ttn_raw)
    if carrier == "rozetka":
        from bot.ttn_pdf_verify import (
            is_plausible_rozetka_waybill,
            sanitize_rozetka_waybill,
        )

        rmp = sanitize_rozetka_waybill(ttn_raw)
        if not is_plausible_rozetka_waybill(rmp):
            raise ValueError(
                "Вкажіть номер Розетки як на етикетці (RMP-…, PRM-…, 723-…)"
            )
        return "rozetka", rmp
    ttn = re.sub(r"\D", "", str(ttn_raw or ""))
    if len(ttn) < 10:
        raise ValueError("Вкажіть повний номер ТТН")
    return "nova_poshta", ttn


async def _resolve_telegram_staff_identity(
    settings: Settings, raw: str
) -> tuple[str, str]:
    """
    Повертає (telegram_user_id, username).
    Приймає числовий id або @username / username.
    """
    text = str(raw or "").strip()
    if not text:
        raise HTTPException(status_code=400, detail="Вкажіть Telegram @username")

    if text.isdigit() or (text.startswith("-") and text[1:].isdigit()):
        return text.lstrip("+"), ""

    username = _norm_tg_username(text)
    if not _USERNAME_RE.match(username):
        raise HTTPException(
            status_code=400,
            detail="Нікнейм має бути у форматі @nickname (5–32 символи: літери, цифри, _)",
        )

    import json
    import urllib.error
    import urllib.parse
    import urllib.request

    def _get_chat() -> dict:
        url = (
            f"https://api.telegram.org/bot{settings.telegram_token}/getChat?"
            + urllib.parse.urlencode({"chat_id": f"@{username}"})
        )
        req = urllib.request.Request(url, method="GET")
        with urllib.request.urlopen(req, timeout=20) as resp:
            return json.loads(resp.read().decode("utf-8"))

    try:
        data = await asyncio.to_thread(_get_chat)
    except urllib.error.HTTPError as exc:
        logger.warning("getChat(@%s) HTTP %s", username, exc.code)
        raise HTTPException(
            status_code=400,
            detail=(
                f"Не знайдено @{username}. Перевірте нік або попросіть людину "
                "спочатку написати боту /menu."
            ),
        ) from exc
    except Exception as exc:
        logger.exception("getChat(@%s) failed", username)
        raise HTTPException(
            status_code=502, detail="Не вдалося перевірити username у Telegram"
        ) from exc

    if not data.get("ok"):
        raise HTTPException(
            status_code=400,
            detail=(
                f"Не знайдено @{username}. Перевірте нік або попросіть людину "
                "спочатку написати боту /menu."
            ),
        )
    chat = data.get("result") or {}
    user_id = str(chat.get("id") or "").strip()
    resolved_username = str(chat.get("username") or username).strip()
    if not user_id:
        raise HTTPException(status_code=400, detail="Telegram не повернув user_id")
    return user_id, resolved_username


class DropperRegisterRequest(BaseModel):
    chat_id: str = Field(..., min_length=2, max_length=64)
    company_name: str = Field(..., min_length=2, max_length=120)
    contact_name: str = Field(..., min_length=2, max_length=120)
    phone: str = Field(..., min_length=10, max_length=32)
    comment: str = Field("", max_length=500)
    user_id: str = Field("", max_length=64)
    username: str = Field("", max_length=64)
    referral_code: str = Field("", max_length=32)


class StaffCreateRequest(BaseModel):
    telegram: str = Field("", max_length=64)  # @username або числовий user_id
    telegram_user_id: str = Field("", max_length=64)  # legacy
    role: str = Field(..., min_length=3, max_length=32)
    full_name: str = Field("", max_length=120)
    username: str = Field("", max_length=64)
    owner_chat_id: str = Field("", max_length=64)
    owner_user_id: str = Field("", max_length=64)
    created_by_user_id: str = Field("", max_length=64)


class PhoneBlacklistRequest(BaseModel):
    owner_chat_id: str = Field("", max_length=64)
    owner_user_id: str = Field("", max_length=64)
    phone: str = Field(..., min_length=10, max_length=32)
    note: str = Field("", max_length=500)


class PhoneBlacklistDeleteRequest(BaseModel):
    owner_chat_id: str = Field("", max_length=64)
    owner_user_id: str = Field("", max_length=64)


class DropperBroadcastRequest(BaseModel):
    owner_chat_id: str = Field("", max_length=64)
    owner_user_id: str = Field("", max_length=64)
    message: str = Field(..., min_length=1, max_length=3500)
    chat_ids: list[str] = Field(default_factory=list)


class OwnerPurgeOrdersRequest(BaseModel):
    owner_chat_id: str = Field("", max_length=64)
    owner_user_id: str = Field("", max_length=64)
    dropper_name: str = Field(..., min_length=2, max_length=150)
    order_numbers: list[str] = Field(default_factory=list)


class DropperSettingsUpdateRequest(BaseModel):
    owner_chat_id: str = Field("", max_length=64)
    owner_user_id: str = Field("", max_length=64)
    allow_cod: bool | None = None
    allow_balance_payment: bool | None = None
    allow_negative_balance: bool | None = None
    negative_balance_limit: float | None = None
    extra_discount_percent: float | None = None
    orders_disabled: bool | None = None
    referral_percent: float | None = None
    referral_program_enabled: bool | None = None
    referral_months: int | None = None
    owner_comment: str | None = None
    owner_title: str | None = None
    credit_holidays_days: int | None = None


class OwnerReferralLinkRequest(BaseModel):
    owner_chat_id: str = Field("", max_length=64)
    owner_user_id: str = Field("", max_length=64)
    referred_chat_id: str = Field(..., min_length=1, max_length=64)


class OwnerBalanceAdjustRequest(BaseModel):
    owner_chat_id: str = Field("", max_length=64)
    owner_user_id: str = Field("", max_length=64)
    direction: str = Field(..., min_length=5, max_length=16)
    amount: float = Field(..., gt=0, le=10_000_000)
    note: str = Field("", max_length=500)
    wallet: str = Field("orders", max_length=16)


class OwnerOrdersArchiveRequest(BaseModel):
    owner_chat_id: str = Field("", max_length=64)
    owner_user_id: str = Field("", max_length=64)
    order_ids: list[str | int] = Field(default_factory=list)
    archived: bool = True


class OwnerOrdersAwaitingPaymentRequest(BaseModel):
    owner_chat_id: str = Field("", max_length=64)
    owner_user_id: str = Field("", max_length=64)
    order_ids: list[str | int] = Field(default_factory=list)
    awaiting: bool = True


class OwnerTtnPdfOverrideRequest(BaseModel):
    owner_chat_id: str = Field("", max_length=64)
    owner_user_id: str = Field("", max_length=64)


class OwnerOrderDeleteRequest(BaseModel):
    owner_chat_id: str = Field("", max_length=64)
    owner_user_id: str = Field("", max_length=64)
    reason: str = Field("", max_length=500)


class DropperOrdersMarkPaidRequest(BaseModel):
    chat_id: str = Field(..., max_length=64)
    user_id: str = Field("", max_length=64)


class WarehouseAttachPdfRequest(BaseModel):
    chat_id: str = Field("", max_length=64)
    user_id: str = Field("", max_length=64)
    username: str = Field("", max_length=64)
    order_number: str = Field("", max_length=64)
    pdf_name: str = Field("", max_length=260)
    pdf_base64: str = Field(..., min_length=20, max_length=3_500_000)


class WarehouseReadySelectedRequest(BaseModel):
    chat_id: str = Field("", max_length=64)
    user_id: str = Field("", max_length=64)
    username: str = Field("", max_length=64)
    order_ids: list[str] = Field(default_factory=list)


class DropperSelfSettingsUpdateRequest(BaseModel):
    chat_id: str = Field(..., min_length=2, max_length=64)
    user_id: str = Field("", max_length=64)
    notify_shipping_events: bool | None = None


class OrderCreateRequest(BaseModel):
    chat_id: str = Field(..., min_length=2, max_length=64)
    user_id: str = Field("", max_length=64)
    first_name: str = Field("", max_length=80)
    patronymic: str = Field("", max_length=80)
    last_name: str = Field("", max_length=80)
    phone: str = Field(..., min_length=10, max_length=32)
    delivery_method: str = Field("", max_length=32)
    city: str = Field("", max_length=200)
    city_ref: str = Field("", max_length=64)
    settlement_ref: str = Field("", max_length=64)
    warehouse: str = Field("", max_length=300)
    warehouse_ref: str = Field("", max_length=64)
    street: str = Field("", max_length=200)
    street_ref: str = Field("", max_length=64)
    house: str = Field("", max_length=32)
    apartment: str = Field("", max_length=32)
    own_ttn: bool = False
    own_ttn_carrier: str = Field("", max_length=32)
    ttn_number: str = Field("", max_length=64)
    payer_type: str = Field("Recipient", max_length=32)
    estimated_cost: float = Field(0, ge=0)
    payment_method: str = Field(..., min_length=2, max_length=32)
    prepay: float = Field(0, ge=0)
    cod_amount: float = Field(0, ge=0)
    comment: str = Field("", max_length=1000)
    receipt_name: str = Field("", max_length=260)
    receipt_pdf_base64: str = Field("", max_length=3_500_000)
    ttn_pdf_name: str = Field("", max_length=260)
    ttn_pdf_base64: str = Field("", max_length=3_500_000)
    cart: list[dict] = Field(default_factory=list)
    total: float = Field(0, ge=0)
    np_city: dict | None = None
    np_warehouse: dict | None = None
    np_street: dict | None = None


class OrderOwnerUpdateRequest(OrderCreateRequest):
    """Редагування замовлення власником (chat_id дроппера береться з існуючого замовлення)."""

    owner_chat_id: str = Field("", max_length=64)
    owner_user_id: str = Field("", max_length=64)
    chat_id: str = Field("", max_length=64)
    phone: str = Field("", min_length=0, max_length=32)
    payment_method: str = Field("", max_length=32)


class OrderDropperUpdateRequest(OrderCreateRequest):
    """Редагування замовлення дроппером."""

    chat_id: str = Field(..., min_length=2, max_length=64)
    user_id: str = Field("", max_length=64)
    phone: str = Field("", min_length=0, max_length=32)
    payment_method: str = Field("", max_length=32)


class OrderDropperActionRequest(BaseModel):
    chat_id: str = Field(..., min_length=2, max_length=64)
    user_id: str = Field("", max_length=64)
    message: str = Field("", max_length=1000)


class OrderDropperReturnRequest(BaseModel):
    chat_id: str = Field(..., min_length=2, max_length=64)
    user_id: str = Field("", max_length=64)
    ttn_number: str = Field(..., min_length=5, max_length=64)
    return_type: str = Field("regular", max_length=32)


class OwnerReturnAcceptRequest(BaseModel):
    owner_chat_id: str = Field("", max_length=64)
    owner_user_id: str = Field("", max_length=64)


class OwnerReturnRejectRequest(BaseModel):
    owner_chat_id: str = Field("", max_length=64)
    owner_user_id: str = Field("", max_length=64)
    reason: str = Field("", max_length=500)


class OwnerSheetReturnArchiveRequest(BaseModel):
    owner_chat_id: str = Field("", max_length=64)
    owner_user_id: str = Field("", max_length=64)
    order_number: str = Field(..., min_length=1, max_length=64)


class GeneralSettingsUpdateRequest(BaseModel):
    owner_chat_id: str = Field("", max_length=64)
    owner_user_id: str = Field("", max_length=64)
    np_api_keys: list[dict] = Field(default_factory=list)
    payment_requisites: list[dict] = Field(default_factory=list)
    warehouse_locations_order: list[str] = Field(default_factory=list)
    sender_city: dict = Field(default_factory=dict)
    sender_warehouse: dict = Field(default_factory=dict)
    parcel_defaults: dict = Field(default_factory=dict)
    orders_spreadsheet_url: str = Field("", max_length=500)
    orders_spreadsheet_id: str = Field("", max_length=128)
    orders_sheet_title: str = Field("Заказы", max_length=80)
    prom_api_token: str = Field("", max_length=200)
    prom_sync_stock: bool = Field(False)
    prom_sync_retail_price: bool = Field(False)
    prom_sync_drop_price: bool = Field(False)


class ExtOrderWriteRequest(BaseModel):
    orderId: str = Field("", max_length=64)
    externalId: str = Field("", max_length=64)
    sourceId: str = Field("auto", max_length=32)
    comment: str = Field("", max_length=1000)


class ExtManualOrderRequest(BaseModel):
    code: str = Field(..., min_length=1, max_length=64)
    color: str = Field("", max_length=80)
    qty: int = Field(1, ge=1, le=999)
    name: str = Field("", max_length=300)
    clientName: str = Field("", max_length=200)
    phone: str = Field("", max_length=32)
    city: str = Field("", max_length=120)
    warehouse: str = Field("", max_length=200)
    payment: str = Field("НАЛОЖКА", max_length=32)
    carrier: str = Field("НП", max_length=32)
    ttn: str = Field("", max_length=64)
    source: str = Field("Телефон", max_length=64)
    comment: str = Field("", max_length=1000)
    retail: str = Field("", max_length=32)
    requireTtn: bool = False


def _apply_dropper_discount(price_raw: str, percent: float) -> tuple[str, str | None]:
    """Повертає (ціна_для_показу, оригінал_або_None)."""
    if not percent or percent <= 0:
        return price_raw, None
    try:
        price = float(str(price_raw).replace(",", ".").strip())
    except (TypeError, ValueError):
        return price_raw, None
    discounted = price * (1.0 - float(percent) / 100.0)
    if discounted < 0:
        discounted = 0.0
    if abs(discounted - round(discounted)) < 1e-9:
        shown = str(int(round(discounted)))
    else:
        shown = f"{discounted:.2f}".rstrip("0").rstrip(".")
    return shown, str(price_raw)

def create_web_app(
    catalog: CatalogService,
    settings: Settings | None = None,
    app_storage: AppStorage | None = None,
) -> FastAPI:
    app = FastAPI(title="Kirs Mini App")
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_methods=["*"],
        allow_headers=["*"],
    )
    np_client = NovaPoshtaClient()
    app_settings = settings
    storage = app_storage or AppStorage()

    def _np_any_configured() -> bool:
        from bot.np_fulfillment import list_np_clients

        return bool(list_np_clients(storage)) or np_client.configured()

    def _np_call(operation: str, fn):
        from bot.np_fulfillment import call_with_np_key_rotation

        return call_with_np_key_rotation(storage, operation, fn)

    def _require_settings() -> Settings:
        if not app_settings:
            raise HTTPException(status_code=503, detail="Settings не ініціалізовано")
        return app_settings

    def _require_owner(owner_chat_id: str = "", owner_user_id: str = "") -> Settings:
        cfg = _require_settings()
        if not is_owner(cfg, owner_chat_id, owner_user_id, storage):
            raise HTTPException(status_code=403, detail="Доступ лише для власника")
        return cfg

    def _require_warehouse(
        *,
        chat_id: str = "",
        user_id: str = "",
        username: str = "",
    ) -> tuple[Settings, str]:
        """Комірник або власник (для preview). Повертає (settings, actor)."""
        cfg = _require_settings()
        if is_owner(cfg, chat_id, user_id, storage, username):
            return cfg, "owner"
        staff = storage.get_staff_by_identity(
            str(user_id or "").strip(), str(username or "").strip()
        )
        if staff and staff.role == "warehouse" and bool(getattr(staff, "active", True)):
            return cfg, "warehouse"
        raise HTTPException(status_code=403, detail="Доступ лише для комірника")

    def _yaml_dropper(chat_id: str) -> DropperConfig | None:
        key = storage.resolve_chat_id(str(chat_id or "").strip())
        if app_settings and key in app_settings.droppers:
            return app_settings.droppers[key]
        raw = str(chat_id or "").strip()
        if app_settings and raw in app_settings.droppers:
            return app_settings.droppers[raw]
        return None

    async def _notify(chat_id: str, text: str, *, raise_on_error: bool = False) -> None:
        cfg = _require_settings()

        def _send() -> None:
            import json
            import urllib.error
            import urllib.request

            url = f"https://api.telegram.org/bot{cfg.telegram_token}/sendMessage"
            payload = json.dumps(
                {
                    "chat_id": chat_id,
                    "text": text,
                    "disable_web_page_preview": True,
                },
                ensure_ascii=False,
            ).encode("utf-8")
            req = urllib.request.Request(
                url,
                data=payload,
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=20) as resp:
                resp.read()

        try:
            await asyncio.to_thread(_send)
        except Exception:
            logger.exception("Не удалось отправить Telegram сообщение в %s", chat_id)
            if raise_on_error:
                raise

    async def _notify_owners(text: str) -> None:
        cfg = _require_settings()
        targets: list[str] = []
        for chat in cfg.owner_chat_ids:
            resolved = storage.resolve_chat_id(chat) or chat
            if resolved and resolved not in targets:
                targets.append(resolved)
        for user in cfg.owner_user_ids:
            if user and user not in targets:
                targets.append(user)
        for target in targets:
            await _notify(target, text)

    def _dropper_alert_name(dropper_id: int) -> str:
        dropper_row = storage.get_dropper_by_id(int(dropper_id or 0))
        if not dropper_row:
            return "—"
        title = str(getattr(dropper_row, "owner_title", "") or "").strip()
        company = str(getattr(dropper_row, "company_name", "") or "").strip()
        return title or company or "—"

    def _order_product_codes(order: dict) -> str:
        cart = ((order.get("payload") or {}).get("cart") or [])
        codes: list[str] = []
        for item in cart:
            if not isinstance(item, dict):
                continue
            code = str(item.get("code") or "").strip()
            if not code:
                continue
            qty = max(1, int(item.get("qty") or 1))
            codes.append(f"{code} ×{qty}" if qty > 1 else code)
        return ", ".join(codes) if codes else "—"

    def _format_order_alert_date(raw: str) -> str:
        from datetime import datetime
        from zoneinfo import ZoneInfo

        text = str(raw or "").strip()
        if not text:
            return "—"
        try:
            if text.endswith("Z"):
                text = text[:-1] + "+00:00"
            dt = datetime.fromisoformat(text)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=ZoneInfo("UTC"))
            return dt.astimezone(ZoneInfo("Europe/Kyiv")).strftime("%d.%m.%Y %H:%M")
        except ValueError:
            return text[:16]

    def _format_repeat_client_alert(orders: list[dict], phone: str) -> str:
        lines = [
            "🔴🔴🔴 !!!!УВАГА!!!! 🔴🔴🔴",
            "Несколько заказов от одного клиента",
            f"Телефон: {phone or '—'}",
            "",
        ]
        for idx, row in enumerate(orders, 1):
            lines.append(
                f"{idx}. {_dropper_alert_name(int(row.get('dropper_id') or 0))} - "
                f"{_order_product_codes(row)} - "
                f"{row.get('order_number') or '—'} - "
                f"{_format_order_alert_date(str(row.get('created_at') or ''))}"
            )
        return "\n".join(lines)

    async def _notify_repeat_client_orders(order: dict) -> None:
        payload = order.get("payload") if isinstance(order.get("payload"), dict) else {}
        recipient = payload.get("recipient") if isinstance(payload.get("recipient"), dict) else {}
        phone = str(recipient.get("phone") or "").strip()
        if not phone:
            return
        recent = storage.list_recent_orders_for_client_phone(phone, days=5)
        if len(recent) < 2:
            return
        await _notify_owners(_format_repeat_client_alert(recent, phone))

    @app.get("/health")
    async def health() -> dict:
        from bot.paths import data_dir, notifications_db_path
        from bot.storage import NotificationStorage

        data_path = data_dir()
        notif_path = notifications_db_path()
        notif_count = 0
        notif_max_id = 0
        unprocessed = 0
        try:
            ns = NotificationStorage(notif_path)
            with ns._connect() as conn:
                row = conn.execute(
                    "SELECT COUNT(*) AS c, COALESCE(MAX(id), 0) AS m FROM notifications"
                ).fetchone()
                notif_count = int(row["c"] or 0)
                notif_max_id = int(row["m"] or 0)
                row2 = conn.execute(
                    "SELECT COUNT(*) AS c FROM notifications WHERE processed = 0"
                ).fetchone()
                unprocessed = int(row2["c"] or 0)
        except Exception:
            logger.exception("health notifications check failed")

        return {
            "ok": True,
            "nova_poshta": _np_any_configured(),
            "app_data_dir_env": (os.getenv("APP_DATA_DIR") or "").strip() or None,
            "data_dir": str(data_path),
            "notifications_db": str(notif_path),
            "notifications_db_exists": notif_path.exists(),
            "notifications_count": notif_count,
            "notifications_max_id": notif_max_id,
            "notifications_unprocessed": unprocessed,
        }

    def _require_ext_token(request: Request) -> None:
        expected = (os.getenv("ORDERS_EXT_TOKEN") or "").strip()
        if not expected:
            raise HTTPException(
                status_code=503,
                detail="ORDERS_EXT_TOKEN не задано на Render",
            )
        header = request.headers.get("authorization") or ""
        token = header[7:].strip() if header.lower().startswith("bearer ") else ""
        if token != expected:
            raise HTTPException(status_code=401, detail="Неверный токен расширения")

    @app.get("/api/ext/sources")
    async def ext_sources(request: Request) -> dict:
        _require_ext_token(request)
        from bot.marketplace_ext import SOURCES, enabled_sources

        enabled_ids = {s["id"] for s in enabled_sources()}
        return {
            "ok": True,
            "sources": [
                {"id": "auto", "label": "Авто (все магазины)"},
                *[
                    {
                        "id": s["id"],
                        "label": s["label"],
                        "configured": s["id"] in enabled_ids,
                    }
                    for s in SOURCES
                ],
            ],
        }

    @app.post("/api/ext/order/write")
    async def ext_order_write(payload: ExtOrderWriteRequest, request: Request) -> dict:
        _require_ext_token(request)
        from bot.marketplace_ext import write_marketplace_order

        order_id = (payload.orderId or payload.externalId or "").strip()
        try:
            return await asyncio.to_thread(
                write_marketplace_order,
                storage,
                order_id=order_id,
                source_id=payload.sourceId or "auto",
                comment=payload.comment or "",
                catalog=catalog,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except Exception as exc:
            logger.exception("ext order write failed")
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/api/ext/catalog")
    async def ext_catalog_lookup(
        request: Request, q: str = Query("", max_length=80)
    ) -> dict:
        _require_ext_token(request)
        from bot.marketplace_ext import lookup_catalog_items

        query = (q or "").strip()
        if not query:
            return {"ok": True, "items": []}
        try:
            items = await asyncio.to_thread(lookup_catalog_items, catalog, query)
        except Exception as exc:
            logger.exception("ext catalog lookup failed")
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"ok": True, "items": items}

    @app.post("/api/ext/order/manual")
    async def ext_order_manual(
        payload: ExtManualOrderRequest, request: Request
    ) -> dict:
        _require_ext_token(request)
        from bot.marketplace_ext import write_manual_order

        if payload.requireTtn and not (payload.ttn or "").strip():
            raise HTTPException(status_code=400, detail="Вкажіть номер ТТН")

        try:
            return await asyncio.to_thread(
                write_manual_order,
                storage,
                code=payload.code,
                color=payload.color or "",
                qty=payload.qty,
                name=payload.name or "",
                client_name=payload.clientName or "",
                phone=payload.phone or "",
                city=payload.city or "",
                warehouse=payload.warehouse or "",
                payment=payload.payment or "НАЛОЖКА",
                carrier=payload.carrier or "НП",
                ttn=payload.ttn or "",
                source=payload.source or "Телефон",
                comment=payload.comment or "",
                retail=payload.retail or "",
                catalog=catalog,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except Exception as exc:
            logger.exception("ext manual order write failed")
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/api/ext/ttn")
    async def ext_ttn_lookup(
        request: Request, number: str = Query("", max_length=64)
    ) -> dict:
        _require_ext_token(request)
        from bot.sheet_tracking import lookup_ttn_details

        ttn = (number or "").strip()
        if not ttn:
            return {"ok": True, "found": False, "ttn": ""}
        try:
            data = await asyncio.to_thread(lookup_ttn_details, storage, ttn)
        except Exception as exc:
            logger.exception("ext ttn lookup failed")
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"ok": True, **data}

    @app.get("/api/session")
    async def session(
        chat_id: str = Query("", max_length=64),
        user_id: str = Query("", max_length=64),
        username: str = Query("", max_length=64),
    ) -> dict:
        cfg = _require_settings()
        return resolve_session(cfg, storage, chat_id, user_id, username)

    @app.get("/api/dropper/settings")
    async def dropper_settings(chat_id: str = Query("", max_length=64)) -> dict:
        payment_requisites = storage.get_enabled_payment_requisites()
        db_dropper = storage.get_dropper_by_chat(chat_id)
        if db_dropper:
            data = db_dropper.to_public_dict()
            data["name"] = db_dropper.company_name
            data["source"] = "db"
            # Реферальні деталі — лише якщо програма увімкнена у цього дроппера.
            data["referred_by"] = None
            data["referrals"] = []
            if db_dropper.referral_program_enabled:
                data["referrals"] = [
                    {
                        "id": r.id,
                        "company_name": r.company_name,
                        "chat_id": r.chat_id,
                    }
                    for r in storage.list_referrals(db_dropper.id)
                ]
            data["balance"] = storage.get_balance(db_dropper.id)
            data["payment_requisites"] = payment_requisites
            return data
        yaml_dropper = _yaml_dropper(chat_id)
        if yaml_dropper:
            data = yaml_dropper.to_public_dict()
            data["source"] = "yaml"
            data["payment_requisites"] = payment_requisites
            return data
        return {
            "chat_id": str(chat_id or "").strip(),
            "name": "",
            "allow_cod": False,
            "allow_balance_payment": False,
            "allow_negative_balance": False,
            "negative_balance_limit": 0,
            "extra_discount_percent": 0,
            "orders_disabled": False,
            "referral_percent": 0,
            "notify_shipping_events": False,
            "payment_requisites": payment_requisites,
            "source": "default",
        }

    @app.get("/api/payment-requisites")
    async def public_payment_requisites() -> dict:
        """Активні реквізити для оплати (галочка у «Загальні»)."""
        items = storage.get_enabled_payment_requisites()
        return {"items": items, "count": len(items)}

    @app.post("/api/dropper/settings")
    async def dropper_update_own_settings(
        payload: DropperSelfSettingsUpdateRequest,
    ) -> dict:
        dropper = storage.get_dropper_by_chat(payload.chat_id)
        if not dropper:
            raise HTTPException(status_code=404, detail="Дроппера не знайдено")
        updated = storage.update_dropper_settings(
            dropper.chat_id,
            notify_shipping_events=payload.notify_shipping_events,
        )
        if not updated:
            raise HTTPException(status_code=404, detail="Дроппера не знайдено")
        data = updated.to_public_dict()
        data["name"] = updated.company_name
        data["balance"] = storage.get_balance(updated.id)
        return {"ok": True, "dropper": data}

    @app.post("/api/droppers/register")
    async def register_dropper(payload: DropperRegisterRequest) -> dict:
        cfg = _require_settings()
        chat_id = payload.chat_id.strip()
        if not chat_id.startswith("-"):
            raise HTTPException(
                status_code=400,
                detail="Реєстрація дроппера доступна лише з групи Telegram",
            )
        if is_owner_chat(cfg, chat_id, storage):
            raise HTTPException(
                status_code=400,
                detail="Цей чат є кабінетом власника, реєстрація дроппера тут не потрібна",
            )
        existing = storage.get_dropper_by_chat(chat_id)
        if existing:
            return {
                "ok": True,
                "already_registered": True,
                "dropper": existing.to_dict(),
            }

        phone_digits = re.sub(r"\D", "", payload.phone.strip())
        if len(phone_digits) < 10:
            raise HTTPException(status_code=400, detail="Некоректний телефон")
        phone = phone_digits

        try:
            dropper = storage.create_dropper(
                chat_id=chat_id,
                company_name=payload.company_name,
                contact_name=payload.contact_name,
                phone=phone,
                comment=payload.comment,
                registered_by_user_id=payload.user_id,
                registered_by_username=payload.username,
                referral_code_used="",
                skip_referral_link=True,
            )
        except Exception as exc:
            logger.exception("register dropper failed")
            if "UNIQUE" in str(exc).upper():
                again = storage.get_dropper_by_chat(chat_id)
                if again:
                    return {"ok": True, "already_registered": True, "dropper": again.to_dict()}
            raise HTTPException(status_code=500, detail="Не вдалося зберегти реєстрацію") from exc

        storage.remember_referral_fingerprints(
            dropper_id=dropper.id,
            user_id=payload.user_id,
            username=payload.username,
            phone=phone,
        )

        group_text = (
            "✅ Реєстрацію дроппера успішно завершено!\n\n"
            f"Компанія: {dropper.company_name}\n"
            f"Контакт: {dropper.contact_name}\n"
            f"Телефон: {dropper.phone}\n"
            f"chat_id цієї групи: {dropper.chat_id}\n"
            "Тепер можна оформлювати замовлення через /menu."
        )
        owner_text = (
            "🆕 Новий дроппер зареєстрований\n\n"
            f"Компанія: {dropper.company_name}\n"
            f"Контакт: {dropper.contact_name}\n"
            f"Телефон: {dropper.phone}\n"
            f"Коментар: {dropper.comment or '—'}\n"
            f"chat_id групи: `{dropper.chat_id}`\n"
            f"Хто зареєстрував: @{dropper.registered_by_username or '—'} "
            f"(user_id={dropper.registered_by_user_id or '—'})\n\n"
            "Дроппер уже активний у базі (SQLite)."
        )

        await _notify(chat_id, group_text)
        await _notify_owners(owner_text)

        return {"ok": True, "already_registered": False, "dropper": dropper.to_dict()}

    @app.get("/api/owner/droppers")
    async def owner_list_droppers(
        owner_chat_id: str = Query("", max_length=64),
        owner_user_id: str = Query("", max_length=64),
    ) -> dict:
        _require_owner(owner_chat_id, owner_user_id)
        items = []
        for d in storage.list_droppers():
            if d.status != "active":
                continue
            data = d.to_dict()
            refs = storage.list_referrals(d.id)
            data["referrals_count"] = len(refs)
            data["referrals"] = [
                {
                    "chat_id": r.chat_id,
                    "company_name": r.company_name,
                    "owner_title": r.owner_title,
                    "phone": r.phone,
                    "referral_expires_at": r.referral_expires_at or "",
                }
                for r in refs
            ]
            data["turnover"] = round(storage.dropper_turnover(d.id), 2)
            data["balance"] = storage.get_balance(d.id)
            if d.referred_by_dropper_id:
                ref = storage.get_dropper_by_id(d.referred_by_dropper_id)
                if ref:
                    data["referred_by_name"] = (
                        f"{ref.owner_title} ({ref.company_name})"
                        if ref.owner_title and ref.owner_title != ref.company_name
                        else ref.company_name
                    )
                else:
                    data["referred_by_name"] = ""
            else:
                data["referred_by_name"] = ""
            items.append(data)
        items.sort(key=lambda x: (-float(x.get("turnover") or 0), str(x.get("company_name") or "").casefold()))
        return {"count": len(items), "items": items}

    @app.post("/api/owner/droppers/broadcast")
    async def owner_broadcast_droppers(payload: DropperBroadcastRequest) -> dict:
        _require_owner(payload.owner_chat_id, payload.owner_user_id)
        text = str(payload.message or "").strip()
        if not text:
            raise HTTPException(status_code=400, detail="Введіть текст повідомлення")
        raw_ids = [str(x or "").strip() for x in (payload.chat_ids or [])]
        chat_ids = []
        seen: set[str] = set()
        for cid in raw_ids:
            if not cid or cid in seen:
                continue
            seen.add(cid)
            chat_ids.append(cid)
        if not chat_ids:
            raise HTTPException(status_code=400, detail="Оберіть хоча б одного дроппера")
        if len(chat_ids) > 300:
            raise HTTPException(status_code=400, detail="Занадто багато отримувачів (макс. 300)")

        active = {
            d.chat_id: d
            for d in storage.list_droppers()
            if d.status == "active"
        }
        sent = 0
        failed = 0
        skipped = 0
        errors: list[str] = []
        message = f"📢 Повідомлення від постачальника\n\n{text}"

        for cid in chat_ids:
            dropper = active.get(cid) or active.get(storage.resolve_chat_id(cid) or "")
            if not dropper:
                skipped += 1
                continue
            target = dropper.chat_id
            try:
                cfg = _require_settings()

                def _send(chat: str = target, body: str = message) -> None:
                    import json
                    import urllib.request

                    url = f"https://api.telegram.org/bot{cfg.telegram_token}/sendMessage"
                    req = urllib.request.Request(
                        url,
                        data=json.dumps(
                            {
                                "chat_id": chat,
                                "text": body,
                                "disable_web_page_preview": True,
                            },
                            ensure_ascii=False,
                        ).encode("utf-8"),
                        headers={"Content-Type": "application/json"},
                        method="POST",
                    )
                    with urllib.request.urlopen(req, timeout=20) as resp:
                        resp.read()

                await asyncio.to_thread(_send)
                sent += 1
            except Exception as exc:
                failed += 1
                logger.exception("Broadcast failed for %s", target)
                if len(errors) < 8:
                    errors.append(f"{dropper.company_name}: {exc}")

        return {
            "ok": True,
            "sent": sent,
            "failed": failed,
            "skipped": skipped,
            "errors": errors,
        }

    @app.get("/api/dropper/balance")
    async def dropper_balance(chat_id: str = Query(..., max_length=64)) -> dict:
        dropper = storage.get_dropper_by_chat(chat_id)
        if not dropper:
            raise HTTPException(status_code=404, detail="Дроппера не знайдено")
        ledger_all = storage.list_ledger(dropper.id, limit=5000)
        ledger = ledger_all[:200]
        credited_total = round(sum(x["amount"] for x in ledger_all if x["amount"] > 0), 2)
        debited_total = round(
            abs(sum(x["amount"] for x in ledger_all if x["amount"] < 0)), 2
        )
        program_on = bool(dropper.referral_program_enabled)
        from bot.balance_settle import (
            REFERRAL_BALANCE_ENTRY_TYPES,
            compute_conditional_balance,
            compute_referral_pending_for_referrer,
            split_displayed_balances,
        )

        # Ручні реферальні проводки лишаються на реферальному балансі,
        # навіть якщо програма вимкнена. Інакше сума з’їхала б у баланс замовлень.
        referral_types = (
            tuple(REFERRAL_BALANCE_ENTRY_TYPES)
            if program_on
            else ("referral_manual_credit", "referral_manual_debit")
        )
        referral_earned_total = storage.sum_ledger_entry_types(
            dropper.id, referral_types
        )
        posted_ref_orders = storage.ledger_positive_order_ids(
            dropper.id, "referral_credit"
        )
        referral_pending_total = (
            compute_referral_pending_for_referrer(
                storage,
                dropper.id,
                posted_order_numbers=posted_ref_orders,
            )
            if program_on
            else 0.0
        )

        enriched = []
        for row in ledger:
            item = dict(row)
            related_id = row.get("related_dropper_id")
            if program_on and related_id:
                source = storage.get_dropper_by_id(related_id)
                item["related_dropper_name"] = (
                    source.company_name if source else ""
                )
            else:
                item["related_dropper_name"] = ""
            # Без увімкненої програми — без реферальних підписів у історії.
            if not program_on and item.get("entry_type") in {
                "referral_credit",
                "referral_reversal",
            }:
                item["entry_type"] = (
                    "manual_debit"
                    if item.get("entry_type")
                    in {"referral_reversal", "referral_manual_debit"}
                    else "manual_credit"
                )
                item["title"] = (
                    "Списання" if item["entry_type"] == "manual_debit" else "Нарахування"
                )
                item["note"] = ""
                item["related_dropper_id"] = None
            enriched.append(item)

        balance = storage.get_balance(dropper.id)
        cond = compute_conditional_balance(storage, dropper.id, factual=balance)
        floor = (
            -max(0.0, float(dropper.negative_balance_limit or 0))
            if dropper.allow_negative_balance
            else 0.0
        )
        spend_room = (
            max(0.0, balance - floor) if dropper.allow_negative_balance else 0.0
        )
        note = (
            "Баланс замовлень — прибуток і списання по ваших посилках. "
            "Реферальний баланс — окремо, після отримання замовлень запрошених дропперів. "
            "«Умовно» — сума ще в дорозі, на баланс ще не зарахована. "
            "Оплата з балансу бере загальну суму обох."
            if program_on
            else (
                "Фактичний баланс змінюється після отримання посилки клієнтом: "
                "прибуток з наложки або списання «Дроп ціна». "
                "«Умовно» — прогноз з урахуванням посилок ще в дорозі. "
                "Самі замовлення — у вкладці «Історія»."
            )
        )
        split = split_displayed_balances(
            total_balance=balance,
            referral_earned=referral_earned_total,
            orders_pending=cond["conditional_delta"],
            referral_pending=referral_pending_total,
        )
        return {
            "dropper": dropper.to_public_dict(),
            "balance": balance,
            "conditional_balance": cond["conditional_balance"],
            "conditional_delta": cond["conditional_delta"],
            "orders_balance": split["orders_balance"],
            "orders_conditional_balance": split["orders_conditional_balance"],
            "spend_room": round(spend_room, 2),
            "referral_earned_total": split["referral_balance"],
            "referral_balance": split["referral_balance"],
            "referral_pending_total": split["referral_pending_total"],
            "referral_conditional_total": split["referral_conditional_total"],
            "credited_total": credited_total,
            "debited_total": debited_total,
            "ledger": enriched,
            "referrals": (
                [x for x in enriched if x["entry_type"] == "referral_credit"]
                if program_on
                else []
            ),
            "note": note,
        }

    @app.get("/api/dropper/balance/export.xlsx")
    async def dropper_balance_export(
        chat_id: str = Query(..., max_length=64),
        status: str = Query("", max_length=32),
        date_from: str = Query("", max_length=16),
        date_to: str = Query("", max_length=16),
    ) -> Response:
        from bot.excel_export import (
            build_balance_ledger_xlsx,
            order_matches_export_filters,
            safe_filename,
        )

        dropper = storage.get_dropper_by_chat(chat_id)
        if not dropper:
            raise HTTPException(status_code=404, detail="Дроппера не знайдено")
        ledger_all = storage.list_ledger(dropper.id, limit=5000)
        orders_by_number: dict[str, dict] = {}
        for order in storage.list_orders_for_dropper(dropper.id, limit=500):
            num = str(order.get("order_number") or "").strip()
            if num:
                orders_by_number[num] = order

        export_rows: list[dict] = []
        for row in ledger_all:
            order_no = str(row.get("related_order_id") or "").strip()
            order = orders_by_number.get(order_no) if order_no else None
            if order is not None:
                if not order_matches_export_filters(
                    order,
                    status=status,
                    date_from=date_from.strip(),
                    date_to=date_to.strip(),
                ):
                    continue
            elif str(status or "").strip() and str(status).strip().lower() not in {
                "",
                "all",
            }:
                continue
            elif date_from.strip() or date_to.strip():
                day = str(row.get("created_at") or "")[:10]
                if date_from.strip() and (not day or day < date_from.strip()):
                    continue
                if date_to.strip() and (not day or day > date_to.strip()):
                    continue
            export_rows.append({"ledger": row, "order": order})

        data = build_balance_ledger_xlsx(export_rows, sheet_title="Баланс")
        filename = safe_filename(f"balance_{dropper.company_name or dropper.chat_id}")
        return Response(
            content=data,
            media_type=(
                "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
            ),
            headers={"Content-Disposition": f'attachment; filename="{filename}"'},
        )

    @app.get("/api/owner/balances")
    async def owner_balances(
        owner_chat_id: str = Query("", max_length=64),
        owner_user_id: str = Query("", max_length=64),
    ) -> dict:
        _require_owner(owner_chat_id, owner_user_id)
        items = storage.list_dropper_balances()
        referral_history = []
        for entry_type in (
            "referral_credit",
            "referral_manual_credit",
            "referral_manual_debit",
        ):
            referral_history.extend(
                storage.list_ledger(entry_type=entry_type, limit=100)
            )
        referral_history.sort(key=lambda row: int(row.get("id") or 0), reverse=True)
        referral_history = referral_history[:100]
        # збагачуємо іменами
        enriched = []
        for row in referral_history:
            beneficiary = storage.get_dropper_by_id(row["dropper_id"])
            source = (
                storage.get_dropper_by_id(row["related_dropper_id"])
                if row.get("related_dropper_id")
                else None
            )
            enriched.append(
                {
                    **row,
                    "beneficiary_name": beneficiary.company_name if beneficiary else "",
                    "source_name": source.company_name if source else "",
                }
            )
        return {
            "count": len(items),
            "items": items,
            "referral_history": enriched,
            "rule": "Реф.% рахується від дроп-ціни замовлення приведеного дроппера і падає на баланс лише після отримання посилки.",
        }

    @app.post("/api/owner/droppers/{chat_id}/balance/adjust")
    async def owner_balance_adjust(
        chat_id: str,
        payload: OwnerBalanceAdjustRequest,
    ) -> dict:
        """Ручне нарахування (+) або списання (−) по балансу дроппера."""
        import uuid

        from bot.credit_holidays import evaluate_credit_holidays

        _require_owner(payload.owner_chat_id, payload.owner_user_id)
        dropper = storage.get_dropper_by_chat(chat_id.strip())
        if not dropper:
            raise HTTPException(status_code=404, detail="Дроппера не знайдено")

        direction = str(payload.direction or "").strip().lower()
        if direction not in {"credit", "debit"}:
            raise HTTPException(
                status_code=400,
                detail="direction: credit або debit",
            )
        wallet = str(payload.wallet or "orders").strip().lower()
        if wallet not in {"orders", "referral"}:
            raise HTTPException(
                status_code=400,
                detail="wallet: orders або referral",
            )
        if wallet == "referral" and not _dropper_is_darya_dmitrievna(dropper):
            raise HTTPException(
                status_code=403,
                detail=(
                    "Ручне коригування реферального балансу доступне "
                    "лише для Дарії Дмитрівни"
                ),
            )
        amount_abs = round(abs(float(payload.amount)), 2)
        if amount_abs <= 0:
            raise HTTPException(status_code=400, detail="Сума має бути більшою за 0")

        note = str(payload.note or "").strip()
        if wallet == "referral" and direction == "credit":
            signed = amount_abs
            entry_type = "referral_manual_credit"
            title = "Ручне нарахування реферального балансу"
            default_note = "Нарахування реферального балансу від власника"
        elif wallet == "referral":
            signed = -amount_abs
            entry_type = "referral_manual_debit"
            title = "Ручне списання реферального балансу"
            default_note = "Списання реферального балансу від власника"
        elif direction == "credit":
            signed = amount_abs
            entry_type = "manual_credit"
            title = "Ручне нарахування"
            default_note = "Оплата / нарахування від власника"
        else:
            signed = -amount_abs
            entry_type = "manual_debit"
            title = "Ручне списання"
            default_note = "Списання / борг від власника"

        entry = storage.add_ledger_entry(
            dropper_id=dropper.id,
            amount=signed,
            entry_type=entry_type,
            title=title,
            note=note or default_note,
            related_order_id=f"manual-{uuid.uuid4().hex}",
        )
        if not entry:
            raise HTTPException(status_code=500, detail="Не вдалося записати в ledger")

        evaluate_credit_holidays(storage, dropper)
        balance = storage.get_balance(dropper.id)
        from bot.balance_settle import compute_conditional_balance

        cond = compute_conditional_balance(storage, dropper.id, factual=balance)
        return {
            "ok": True,
            "entry": entry,
            "balance": balance,
            "conditional_balance": cond.get("conditional_balance"),
            "dropper": (storage.get_dropper_by_chat(chat_id) or dropper).to_dict(),
        }

    @app.get("/api/owner/blacklist")
    async def owner_list_blacklist(
        owner_chat_id: str = Query("", max_length=64),
        owner_user_id: str = Query("", max_length=64),
    ) -> dict:
        _require_owner(owner_chat_id, owner_user_id)
        from bot.buyout import build_client_phone_profile

        items = storage.list_phone_blacklist()
        enriched: list[dict] = []
        for item in items:
            row = dict(item)
            try:
                profile = build_client_phone_profile(
                    storage,
                    row.get("phone_digits") or "",
                    include_orders=False,
                )
                row["buyout"] = profile.get("buyout") or {}
                row["orders_total"] = int(profile.get("orders_total") or 0)
            except Exception:
                row["buyout"] = {}
                row["orders_total"] = 0
            enriched.append(row)
        return {"count": len(enriched), "items": enriched}

    @app.get("/api/owner/blacklist/client")
    async def owner_blacklist_client(
        phone: str = Query(..., min_length=5, max_length=32),
        owner_chat_id: str = Query("", max_length=64),
        owner_user_id: str = Query("", max_length=64),
        limit: int = Query(100, ge=1, le=200),
    ) -> dict:
        _require_owner(owner_chat_id, owner_user_id)
        from bot.buyout import build_client_phone_profile

        profile = build_client_phone_profile(
            storage, phone, include_orders=True, orders_limit=limit
        )
        if not profile.get("phone_digits"):
            raise HTTPException(status_code=400, detail="Невірний номер телефону")
        return profile

    @app.post("/api/owner/blacklist")
    async def owner_add_blacklist(payload: PhoneBlacklistRequest) -> dict:
        _require_owner(payload.owner_chat_id, payload.owner_user_id)
        try:
            entry = storage.add_phone_blacklist(
                payload.phone,
                note=payload.note,
                created_by_user_id=payload.owner_user_id,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"ok": True, "item": entry}

    @app.delete("/api/owner/blacklist/{entry_id}")
    async def owner_delete_blacklist(
        entry_id: int,
        owner_chat_id: str = Query("", max_length=64),
        owner_user_id: str = Query("", max_length=64),
    ) -> dict:
        _require_owner(owner_chat_id, owner_user_id)
        ok = storage.remove_phone_blacklist(entry_id)
        if not ok:
            raise HTTPException(status_code=404, detail="Запис не знайдено")
        return {"ok": True}

    @app.get("/api/checkout/blacklist-check")
    async def checkout_blacklist_check(
        phone: str = Query(..., min_length=5, max_length=32),
    ) -> dict:
        blocked = storage.is_phone_blacklisted(phone)
        return {
            "blocked": blocked,
            "message": (
                "Клієнт у чорному списку. Відправка неможлива. "
                "Зверніться до постачальника."
                if blocked
                else ""
            ),
        }

    @app.get("/api/owner/staff")
    async def owner_list_staff(
        owner_chat_id: str = Query("", max_length=64),
        owner_user_id: str = Query("", max_length=64),
    ) -> dict:
        _require_owner(owner_chat_id, owner_user_id)
        items = [s.to_dict() for s in storage.list_staff()]
        return {"count": len(items), "items": items}

    @app.post("/api/owner/staff")
    async def owner_add_staff(payload: StaffCreateRequest) -> dict:
        cfg = _require_owner(
            payload.owner_chat_id, payload.owner_user_id or payload.created_by_user_id
        )
        identity = (payload.telegram or payload.telegram_user_id or "").strip()
        if not identity:
            raise HTTPException(status_code=400, detail="Вкажіть Telegram @username")
        user_id, resolved_username = await _resolve_telegram_staff_identity(cfg, identity)
        username = resolved_username or _norm_tg_username(payload.username or identity)
        try:
            member = storage.upsert_staff(
                telegram_user_id=user_id,
                role=payload.role,
                full_name=payload.full_name,
                username=username,
                created_by_user_id=payload.created_by_user_id,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"ok": True, "staff": member.to_dict()}

    @app.post("/api/owner/droppers/{chat_id}/settings")
    async def owner_update_dropper_settings(
        chat_id: str,
        payload: DropperSettingsUpdateRequest,
    ) -> dict:
        _require_owner(payload.owner_chat_id, payload.owner_user_id)
        dropper = storage.update_dropper_settings(
            chat_id,
            allow_cod=payload.allow_cod,
            allow_negative_balance=payload.allow_negative_balance,
            negative_balance_limit=payload.negative_balance_limit,
            extra_discount_percent=payload.extra_discount_percent,
            orders_disabled=payload.orders_disabled,
            referral_percent=payload.referral_percent,
            referral_program_enabled=payload.referral_program_enabled,
            referral_months=payload.referral_months,
            owner_comment=payload.owner_comment,
            owner_title=payload.owner_title,
            credit_holidays_days=payload.credit_holidays_days,
        )
        if not dropper:
            raise HTTPException(status_code=404, detail="Дроппера не знайдено")
        # Після зміни ліміту/канікул — перерахувати стан боргу
        from bot.credit_holidays import evaluate_credit_holidays

        evaluate_credit_holidays(storage, dropper)
        dropper = storage.get_dropper_by_chat(chat_id) or dropper
        return {"ok": True, "dropper": dropper.to_dict()}

    @app.post("/api/owner/droppers/{chat_id}/referrals")
    async def owner_add_referral(
        chat_id: str,
        payload: OwnerReferralLinkRequest,
    ) -> dict:
        """Додати дроппера в реферальне дерево (referred → referrer=chat_id)."""
        _require_owner(payload.owner_chat_id, payload.owner_user_id)
        referrer = storage.get_dropper_by_chat(chat_id)
        if not referrer:
            raise HTTPException(status_code=404, detail="Дроппера-реферера не знайдено")
        referred = storage.get_dropper_by_chat(payload.referred_chat_id.strip())
        if not referred:
            raise HTTPException(status_code=404, detail="Дроппера для привʼязки не знайдено")
        try:
            storage.assign_dropper_referrer(
                referred_dropper_id=referred.id,
                referrer_dropper_id=referrer.id,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        refs = storage.list_referrals(referrer.id)
        return {
            "ok": True,
            "referrals": [
                {
                    "chat_id": r.chat_id,
                    "company_name": r.company_name,
                    "phone": r.phone,
                    "referral_expires_at": r.referral_expires_at or "",
                }
                for r in refs
            ],
        }

    @app.delete("/api/owner/droppers/{chat_id}/referrals/{referred_chat_id}")
    async def owner_remove_referral(
        chat_id: str,
        referred_chat_id: str,
        owner_chat_id: str = Query("", max_length=64),
        owner_user_id: str = Query("", max_length=64),
    ) -> dict:
        _require_owner(owner_chat_id, owner_user_id)
        referrer = storage.get_dropper_by_chat(chat_id)
        if not referrer:
            raise HTTPException(status_code=404, detail="Дроппера не знайдено")
        referred = storage.get_dropper_by_chat(referred_chat_id)
        if not referred:
            raise HTTPException(status_code=404, detail="Привʼязаного дроппера не знайдено")
        if int(referred.referred_by_dropper_id or 0) != int(referrer.id):
            raise HTTPException(status_code=400, detail="Цей дроппер не в дереві реферера")
        storage.clear_dropper_referrer(referred.id)
        refs = storage.list_referrals(referrer.id)
        return {
            "ok": True,
            "referrals": [
                {
                    "chat_id": r.chat_id,
                    "company_name": r.company_name,
                    "phone": r.phone,
                    "referral_expires_at": r.referral_expires_at or "",
                }
                for r in refs
            ],
        }

    @app.delete("/api/owner/droppers/{chat_id}")
    async def owner_delete_dropper(
        chat_id: str,
        owner_chat_id: str = Query("", max_length=64),
        owner_user_id: str = Query("", max_length=64),
    ) -> dict:
        _require_owner(owner_chat_id, owner_user_id)
        dropper = storage.get_dropper_by_chat(chat_id)
        if not dropper:
            raise HTTPException(status_code=404, detail="Дроппера не знайдено")
        name = dropper.company_name
        ok = storage.delete_dropper(chat_id)
        if not ok:
            raise HTTPException(status_code=404, detail="Дроппера не знайдено")
        return {"ok": True, "deleted": name, "chat_id": chat_id}

    @app.post("/api/owner/orders/purge")
    async def owner_purge_orders(payload: OwnerPurgeOrdersRequest) -> dict:
        from bot.order_purge import purge_dropper_orders

        _require_owner(payload.owner_chat_id, payload.owner_user_id)
        numbers = [
            str(x or "").strip()
            for x in (payload.order_numbers or [])
            if str(x or "").strip()
        ]
        if not numbers:
            raise HTTPException(status_code=400, detail="Вкажіть номери замовлень")
        if len(numbers) > 50:
            raise HTTPException(status_code=400, detail="Занадто багато номерів (макс. 50)")
        result = purge_dropper_orders(
            storage,
            dropper_name=payload.dropper_name,
            order_numbers=numbers,
        )
        if not result.get("ok"):
            raise HTTPException(
                status_code=404,
                detail=str(result.get("error") or "Дроппера не знайдено"),
            )
        return result

    @app.get("/api/products/colors")
    async def product_colors(
        q: str = Query("", max_length=64),
        limit: int = Query(40, ge=1, le=200),
    ) -> dict:
        try:
            colors = catalog.list_colors(query=q, limit=limit)
        except Exception:
            logger.exception("Ошибка чтения цветов каталога")
            raise HTTPException(status_code=500, detail="Не удалось прочитать каталог") from None
        return {"query": q.strip(), "count": len(colors), "items": colors}

    @app.get("/api/products/search")
    async def search_products(
        q: str = Query("", max_length=120),
        code: str = Query("", max_length=64),
        color: str = Query("", max_length=64),
        chat_id: str = Query("", max_length=64),
        limit: int = Query(80, ge=1, le=200),
    ) -> dict:
        query = (q or code or "").strip()
        color_q = color.strip()
        if not query and not color_q:
            raise HTTPException(status_code=400, detail="Вкажіть пошуковий запит або колір")
        try:
            variants = catalog.search(query=query, color=color_q, limit=limit)
        except Exception:
            logger.exception("Ошибка поиска query=%s color=%s", query, color_q)
            raise HTTPException(status_code=500, detail="Не удалось прочитать каталог") from None

        dropper = storage.get_dropper_by_chat(chat_id) if chat_id else None
        discount = float(dropper.extra_discount_percent) if dropper else 0.0
        items = []
        for v in variants:
            data = v.to_dict()
            shown, original = _apply_dropper_discount(data.get("drop_price") or "", discount)
            data["drop_price"] = shown
            if original is not None:
                data["drop_price_original"] = original
                data["extra_discount_percent"] = discount
            items.append(data)

        return {
            "query": query,
            "color": color_q,
            "count": len(items),
            "items": items,
        }

    @app.get("/api/np/settlements")
    async def search_settlements(
        q: str = Query(..., min_length=2, max_length=100),
        limit: int = Query(20, ge=1, le=50),
    ) -> dict:
        if not _np_any_configured():
            raise HTTPException(status_code=503, detail="Немає API-ключа Нової Пошти")
        try:
            items = await asyncio.to_thread(
                _np_call, "settlements", lambda c: c.search_settlements(q, limit)
            )
        except NovaPoshtaError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc
        except Exception:
            logger.exception("NP settlements failed")
            raise HTTPException(status_code=502, detail="Помилка пошуку населених пунктів") from None
        return {"query": q.strip(), "count": len(items), "items": [i.to_dict() for i in items]}

    @app.get("/api/np/warehouses")
    async def search_warehouses(
        city_ref: str = Query(..., min_length=10, max_length=64),
        q: str = Query("", max_length=100),
        limit: int = Query(30, ge=1, le=500),
    ) -> dict:
        if not _np_any_configured():
            raise HTTPException(status_code=503, detail="Немає API-ключа Нової Пошти")
        try:
            items = await asyncio.to_thread(
                _np_call,
                "warehouses",
                lambda c: c.search_warehouses(city_ref, q, limit),
            )
        except NovaPoshtaError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc
        except Exception:
            logger.exception("NP warehouses failed")
            raise HTTPException(status_code=502, detail="Помилка пошуку відділень") from None
        return {
            "city_ref": city_ref.strip(),
            "query": q.strip(),
            "count": len(items),
            "items": [i.to_dict() for i in items],
        }

    @app.get("/api/np/streets")
    async def search_streets(
        q: str = Query(..., min_length=2, max_length=100),
        settlement_ref: str = Query("", max_length=64),
        city_ref: str = Query("", max_length=64),
        limit: int = Query(20, ge=1, le=50),
    ) -> dict:
        if not _np_any_configured():
            raise HTTPException(status_code=503, detail="Немає API-ключа Нової Пошти")
        if not settlement_ref.strip() and not city_ref.strip():
            raise HTTPException(status_code=400, detail="Потрібен settlement_ref або city_ref")
        try:
            items = await asyncio.to_thread(
                _np_call,
                "streets",
                lambda c: c.search_streets(settlement_ref, q, city_ref, limit),
            )
        except NovaPoshtaError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc
        except Exception:
            logger.exception("NP streets failed")
            raise HTTPException(status_code=502, detail="Помилка пошуку вулиць") from None
        return {
            "query": q.strip(),
            "settlement_ref": settlement_ref.strip(),
            "city_ref": city_ref.strip(),
            "count": len(items),
            "items": [i.to_dict() for i in items],
        }

    @app.post("/api/np/webhook")
    async def np_tracking_webhook(
        request: Request,
        token: str = Query("", max_length=128),
    ) -> dict:
        """
        Основний канал статусів — опитування раз на ~6 год.
        Webhook (якщо НП підключений) — додатковий push на цей URL.
        Захист: якщо задано NP_WEBHOOK_TOKEN — обовʼязковий ?token=...
        """
        expected = os.getenv("NP_WEBHOOK_TOKEN", "").strip()
        if expected and token.strip() != expected:
            raise HTTPException(status_code=403, detail="Невірний webhook token")
        try:
            body = await request.json()
        except Exception as exc:
            raise HTTPException(status_code=400, detail="Очікується JSON") from exc
        from bot.np_fulfillment import apply_webhook_payload

        stats = await apply_webhook_payload(
            storage, body, notify=_notify, owner_notify=_notify_owners
        )
        logger.info("NP webhook: %s", stats)
        return {"ok": True, **stats}

    def _balance_spend_room(dropper) -> float:
        # Робота з балансом дозволена лише якщо увімкнено мінус-баланс
        if not getattr(dropper, "allow_negative_balance", False):
            return 0.0
        balance = storage.get_balance(dropper.id)
        floor = -max(0.0, float(dropper.negative_balance_limit or 0))
        return max(0.0, balance - floor)

    def _assert_requisites_receipt(
        payload: OrderCreateRequest, *, existing_receipt_name: str = ""
    ) -> None:
        if payload.payment_method != "requisites":
            return
        name = str(payload.receipt_name or "").strip()
        b64 = str(getattr(payload, "receipt_pdf_base64", None) or "").strip()
        existing = str(existing_receipt_name or "").strip()
        if b64:
            check_name = name or existing
            if not check_name.lower().endswith(".pdf"):
                raise HTTPException(
                    status_code=400,
                    detail="Квитанція має бути у форматі PDF",
                )
            return
        if existing:
            if name and not name.lower().endswith(".pdf"):
                raise HTTPException(
                    status_code=400,
                    detail="Квитанція має бути у форматі PDF",
                )
            return
        raise HTTPException(
            status_code=400,
            detail="Прикріпіть PDF квитанцію оплати",
        )

    def _validate_order_payload(
        payload: OrderCreateRequest,
        dropper,
        *,
        for_owner_edit: bool = False,
        existing_receipt_name: str = "",
    ) -> tuple[float, float, float, float]:
        if not for_owner_edit and dropper.orders_disabled:
            raise HTTPException(status_code=403, detail="Передачу замовлень заблоковано")
        if not for_owner_edit and dropper.credit_holidays_blocked:
            raise HTTPException(
                status_code=403,
                detail="Передачу заблоковано: вичерпано кредитні канікули. Погасіть борг повністю.",
            )
        if not payload.cart:
            raise HTTPException(status_code=400, detail="Кошик порожній")
        total = max(0.0, float(payload.total or 0))
        cart_sum = 0.0
        for item in payload.cart:
            try:
                price = float(str(item.get("drop_price") or "0").replace(",", "."))
            except (TypeError, ValueError):
                price = 0.0
            qty = max(1, int(item.get("qty") or 1))
            cart_sum += price * qty
        if abs(cart_sum - total) > 1.0 and total <= 0:
            total = round(cart_sum, 2)
        if total <= 0 and cart_sum > 0:
            total = round(cart_sum, 2)
        prepay = max(0.0, float(payload.prepay or 0))
        cod_amount = max(0.0, float(payload.cod_amount or 0))
        debit = 0.0
        if not str(payload.phone or "").strip():
            raise HTTPException(status_code=400, detail="Вкажіть номер телефону клієнта")
        if not for_owner_edit and storage.is_phone_blacklisted(payload.phone):
            raise HTTPException(
                status_code=400,
                detail=(
                    "Клієнт у чорному списку. Відправка неможлива. "
                    "Зверніться до постачальника."
                ),
            )

        if payload.own_ttn:
            if payload.payment_method not in ("requisites", "balance"):
                raise HTTPException(
                    status_code=400,
                    detail="При власній ТТН доступна оплата на реквізити або з балансу",
                )
            try:
                _own_ttn_carrier_and_number(
                    payload.own_ttn_carrier or "nova_poshta",
                    payload.ttn_number or "",
                )
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
            if not for_owner_edit:
                if not str(payload.ttn_pdf_name or "").strip():
                    raise HTTPException(
                        status_code=400,
                        detail="Прикріпіть файл PDF 100×100",
                    )
                pdf_name = str(payload.ttn_pdf_name or "").strip().lower()
                if not pdf_name.endswith(".pdf"):
                    raise HTTPException(
                        status_code=400,
                        detail="Файл 100×100 має бути у форматі PDF",
                    )
                pdf_b64 = str(getattr(payload, "ttn_pdf_base64", None) or "").strip()
                if not pdf_b64:
                    raise HTTPException(
                        status_code=400,
                        detail="Не вдалося прочитати PDF — оберіть файл етикетки ще раз",
                    )
            # Номер ТТН має збігатися з етикеткою PDF — інакше замовлення не приймаємо.
        elif not for_owner_edit and not getattr(dropper, "allow_cod", False):
            # Без наложенки від постачальника дроппер може передавати лише за власною ТТН
            raise HTTPException(
                status_code=403,
                detail="Відправлення накладним платежем заблоковано постачальником",
            )

        if payload.payment_method == "balance":
            if not for_owner_edit and not dropper.allow_negative_balance:
                raise HTTPException(
                    status_code=403,
                    detail="Оплата з балансу для вас вимкнена",
                )
            if not for_owner_edit:
                room = _balance_spend_room(dropper)
                if total > room + 0.01:
                    raise HTTPException(
                        status_code=400,
                        detail=(
                            f"Недостатньо доступного балансу "
                            f"(потрібно {round(total)} грн, доступно {round(room)} грн)"
                        ),
                    )
            debit = round(total, 2)
            prepay = 0.0
            cod_amount = 0.0
        elif payload.own_ttn:
            cod_amount = 0.0
            prepay = 0.0
        elif payload.payment_method == "cod":
            if not for_owner_edit and not getattr(dropper, "allow_cod", False):
                raise HTTPException(
                    status_code=403,
                    detail="Передачу замовлень наложкою для вас вимкнено",
                )
            if cod_amount < 0:
                raise HTTPException(status_code=400, detail="Вкажіть суму накладного платежу")
            if prepay > cod_amount + 0.01:
                raise HTTPException(
                    status_code=400,
                    detail="Передплата не може перевищувати суму накладного платежу",
                )
            if not for_owner_edit:
                room = _balance_spend_room(dropper)
                max_prepay = total + room
                if prepay > max_prepay + 0.01:
                    raise HTTPException(
                        status_code=400,
                        detail=f"Передплата не може перевищувати {round(max_prepay)} грн",
                    )
            debit = max(0.0, round(prepay - total, 2))
        else:
            cod_amount = 0.0
            prepay = 0.0

        if not for_owner_edit:
            _assert_requisites_receipt(
                payload, existing_receipt_name=existing_receipt_name
            )

        if payload.own_ttn:
            # Доставка й ПІБ не з форми. Номер ТТН звіряється з етикеткою PDF.
            pass
        elif for_owner_edit:
            # Власник може правити текст без повторного вибору з автокомпліту НП
            if not payload.first_name.strip() or not payload.last_name.strip():
                raise HTTPException(status_code=400, detail="Вкажіть ім'я та прізвище отримувача")
        else:
            if not payload.first_name.strip() or not payload.last_name.strip():
                raise HTTPException(status_code=400, detail="Вкажіть ім'я та прізвище отримувача")
            if not payload.city_ref.strip():
                raise HTTPException(status_code=400, detail="Оберіть населений пункт")
            if payload.delivery_method == "np_warehouse" and not payload.warehouse_ref:
                raise HTTPException(status_code=400, detail="Оберіть відділення/поштомат")
            if payload.delivery_method == "np_courier":
                if not payload.patronymic.strip():
                    raise HTTPException(status_code=400, detail="Для курʼєра вкажіть по батькові")
                if not payload.street_ref or not payload.house.strip():
                    raise HTTPException(status_code=400, detail="Вкажіть адресу для курʼєра")

        return total, prepay, debit, cod_amount

    def _format_dropper_accept_message(order: dict, dropper) -> str:
        payload = order.get("payload") or {}
        cart = payload.get("cart") or []
        lines = [
            "✅ Замовлення прийнято",
            "",
            f"Номер: {order.get('order_number')}",
            f"Сума: {round(float(order.get('total') or 0))} ₴",
        ]
        if order.get("cod_amount"):
            lines.append(f"Накладений платіж: {round(float(order.get('cod_amount') or 0))} ₴")
        if order.get("prepay"):
            lines.append(f"Передплата: {round(float(order.get('prepay') or 0))} ₴")
        if order.get("prepay_balance_debit"):
            lines.append(
                f"З балансу спишеться після отримання: "
                f"{round(float(order.get('prepay_balance_debit') or 0))} ₴"
            )
        method = (order.get("payment_method") or "").strip()
        if method == "balance":
            lines.append("Оплата: з балансу")
        elif method == "requisites":
            lines.append("Оплата: на реквізити")
        elif method == "cod":
            lines.append("Оплата: при отриманні")
        if order.get("own_ttn") and order.get("ttn_number"):
            carrier = ((order.get("payload") or {}).get("own_ttn_carrier") or "").strip()
            if carrier == "rozetka":
                lines.append(f"Ваш RMP: {order.get('ttn_number')}")
            elif carrier == "ukrposhta":
                lines.append(f"Ваш ШКІ Укрпошти: {order.get('ttn_number')}")
            else:
                lines.append(f"Ваша ТТН: {order.get('ttn_number')}")
        elif order.get("ttn_number"):
            lines.append(f"ТТН: {order.get('ttn_number')}")
        else:
            lines.append("ТТН: створюється через API Нової Пошти…")
        lines.append("")
        lines.append("Товари:")
        for item in cart[:20]:
            code = item.get("code") or ""
            name = item.get("name") or ""
            qty = item.get("qty") or 1
            lines.append(f"• {code} — {name} × {qty}")
        if len(cart) > 20:
            lines.append(f"… ще {len(cart) - 20}")
        lines.append("")
        lines.append("Деталі — у вкладці «Історія замовлень» Mini App.")
        return "\n".join(lines)

    async def _reject_if_own_ttn_pdf_mismatch(
        *,
        dropper,
        pdf_b64: str,
        ttn_number: str,
        carrier: str,
        filename: str,
        phone: str,
        notify_dropper: bool = True,
    ) -> None:
        from bot.ttn_pdf_verify import (
            decode_pdf_base64,
            format_ttn_pdf_reject_message,
            verify_ttn_pdf,
        )

        try:
            pdf_bytes = decode_pdf_base64(pdf_b64)
            check = verify_ttn_pdf(
                pdf_bytes=pdf_bytes,
                ttn_number=ttn_number,
                carrier=carrier,
                filename=filename,
                phone=phone,
            )
        except ValueError as exc:
            check = {
                "ok": False,
                "ttn_ok": False,
                "expected": ttn_number,
                "found": [],
                "message": str(exc),
            }
        if check.get("ok"):
            return
        if notify_dropper and dropper is not None:
            try:
                await _notify(
                    dropper.chat_id,
                    format_ttn_pdf_reject_message(check, ttn_number=ttn_number),
                )
            except Exception:
                logger.exception(
                    "notify ttn pdf reject failed chat=%s",
                    getattr(dropper, "chat_id", ""),
                )
        detail = str(check.get("message") or "").strip() or (
            "Замовлення не прийнято: номер ТТН не збігається з етикеткою PDF."
        )
        raise HTTPException(status_code=400, detail=detail)

    def _duplicate_own_ttn_message(existing: dict, ttn_number: str) -> str:
        ttn = str(ttn_number or existing.get("ttn_number") or "").strip()
        order_no = str(existing.get("order_number") or "").strip()
        if order_no:
            return (
                f"Неможливо подати замовлення: замовлення з ТТН {ttn} "
                f"уже є в системі ({order_no})."
            )
        return (
            f"Неможливо подати замовлення: замовлення з ТТН {ttn} "
            "уже є в системі."
        )

    async def _reject_if_duplicate_own_ttn(
        *,
        dropper,
        ttn_number: str,
        exclude_order_id: int | None = None,
        notify_dropper: bool = True,
    ) -> None:
        existing = storage.find_active_order_by_ttn(
            ttn_number, exclude_order_id=exclude_order_id
        )
        if not existing:
            return
        detail = _duplicate_own_ttn_message(existing, ttn_number)
        if notify_dropper and dropper is not None:
            try:
                await _notify(
                    dropper.chat_id,
                    "❌ Замовлення не прийнято\n" + detail,
                )
            except Exception:
                logger.exception(
                    "notify duplicate ttn reject failed chat=%s",
                    getattr(dropper, "chat_id", ""),
                )
        raise HTTPException(status_code=400, detail=detail)

    @app.post("/api/orders")
    async def create_order(payload: OrderCreateRequest) -> dict:
        dropper = storage.get_dropper_by_chat(payload.chat_id)
        if not dropper:
            raise HTTPException(status_code=404, detail="Дроппера не знайдено")
        total, prepay, debit, cod_amount = _validate_order_payload(payload, dropper)

        own_ttn = bool(payload.own_ttn)
        if own_ttn:
            try:
                carrier, ttn_number = _own_ttn_carrier_and_number(
                    payload.own_ttn_carrier or "nova_poshta",
                    payload.ttn_number or "",
                )
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
        else:
            carrier = ""
            ttn_number = ""
        if own_ttn:
            ttn_status = "provided"
        else:
            ttn_status = "pending_create"

        if own_ttn:
            await _reject_if_duplicate_own_ttn(
                dropper=dropper,
                ttn_number=ttn_number,
            )

        if own_ttn:
            await _reject_if_own_ttn_pdf_mismatch(
                dropper=dropper,
                pdf_b64=str(getattr(payload, "ttn_pdf_base64", None) or "").strip(),
                ttn_number=ttn_number,
                carrier=carrier,
                filename=str(payload.ttn_pdf_name or ""),
                phone=str(payload.phone or ""),
            )

        safe_cart = []
        for item in payload.cart:
            safe_cart.append(
                {
                    "product_id": item.get("product_id") or "",
                    "code": item.get("code") or "",
                    "name": item.get("name") or "",
                    "color": item.get("color") or "",
                    "qty": max(1, int(item.get("qty") or 1)),
                    "drop_price": item.get("drop_price") or "",
                    "drop_price_original": item.get("drop_price_original") or "",
                    "extra_discount_percent": item.get("extra_discount_percent") or 0,
                    "stock": item.get("stock"),
                    "photo_url": item.get("photo_url") or "",
                    "retail_price": item.get("retail_price") or "",
                    "location": item.get("location") or "",
                }
            )

        # Підтягнути РРЦ / розташування з каталогу для Sheet і пакування
        try:
            from bot.orders_sheets import _lookup_variant_meta

            for item in safe_cart:
                if item.get("retail_price") and item.get("location"):
                    continue
                retail, loc, *_rest = _lookup_variant_meta(
                    catalog, str(item.get("code") or ""), str(item.get("color") or "")
                )
                if not item.get("retail_price") and retail:
                    item["retail_price"] = retail
                if not item.get("location") and loc:
                    item["location"] = loc
        except Exception:
            logger.exception("cart enrich location/retail failed")

        # Лише читання F: замовлення не списує наявність у таблиці.
        try:
            catalog.consume_cart_stock(safe_cart)
        except InsufficientStockError as exc:
            raise HTTPException(status_code=400, detail=str(exc) or "Немає в наявності") from exc
        except Exception:
            logger.exception("Stock consume failed before order create")
            raise HTTPException(
                status_code=503,
                detail="Не вдалося оновити наявність у таблиці. Спробуйте ще раз.",
            )

        from bot.np_fulfillment import build_cart_ttn_description

        cargo_desc = build_cart_ttn_description(safe_cart)
        estimated = float(payload.estimated_cost or 0)
        if estimated <= 0:
            estimated = max(1.0, total)

        order_payload = {
            "recipient": {
                "first_name": payload.first_name.strip(),
                "patronymic": payload.patronymic.strip(),
                "last_name": payload.last_name.strip(),
                "phone": payload.phone.strip(),
            },
            "delivery": {
                "method": "own_ttn" if own_ttn else payload.delivery_method,
                "city": payload.city,
                "city_ref": payload.city_ref,
                "settlement_ref": payload.settlement_ref,
                "warehouse": payload.warehouse,
                "warehouse_ref": payload.warehouse_ref,
                "street": payload.street,
                "street_ref": payload.street_ref,
                "house": payload.house,
                "apartment": payload.apartment,
                "np_city": payload.np_city,
                "np_warehouse": payload.np_warehouse,
                "np_street": payload.np_street,
            },
            "payment": {
                "method": payload.payment_method,
                "prepay": prepay,
                "cod_amount": cod_amount,
                "prepay_balance_debit": debit,
                "receipt_name": payload.receipt_name,
            },
            "shipment": {
                "payer_type": payload.payer_type or "Recipient",
                "estimated_cost": estimated,
                "description": cargo_desc,
            },
            "own_ttn": own_ttn,
            "own_ttn_carrier": carrier,
            "ttn_number": ttn_number,
            "ttn_pdf_name": payload.ttn_pdf_name,
            "comment": payload.comment.strip(),
            "cart": safe_cart,
            "created_by_user_id": payload.user_id.strip(),
        }

        if own_ttn:
            delivery_method = "own_ttn"
        else:
            delivery_method = payload.delivery_method

        if own_ttn:
            await _reject_if_duplicate_own_ttn(
                dropper=dropper,
                ttn_number=ttn_number,
            )

        order = storage.create_order(
            dropper_id=dropper.id,
            chat_id=dropper.chat_id,
            payment_method=payload.payment_method,
            delivery_method=delivery_method,
            own_ttn=own_ttn,
            total=total,
            prepay=prepay,
            prepay_balance_debit=debit,
            cod_amount=cod_amount,
            ttn_number=ttn_number,
            ttn_status=ttn_status,
            payload=order_payload,
        )
        from bot.warehouse import initial_warehouse_stage

        wh_stage = initial_warehouse_stage()
        storage.set_order_warehouse_stage(int(order["id"]), wh_stage)
        storage.merge_order_payload(int(order["id"]), {"warehouse_stage": wh_stage})
        order = storage.get_order(int(order["id"])) or order

        receipt_b64 = str(getattr(payload, "receipt_pdf_base64", None) or "").strip()
        if payload.payment_method == "requisites" and receipt_b64:
            try:
                from bot.ttn_drive import decode_pdf_base64, persist_order_receipt_pdf

                persist_order_receipt_pdf(
                    storage,
                    order,
                    pdf_bytes=decode_pdf_base64(receipt_b64),
                    filename=str(payload.receipt_name or "")
                    or f"{order.get('order_number')}_receipt.pdf",
                )
                order = storage.get_order(int(order["id"])) or order
            except Exception:
                logger.exception(
                    "receipt pdf save after order %s failed",
                    order.get("order_number"),
                )

        if debit > 0:
            # Суму запам'ятовуємо; проводка на баланс — лише після забрання.
            storage.merge_order_payload(
                order["id"],
                {
                    "pending_balance_debit": debit,
                    "pending_balance_debit_method": payload.payment_method,
                },
            )

        try:
            await _notify(
                dropper.chat_id,
                _format_dropper_accept_message(order, dropper),
            )
            storage.update_order_flags(order["id"], notify_dropper_status="sent")
            order = storage.get_order(order["id"]) or order
        except Exception:
            logger.exception("Не вдалося повідомити дроппера про заказ %s", order["order_number"])
            storage.update_order_flags(order["id"], notify_dropper_status="error")

        if not own_ttn:
            from bot.np_fulfillment import fulfill_new_order

            try:
                order = await fulfill_new_order(
                    storage, order, notify=_notify, owner_notify=_notify_owners
                )
            except Exception:
                logger.exception(
                    "NP fulfill after order %s failed", order.get("order_number")
                )

        # Звірка вже пройшла до створення; тут лише прапорці + Drive.
        if own_ttn:
            pdf_b64 = str(getattr(payload, "ttn_pdf_base64", None) or "").strip()
            if pdf_b64:
                try:
                    from bot.ttn_pdf_verify import apply_ttn_pdf_check

                    applied = apply_ttn_pdf_check(
                        storage,
                        order,
                        pdf_b64=pdf_b64,
                        ttn_number=ttn_number,
                        carrier=carrier,
                        filename=str(getattr(payload, "ttn_pdf_name", None) or ""),
                    )
                    order = applied.get("order") or order
                except Exception:
                    logger.exception(
                        "ttn pdf flags after order %s failed",
                        order.get("order_number"),
                    )
                # PDF уже звірений до створення — зберігаємо етикетку на Drive.
                try:
                    from bot.ttn_drive import decode_pdf_base64, persist_order_ttn_pdf

                    persist_order_ttn_pdf(
                        storage,
                        order,
                        pdf_bytes=decode_pdf_base64(pdf_b64),
                        source="upload",
                        filename=str(
                            getattr(payload, "ttn_pdf_name", None)
                            or f"{order.get('order_number')}_{ttn_number}.pdf"
                        ),
                    )
                except Exception:
                    logger.exception(
                        "ttn pdf drive save after order %s failed",
                        order.get("order_number"),
                    )

            try:
                from bot.ttn_pdf_verify import decode_pdf_base64, fill_own_ttn_recipient

                pdf_bytes = decode_pdf_base64(pdf_b64) if pdf_b64 else None
                order = fill_own_ttn_recipient(
                    storage,
                    storage.get_order(order["id"]) or order,
                    pdf_bytes=pdf_bytes,
                )
            except Exception:
                logger.exception(
                    "own ttn recipient fill after order %s failed",
                    order.get("order_number"),
                )

            try:
                from bot.ukrposhta_tracking import sync_ukrposhta_settlement

                order = (
                    sync_ukrposhta_settlement(
                        storage, storage.get_order(order["id"]) or order
                    )
                    or order
                )
            except Exception:
                logger.exception(
                    "ukrposhta settlement after order %s failed",
                    order.get("order_number"),
                )

        # Дзеркало в Google Sheet «Заказы» (не при hold_pdf)
        try:
            from bot.orders_sheets import sync_order_to_sheet

            order = (
                sync_order_to_sheet(
                    storage, storage.get_order(order["id"]) or order, catalog=catalog, full=True
                )
                or order
            )
        except Exception:
            logger.exception(
                "orders sheet sync after create %s failed",
                order.get("order_number"),
            )

        try:
            await _notify_repeat_client_orders(order)
        except Exception:
            logger.exception(
                "repeat client notify failed %s", order.get("order_number")
            )

        return {"ok": True, "order": order}

    @app.get("/api/dropper/orders")
    async def dropper_orders(
        chat_id: str = Query(..., max_length=64),
        limit: int = Query(200, ge=1, le=500),
    ) -> dict:
        from bot.order_edit import enrich_orders_with_changes
        from bot.order_edit_window import dropper_edit_window_info
        from bot.ttn_pdf_verify import enrich_orders_meest_label

        dropper = storage.get_dropper_by_chat(chat_id)
        if not dropper:
            raise HTTPException(status_code=404, detail="Дроппера не знайдено")
        try:
            from bot.returns import backfill_auto_returns

            backfill_auto_returns(storage, dropper_id=dropper.id, limit=200)
        except Exception:
            logger.exception("dropper orders auto-return backfill failed")
        items = storage.list_orders_for_dropper(dropper.id, limit=limit)
        items = enrich_orders_with_changes(storage, items)
        items = enrich_orders_meest_label(storage, items)
        window = dropper_edit_window_info()
        return {
            "count": len(items),
            "items": items,
            "edit_window": window,
        }

    @app.get("/api/owner/form-history")
    async def owner_form_history(
        owner_chat_id: str = Query("", max_length=64),
        owner_user_id: str = Query("", max_length=64),
        limit: int = Query(500, ge=1, le=500),
    ) -> dict:
        from bot.order_edit import enrich_orders_with_changes
        from bot.warehouse import list_owner_form_history

        _require_owner(owner_chat_id, owner_user_id)
        items = list_owner_form_history(
            storage, owner_chat_id=owner_chat_id, limit=limit
        )
        sqlite_items = [o for o in items if not (o.get("payload") or {}).get("sheet_order")]
        sheet_items = [o for o in items if (o.get("payload") or {}).get("sheet_order")]
        sqlite_items = enrich_orders_with_changes(storage, sqlite_items)
        merged = [*sqlite_items, *sheet_items]
        merged.sort(key=lambda o: str(o.get("created_at") or ""), reverse=True)
        return {"count": len(merged), "items": merged, "edit_window": None}

    @app.get("/api/owner/form-history/export.xlsx")
    async def owner_form_history_export(
        owner_chat_id: str = Query("", max_length=64),
        owner_user_id: str = Query("", max_length=64),
        status: str = Query("", max_length=32),
        date_from: str = Query("", max_length=16),
        date_to: str = Query("", max_length=16),
    ) -> Response:
        from bot.excel_export import (
            build_orders_xlsx,
            order_matches_export_filters,
            safe_filename,
        )
        from bot.warehouse import list_owner_form_history

        _require_owner(owner_chat_id, owner_user_id)
        items = list_owner_form_history(
            storage, owner_chat_id=owner_chat_id, limit=500
        )
        filtered = [
            o
            for o in items
            if order_matches_export_filters(
                o,
                status=status,
                date_from=date_from.strip(),
                date_to=date_to.strip(),
            )
        ]
        data = build_orders_xlsx(filtered, sheet_title="Замовлення")
        filename = safe_filename("orders_owner_form")
        return Response(
            content=data,
            media_type=(
                "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
            ),
            headers={"Content-Disposition": f'attachment; filename="{filename}"'},
        )

    @app.get("/api/dropper/orders/export.xlsx")
    async def dropper_orders_export(
        chat_id: str = Query(..., max_length=64),
        status: str = Query("", max_length=32),
        date_from: str = Query("", max_length=16),
        date_to: str = Query("", max_length=16),
    ) -> Response:
        from bot.excel_export import (
            build_orders_xlsx,
            order_matches_export_filters,
            safe_filename,
        )

        dropper = storage.get_dropper_by_chat(chat_id)
        if not dropper:
            raise HTTPException(status_code=404, detail="Дроппера не знайдено")
        items = storage.list_orders_for_dropper(dropper.id, limit=500)
        filtered = [
            o
            for o in items
            if order_matches_export_filters(
                o,
                status=status,
                date_from=date_from.strip(),
                date_to=date_to.strip(),
            )
        ]
        data = build_orders_xlsx(filtered, sheet_title="Замовлення")
        filename = safe_filename(f"orders_{dropper.company_name or dropper.chat_id}")
        return Response(
            content=data,
            media_type=(
                "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
            ),
            headers={"Content-Disposition": f'attachment; filename="{filename}"'},
        )

    @app.get("/api/orders/edit-window")
    async def orders_edit_window() -> dict:
        from bot.order_edit_window import dropper_edit_window_info

        return dropper_edit_window_info()

    @app.get("/api/owner/droppers/{chat_id}/orders")
    async def owner_dropper_orders(
        chat_id: str,
        owner_chat_id: str = Query("", max_length=64),
        owner_user_id: str = Query("", max_length=64),
        limit: int = Query(200, ge=1, le=500),
    ) -> dict:
        from bot.order_edit import enrich_orders_with_changes
        from bot.ttn_pdf_verify import enrich_orders_meest_label

        _require_owner(owner_chat_id, owner_user_id)
        dropper = storage.get_dropper_by_chat(chat_id)
        if not dropper:
            raise HTTPException(status_code=404, detail="Дроппера не знайдено")
        items = storage.list_orders_for_dropper(dropper.id, limit=limit)
        items = enrich_orders_with_changes(storage, items)
        items = enrich_orders_meest_label(storage, items)
        return {
            "dropper": dropper.to_dict(),
            "count": len(items),
            "items": items,
        }

    @app.post("/api/owner/droppers/{chat_id}/orders/archive")
    async def owner_dropper_orders_archive(
        chat_id: str,
        payload: OwnerOrdersArchiveRequest,
    ) -> dict:
        from bot.order_archive import set_orders_archived
        from bot.order_edit import enrich_orders_with_changes

        _require_owner(payload.owner_chat_id, payload.owner_user_id)
        dropper = storage.get_dropper_by_chat(chat_id.strip())
        if not dropper:
            raise HTTPException(status_code=404, detail="Дроппера не знайдено")
        if not payload.order_ids:
            raise HTTPException(status_code=400, detail="Оберіть замовлення")
        result = set_orders_archived(
            storage,
            dropper_id=dropper.id,
            order_ids=payload.order_ids,
            archived=bool(payload.archived),
            actor_user_id=payload.owner_user_id,
            actor_label="Власник",
        )
        items = enrich_orders_with_changes(storage, result.get("updated") or [])
        return {
            "ok": True,
            "archived": bool(payload.archived),
            "count": len(items),
            "skipped": int(result.get("skipped") or 0),
            "items": items,
        }

    @app.post("/api/owner/droppers/{chat_id}/orders/{order_id}/ttn-pdf-override")
    async def owner_dropper_order_ttn_pdf_override(
        chat_id: str,
        order_id: int,
        payload: OwnerTtnPdfOverrideRequest,
    ) -> dict:
        from bot.order_edit import enrich_orders_with_changes
        from bot.ttn_pdf_verify import release_ttn_pdf_hold

        _require_owner(payload.owner_chat_id, payload.owner_user_id)
        dropper = storage.get_dropper_by_chat(chat_id.strip())
        if not dropper:
            raise HTTPException(status_code=404, detail="Дроппера не знайдено")
        order = storage.get_order(int(order_id))
        if not order or int(order.get("dropper_id") or 0) != int(dropper.id):
            raise HTTPException(status_code=404, detail="Замовлення не знайдено")
        if not (order.get("payload") or {}).get("ttn_pdf_hold"):
            items = enrich_orders_with_changes(storage, [order])
            return {"ok": True, "already": True, "order": items[0] if items else order}
        saved = release_ttn_pdf_hold(
            storage,
            order,
            actor_user_id=payload.owner_user_id,
            actor_label="Власник",
        )
        items = enrich_orders_with_changes(storage, [saved or order])
        return {"ok": True, "already": False, "order": items[0] if items else saved}

    @app.get("/api/owner/droppers/{chat_id}/orders/{order_id}/ttn-pdf")
    async def owner_dropper_order_ttn_pdf(
        chat_id: str,
        order_id: int,
        owner_chat_id: str = Query("", max_length=64),
        owner_user_id: str = Query("", max_length=64),
    ) -> Response:
        from bot.warehouse import load_order_ttn_pdf_bytes, order_ttn_pdf_filename

        _require_owner(owner_chat_id, owner_user_id)
        dropper = storage.get_dropper_by_chat(chat_id.strip())
        if not dropper:
            raise HTTPException(status_code=404, detail="Дроппера не знайдено")
        order = storage.get_order(int(order_id))
        if not order or int(order.get("dropper_id") or 0) != int(dropper.id):
            raise HTTPException(status_code=404, detail="Замовлення не знайдено")
        try:
            data = load_order_ttn_pdf_bytes(order)
        except ValueError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except Exception:
            logger.exception("owner ttn pdf view failed %s", order.get("order_number"))
            raise HTTPException(
                status_code=503, detail="Не вдалося відкрити PDF етикетки"
            ) from None
        name = order_ttn_pdf_filename(order).replace('"', "")
        return Response(
            content=data,
            media_type="application/pdf",
            headers={"Content-Disposition": f'inline; filename="{name}"'},
        )

    @app.post("/api/owner/droppers/{chat_id}/orders/awaiting-payment")
    async def owner_dropper_orders_awaiting_payment(
        chat_id: str,
        payload: OwnerOrdersAwaitingPaymentRequest,
    ) -> dict:
        from bot.order_archive import (
            format_awaiting_payment_notice,
            set_orders_awaiting_payment,
        )
        from bot.order_edit import enrich_orders_with_changes

        _require_owner(payload.owner_chat_id, payload.owner_user_id)
        dropper = storage.get_dropper_by_chat(chat_id.strip())
        if not dropper:
            raise HTTPException(status_code=404, detail="Дроппера не знайдено")
        if not payload.order_ids:
            raise HTTPException(status_code=400, detail="Оберіть замовлення")
        result = set_orders_awaiting_payment(
            storage,
            dropper_id=dropper.id,
            order_ids=payload.order_ids,
            awaiting=bool(payload.awaiting),
            actor_user_id=payload.owner_user_id,
            actor_label="Власник",
        )
        items = enrich_orders_with_changes(storage, result.get("updated") or [])
        if items and payload.awaiting:
            text = format_awaiting_payment_notice(result)
            try:
                await _notify(str(dropper.chat_id or ""), text)
            except Exception:
                logger.exception("awaiting-payment notify dropper failed")
            try:
                await _notify_owners(text)
            except Exception:
                logger.exception("awaiting-payment notify owners failed")
        return {
            "ok": True,
            "awaiting": bool(payload.awaiting),
            "count": len(items),
            "skipped": int(result.get("skipped") or 0),
            "sum": result.get("sum") or 0,
            "items": items,
        }

    @app.post("/api/dropper/orders/mark-paid")
    async def dropper_orders_mark_paid(payload: DropperOrdersMarkPaidRequest) -> dict:
        from bot.order_archive import (
            format_dropper_paid_notice,
            mark_orders_paid_by_dropper,
        )
        from bot.order_edit import enrich_orders_with_changes

        dropper = storage.get_dropper_by_chat(str(payload.chat_id or "").strip())
        if not dropper:
            raise HTTPException(status_code=404, detail="Дроппера не знайдено")
        result = mark_orders_paid_by_dropper(
            storage,
            dropper_id=dropper.id,
            actor_user_id=payload.user_id,
            actor_label=str(dropper.company_name or "Дроппер"),
        )
        items = enrich_orders_with_changes(storage, result.get("updated") or [])
        if items:
            text = format_dropper_paid_notice(result)
            try:
                await _notify(str(dropper.chat_id or ""), text)
            except Exception:
                logger.exception("mark-paid notify dropper failed")
            try:
                await _notify_owners(text)
            except Exception:
                logger.exception("mark-paid notify owners failed")
        return {
            "ok": True,
            "count": len(items),
            "already": int(result.get("already") or 0),
            "sum": result.get("sum") or 0,
            "tone": result.get("tone") or "",
            "items": items,
        }

    @app.get("/api/owner/droppers/{chat_id}/orders/export.xlsx")
    async def owner_dropper_orders_export(
        chat_id: str,
        owner_chat_id: str = Query("", max_length=64),
        owner_user_id: str = Query("", max_length=64),
        status: str = Query("", max_length=32),
        date_from: str = Query("", max_length=16),
        date_to: str = Query("", max_length=16),
    ) -> Response:
        from bot.excel_export import (
            build_orders_xlsx,
            order_matches_export_filters,
            safe_filename,
        )

        _require_owner(owner_chat_id, owner_user_id)
        dropper = storage.get_dropper_by_chat(chat_id)
        if not dropper:
            raise HTTPException(status_code=404, detail="Дроппера не знайдено")
        items = storage.list_orders_for_dropper(dropper.id, limit=500)
        filtered = [
            o
            for o in items
            if order_matches_export_filters(
                o,
                status=status,
                date_from=date_from.strip(),
                date_to=date_to.strip(),
            )
        ]
        data = build_orders_xlsx(filtered, sheet_title="Замовлення")
        filename = safe_filename(f"orders_{dropper.company_name or dropper.chat_id}")
        return Response(
            content=data,
            media_type=(
                "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
            ),
            headers={"Content-Disposition": f'attachment; filename="{filename}"'},
        )

    @app.get("/api/owner/droppers/{chat_id}/balance/export.xlsx")
    async def owner_dropper_balance_export(
        chat_id: str,
        owner_chat_id: str = Query("", max_length=64),
        owner_user_id: str = Query("", max_length=64),
        status: str = Query("", max_length=32),
        date_from: str = Query("", max_length=16),
        date_to: str = Query("", max_length=16),
    ) -> Response:
        from bot.excel_export import (
            build_balance_ledger_xlsx,
            order_matches_export_filters,
            safe_filename,
        )

        _require_owner(owner_chat_id, owner_user_id)
        dropper = storage.get_dropper_by_chat(chat_id)
        if not dropper:
            raise HTTPException(status_code=404, detail="Дроппера не знайдено")
        ledger_all = storage.list_ledger(dropper.id, limit=5000)
        orders_by_number: dict[str, dict] = {}
        for order in storage.list_orders_for_dropper(dropper.id, limit=500):
            num = str(order.get("order_number") or "").strip()
            if num:
                orders_by_number[num] = order
        export_rows: list[dict] = []
        for row in ledger_all:
            order_no = str(row.get("related_order_id") or "").strip()
            order = orders_by_number.get(order_no) if order_no else None
            if order is not None:
                if not order_matches_export_filters(
                    order,
                    status=status,
                    date_from=date_from.strip(),
                    date_to=date_to.strip(),
                ):
                    continue
            elif str(status or "").strip() and str(status).strip().lower() not in {
                "",
                "all",
            }:
                continue
            elif date_from.strip() or date_to.strip():
                day = str(row.get("created_at") or "")[:10]
                if date_from.strip() and (not day or day < date_from.strip()):
                    continue
                if date_to.strip() and (not day or day > date_to.strip()):
                    continue
            export_rows.append({"ledger": row, "order": order})
        data = build_balance_ledger_xlsx(export_rows, sheet_title="Баланс")
        filename = safe_filename(f"balance_{dropper.company_name or dropper.chat_id}")
        return Response(
            content=data,
            media_type=(
                "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
            ),
            headers={"Content-Disposition": f'attachment; filename="{filename}"'},
        )

    async def _perform_order_edit(
        *,
        order_id: int,
        edit_data: dict,
        dropper,
        actor_role: str,
        actor_user_id: str,
        actor_label: str,
        notify_dropper_group: bool,
        for_owner_edit: bool,
        skip_unshipped_check: bool = False,
    ) -> dict:
        from bot.catalog import InsufficientStockError
        from bot.np_fulfillment import can_recreate_ttn, recreate_ttn_for_order
        from bot.novaposhta import NovaPoshtaError
        from bot.order_edit import (
            build_payload_from_edit,
            can_modify_unshipped_order,
            compute_order_diff,
            summarize_diffs,
            sync_ledger_for_edited_order,
        )

        order = storage.get_order(order_id)
        if not order:
            raise HTTPException(status_code=404, detail="Замовлення не знайдено")
        if (order.get("payload") or {}).get("owner_deleted"):
            raise HTTPException(
                status_code=400,
                detail="Замовлення видалено — спочатку відновіть",
            )
        if not skip_unshipped_check and not can_modify_unshipped_order(order):
            raise HTTPException(
                status_code=400,
                detail="Замовлення вже відправлено — редагування недоступне",
            )

        edit_data = dict(edit_data)
        edit_data["chat_id"] = dropper.chat_id
        if not str(edit_data.get("phone") or "").strip():
            edit_data["phone"] = ((order.get("payload") or {}).get("recipient") or {}).get(
                "phone"
            ) or ""
        if not str(edit_data.get("payment_method") or "").strip():
            edit_data["payment_method"] = order.get("payment_method") or "cod"
        try:
            validate_payload = OrderCreateRequest(**edit_data)
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        total, prepay, debit, cod_amount = _validate_order_payload(
            validate_payload,
            dropper,
            for_owner_edit=for_owner_edit,
            existing_receipt_name=str(
                ((order.get("payload") or {}).get("payment") or {}).get(
                    "receipt_name"
                )
                or ""
            ),
        )
        if actor_role == "dropper":
            _assert_requisites_receipt(
                validate_payload,
                existing_receipt_name=str(
                    ((order.get("payload") or {}).get("payment") or {}).get(
                        "receipt_name"
                    )
                    or ""
                ),
            )

        own_ttn = bool(validate_payload.own_ttn)
        if own_ttn:
            try:
                carrier, ttn_number = _own_ttn_carrier_and_number(
                    validate_payload.own_ttn_carrier or "nova_poshta",
                    validate_payload.ttn_number or "",
                )
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
        else:
            carrier = ""
            ttn_number = str(order.get("ttn_number") or "").strip()

        if own_ttn:
            await _reject_if_duplicate_own_ttn(
                dropper=dropper,
                ttn_number=ttn_number,
                exclude_order_id=int(order_id),
                notify_dropper=False,
            )
            pdf_b64_check = str(
                getattr(validate_payload, "ttn_pdf_base64", None) or ""
            ).strip()
            from bot.accounts import canonical_ttn_key

            ttn_changed = canonical_ttn_key(ttn_number) != canonical_ttn_key(
                str(order.get("ttn_number") or "")
            )
            if pdf_b64_check or ttn_changed:
                if not pdf_b64_check:
                    try:
                        from bot.warehouse import load_order_ttn_pdf_bytes
                        import base64

                        # Нижче файл звіряється вже з новим номером ТТН.
                        raw_pdf = load_order_ttn_pdf_bytes(order, verify=False)
                        if raw_pdf:
                            pdf_b64_check = base64.b64encode(raw_pdf).decode("ascii")
                    except Exception:
                        logger.exception(
                            "load existing ttn pdf for recheck %s failed",
                            order.get("order_number"),
                        )
                        pdf_b64_check = ""
                if not pdf_b64_check:
                    raise HTTPException(
                        status_code=400,
                        detail="Прикріпіть файл PDF 100×100",
                    )
                await _reject_if_own_ttn_pdf_mismatch(
                    dropper=dropper,
                    pdf_b64=pdf_b64_check,
                    ttn_number=ttn_number,
                    carrier=carrier,
                    filename=str(validate_payload.ttn_pdf_name or ""),
                    phone=str(validate_payload.phone or ""),
                    notify_dropper=actor_role == "dropper",
                )

        safe_cart = []
        for item in validate_payload.cart:
            safe_cart.append(
                {
                    "product_id": item.get("product_id") or "",
                    "code": item.get("code") or "",
                    "name": item.get("name") or "",
                    "color": item.get("color") or "",
                    "qty": max(1, int(item.get("qty") or 1)),
                    "drop_price": item.get("drop_price") or "",
                    "drop_price_original": item.get("drop_price_original") or "",
                    "extra_discount_percent": item.get("extra_discount_percent") or 0,
                    "stock": item.get("stock"),
                    "photo_url": item.get("photo_url") or "",
                }
            )

        old_payload = dict(order.get("payload") or {})
        old_cart = list(old_payload.get("cart") or [])

        # Дроппер не може змінювати дроп-ціну — лишаємо з оригінального замовлення
        if actor_role == "dropper":
            old_by_pid: dict[str, dict] = {}
            old_by_code: dict[str, dict] = {}
            for row in old_cart:
                if not isinstance(row, dict):
                    continue
                pid = str(row.get("product_id") or "").strip()
                code = str(row.get("code") or "").strip()
                color = str(row.get("color") or "").strip()
                if pid:
                    old_by_pid[pid] = row
                if code:
                    old_by_code[f"{code}|{color}"] = row
            for row in safe_cart:
                pid = str(row.get("product_id") or "").strip()
                code = str(row.get("code") or "").strip()
                color = str(row.get("color") or "").strip()
                src = old_by_pid.get(pid) if pid else None
                if not src:
                    src = old_by_code.get(f"{code}|{color}")
                if src:
                    row["drop_price"] = src.get("drop_price") or row.get("drop_price") or ""
                    row["drop_price_original"] = (
                        src.get("drop_price_original") or row.get("drop_price_original") or ""
                    )
                    row["extra_discount_percent"] = src.get("extra_discount_percent") or 0
            # Перерахунок total після фіксації цін
            total = 0.0
            for row in safe_cart:
                try:
                    price = float(str(row.get("drop_price") or "0").replace(",", "."))
                except (TypeError, ValueError):
                    price = 0.0
                qty = max(1, int(row.get("qty") or 1))
                total += max(0.0, price) * qty
            total = round(total, 2)
            if validate_payload.payment_method == "balance":
                debit = round(total, 2)
                prepay = 0.0

        recipient = {
            "first_name": validate_payload.first_name.strip(),
            "patronymic": validate_payload.patronymic.strip(),
            "last_name": validate_payload.last_name.strip(),
            "phone": validate_payload.phone.strip(),
        }
        delivery_method = "own_ttn" if own_ttn else validate_payload.delivery_method
        delivery = {
            "method": delivery_method,
            "city": validate_payload.city,
            "city_ref": validate_payload.city_ref,
            "settlement_ref": validate_payload.settlement_ref,
            "warehouse": validate_payload.warehouse,
            "warehouse_ref": validate_payload.warehouse_ref,
            "street": validate_payload.street,
            "street_ref": validate_payload.street_ref,
            "house": validate_payload.house,
            "apartment": validate_payload.apartment,
            "np_city": validate_payload.np_city,
            "np_warehouse": validate_payload.np_warehouse,
            "np_street": validate_payload.np_street,
        }
        old_payment = old_payload.get("payment") or {}
        receipt_name = str(validate_payload.receipt_name or "").strip() or str(
            old_payment.get("receipt_name") or ""
        )
        receipt_b64 = str(
            getattr(validate_payload, "receipt_pdf_base64", None) or ""
        ).strip()
        payment_block = {
            "method": validate_payload.payment_method,
            "prepay": prepay,
            "cod_amount": cod_amount,
            "prepay_balance_debit": debit,
            "receipt_name": receipt_name,
        }
        if not receipt_b64:
            for key in (
                "receipt_local_path",
                "receipt_local_abs",
                "receipt_saved_at",
            ):
                if old_payment.get(key):
                    payment_block[key] = old_payment[key]

        new_snap = {
            "payment_method": validate_payload.payment_method,
            "delivery_method": delivery_method,
            "own_ttn": own_ttn,
            "total": total,
            "prepay": prepay,
            "prepay_balance_debit": debit,
            "cod_amount": cod_amount,
            "ttn_number": ttn_number if own_ttn else (order.get("ttn_number") or ""),
            "comment": validate_payload.comment.strip(),
            "own_ttn_carrier": carrier,
            "recipient": recipient,
            "delivery": delivery,
            "cart": safe_cart,
        }
        diffs = compute_order_diff(order, new_snap)
        pdf_b64 = str(getattr(validate_payload, "ttn_pdf_base64", None) or "").strip()
        pdf_only = bool(own_ttn and pdf_b64 and not diffs)
        if not diffs and not pdf_only and not receipt_b64:
            changes = storage.list_order_changes(order_id, limit=100)
            return {
                "ok": True,
                "order": {**order, "changes": changes},
                "changed": False,
                "ttn_recreated": False,
                "ttn_error": "",
                "diff": [],
            }

        if pdf_only:
            from bot.ttn_pdf_verify import (
                apply_ttn_pdf_check,
                format_ttn_pdf_mismatch_message,
            )

            pdf_name = str(validate_payload.ttn_pdf_name or "").strip() or (
                f"{order.get('order_number')}_{ttn_number}.pdf"
            )
            applied = apply_ttn_pdf_check(
                storage,
                order,
                pdf_b64=pdf_b64,
                ttn_number=ttn_number,
                carrier=carrier,
                filename=pdf_name,
            )
            saved = applied.get("order") or order
            storage.add_order_change(
                order_id=order_id,
                order_number=str(saved.get("order_number") or ""),
                actor_role=actor_role,
                actor_user_id=str(actor_user_id or "").strip(),
                actor_label=actor_label,
                change_type="ttn",
                summary=(
                    "Етикетку збережено"
                    if applied.get("ok")
                    else "PDF етикетки не прочитано"
                ),
                diff=[
                    {
                        "field": "ttn_pdf",
                        "old": str(old_payload.get("ttn_pdf_name") or ""),
                        "new": pdf_name,
                    }
                ],
            )
            try:
                if applied.get("ok"):
                    await _notify(
                        str(saved.get("chat_id") or dropper.chat_id),
                        (
                            f"Етикетку збережено · {saved.get('order_number')}\n"
                            "Замовлення може йти в роботу."
                        ),
                    )
                else:
                    await _notify(
                        str(saved.get("chat_id") or dropper.chat_id),
                        format_ttn_pdf_mismatch_message(
                            saved, applied.get("check") or {}
                        ),
                    )
            except Exception:
                logger.exception(
                    "notify ttn pdf recheck failed %s", saved.get("order_number")
                )
            try:
                from bot.ttn_drive import decode_pdf_base64, persist_order_ttn_pdf

                persist_order_ttn_pdf(
                    storage,
                    saved,
                    pdf_bytes=decode_pdf_base64(pdf_b64),
                    source="upload",
                    filename=pdf_name,
                )
            except Exception:
                logger.exception(
                    "ttn pdf drive save on recheck failed %s",
                    saved.get("order_number"),
                )
            try:
                from bot.ukrposhta_tracking import sync_ukrposhta_settlement

                saved = (
                    sync_ukrposhta_settlement(
                        storage, storage.get_order(order_id) or saved
                    )
                    or saved
                )
            except Exception:
                logger.exception(
                    "ukrposhta settlement on pdf recheck %s failed",
                    saved.get("order_number"),
                )
            try:
                from bot.orders_sheets import sync_order_to_sheet

                saved = (
                    sync_order_to_sheet(
                        storage,
                        storage.get_order(order_id) or saved,
                        catalog=catalog,
                        full=True,
                    )
                    or saved
                )
            except Exception:
                logger.exception(
                    "orders sheet sync on pdf recheck %s failed",
                    saved.get("order_number"),
                )
            changes = storage.list_order_changes(order_id, limit=100)
            return {
                "ok": True,
                "order": {**saved, "changes": changes},
                "changed": True,
                "ttn_recreated": False,
                "ttn_error": "",
                "diff": [],
                "can_recreate_ttn": can_recreate_ttn(saved),
                "ttn_pdf_ok": bool(applied.get("ok")),
            }

        try:
            catalog.replace_cart_stock(old_cart, safe_cart)
        except InsufficientStockError as exc:
            raise HTTPException(status_code=400, detail=str(exc) or "Немає в наявності") from exc
        except Exception:
            logger.exception("Stock replace failed on order edit %s", order.get("order_number"))
            raise HTTPException(
                status_code=503,
                detail="Не вдалося оновити наявність у таблиці. Спробуйте ще раз.",
            )

        estimated = float(getattr(validate_payload, "estimated_cost", 0) or 0)
        if estimated <= 0:
            estimated = max(1.0, total)
        shipment_block = dict(old_payload.get("shipment") or {})
        shipment_block["estimated_cost"] = estimated

        new_payload = build_payload_from_edit(
            old_payload=old_payload,
            recipient=recipient,
            delivery=delivery,
            payment=payment_block,
            cart=safe_cart,
            comment=validate_payload.comment.strip(),
            own_ttn=own_ttn,
            own_ttn_carrier=carrier,
            ttn_number=ttn_number if own_ttn else str(order.get("ttn_number") or ""),
            ttn_pdf_name=validate_payload.ttn_pdf_name,
            shipment=shipment_block,
        )

        ttn_status = str(order.get("ttn_status") or "none")
        saved_ttn_number = ttn_number if own_ttn else str(order.get("ttn_number") or "")
        if own_ttn:
            from bot.ukrposhta_tracking import is_ukrposhta_carrier

            new_pdf = bool(pdf_b64)
            pdf_already_ok = (
                old_payload.get("ttn_pdf_ok") is True
                and not old_payload.get("ttn_pdf_hold")
            )
            if is_ukrposhta_carrier(carrier) and not new_pdf and pdf_already_ok:
                ttn_status = "received"
            else:
                ttn_status = "provided"
            new_payload["ttn_number"] = ttn_number
        elif order.get("own_ttn") and not own_ttn:
            ttn_status = "pending_create"
            saved_ttn_number = ""
            new_payload["ttn_number"] = ""

        if debit > 0:
            new_payload["pending_balance_debit"] = debit
            new_payload["pending_balance_debit_method"] = validate_payload.payment_method
        else:
            new_payload.pop("pending_balance_debit", None)
            new_payload.pop("pending_balance_debit_method", None)

        keep_pdf_hold = False
        saved = storage.replace_order(
            order_id,
            payment_method=validate_payload.payment_method,
            delivery_method=delivery_method,
            own_ttn=own_ttn,
            total=total,
            prepay=prepay,
            prepay_balance_debit=debit,
            cod_amount=cod_amount,
            ttn_number=saved_ttn_number,
            ttn_status=ttn_status,
            payload=new_payload,
            sheets_sync_status="hold_pdf" if keep_pdf_hold else "pending",
        )
        if not saved:
            raise HTTPException(status_code=500, detail="Не вдалося зберегти замовлення")

        if receipt_b64:
            try:
                from bot.ttn_drive import decode_pdf_base64, persist_order_receipt_pdf

                persist_order_receipt_pdf(
                    storage,
                    saved,
                    pdf_bytes=decode_pdf_base64(receipt_b64),
                    filename=receipt_name
                    or f"{saved.get('order_number')}_receipt.pdf",
                )
                saved = storage.get_order(order_id) or saved
            except Exception:
                logger.exception(
                    "receipt pdf save on edit %s failed",
                    saved.get("order_number"),
                )

        try:
            sync_ledger_for_edited_order(storage, saved)
            from bot.credit_holidays import evaluate_credit_holidays

            evaluate_credit_holidays(storage, dropper)
        except Exception:
            logger.exception("Ledger sync failed for order edit %s", saved.get("order_number"))

        summary = summarize_diffs(diffs)
        storage.add_order_change(
            order_id=order_id,
            order_number=str(saved.get("order_number") or ""),
            actor_role=actor_role,
            actor_user_id=str(actor_user_id or "").strip(),
            actor_label=actor_label,
            change_type="edit",
            summary=summary or "Замовлення відредаговано",
            diff=diffs,
        )

        ttn_recreated = False
        ttn_error = ""
        # Для recreate потрібен статус awaiting; після replace own_ttn=false pending — can_recreate
        if not own_ttn and can_recreate_ttn(saved):
            try:
                saved = recreate_ttn_for_order(storage, saved)
                ttn_recreated = bool(saved.get("ttn_number"))
                storage.add_order_change(
                    order_id=order_id,
                    order_number=str(saved.get("order_number") or ""),
                    actor_role="system",
                    actor_label="Нова Пошта",
                    change_type="ttn",
                    summary=(
                        f"ТТН перестворено: {saved.get('ttn_number')}"
                        if ttn_recreated
                        else "Спроба перестворити ТТН"
                    ),
                    diff=[
                        {
                            "field": "ttn_number",
                            "old": str(order.get("ttn_number") or ""),
                            "new": str(saved.get("ttn_number") or ""),
                        }
                    ],
                )
            except NovaPoshtaError as exc:
                ttn_error = str(exc)
                storage.add_order_change(
                    order_id=order_id,
                    order_number=str(saved.get("order_number") or ""),
                    actor_role="system",
                    actor_label="Нова Пошта",
                    change_type="ttn",
                    summary=f"Помилка перестворення ТТН: {ttn_error}",
                    diff=[],
                )
            except Exception as exc:
                ttn_error = str(exc)
                logger.exception("TTN recreate failed for %s", saved.get("order_number"))

        saved = storage.get_order(order_id) or saved

        if notify_dropper_group:
            who = actor_label or actor_role
            notify_lines = [
                f"✏️ Замовлення відредаговано ({who})",
                "",
                f"Номер: {saved.get('order_number')}",
                "",
                "Що змінилось:",
                summary or "—",
            ]
            if ttn_recreated and saved.get("ttn_number"):
                notify_lines.append("")
                notify_lines.append(f"Нова ТТН: {saved.get('ttn_number')}")
            elif ttn_error:
                notify_lines.append("")
                notify_lines.append(f"ТТН: помилка перестворення ({ttn_error[:200]})")
            notify_lines.append("")
            notify_lines.append("Деталі — у вкладці «Історія замовлень» Mini App.")
            try:
                await _notify(
                    str(saved.get("chat_id") or dropper.chat_id),
                    "\n".join(notify_lines),
                )
            except Exception:
                logger.exception(
                    "Не вдалося повідомити про редагування %s",
                    saved.get("order_number"),
                )

        if actor_role == "dropper":
            try:
                await _notify_owners(
                    "✏️ Дроппер відредагував замовлення\n"
                    f"Номер: {saved.get('order_number')}\n"
                    f"Дроппер: {dropper.company_name}\n"
                    f"{summary or '—'}"
                )
            except Exception:
                logger.exception("notify owners about dropper edit failed")

        # Повторна звірка PDF після правки власної ТТН
        if own_ttn:
            pdf_b64 = str(getattr(validate_payload, "ttn_pdf_base64", None) or "").strip()
            if pdf_b64:
                try:
                    from bot.ttn_pdf_verify import (
                        apply_ttn_pdf_check,
                        format_ttn_pdf_mismatch_message,
                    )

                    applied = apply_ttn_pdf_check(
                        storage,
                        saved,
                        pdf_b64=pdf_b64,
                        ttn_number=saved_ttn_number,
                        carrier=carrier,
                        filename=str(
                            getattr(validate_payload, "ttn_pdf_name", None) or ""
                        ),
                    )
                    saved = applied.get("order") or saved
                    if not applied.get("ok"):
                        try:
                            await _notify(
                                str(saved.get("chat_id") or dropper.chat_id),
                                format_ttn_pdf_mismatch_message(
                                    saved, applied.get("check") or {}
                                ),
                            )
                        except Exception:
                            logger.exception(
                                "notify ttn pdf mismatch on edit failed %s",
                                saved.get("order_number"),
                            )
                    else:
                        try:
                            await _notify(
                                str(saved.get("chat_id") or dropper.chat_id),
                                (
                                    f"Етикетку збережено · {saved.get('order_number')}\n"
                                    "Замовлення може йти в роботу."
                                ),
                            )
                        except Exception:
                            logger.exception("notify ttn pdf ok on edit failed")
                    # Зберегти PDF на Google Drive
                    try:
                        from bot.ttn_drive import decode_pdf_base64, persist_order_ttn_pdf

                        persist_order_ttn_pdf(
                            storage,
                            saved,
                            pdf_bytes=decode_pdf_base64(pdf_b64),
                            source="upload",
                            filename=str(
                                getattr(validate_payload, "ttn_pdf_name", None)
                                or f"{saved.get('order_number')}_{saved_ttn_number}.pdf"
                            ),
                        )
                    except Exception:
                        logger.exception(
                            "ttn pdf drive save on edit failed %s",
                            saved.get("order_number"),
                        )
                except Exception:
                    logger.exception(
                        "ttn pdf check on edit %s failed", saved.get("order_number")
                    )

        try:
            from bot.ukrposhta_tracking import sync_ukrposhta_settlement

            saved = (
                sync_ukrposhta_settlement(
                    storage, storage.get_order(order_id) or saved
                )
                or saved
            )
        except Exception:
            logger.exception(
                "ukrposhta settlement on edit %s failed",
                saved.get("order_number"),
            )

        try:
            from bot.orders_sheets import sync_order_to_sheet

            saved = (
                sync_order_to_sheet(
                    storage,
                    storage.get_order(order_id) or saved,
                    catalog=catalog,
                    full=True,
                )
                or saved
            )
        except Exception:
            logger.exception(
                "orders sheet sync on edit %s failed", saved.get("order_number")
            )

        changes = storage.list_order_changes(order_id, limit=100)
        return {
            "ok": True,
            "order": {**saved, "changes": changes},
            "changed": True,
            "ttn_recreated": ttn_recreated,
            "ttn_error": ttn_error,
            "diff": diffs,
            "can_recreate_ttn": can_recreate_ttn(saved),
        }

    @app.get("/api/owner/orders/{order_id}")
    async def owner_get_order(
        order_id: int,
        owner_chat_id: str = Query("", max_length=64),
        owner_user_id: str = Query("", max_length=64),
    ) -> dict:
        _require_owner(owner_chat_id, owner_user_id)
        order = storage.get_order(order_id)
        if not order:
            raise HTTPException(status_code=404, detail="Замовлення не знайдено")
        changes = storage.list_order_changes(order_id, limit=100)
        payload = order.get("payload") or {}
        return {
            "order": {**order, "changes": changes},
            "tracking_events": payload.get("tracking_events") or [],
            "changes": changes,
        }

    @app.patch("/api/owner/orders/{order_id}")
    async def owner_update_order(
        order_id: int,
        payload: OrderOwnerUpdateRequest,
    ) -> dict:
        _require_owner(payload.owner_chat_id, payload.owner_user_id)
        order = storage.get_order(order_id)
        if not order:
            raise HTTPException(status_code=404, detail="Замовлення не знайдено")
        dropper = storage.get_dropper_by_id(int(order["dropper_id"]))
        if not dropper:
            raise HTTPException(status_code=404, detail="Дроппера не знайдено")
        return await _perform_order_edit(
            order_id=order_id,
            edit_data=payload.model_dump(),
            dropper=dropper,
            actor_role="owner",
            actor_user_id=payload.owner_user_id,
            actor_label="Власник",
            notify_dropper_group=True,
            for_owner_edit=True,
            skip_unshipped_check=True,
        )

    @app.post("/api/owner/orders/{order_id}/delete")
    async def owner_delete_order_api(
        order_id: int,
        payload: OwnerOrderDeleteRequest,
    ) -> dict:
        from bot.order_delete import owner_delete_order
        from bot.order_edit import enrich_orders_with_changes

        _require_owner(payload.owner_chat_id, payload.owner_user_id)
        reason = str(payload.reason or "").strip()
        if not reason:
            raise HTTPException(status_code=400, detail="Вкажіть причину видалення")
        order = storage.get_order(order_id)
        if not order:
            raise HTTPException(status_code=404, detail="Замовлення не знайдено")
        try:
            saved = owner_delete_order(
                storage,
                order,
                catalog=catalog,
                actor_user_id=payload.owner_user_id,
                actor_label="Власник",
                reason=reason,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except Exception:
            logger.exception("owner delete order %s failed", order_id)
            raise HTTPException(
                status_code=503,
                detail="Не вдалося видалити замовлення. Спробуйте ще раз.",
            ) from None

        dropper = storage.get_dropper_by_id(int((saved or order).get("dropper_id") or 0))
        text = (
            f"❌ Замовлення видалено власником\n"
            f"Номер: {(saved or order).get('order_number')}\n"
            f"Причина: {reason}\n"
            f"ТТН у кабінеті Нової Пошти не змінювали."
        )
        if dropper:
            try:
                await _notify(str(order.get("chat_id") or dropper.chat_id), text)
            except Exception:
                logger.exception("notify owner-delete to dropper failed")
        items = enrich_orders_with_changes(storage, [saved or order])
        return {"ok": True, "deleted": True, "order": items[0] if items else saved}

    @app.post("/api/owner/orders/{order_id}/restore")
    async def owner_restore_order_api(
        order_id: int,
        payload: OwnerOrderDeleteRequest,
    ) -> dict:
        from bot.catalog import InsufficientStockError
        from bot.order_delete import owner_restore_order
        from bot.order_edit import enrich_orders_with_changes

        _require_owner(payload.owner_chat_id, payload.owner_user_id)
        order = storage.get_order(order_id)
        if not order:
            raise HTTPException(status_code=404, detail="Замовлення не знайдено")
        try:
            saved = owner_restore_order(
                storage,
                order,
                catalog=catalog,
                actor_user_id=payload.owner_user_id,
                actor_label="Власник",
            )
        except InsufficientStockError as exc:
            raise HTTPException(
                status_code=400,
                detail=str(exc) or "Немає в наявності для відновлення",
            ) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except Exception:
            logger.exception("owner restore order %s failed", order_id)
            raise HTTPException(
                status_code=503,
                detail="Не вдалося відновити замовлення. Спробуйте ще раз.",
            ) from None

        dropper = storage.get_dropper_by_id(int((saved or order).get("dropper_id") or 0))
        text = (
            f"♻️ Замовлення відновлено власником\n"
            f"Номер: {(saved or order).get('order_number')}"
        )
        if dropper:
            try:
                await _notify(str(order.get("chat_id") or dropper.chat_id), text)
            except Exception:
                logger.exception("notify owner-restore to dropper failed")
        items = enrich_orders_with_changes(storage, [saved or order])
        return {"ok": True, "restored": True, "order": items[0] if items else saved}

    @app.post("/api/owner/orders/{order_id}/mark-client-received")
    async def owner_mark_client_received(
        order_id: int,
        payload: OwnerOrderDeleteRequest,
    ) -> dict:
        """Власник вручну переводить посилку з «В дорозі» в «Отримано»."""
        from datetime import datetime

        from bot.balance_settle import settle_order_on_received
        from bot.np_fulfillment import _maybe_eval_buyout
        from bot.order_edit import enrich_orders_with_changes
        from bot.warehouse import STAGE_SHIPPED

        _require_owner(payload.owner_chat_id, payload.owner_user_id)
        order = storage.get_order(order_id)
        if not order:
            raise HTTPException(status_code=404, detail="Замовлення не знайдено")
        body = order.get("payload") if isinstance(order.get("payload"), dict) else {}
        if body.get("owner_deleted") or str(order.get("status") or "") == "cancelled":
            raise HTTPException(status_code=400, detail="Замовлення скасовано або видалено")
        if body.get("sheet_order"):
            raise HTTPException(status_code=400, detail="Це рядок таблиці, не замовлення дроппера")
        ret = body.get("dropper_return")
        if isinstance(ret, dict) and ret.get("status"):
            raise HTTPException(
                status_code=400,
                detail="По замовленню вже є заявка на повернення",
            )
        prev_ttn = str(order.get("ttn_status") or "").strip()
        if prev_ttn == "received" or body.get("owner_marked_received"):
            raise HTTPException(status_code=400, detail="Замовлення вже в «Отримано»")
        if prev_ttn not in {"in_transit", "at_warehouse"}:
            raise HTTPException(
                status_code=400,
                detail="Позначити отриманим можна лише замовлення «В дорозі» або «Прибуло до відділення»",
            )

        now = datetime.now().isoformat(timespec="seconds")
        storage.update_order_flags(
            order_id, ttn_status="received", warehouse_stage=STAGE_SHIPPED
        )
        storage.merge_order_payload(
            order_id,
            {
                "ever_received": True,
                "warehouse_stage": STAGE_SHIPPED,
                "owner_marked_received": True,
                "owner_marked_received_at": now,
                "owner_marked_received_by": str(payload.owner_user_id or "").strip(),
                "np_status_text": "Позначено власником: отримано",
            },
        )
        order = storage.get_order(order_id) or order
        try:
            storage.add_order_change(
                order_id=order_id,
                order_number=str(order.get("order_number") or ""),
                actor_role="owner",
                actor_user_id=str(payload.owner_user_id or "").strip(),
                actor_label="Власник",
                change_type="status",
                summary="Власник позначив посилку отриманою",
                diff=[{"field": "ttn_status", "old": prev_ttn, "new": "received"}],
            )
        except Exception:
            logger.exception("order_change owner mark received failed")

        settled = settle_order_on_received(storage, order)
        order = storage.get_order(order_id) or order
        try:
            from bot.orders_sheets import sync_order_to_sheet

            order = sync_order_to_sheet(storage, order, full=False) or order
        except Exception:
            logger.exception(
                "orders sheet sync on owner mark received %s failed",
                order.get("order_number"),
            )
        try:
            await _maybe_eval_buyout(storage, order, _notify)
        except Exception:
            logger.exception("buyout eval after owner mark received failed")

        dropper = storage.get_dropper_by_id(int(order.get("dropper_id") or 0))
        lines = [
            "✅ Замовлення переміщено в «Отримано»",
            f"Дроппер: {dropper.company_name if dropper else '—'}",
            f"Номер: {order.get('order_number')}",
            f"ТТН: {order.get('ttn_number') or '—'}",
            "Власник позначив посилку отриманою.",
        ]
        goods = settled.get("goods_entry") or {}
        profit = settled.get("profit_entry") or {}
        overage = settled.get("overage_entry") or {}
        referral = settled.get("referral_entry") or {}
        if goods:
            amount = round(abs(float(goods.get("amount") or 0)), 2)
            lines.append(f"З балансу списано «Дроп ціна»: −{amount} ₴")
        if profit:
            amount = round(float(profit.get("amount") or 0), 2)
            lines.append(f"Прибуток нараховано на баланс: +{amount} ₴")
        if overage:
            amount = round(abs(float(overage.get("amount") or 0)), 2)
            lines.append(f"Передплата понад дроп списана: −{amount} ₴")
        if referral:
            amount = round(float(referral.get("amount") or 0), 2)
            lines.append(f"Рефералу нараховано: +{amount} ₴")
        text = "\n".join(lines)
        await _notify_owners(text)
        if dropper:
            try:
                await _notify(str(order.get("chat_id") or dropper.chat_id), text)
            except Exception:
                logger.exception("notify owner mark-received to dropper failed")

        items = enrich_orders_with_changes(storage, [order])
        return {"ok": True, "order": items[0] if items else order}

    @app.patch("/api/dropper/orders/{order_id}")
    async def dropper_update_order(
        order_id: int,
        payload: OrderDropperUpdateRequest,
    ) -> dict:
        from bot.order_edit import can_modify_unshipped_order
        from bot.order_edit_window import dropper_edit_window_info, is_dropper_edit_locked

        dropper = storage.get_dropper_by_chat(payload.chat_id)
        if not dropper:
            raise HTTPException(status_code=404, detail="Дроппера не знайдено")
        order = storage.get_order(order_id)
        if not order or int(order.get("dropper_id") or 0) != int(dropper.id):
            raise HTTPException(status_code=404, detail="Замовлення не знайдено")
        if is_dropper_edit_locked():
            window = dropper_edit_window_info()
            raise HTTPException(
                status_code=403,
                detail=window.get("message")
                or "Редагування закрите після 14:00 (сб після 13:00). Подайте запит власнику.",
            )
        if not can_modify_unshipped_order(order):
            raise HTTPException(
                status_code=400,
                detail="Замовлення вже відправлено — редагування недоступне",
            )
        if (
            str(payload.payment_method or "").strip() == "cod"
            and not getattr(dropper, "allow_cod", False)
        ):
            raise HTTPException(
                status_code=403,
                detail="Передачу замовлень наложкою для вас вимкнено",
            )
        if (
            str(payload.payment_method or "").strip() == "balance"
            and not getattr(dropper, "allow_negative_balance", False)
        ):
            raise HTTPException(
                status_code=403,
                detail="Оплата з балансу для вас вимкнена",
            )
        return await _perform_order_edit(
            order_id=order_id,
            edit_data=payload.model_dump(),
            dropper=dropper,
            actor_role="dropper",
            actor_user_id=payload.user_id,
            actor_label=dropper.company_name or "Дроппер",
            notify_dropper_group=True,
            for_owner_edit=True,
            skip_unshipped_check=False,
        )

    @app.post("/api/dropper/orders/{order_id}/cancel")
    async def dropper_cancel_order(
        order_id: int,
        payload: OrderDropperActionRequest,
    ) -> dict:
        from bot.np_fulfillment import delete_ttn_document_if_possible
        from bot.order_edit import (
            can_modify_unshipped_order,
            clear_ledger_for_cancelled_order,
        )
        from bot.order_edit_window import dropper_edit_window_info, is_dropper_edit_locked

        dropper = storage.get_dropper_by_chat(payload.chat_id)
        if not dropper:
            raise HTTPException(status_code=404, detail="Дроппера не знайдено")
        order = storage.get_order(order_id)
        if not order or int(order.get("dropper_id") or 0) != int(dropper.id):
            raise HTTPException(status_code=404, detail="Замовлення не знайдено")
        if is_dropper_edit_locked():
            window = dropper_edit_window_info()
            raise HTTPException(
                status_code=403,
                detail=window.get("message")
                or "Скасування закрите після 14:00 (сб після 13:00). Подайте запит власнику.",
            )
        if not can_modify_unshipped_order(order):
            raise HTTPException(
                status_code=400,
                detail="Замовлення вже відправлено — скасування недоступне",
            )

        old_cart = list((order.get("payload") or {}).get("cart") or [])
        ttn_ok, ttn_err = delete_ttn_document_if_possible(storage, order)
        if not ttn_ok:
            raise HTTPException(
                status_code=502,
                detail=f"Не вдалося видалити ТТН у Новій Пошті: {ttn_err}",
            )

        try:
            if old_cart:
                catalog.restore_cart_stock(old_cart)
        except Exception:
            logger.exception("Stock restore failed on cancel %s", order.get("order_number"))
            raise HTTPException(
                status_code=503,
                detail="Не вдалося повернути наявність. Спробуйте ще раз.",
            )

        payload_new = dict(order.get("payload") or {})
        payload_new["cancelled_by"] = "dropper"
        payload_new["ttn_number"] = ""
        payload_new["np_document_ref"] = ""
        payload_new["np_error"] = ""

        saved = storage.replace_order(
            order_id,
            payment_method=str(order.get("payment_method") or ""),
            delivery_method=str(order.get("delivery_method") or ""),
            own_ttn=bool(order.get("own_ttn")),
            total=float(order.get("total") or 0),
            prepay=float(order.get("prepay") or 0),
            prepay_balance_debit=float(order.get("prepay_balance_debit") or 0),
            cod_amount=float(order.get("cod_amount") or 0),
            ttn_number="",
            ttn_status="cancelled",
            payload=payload_new,
            status="cancelled",
            sheets_sync_status="pending",
        )
        clear_ledger_for_cancelled_order(storage, saved or order)
        storage.add_order_change(
            order_id=order_id,
            order_number=str((saved or order).get("order_number") or ""),
            actor_role="dropper",
            actor_user_id=str(payload.user_id or "").strip(),
            actor_label=dropper.company_name or "Дроппер",
            change_type="status",
            summary="Замовлення скасовано дроппером",
            diff=[{"field": "status", "old": order.get("status") or "", "new": "cancelled"}],
        )

        text = (
            f"❌ Замовлення скасовано\n"
            f"Номер: {(saved or order).get('order_number')}\n"
            f"Дроппер: {dropper.company_name}"
        )
        try:
            await _notify(str(order.get("chat_id") or dropper.chat_id), text)
        except Exception:
            logger.exception("notify cancel to dropper failed")
        try:
            await _notify_owners(text)
        except Exception:
            logger.exception("notify cancel to owners failed")

        try:
            from bot.orders_sheets import sync_order_to_sheet

            saved = (
                sync_order_to_sheet(
                    storage, storage.get_order(order_id) or saved, full=True
                )
                or saved
            )
        except Exception:
            logger.exception(
                "orders sheet sync on cancel %s failed",
                (saved or order).get("order_number"),
            )

        changes = storage.list_order_changes(order_id, limit=100)
        return {
            "ok": True,
            "order": {**(saved or order), "changes": changes},
            "cancelled": True,
        }

    @app.post("/api/dropper/orders/{order_id}/correction-request")
    async def dropper_correction_request(
        order_id: int,
        payload: OrderDropperActionRequest,
    ) -> dict:
        from bot.order_edit import can_modify_unshipped_order
        from bot.order_edit_window import is_dropper_edit_locked

        dropper = storage.get_dropper_by_chat(payload.chat_id)
        if not dropper:
            raise HTTPException(status_code=404, detail="Дроппера не знайдено")
        order = storage.get_order(order_id)
        if not order or int(order.get("dropper_id") or 0) != int(dropper.id):
            raise HTTPException(status_code=404, detail="Замовлення не знайдено")
        if not can_modify_unshipped_order(order):
            raise HTTPException(
                status_code=400,
                detail="Замовлення вже відправлено — виправлення недоступне",
            )
        # Запит потрібен саме в закрите вікно; поза ним можна редагувати самим
        if not is_dropper_edit_locked():
            raise HTTPException(
                status_code=400,
                detail="Зараз редагування відкрите — внесіть правки самі у Mini App",
            )

        note = str(payload.message or "").strip() or "Без деталей"
        storage.add_order_change(
            order_id=order_id,
            order_number=str(order.get("order_number") or ""),
            actor_role="dropper",
            actor_user_id=str(payload.user_id or "").strip(),
            actor_label=dropper.company_name or "Дроппер",
            change_type="system",
            summary=f"Запит на виправлення: {note}",
            diff=[{"field": "correction_request", "old": "", "new": note}],
        )
        storage.merge_order_payload(
            order_id,
            {
                "correction_request": note,
                "correction_request_at": __import__("datetime")
                .datetime.now()
                .isoformat(timespec="seconds"),
            },
        )
        owner_text = (
            "📩 Запит на виправлення замовлення\n"
            f"Номер: {order.get('order_number')}\n"
            f"Дроппер: {dropper.company_name}\n"
            f"chat_id: {dropper.chat_id}\n"
            f"Що потрібно: {note}\n"
            "\n"
            "Після 14:00 (сб після 13:00) дроппер не може редагувати сам. "
            "Відкрийте замовлення в кабінеті власника і внесіть правки."
        )
        await _notify_owners(owner_text)
        try:
            await _notify(
                dropper.chat_id,
                f"📩 Запит на виправлення {order.get('order_number')} надіслано власнику.",
            )
        except Exception:
            logger.exception("ack correction request failed")

        changes = storage.list_order_changes(order_id, limit=100)
        return {"ok": True, "order": {**order, "changes": changes}}

    @app.post("/api/dropper/orders/{order_id}/return")
    async def dropper_create_return(
        order_id: int,
        payload: OrderDropperReturnRequest,
    ) -> dict:
        dropper = storage.get_dropper_by_chat(payload.chat_id)
        if not dropper:
            raise HTTPException(status_code=404, detail="Дроппера не знайдено")
        order = storage.get_order(order_id)
        if not order or int(order.get("dropper_id") or 0) != int(dropper.id):
            raise HTTPException(status_code=404, detail="Замовлення не знайдено")
        if str(order.get("status") or "") == "cancelled":
            raise HTTPException(status_code=400, detail="Замовлення скасовано")
        ttn_status = str(order.get("ttn_status") or "")
        if ttn_status != "received":
            raise HTTPException(
                status_code=400,
                detail="Повернення можна оформити лише після отримання клієнтом",
            )
        existing = (order.get("payload") or {}).get("dropper_return")
        if isinstance(existing, dict) and existing.get("status"):
            raise HTTPException(
                status_code=400,
                detail="Заявка на повернення вже створена",
            )
        return_type = str(payload.return_type or "regular").strip().lower()
        if return_type not in {"regular", "easy"}:
            raise HTTPException(
                status_code=400,
                detail="Оберіть тип: звичайне або легке повернення",
            )
        ttn_raw = str(payload.ttn_number or "").strip().upper()
        ttn_digits = re.sub(r"\D", "", ttn_raw)
        from bot.ttn_pdf_verify import (
            is_plausible_rozetka_waybill,
            sanitize_rozetka_waybill,
        )

        rz_ttn = sanitize_rozetka_waybill(ttn_raw)
        if len(ttn_digits) < 10 and not is_plausible_rozetka_waybill(rz_ttn):
            raise HTTPException(
                status_code=400,
                detail="Вкажіть коректний номер зворотної ТТН",
            )
        return_ttn = rz_ttn if is_plausible_rozetka_waybill(rz_ttn) else ttn_digits
        from bot.returns import (
            ORIGIN_MANUAL,
            STATUS_AWAITING_RECEIPT,
            new_dropper_return,
            return_type_label,
        )

        dropper_return = new_dropper_return(
            return_type=return_type, ttn_number=return_ttn, origin=ORIGIN_MANUAL
        )
        type_label = return_type_label(dropper_return)
        saved = storage.merge_order_payload(order_id, {"dropper_return": dropper_return})
        storage.add_order_change(
            order_id=order_id,
            order_number=str(order.get("order_number") or ""),
            actor_role="dropper",
            actor_user_id=str(payload.user_id or "").strip(),
            actor_label=dropper.company_name or "Дроппер",
            change_type="system",
            summary=f"Заявка на повернення ({type_label}), ТТН {return_ttn}",
            diff=[
                {"field": "dropper_return.type", "old": "", "new": return_type},
                {"field": "dropper_return.ttn_number", "old": "", "new": return_ttn},
                {
                    "field": "dropper_return.status",
                    "old": "",
                    "new": STATUS_AWAITING_RECEIPT,
                },
            ],
        )
        owner_text = (
            "↩️ Нова заявка на повернення\n"
            f"Замовлення: {order.get('order_number')}\n"
            f"Дроппер: {dropper.company_name}\n"
            f"Тип: {type_label}\n"
            f"ТТН повернення: {return_ttn}\n"
            "Статус: очікує отримання\n"
            "\n"
            "Кабінет власника → вкладка «Повернення»."
        )
        await _notify_owners(owner_text)
        try:
            await _notify(
                dropper.chat_id,
                (
                    f"↩️ Заявку на повернення {order.get('order_number')} прийнято.\n"
                    f"Тип: {type_label}\n"
                    f"ТТН: {return_ttn}\n"
                    "Статус: очікує отримання зворотної посилки."
                ),
            )
        except Exception:
            logger.exception("dropper return ack failed")
        changes = storage.list_order_changes(order_id, limit=100)
        return {"ok": True, "order": {**(saved or order), "changes": changes}}

    @app.get("/api/owner/returns")
    async def owner_list_returns(
        owner_chat_id: str = Query("", max_length=64),
        owner_user_id: str = Query("", max_length=64),
        dropper_chat_id: str = Query("", max_length=64),
        bucket: str = Query("", max_length=32),
        q: str = Query("", max_length=32),
        carrier: str = Query("", max_length=32),
        limit: int = Query(200, ge=1, le=500),
    ) -> dict:
        from bot.returns import (
            BUCKET_AWAITING_CONFIRM,
            BUCKET_AWAITING_RECEIPT,
            BUCKET_CLOSED,
            backfill_auto_returns,
            normalize_return_status,
            return_bucket,
            return_matches_ttn_query,
            return_tab_sort_ts,
            return_type_label,
            status_label_uk,
        )
        from bot.ttn_pdf_verify import maybe_backfill_meest_label, order_meest_label
        from bot.warehouse import warehouse_delivery_carrier, warehouse_delivery_carrier_label

        _require_owner(owner_chat_id, owner_user_id)
        try:
            backfill_auto_returns(storage, limit=400)
        except Exception:
            logger.exception("owner returns auto-backfill failed")
        dropper_id = None
        if dropper_chat_id.strip():
            dropper = storage.get_dropper_by_chat(dropper_chat_id.strip())
            if not dropper:
                raise HTTPException(status_code=404, detail="Дроппера не знайдено")
            dropper_id = dropper.id
        items = storage.list_dropper_return_requests(
            dropper_id=dropper_id, limit=500
        )
        known_numbers = {
            str(row.get("order_number") or "").strip()
            for row in items
            if str(row.get("order_number") or "").strip()
        }
        try:
            from bot.warehouse import list_sheet_return_orders

            for row in list_sheet_return_orders(storage):
                number = str(row.get("order_number") or "").strip()
                if not number or number in known_numbers:
                    continue
                if dropper_id is not None and int(row.get("dropper_id") or 0) != int(dropper_id):
                    continue
                items.append(row)
                known_numbers.add(number)
        except Exception:
            logger.exception("owner returns sheet merge failed")
        merged = list(items)
        bucket_key = str(bucket or "").strip().lower()
        query = str(q or "").strip()
        carrier_key = str(carrier or "").strip().lower().replace("-", "_")
        if carrier_key in {"np", "rozetka", "ukrposhta"}:
            items = [
                x for x in items if warehouse_delivery_carrier(x) == carrier_key
            ]
        if bucket_key in {
            BUCKET_AWAITING_RECEIPT,
            BUCKET_AWAITING_CONFIRM,
            BUCKET_CLOSED,
        }:
            items = [x for x in items if return_bucket(x.get("dropper_return")) == bucket_key]
        if query:
            items = [x for x in items if return_matches_ttn_query(x, query)]
        items.sort(
            key=lambda row: return_tab_sort_ts(
                row.get("dropper_return"),
                bucket_key or return_bucket(row.get("dropper_return")),
            ),
            reverse=True,
        )
        items = items[:limit]

        enriched: list[dict] = []
        counts = {
            BUCKET_AWAITING_RECEIPT: 0,
            BUCKET_AWAITING_CONFIRM: 0,
            BUCKET_CLOSED: 0,
        }
        all_items = merged
        if carrier_key in {"np", "rozetka", "ukrposhta"}:
            all_items = [
                x for x in all_items if warehouse_delivery_carrier(x) == carrier_key
            ]
        for row in all_items:
            b = return_bucket(row.get("dropper_return"))
            counts[b] = counts.get(b, 0) + 1

        meest_scans = 0
        for row in items:
            item = dict(row)
            ret = dict(item.get("dropper_return") or {})
            st = normalize_return_status(ret.get("status"))
            ret["status"] = st
            ret["status_label"] = status_label_uk(st)
            ret["bucket"] = return_bucket(ret)
            ret["type_label"] = return_type_label(ret)
            item["dropper_return"] = ret
            item["return_bucket"] = ret["bucket"]
            delivery_carrier = warehouse_delivery_carrier(item)
            item["delivery_carrier"] = delivery_carrier
            item["delivery_carrier_label"] = warehouse_delivery_carrier_label(
                delivery_carrier
            )
            payload = item.get("payload") if isinstance(item.get("payload"), dict) else {}
            if delivery_carrier == "rozetka" and "meest_label" not in payload:
                path = str(
                    payload.get("ttn_pdf_local_abs")
                    or payload.get("ttn_pdf_local_path")
                    or ""
                ).strip()
                if path and meest_scans < 20:
                    maybe_backfill_meest_label(storage, item)
                    meest_scans += 1
            item["meest_label"] = order_meest_label(item)
            enriched.append(item)

        return {
            "items": enriched,
            "count": len(enriched),
            "counts": counts,
            "bucket": bucket_key or "all",
            "carrier": carrier_key or "all",
        }

    @app.post("/api/owner/returns/sheet-archive")
    async def owner_archive_sheet_return(payload: OwnerSheetReturnArchiveRequest) -> dict:
        """Рядок таблиці → «ПОВЕРНЕННЯ ЗАБРАЛИ». Баланс і склад не змінює."""
        from bot.orders_sheets import mark_sheet_return_picked

        _require_owner(payload.owner_chat_id, payload.owner_user_id)
        order_no = str(payload.order_number or "").strip()
        written = mark_sheet_return_picked(storage, order_no)
        if not written:
            raise HTTPException(status_code=404, detail="Рядок у таблиці не знайдено")
        return {"ok": True, "order_number": order_no, "rows": written}

    @app.post("/api/owner/returns/{order_id}/mark-received")
    async def owner_mark_return_received(
        order_id: int,
        payload: OwnerReturnAcceptRequest,
    ) -> dict:
        """Вручну: зворотна посилка на пошті → «Очікують підтвердження»."""
        from bot.returns import (
            STATUS_AWAITING_CONFIRM,
            STATUS_AWAITING_RECEIPT,
            mark_return_received_async,
            normalize_return_status,
        )

        _require_owner(payload.owner_chat_id, payload.owner_user_id)
        order = storage.get_order(order_id)
        if not order:
            raise HTTPException(status_code=404, detail="Замовлення не знайдено")
        ret = (order.get("payload") or {}).get("dropper_return")
        if not isinstance(ret, dict) or not ret.get("status"):
            raise HTTPException(status_code=400, detail="Немає заявки на повернення")
        st = normalize_return_status(ret.get("status"))
        if st == STATUS_AWAITING_CONFIRM:
            changes = storage.list_order_changes(order_id, limit=100)
            return {"ok": True, "order": {**order, "changes": changes}, "already": True}
        if st != STATUS_AWAITING_RECEIPT:
            raise HTTPException(
                status_code=400,
                detail="Можна лише для заявок, що очікують отримання",
            )
        saved = await mark_return_received_async(
            storage,
            order,
            ttn_status="received",
            actor_role="owner",
            actor_label="Власник",
            actor_user_id=str(payload.owner_user_id or "").strip(),
            owner_notify=_notify_owners,
        )
        try:
            from bot.orders_sheets import sync_order_to_sheet

            saved = (
                sync_order_to_sheet(
                    storage, storage.get_order(order_id) or saved, full=False
                )
                or saved
            )
        except Exception:
            logger.exception(
                "orders sheet sync on return received %s failed", order_id
            )
        changes = storage.list_order_changes(order_id, limit=100)
        return {
            "ok": True,
            "order": {**(saved or order), "changes": changes},
            "status": STATUS_AWAITING_CONFIRM,
        }

    @app.post("/api/owner/returns/{order_id}/accept")
    async def owner_accept_return(
        order_id: int,
        payload: OwnerReturnAcceptRequest,
    ) -> dict:
        from bot.returns import settle_confirmed_return

        _require_owner(payload.owner_chat_id, payload.owner_user_id)
        order = storage.get_order(order_id)
        if not order:
            raise HTTPException(status_code=404, detail="Замовлення не знайдено")
        try:
            result = settle_confirmed_return(
                storage,
                order,
                accepted_by=str(payload.owner_user_id or "").strip(),
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        saved = result.get("order") or order
        dropper = storage.get_dropper_by_id(int(saved.get("dropper_id") or 0))
        ret = (saved.get("payload") or {}).get("dropper_return") or {}
        stock_note = ""
        if not result.get("already"):
            payload_now = dict(saved.get("payload") or {})
            if not payload_now.get("stock_restored_on_return"):
                cart = payload_now.get("cart") if isinstance(payload_now.get("cart"), list) else []
                try:
                    if cart and catalog is not None:
                        restored = catalog.restore_cart_stock(cart)
                        payload_now["stock_restored_on_return"] = True
                        payload_now["stock_restored_at"] = (
                            ret.get("accepted_at") or ""
                        )
                        payload_now["dropper_return"] = ret
                        saved = (
                            storage.merge_order_payload(int(saved["id"]), payload_now)
                            or saved
                        )
                        rows = int((restored or {}).get("updated_rows") or 0)
                        if rows:
                            stock_note = f"наявність +{rows} ряд."
                            notes = list(result.get("ledger_notes") or [])
                            notes.append(stock_note)
                            result["ledger_notes"] = notes
                except Exception:
                    logger.exception(
                        "stock restore on return accept %s failed", order_id
                    )
        if dropper and not result.get("already"):
            from bot.returns import return_type_label

            type_label = return_type_label(ret)
            refund = round(float(result.get("refund_amount") or 0), 2)
            notes = result.get("ledger_notes") or []
            try:
                await _notify(
                    dropper.chat_id,
                    (
                        f"✅ Повернення підтверджено\n"
                        f"Замовлення: {saved.get('order_number')}\n"
                        f"Тип: {type_label}\n"
                        f"ТТН повернення: {ret.get('ttn_number') or '—'}\n"
                        + (
                            f"Нараховано на баланс (товар): +{refund} ₴\n"
                            if refund > 0
                            else ""
                        )
                        + (f"Розноска: {', '.join(notes)}" if notes else "")
                    ),
                )
            except Exception:
                logger.exception("owner accept return notify failed")
        try:
            from bot.orders_sheets import sync_order_to_sheet

            saved = (
                sync_order_to_sheet(
                    storage, storage.get_order(order_id) or saved, full=False
                )
                or saved
            )
        except Exception:
            logger.exception(
                "orders sheet sync on return accept %s failed", order_id
            )
        changes = storage.list_order_changes(order_id, limit=100)
        return {
            "ok": True,
            "order": {**saved, "changes": changes},
            "already": bool(result.get("already")),
            "refund_amount": result.get("refund_amount"),
            "ledger_notes": result.get("ledger_notes") or [],
        }

    @app.post("/api/owner/returns/{order_id}/reject")
    async def owner_reject_return(
        order_id: int,
        payload: OwnerReturnRejectRequest,
    ) -> dict:
        from bot.returns import reject_open_return

        _require_owner(payload.owner_chat_id, payload.owner_user_id)
        order = storage.get_order(order_id)
        if not order:
            raise HTTPException(status_code=404, detail="Замовлення не знайдено")
        try:
            result = reject_open_return(
                storage,
                order,
                reason=payload.reason,
                rejected_by=str(payload.owner_user_id or "").strip(),
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        saved = result.get("order") or order
        dropper = storage.get_dropper_by_id(int(saved.get("dropper_id") or 0))
        reason_text = str(result.get("reason") or "").strip()
        goods_amount = round(float(result.get("goods_amount") or 0), 2)
        owner_lines = [
            "↩️ Повернення не прийнято",
            f"Замовлення: {saved.get('order_number')}",
            f"Дроппер: {(dropper.company_name if dropper else '') or '—'}",
            f"Тип: {result.get('return_type_label') or '—'}",
            f"ТТН повернення: {result.get('return_ttn') or '—'}",
            f"Причина: {reason_text}",
            "Замовлення знову у вкладці «Отримано».",
        ]
        dropper_lines = [
            "↩️ Повернення не прийнято",
            f"Замовлення: {saved.get('order_number')}",
            f"ТТН повернення: {result.get('return_ttn') or '—'}",
            f"Причина: {reason_text}",
            "Замовлення знову у вкладці «Отримано».",
        ]
        if goods_amount > 0:
            debit_line = f"З балансу списано «Дроп ціна»: −{goods_amount} ₴"
            owner_lines.append(debit_line)
            dropper_lines.append(debit_line)
        await _notify_owners("\n".join(owner_lines))
        if dropper:
            try:
                await _notify(
                    str(saved.get("chat_id") or dropper.chat_id),
                    "\n".join(dropper_lines),
                )
            except Exception:
                logger.exception("owner reject return dropper notify failed")
        try:
            from bot.orders_sheets import sync_order_to_sheet

            saved = (
                sync_order_to_sheet(
                    storage, storage.get_order(order_id) or saved, full=False
                )
                or saved
            )
        except Exception:
            logger.exception(
                "orders sheet sync on return reject %s failed", order_id
            )
        changes = storage.list_order_changes(order_id, limit=100)
        return {
            "ok": True,
            "order": {**saved, "changes": changes},
            "reason": reason_text,
            "goods_amount": goods_amount,
        }

    @app.get("/api/owner/settings")
    async def get_owner_settings(
        owner_chat_id: str = Query("", max_length=64),
        owner_user_id: str = Query("", max_length=64),
    ) -> dict:
        _require_owner(owner_chat_id, owner_user_id)
        settings = storage.get_general_settings()
        enabled = storage.get_enabled_np_api_keys()
        base = (os.getenv("WEBAPP_URL") or "").rstrip("/")
        webhook_token = (os.getenv("NP_WEBHOOK_TOKEN") or "").strip()
        webhook_url = ""
        if base:
            webhook_url = f"{base}/api/np/webhook"
            if webhook_token:
                webhook_url = f"{webhook_url}?token={webhook_token}"

        catalog_locations: list[str] = []
        if catalog is not None:
            try:
                from bot.marketplace_ext import _real_location

                seen_locs: set[str] = set()
                for v in catalog.all_variants():
                    loc = _real_location(getattr(v, "location", ""))
                    if loc and loc not in seen_locs:
                        seen_locs.add(loc)
                        catalog_locations.append(loc)
                catalog_locations.sort()
            except Exception:
                logger.exception("Failed to collect catalog locations for owner settings")

        return {
            "settings": settings,
            "catalog_locations": catalog_locations,
            "enabled_np_keys_count": len(enabled),
            "np_webhook_url": webhook_url,
            "np_webhook_token_set": bool(webhook_token),
            "sheet_columns": [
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
            ],
            "note": (
                "Галочка = основний кабінет НП. Ключі без галочки — резерв при помилці основного. "
                "Статуси ТТН перевіряються автоматично раз на ~6 год."
            ),
        }

    @app.post("/api/owner/settings")
    async def save_owner_settings(payload: GeneralSettingsUpdateRequest) -> dict:
        _require_owner(payload.owner_chat_id, payload.owner_user_id)
        saved = storage.save_general_settings(
            {
                "np_api_keys": payload.np_api_keys,
                "payment_requisites": payload.payment_requisites,
                "warehouse_locations_order": payload.warehouse_locations_order,
                "sender_city": payload.sender_city,
                "sender_warehouse": payload.sender_warehouse,
                "parcel_defaults": payload.parcel_defaults,
                "orders_spreadsheet_url": payload.orders_spreadsheet_url,
                "orders_spreadsheet_id": payload.orders_spreadsheet_id,
                "orders_sheet_title": payload.orders_sheet_title,
                "prom_api_token": payload.prom_api_token,
                "prom_sync_stock": payload.prom_sync_stock,
                "prom_sync_retail_price": payload.prom_sync_retail_price,
                "prom_sync_drop_price": payload.prom_sync_drop_price,
            }
        )
        return {
            "ok": True,
            "settings": saved,
            "enabled_np_keys_count": len(
                [k for k in saved.get("np_api_keys", []) if k.get("enabled") and k.get("api_key")]
            ),
            "enabled_payment_requisites_count": len(
                [r for r in saved.get("payment_requisites", []) if r.get("enabled")]
            ),
            "warehouse_locations_count": len(saved.get("warehouse_locations_order") or []),
        }

    @app.get("/api/warehouse/queue")
    async def warehouse_queue(
        stage: str = Query("packing", max_length=32),
        chat_id: str = Query("", max_length=64),
        user_id: str = Query("", max_length=64),
        username: str = Query("", max_length=64),
        limit: int = Query(200, ge=1, le=500),
    ) -> dict:
        from bot.warehouse import (
            created_at_sort_value,
            format_warehouse_entered_label,
            list_warehouse_queue,
            merge_ready_ttn_pdfs,
            order_has_ttn_pdf,
            order_warehouse_stage,
            warehouse_delivery_carrier,
            warehouse_delivery_carrier_label,
            warehouse_ttn_owner,
        )

        _require_warehouse(chat_id=chat_id, user_id=user_id, username=username)
        if stage == "ready_to_ship":
            stage_key = "ready_to_ship"
        elif stage == "next_ship":
            stage_key = "next_ship"
        else:
            stage_key = "packing"
        items = list_warehouse_queue(storage, stage=stage_key, limit=limit)
        dropper_names: dict[int, str] = {}
        enriched = []
        for o in items:
            payload = o.get("payload") or {}
            cart = payload.get("cart") or []
            dropper_name = ""
            try:
                did = int(o.get("dropper_id") or 0)
            except (TypeError, ValueError):
                did = 0
            if did:
                if did not in dropper_names:
                    dropper = storage.get_dropper_by_id(did)
                    if dropper:
                        dropper_names[did] = str(
                            dropper.owner_title or dropper.company_name or ""
                        ).strip()
                    else:
                        dropper_names[did] = ""
                dropper_name = dropper_names.get(did) or ""
            source_label = str(payload.get("market_source") or "").strip()
            cart_summary = []
            for x in cart:
                if not isinstance(x, dict):
                    continue
                code = str(x.get("code") or "")
                color = str(x.get("color") or "")
                name = str(x.get("name") or "")
                if catalog is not None and code:
                    try:
                        from bot.orders_sheets import _lookup_variant_meta

                        _retail, _loc, name_cat, _drop = _lookup_variant_meta(
                            catalog, code, color
                        )
                        if name_cat:
                            name = str(name_cat).strip()
                    except Exception:
                        pass
                cart_summary.append(
                    {
                        "code": code,
                        "color": color,
                        "qty": int(x.get("qty") or 1),
                        "name": name,
                        "location": str(x.get("location") or ""),
                    }
                )
                if len(cart_summary) >= 20:
                    break
            created_at = o.get("created_at")
            delivery_carrier = warehouse_delivery_carrier(o)
            enriched.append(
                {
                    **o,
                    "warehouse_stage": order_warehouse_stage(o),
                    "has_ttn_pdf": order_has_ttn_pdf(o),
                    "dropper_name": dropper_name,
                    "source_label": source_label or dropper_name,
                    "delivery_carrier": delivery_carrier,
                    "delivery_carrier_label": warehouse_delivery_carrier_label(
                        delivery_carrier
                    ),
                    "ttn_owner": warehouse_ttn_owner(o),
                    "entered_label": format_warehouse_entered_label(created_at),
                    "created_sort": created_at_sort_value(created_at),
                    "cart_summary": cart_summary,
                    "recipient_name": " ".join(
                        [
                            str((payload.get("recipient") or {}).get("last_name") or ""),
                            str((payload.get("recipient") or {}).get("first_name") or ""),
                        ]
                    ).strip(),
                }
            )
        return {"stage": stage_key, "count": len(enriched), "items": enriched}

    @app.post("/api/warehouse/queue/ready-all")
    async def warehouse_mark_all_ready(
        chat_id: str = Query("", max_length=64),
        user_id: str = Query("", max_length=64),
        username: str = Query("", max_length=64),
    ) -> dict:
        from bot.warehouse import mark_packing_queue_ready_to_ship

        _require_warehouse(chat_id=chat_id, user_id=user_id, username=username)
        result = mark_packing_queue_ready_to_ship(
            storage, actor_user_id=user_id
        )
        return {"ok": True, **result}

    @app.post("/api/warehouse/queue/back-to-packing-all")
    async def warehouse_mark_all_back_to_packing(
        chat_id: str = Query("", max_length=64),
        user_id: str = Query("", max_length=64),
        username: str = Query("", max_length=64),
    ) -> dict:
        from bot.warehouse import mark_ready_queue_back_to_packing

        _require_warehouse(chat_id=chat_id, user_id=user_id, username=username)
        result = mark_ready_queue_back_to_packing(
            storage, actor_user_id=user_id
        )
        return {"ok": True, **result}

    @app.post("/api/warehouse/queue/ready-selected")
    async def warehouse_mark_selected_ready(
        payload: WarehouseReadySelectedRequest,
    ) -> dict:
        from bot.warehouse import mark_packing_orders_ready_to_ship

        _require_warehouse(
            chat_id=payload.chat_id,
            user_id=payload.user_id,
            username=payload.username,
        )
        result = mark_packing_orders_ready_to_ship(
            storage,
            payload.order_ids,
            actor_user_id=payload.user_id,
        )
        return {"ok": True, **result}

    @app.post("/api/warehouse/queue/to-packing-selected")
    async def warehouse_mark_selected_to_packing(
        payload: WarehouseReadySelectedRequest,
    ) -> dict:
        from bot.warehouse import mark_next_ship_orders_to_packing

        _require_warehouse(
            chat_id=payload.chat_id,
            user_id=payload.user_id,
            username=payload.username,
        )
        result = mark_next_ship_orders_to_packing(
            storage,
            payload.order_ids,
            actor_user_id=payload.user_id,
        )
        return {"ok": True, **result}

    @app.post("/api/warehouse/queue/send-digest")
    async def warehouse_send_packing_digest(
        chat_id: str = Query("", max_length=64),
        user_id: str = Query("", max_length=64),
        username: str = Query("", max_length=64),
    ) -> dict:
        from bot.packing_digest import send_packing_queue_now

        cfg, _actor = _require_warehouse(
            chat_id=chat_id, user_id=user_id, username=username
        )
        target = (
            storage.resolve_chat_id(cfg.packing_digest_chat_id)
            or str(cfg.packing_digest_chat_id or "").strip()
        )
        if not target:
            raise HTTPException(
                status_code=400,
                detail="Не налаштовано групу дайджесту пакування",
            )

        async def _notify_group(group_id: str, text: str) -> None:
            await _notify(group_id, text, raise_on_error=True)

        result = await send_packing_queue_now(
            storage,
            _notify_group,
            chat_id=target,
            catalog=catalog,
        )
        if result.get("errors"):
            raise HTTPException(
                status_code=502,
                detail="Не вдалося надіслати список у групу",
            )
        return {"ok": True, **result}

    @app.post("/api/warehouse/orders/{order_id}/ready")
    async def warehouse_mark_ready(
        order_id: str,
        chat_id: str = Query("", max_length=64),
        user_id: str = Query("", max_length=64),
        username: str = Query("", max_length=64),
    ) -> dict:
        from bot.warehouse import mark_order_ready_to_ship

        _require_warehouse(chat_id=chat_id, user_id=user_id, username=username)
        try:
            order = mark_order_ready_to_ship(
                storage, order_id, actor_user_id=user_id
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"ok": True, "order": order}

    @app.post("/api/warehouse/attach-pdf")
    async def warehouse_attach_pdf(payload: WarehouseAttachPdfRequest) -> dict:
        """Привʼязати PDF накладної до замовлення (тест / ручне завантаження)."""
        from bot.ttn_drive import decode_pdf_base64, persist_order_ttn_pdf
        from bot.warehouse import order_has_ttn_pdf

        _require_warehouse(
            chat_id=payload.chat_id,
            user_id=payload.user_id,
            username=payload.username,
        )
        order = None
        num = str(payload.order_number or "").strip()
        if num:
            order = storage.get_order_by_number(num)
        if not order:
            raise HTTPException(status_code=404, detail="Замовлення не знайдено")
        try:
            pdf_bytes = decode_pdf_base64(payload.pdf_base64)
        except Exception as exc:
            raise HTTPException(status_code=400, detail="Некоректний PDF") from exc
        if pdf_bytes[:4] != b"%PDF":
            raise HTTPException(status_code=400, detail="Файл не є PDF")
        from bot.ttn_pdf_verify import verify_ttn_pdf

        order_payload = order.get("payload") or {}
        order_ttn = str(order.get("ttn_number") or order_payload.get("ttn_number") or "")
        if order_ttn:
            check = verify_ttn_pdf(
                pdf_bytes=pdf_bytes,
                ttn_number=order_ttn,
                carrier=str(order_payload.get("own_ttn_carrier") or ""),
            )
            if not check.get("ok") and check.get("found"):
                raise HTTPException(status_code=400, detail=str(check.get("message")))
        name = str(payload.pdf_name or "").strip() or f"{order.get('order_number')}.pdf"
        saved = persist_order_ttn_pdf(
            storage,
            order,
            pdf_bytes=pdf_bytes,
            source="manual_attach",
            filename=name,
        )
        if not saved:
            raise HTTPException(status_code=500, detail="Не вдалося зберегти PDF")
        return {
            "ok": True,
            "order_number": saved.get("order_number"),
            "has_ttn_pdf": order_has_ttn_pdf(saved),
            "ttn_pdf_local_path": (saved.get("payload") or {}).get("ttn_pdf_local_path"),
        }

    @app.post("/api/warehouse/orders/{order_id}/packing")
    async def warehouse_mark_packing(
        order_id: str,
        chat_id: str = Query("", max_length=64),
        user_id: str = Query("", max_length=64),
        username: str = Query("", max_length=64),
    ) -> dict:
        from bot.warehouse import mark_order_back_to_packing

        _require_warehouse(chat_id=chat_id, user_id=user_id, username=username)
        try:
            order = mark_order_back_to_packing(
                storage, order_id, actor_user_id=user_id
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"ok": True, "order": order}

    @app.post("/api/warehouse/orders/{order_id}/shipped")
    async def warehouse_mark_shipped(
        order_id: str,
        chat_id: str = Query("", max_length=64),
        user_id: str = Query("", max_length=64),
        username: str = Query("", max_length=64),
    ) -> dict:
        from bot.warehouse import mark_order_shipped

        _require_warehouse(chat_id=chat_id, user_id=user_id, username=username)
        try:
            order = mark_order_shipped(
                storage, order_id, actor_user_id=user_id
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"ok": True, "order": order}

    @app.get("/api/warehouse/print-labels.pdf")
    async def warehouse_print_labels(
        chat_id: str = Query("", max_length=64),
        user_id: str = Query("", max_length=64),
        username: str = Query("", max_length=64),
        order_id: list[str] = Query(default=[]),
    ) -> Response:
        from bot.warehouse import list_warehouse_queue, merge_ready_ttn_pdfs

        _require_warehouse(chat_id=chat_id, user_id=user_id, username=username)
        items = list_warehouse_queue(storage, stage="ready_to_ship", limit=300)
        selected = [str(x).strip() for x in (order_id or []) if str(x).strip()]
        if selected:
            wanted = set(selected)
            items = [o for o in items if str(o.get("id") or "") in wanted]
            if not items:
                raise HTTPException(
                    status_code=400,
                    detail="Немає вибраних замовлень у черзі «На відправлення»",
                )
        else:
            raise HTTPException(
                status_code=400,
                detail="Виберіть хоча б одну накладну для друку",
            )
        try:
            data = merge_ready_ttn_pdfs(storage, items)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        from datetime import datetime
        from zoneinfo import ZoneInfo

        day = datetime.now(ZoneInfo("Europe/Kyiv")).strftime("%d.%m.%Y")
        return Response(
            content=data,
            media_type="application/pdf",
            headers={
                "Content-Disposition": f'inline; filename="nakladni_{day}.pdf"'
            },
        )

    @app.get("/favicon.ico")
    async def favicon_ico() -> FileResponse:
        icon = MINIAPP_DIR / "favicon.png"
        if not icon.exists():
            raise HTTPException(status_code=404, detail="Favicon не найдена")
        return FileResponse(icon, media_type="image/png")

    @app.get("/")
    async def miniapp_index() -> FileResponse:
        index = MINIAPP_DIR / "index.html"
        if not index.exists():
            raise HTTPException(status_code=404, detail="Mini App не найдена")
        return FileResponse(
            index,
            headers={
                "Cache-Control": "no-store, no-cache, must-revalidate",
                "Pragma": "no-cache",
            },
        )

    if MINIAPP_DIR.exists():
        app.mount("/static", StaticFiles(directory=str(MINIAPP_DIR)), name="static")

    return app


def get_public_webapp_url() -> str:
    explicit = os.getenv("WEBAPP_URL", "").strip().rstrip("/")
    if explicit:
        return explicit
    render_url = os.getenv("RENDER_EXTERNAL_URL", "").strip().rstrip("/")
    if render_url:
        return render_url
    return "http://127.0.0.1:8000"
