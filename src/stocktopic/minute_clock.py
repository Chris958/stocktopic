"""Minute cadence for observation workers only. Never changes the rt_k or close clock."""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta

from .market_clock import MarketClock

logger = logging.getLogger(__name__)
MAX_AGE = 120


def minute_slot(now):
    local = MarketClock.normalize(now)
    slot = local.strftime("%H:%M")
    if "09:30" <= slot < "11:30" or "13:00" <= slot < "15:00":
        return slot
    return None


def previous_slot(day, slot):
    prior = datetime.fromisoformat(day + "T" + slot) - timedelta(minutes=1)
    return minute_slot(prior)


def delay(started, finished):
    # Account for collection time. If a scan ran long, start the current minute
    # immediately, never enqueue missed ticks. Keep a bounded wait after clock changes.
    boundary = started.replace(second=0, microsecond=0) + timedelta(minutes=1)
    return max(0.05, min(60, (boundary - finished).total_seconds()))


async def run_minutes(service, work, label):
    stop = service._stop_event
    while not stop.is_set():
        start = service.clock.china_now()
        try:
            await asyncio.to_thread(work)
        except Exception as exc:
            logger.warning("%s collection paused (%s)", label, type(exc).__name__)
        try:
            await asyncio.wait_for(stop.wait(), delay(start, service.clock.china_now()))
        except TimeoutError:
            pass
