import asyncio
import logging
import os
import signal
import sys
import time

import uvicorn

from bot.catalog import CatalogService
from bot.core import BotContext, load_settings
from bot.runner import create_modules, run_modules
from bot.telegram_app import start_telegram_app, stop_telegram_app
from bot.webapp import create_web_app

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    handlers=[logging.StreamHandler(sys.stdout)],
)
logger = logging.getLogger(__name__)


async def main() -> None:
    settings = load_settings()
    from bot.accounts import AppStorage

    app_storage = AppStorage()
    catalog = CatalogService()
    ctx = BotContext(settings, app_storage=app_storage, catalog=catalog)

    # Прогрев каталога (не падаем, если Sheets временно недоступен)
    try:
        await asyncio.to_thread(catalog.refresh, True)
    except Exception:
        logger.exception("Не удалось заранее загрузить каталог — поиск попробует позже")

    web = create_web_app(catalog, settings, app_storage)
    port = int(os.getenv("PORT", "8000"))
    config = uvicorn.Config(web, host="0.0.0.0", port=port, log_level="info")
    server = uvicorn.Server(config)
    web_task = asyncio.create_task(server.serve(), name="web")

    telegram_app = await start_telegram_app(ctx)
    modules = create_modules(ctx)

    if not modules:
        logger.error("Нет активных модулей. Проверьте config.yaml")
        server.should_exit = True
        await web_task
        await stop_telegram_app(telegram_app)
        sys.exit(1)

    logger.info(
        "Бот запущен. Модулей: %d. Mini App: %s. Data: %s. Notifications DB: %s",
        len(modules),
        settings.webapp_url or f"http://0.0.0.0:{port}",
        app_storage.db_path.parent,
        ctx.storage.db_path,
    )

    async def requested_order_purge_once() -> None:
        await asyncio.sleep(8)
        try:
            from bot.order_purge import run_vlad_price_july2026_purge

            stats = await asyncio.to_thread(
                run_vlad_price_july2026_purge, app_storage
            )
            logger.info("Requested order purge: %s", stats)
        except Exception:
            logger.exception("Requested order purge failed")

    asyncio.create_task(requested_order_purge_once(), name="order-purge-once")

    async def requested_kryupenyukova_fix_once() -> None:
        await asyncio.sleep(10)
        try:
            from bot.oneoff_kryupenyukova import (
                run_kryupenyukova_balance_referral_fix,
            )

            stats = await asyncio.to_thread(
                run_kryupenyukova_balance_referral_fix, app_storage
            )
            logger.info("Kryupenyukova balance/referral fix: %s", stats)
        except Exception:
            logger.exception("Kryupenyukova balance/referral fix failed")

    asyncio.create_task(
        requested_kryupenyukova_fix_once(), name="kryupenyukova-fix-once"
    )

    async def requested_kryupenyukova_0008_once() -> None:
        await asyncio.sleep(11)
        try:
            from bot.oneoff_kryupenyukova import run_kryupenyukova_0008_balance_fix

            stats = await asyncio.to_thread(
                run_kryupenyukova_0008_balance_fix, app_storage
            )
            logger.info("Kryupenyukova 0008 balance fix: %s", stats)
        except Exception:
            logger.exception("Kryupenyukova 0008 balance fix failed")

    asyncio.create_task(
        requested_kryupenyukova_0008_once(), name="kryupenyukova-0008-once"
    )

    async def requested_defer_referral_once() -> None:
        await asyncio.sleep(12)
        try:
            from bot.balance_settle import unpost_premature_referral_credits

            stats = await asyncio.to_thread(
                unpost_premature_referral_credits, app_storage
            )
            logger.info("Defer referral until received: %s", stats)
        except Exception:
            logger.exception("Defer referral until received failed")

    asyncio.create_task(
        requested_defer_referral_once(), name="defer-referral-once"
    )

    async def oneoff_early_separator_20261227() -> None:
        await asyncio.sleep(9)
        try:
            from bot.orders_day_separator import run_oneoff_early_separator_20261227

            stats = await asyncio.to_thread(
                run_oneoff_early_separator_20261227, app_storage
            )
            logger.info("One-off early day separator 28.12: %s", stats)
        except Exception:
            logger.exception("One-off early day separator 28.12 failed")

    asyncio.create_task(
        oneoff_early_separator_20261227(), name="oneoff-early-separator-20261227"
    )

    async def requested_qty_line_totals_once() -> None:
        await asyncio.sleep(14)
        try:
            from bot.oneoff_qty_line_totals import run_qty_line_totals_fix

            stats = await asyncio.to_thread(
                run_qty_line_totals_fix, app_storage, catalog=catalog
            )
            logger.info("Qty line-totals sheet fix: %s", stats)
        except Exception:
            logger.exception("Qty line-totals sheet fix failed")

    asyncio.create_task(
        requested_qty_line_totals_once(), name="qty-line-totals-once"
    )

    async def requested_catalog_sheet_enrich_once() -> None:
        await asyncio.sleep(18)
        try:
            from bot.oneoff_catalog_sheet_enrich import run_catalog_sheet_enrich

            stats = await asyncio.to_thread(
                run_catalog_sheet_enrich, app_storage, catalog=catalog
            )
            logger.info("Catalog sheet enrich: %s", stats)
        except Exception:
            logger.exception("Catalog sheet enrich failed")

    asyncio.create_task(
        requested_catalog_sheet_enrich_once(), name="catalog-sheet-enrich-once"
    )

    async def requested_own_ttn_recipient_once() -> None:
        await asyncio.sleep(20)
        try:
            from bot.oneoff_own_ttn_recipient import run_own_ttn_recipient_sender_fix

            stats = await asyncio.to_thread(
                run_own_ttn_recipient_sender_fix, app_storage, catalog=catalog
            )
            logger.info("Own TTN recipient-not-sender fix: %s", stats)
        except Exception:
            logger.exception("Own TTN recipient-not-sender fix failed")

    asyncio.create_task(
        requested_own_ttn_recipient_once(), name="own-ttn-recipient-once"
    )

    async def requested_redirect_false_returns_once() -> None:
        await asyncio.sleep(13)
        try:
            from bot.oneoff_redirect_false_returns import (
                run_redirect_false_returns_fix,
            )

            stats = await asyncio.to_thread(
                run_redirect_false_returns_fix, app_storage
            )
            logger.info("Redirect false-return fix: %s", stats)
        except Exception:
            logger.exception("Redirect false-return fix failed")

    asyncio.create_task(
        requested_redirect_false_returns_once(),
        name="redirect-false-returns-once",
    )

    async def requested_skip_sheet_k260912_once() -> None:
        await asyncio.sleep(14)
        try:
            from bot.oneoff_skip_sheet_k260912 import run_skip_sheet_k260912

            stats = await asyncio.to_thread(run_skip_sheet_k260912, app_storage)
            logger.info("Skip sheet K-260912-0001: %s", stats)
        except Exception:
            logger.exception("Skip sheet K-260912-0001 failed")

    asyncio.create_task(
        requested_skip_sheet_k260912_once(),
        name="skip-sheet-k260912-once",
    )

    async def requested_received_k261009_0002_once() -> None:
        await asyncio.sleep(15)
        try:
            from bot.oneoff_received_k261009_0002 import (
                run_mark_received_k261009_0002,
            )

            stats = await asyncio.to_thread(
                run_mark_received_k261009_0002, app_storage
            )
            logger.info("Mark received K-261009-0002: %s", stats)
        except Exception:
            logger.exception("Mark received K-261009-0002 failed")

    asyncio.create_task(
        requested_received_k261009_0002_once(),
        name="received-k261009-0002-once",
    )

    stop_event = asyncio.Event()

    def request_stop(*_args) -> None:
        logger.info("Получен сигнал остановки...")
        stop_event.set()

    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(sig, request_stop)
        except NotImplementedError:
            signal.signal(sig, request_stop)

    async def _np_notify(chat_id: str, text: str) -> None:
        if not chat_id or not text:
            return
        try:
            await telegram_app.bot.send_message(
                chat_id=chat_id,
                text=text,
                disable_web_page_preview=True,
            )
        except Exception:
            logger.exception("NP notify failed for %s", chat_id)

    async def _np_owner_notify(text: str) -> None:
        if not text:
            return
        targets: list[str] = []
        for chat in settings.owner_chat_ids:
            resolved = app_storage.resolve_chat_id(chat) or chat
            if resolved and resolved not in targets:
                targets.append(resolved)
        for user in settings.owner_user_ids:
            if user and str(user) not in targets:
                targets.append(str(user))
        for target in targets:
            await _np_notify(target, text)

    async def np_maintenance_loop() -> None:
        from bot.np_fulfillment import run_np_maintenance_once

        # Створення ТТН — кожні 30 хв; опитування статусів — раз на 6 год.
        create_interval_sec = 30 * 60
        track_interval_sec = 6 * 60 * 60
        last_track_at = 0.0
        await asyncio.sleep(20)
        while not stop_event.is_set():
            now = time.monotonic()
            do_track = last_track_at == 0.0 or (now - last_track_at) >= track_interval_sec
            if do_track:
                last_track_at = now
            try:
                stats = await run_np_maintenance_once(
                    app_storage,
                    notify=_np_notify,
                    owner_notify=_np_owner_notify,
                    track_statuses=do_track,
                )
                if any(
                    stats.get(k)
                    for k in (
                        "create_ok",
                        "create_fail",
                        "backup_used",
                        "updated",
                        "received",
                        "returned",
                        "checked",
                        "errors",
                    )
                ):
                    logger.info("NP maintenance: %s", stats)
            except Exception:
                logger.exception("NP maintenance loop error")
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=create_interval_sec)
            except asyncio.TimeoutError:
                pass

    async def warehouse_reminders_loop() -> None:
        """О 10:00 Київ — разові нагадування на 5-й і 7-й день на відділенні."""
        from bot.warehouse_reminders import (
            run_warehouse_reminders_pass,
            seconds_until_next_notify_hour,
        )

        await asyncio.sleep(45)
        while not stop_event.is_set():
            try:
                delay = seconds_until_next_notify_hour(allow_current_hour=True)
                if delay > 0:
                    logger.info(
                        "Warehouse reminders: next pass in %.0f min", delay / 60.0
                    )
                    try:
                        await asyncio.wait_for(stop_event.wait(), timeout=delay)
                        break
                    except asyncio.TimeoutError:
                        pass
                stats = await run_warehouse_reminders_pass(
                    app_storage, notify=_np_notify
                )
                logger.info("Warehouse reminders: %s", stats)
                # Наступний прохід — завтра о 10:00 (не в межах тієї ж години)
                delay = seconds_until_next_notify_hour(allow_current_hour=False)
                try:
                    await asyncio.wait_for(stop_event.wait(), timeout=delay)
                    break
                except asyncio.TimeoutError:
                    pass
            except Exception:
                logger.exception("Warehouse reminders loop error")
                try:
                    await asyncio.wait_for(stop_event.wait(), timeout=300)
                except asyncio.TimeoutError:
                    pass

    async def packing_digest_loop() -> None:
        """О 14:00 Київ — нові замовлення в групу УПАКОВКА після ручного списку."""
        from bot.packing_digest import (
            run_packing_digest_pass,
            seconds_until_next_digest_slot,
        )

        await asyncio.sleep(55)
        while not stop_event.is_set():
            try:
                delay, hour = seconds_until_next_digest_slot(allow_current_hour=True)
                if delay > 0:
                    logger.info(
                        "Packing digest: next %02d:00 in %.0f min → %s",
                        hour,
                        delay / 60.0,
                        settings.packing_digest_chat_id,
                    )
                    try:
                        await asyncio.wait_for(stop_event.wait(), timeout=delay)
                        break
                    except asyncio.TimeoutError:
                        pass
                _, hour = seconds_until_next_digest_slot(allow_current_hour=True)
                chat_id = (
                    app_storage.resolve_chat_id(settings.packing_digest_chat_id)
                    or settings.packing_digest_chat_id
                )
                stats = await run_packing_digest_pass(
                    app_storage,
                    _np_notify,
                    chat_id=chat_id,
                    hour=hour,
                    catalog=catalog,
                )
                logger.info("Packing digest: %s", stats)
                delay, hour = seconds_until_next_digest_slot(allow_current_hour=False)
                try:
                    await asyncio.wait_for(stop_event.wait(), timeout=delay)
                    break
                except asyncio.TimeoutError:
                    pass
            except Exception:
                logger.exception("Packing digest loop error")
                try:
                    await asyncio.wait_for(stop_event.wait(), timeout=300)
                except asyncio.TimeoutError:
                    pass

    async def next_ship_promote_loop() -> None:
        """О 21:00 Київ — «Наступна відправка» → «На пакування» (27.12.2026 — о 22:00)."""
        from bot.warehouse import (
            next_ship_promote_hour,
            run_next_ship_promote_pass,
            seconds_until_next_ship_promote,
        )

        await asyncio.sleep(58)
        while not stop_event.is_set():
            try:
                delay = seconds_until_next_ship_promote(allow_current_hour=True)
                if delay > 0:
                    logger.info(
                        "Next-ship promote: next %s:00 in %.0f min",
                        next_ship_promote_hour(),
                        delay / 60.0,
                    )
                    try:
                        await asyncio.wait_for(stop_event.wait(), timeout=delay)
                        break
                    except asyncio.TimeoutError:
                        pass
                stats = await asyncio.to_thread(
                    run_next_ship_promote_pass, app_storage
                )
                logger.info("Next-ship promote: %s", stats)
                delay = seconds_until_next_ship_promote(allow_current_hour=False)
                try:
                    await asyncio.wait_for(stop_event.wait(), timeout=delay)
                    break
                except asyncio.TimeoutError:
                    pass
            except Exception:
                logger.exception("Next-ship promote loop error")
                try:
                    await asyncio.wait_for(stop_event.wait(), timeout=300)
                except asyncio.TimeoutError:
                    pass

    async def to_order_digest_loop() -> None:
        """О 9:00 Київ — список кодів «Замовити» власнику."""
        from bot.to_order import (
            run_to_order_digest_pass,
            seconds_until_next_to_order_hour,
        )

        await asyncio.sleep(50)
        while not stop_event.is_set():
            try:
                delay = seconds_until_next_to_order_hour(allow_current_hour=True)
                if delay > 0:
                    logger.info(
                        "To-order digest: next 09:00 in %.0f min", delay / 60.0
                    )
                    try:
                        await asyncio.wait_for(stop_event.wait(), timeout=delay)
                        break
                    except asyncio.TimeoutError:
                        pass
                stats = await run_to_order_digest_pass(
                    app_storage, owner_notify=_np_owner_notify
                )
                logger.info("To-order digest: %s", stats)
                delay = seconds_until_next_to_order_hour(allow_current_hour=False)
                try:
                    await asyncio.wait_for(stop_event.wait(), timeout=delay)
                    break
                except asyncio.TimeoutError:
                    pass
            except Exception:
                logger.exception("To-order digest loop error")
                try:
                    await asyncio.wait_for(stop_event.wait(), timeout=300)
                except asyncio.TimeoutError:
                    pass

    run_task = asyncio.create_task(run_modules(modules, ctx), name="modules")
    np_task = asyncio.create_task(np_maintenance_loop(), name="np-maintenance")
    warehouse_task = asyncio.create_task(
        warehouse_reminders_loop(), name="warehouse-reminders"
    )
    packing_task = asyncio.create_task(
        packing_digest_loop(), name="packing-digest"
    )
    next_ship_task = asyncio.create_task(
        next_ship_promote_loop(), name="next-ship-promote"
    )
    to_order_task = asyncio.create_task(
        to_order_digest_loop(), name="to-order-digest"
    )

    async def stock_digest_loop() -> None:
        """О 10:00 і 20:00 Київ — зʼявилось / зникло з наявності в групу дропперів."""
        from bot.stock_digest import (
            run_stock_digest_pass,
            seconds_until_next_stock_digest,
        )

        await asyncio.sleep(70)
        while not stop_event.is_set():
            try:
                delay, hour = seconds_until_next_stock_digest(allow_current_hour=True)
                if delay > 0:
                    logger.info(
                        "Stock digest: next %02d:00 in %.0f min → %s",
                        hour,
                        delay / 60.0,
                        settings.stock_digest_chat_id,
                    )
                    try:
                        await asyncio.wait_for(stop_event.wait(), timeout=delay)
                        break
                    except asyncio.TimeoutError:
                        pass
                _, hour = seconds_until_next_stock_digest(allow_current_hour=True)
                chat_id = (
                    app_storage.resolve_chat_id(settings.stock_digest_chat_id)
                    or settings.stock_digest_chat_id
                )
                stats = await run_stock_digest_pass(
                    app_storage,
                    catalog,
                    _np_notify,
                    chat_id=chat_id,
                    hour=hour,
                )
                logger.info("Stock digest: %s", stats)
                delay, hour = seconds_until_next_stock_digest(allow_current_hour=False)
                try:
                    await asyncio.wait_for(stop_event.wait(), timeout=delay)
                    break
                except asyncio.TimeoutError:
                    pass
            except Exception:
                logger.exception("Stock digest loop error")
                try:
                    await asyncio.wait_for(stop_event.wait(), timeout=300)
                except asyncio.TimeoutError:
                    pass

    stock_task = asyncio.create_task(stock_digest_loop(), name="stock-digest")

    async def ttn_pdf_cleanup_loop() -> None:
        """Раз на добу — видалити PDF накладних старші за 10 днів."""
        from bot.ttn_store import cleanup_old_ttn_pdfs

        await asyncio.sleep(90)
        while not stop_event.is_set():
            try:
                stats = await asyncio.to_thread(cleanup_old_ttn_pdfs)
                logger.info("TTN PDF cleanup: %s", stats)
            except Exception:
                logger.exception("TTN PDF cleanup loop error")
            try:
                # наступний прохід через ~24 год
                await asyncio.wait_for(stop_event.wait(), timeout=24 * 3600)
                break
            except asyncio.TimeoutError:
                pass

    cleanup_task = asyncio.create_task(ttn_pdf_cleanup_loop(), name="ttn-pdf-cleanup")

    async def orders_sheet_sync_loop() -> None:
        """Ретрай дзеркала замовлень у Google Sheet (sheets_sync_status=pending)."""
        from bot.orders_sheets import run_pending_orders_sheet_sync

        await asyncio.sleep(75)
        while not stop_event.is_set():
            try:
                stats = await asyncio.to_thread(
                    run_pending_orders_sheet_sync,
                    app_storage,
                    catalog=catalog,
                    limit=40,
                )
                if stats.get("synced") or stats.get("errors") or stats.get("checked"):
                    logger.info("Orders sheet sync retry: %s", stats)
            except Exception:
                logger.exception("Orders sheet sync loop error")
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=600)
                break
            except asyncio.TimeoutError:
                pass

    async def sheet_tracking_loop() -> None:
        """О 10:00 і 21:00 Київ — опитування статусів ТТН з перевізників та оновлення стовпця N у Google Sheet."""
        from bot.sheet_tracking import (
            run_sheet_tracking_sync,
            seconds_until_next_tracking_slot,
        )

        await asyncio.sleep(40)
        first_pass = True
        while not stop_event.is_set():
            try:
                hour = 0
                if first_pass:
                    logger.info("Sheet tracking sync: startup pass")
                else:
                    delay, hour = seconds_until_next_tracking_slot(allow_current_hour=True)
                    if delay > 0:
                        logger.info(
                            "Sheet tracking sync: next %02d:00 in %.0f min",
                            hour,
                            delay / 60.0,
                        )
                        try:
                            await asyncio.wait_for(stop_event.wait(), timeout=delay)
                            break
                        except asyncio.TimeoutError:
                            pass
                stats = await asyncio.to_thread(run_sheet_tracking_sync, app_storage)
                first_pass = False
                slot = "startup" if hour == 0 else f"{hour:02d}:00"
                if stats.get("updated_statuses", 0) > 0 or stats.get("checked_ttns", 0) > 0:
                    logger.info("Sheet tracking sync (%s): %s", slot, stats)
                delay, hour = seconds_until_next_tracking_slot(allow_current_hour=False)
                try:
                    await asyncio.wait_for(stop_event.wait(), timeout=delay)
                    break
                except asyncio.TimeoutError:
                    pass
            except Exception:
                logger.exception("Sheet tracking loop error")
                try:
                    await asyncio.wait_for(stop_event.wait(), timeout=300)
                except asyncio.TimeoutError:
                    pass

    sheet_tracking_task = asyncio.create_task(
        sheet_tracking_loop(), name="sheet-tracking"
    )
    sheet_sync_task = asyncio.create_task(
        orders_sheet_sync_loop(), name="orders-sheet-sync"
    )

    async def prom_sync_loop() -> None:
        """Щогодинна синхронізація залишків та цін з Prom.ua (Пром Кірс)."""
        from bot.prom_sync import run_prom_sync_pass

        await asyncio.sleep(60)
        while not stop_event.is_set():
            try:
                stats = await asyncio.to_thread(
                    run_prom_sync_pass,
                    app_storage,
                    catalog,
                )
                if not stats.get("skipped") and (stats.get("updated_items", 0) > 0 or stats.get("errors")):
                    logger.info("Prom.ua sync pass: %s", stats)
            except Exception:
                logger.exception("Prom sync loop error")
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=3600)
                break
            except asyncio.TimeoutError:
                pass

    prom_sync_task = asyncio.create_task(
        prom_sync_loop(), name="prom-sync"
    )

    async def orders_day_separator_loop() -> None:
        """Пн–нд 14:01 / сб 13:01 Київ — синій рядок наступного дня в «Заказы»."""
        from bot.orders_day_separator import (
            run_day_separator_pass,
            seconds_until_next_separator_slot,
        )

        await asyncio.sleep(65)
        while not stop_event.is_set():
            try:
                stats = await asyncio.to_thread(
                    run_day_separator_pass, app_storage
                )
                logger.info("Orders day separator: %s", stats)
                delay = seconds_until_next_separator_slot(allow_current_slot=False)
                logger.info(
                    "Orders day separator: next slot in %.0f min", delay / 60.0
                )
                try:
                    await asyncio.wait_for(stop_event.wait(), timeout=delay)
                    break
                except asyncio.TimeoutError:
                    pass
            except Exception:
                logger.exception("Orders day separator loop error")
                try:
                    await asyncio.wait_for(stop_event.wait(), timeout=300)
                except asyncio.TimeoutError:
                    pass

    day_sep_task = asyncio.create_task(
        orders_day_separator_loop(), name="orders-day-separator"
    )
    stop_task = asyncio.create_task(stop_event.wait(), name="stop")

    done, _ = await asyncio.wait(
        {
            run_task,
            stop_task,
            web_task,
            np_task,
            warehouse_task,
            packing_task,
            next_ship_task,
            to_order_task,
            stock_task,
            cleanup_task,
            sheet_tracking_task,
            sheet_sync_task,
            prom_sync_task,
            day_sep_task,
        },
        return_when=asyncio.FIRST_COMPLETED,
    )

    server.should_exit = True
    stop_event.set()
    for task in (
        run_task,
        np_task,
        warehouse_task,
        packing_task,
        next_ship_task,
        to_order_task,
        stock_task,
        cleanup_task,
        sheet_tracking_task,
        sheet_sync_task,
        prom_sync_task,
        day_sep_task,
    ):
        if not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass

    for module in modules:
        await module.stop()

    await stop_telegram_app(telegram_app)
    if not web_task.done():
        await web_task
    logger.info("Бот остановлен")


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        logger.info("Бот остановлен")
    except ValueError as exc:
        logger.error("Ошибка конфигурации: %s", exc)
        sys.exit(1)
