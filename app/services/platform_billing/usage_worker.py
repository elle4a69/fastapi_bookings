"""Dedicated scheduler for SMS usage reconciliation and opted-in billing dispatch."""

import asyncio
import logging

from app.core.config import settings
from app.db.database import SessionLocal
from app.services.sms.verified_phone_delivery import recover_stale_verification_reservations
from .metering_service import usage_metering_service

logger = logging.getLogger(__name__)
_INTERVAL_SECONDS = 15


def run_sms_usage_tick() -> None:
    with SessionLocal() as db:
        recover_stale_verification_reservations(db)
        if settings.SMS_USAGE_DISPATCH_ENABLED:
            usage_metering_service.dispatch_pending_usage(db)


async def run_sms_usage_worker(stop_event: asyncio.Event) -> None:
    logger.info("sms_usage_worker_started dispatch_enabled=%s", settings.SMS_USAGE_DISPATCH_ENABLED)
    while not stop_event.is_set():
        try:
            await asyncio.to_thread(run_sms_usage_tick)
        except Exception as error:
            logger.error("sms_usage_worker_tick_failed error_type=%s", type(error).__name__)
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=_INTERVAL_SECONDS)
        except asyncio.TimeoutError:
            continue
