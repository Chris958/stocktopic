from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import threading
import time as elapsed_time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import replace
from datetime import datetime, time, timedelta
from typing import Any
from urllib.parse import urlsplit

from . import __version__
from .ai import OpenAIThemeExplainer
from .anomaly import AnomalyDetector
from .backtest import PaperTradeTracker
from .board_pipeline import convert, five_minute_history, usable
from .board_quotes import read as read_board
from .board_status import consecutive_boards
from .config import Settings
from .data_readiness import DiscoveryDataReadiness
from .db import Database
from .discovery_ai_policy import (
    DISCOVERY_AI_OPTIONS,
    MAX_BRIDGE_MEMBERS,
    MAX_NEGATIVE_REVIEWS_PER_INPUT,
    NEGATIVE_REVIEW_MINUTES,
)
from .display_snapshots import DisplaySnapshots
from .domain import StockContext
from .feishu import FeishuNotifier, redact_feishu_webhook
from .fund_flow import EastmoneyFlowClient
from .leader_pool import LeaderPool
from .market_clock import MarketClock
from .market_cycles import MarketCycleTracker
from .market_feedback import day_limits, day_prices, latest_boards, price_board
from .minute_clock import MAX_AGE, minute_slot
from .providers import TushareClient
from .scoring import ThemeScorer
from .theme_directions import DirectionDeferred, ThemeDirectionPool
from .theme_policy import policy_structured_event_clusters as structured_event_clusters
from .themes import ThemeDiscovery
from .tracking_policy import (
    ARCHIVED_TRACKING_DAYS,
    MINIMUM_FORMAL_LIMIT_UPS,
    OPPORTUNITY_ALERT_CATEGORIES,
)
from .verification_cache import VerificationCache

logger = logging.getLogger(__name__)


class StockTopicService:
    def __init__(self, settings: Settings):
        self.settings = settings
        self.database = Database(settings.db_path, settings.archive_dir)
        self.provider = TushareClient(
            settings.tushare_token,
            mcp_url=settings.tushare_mcp_url,
        )
        self.flow_provider = EastmoneyFlowClient()
        self.detector = AnomalyDetector()
        self.discovery = ThemeDiscovery(
            self.database,
            settings.minimum_limit_touches,
        )
        self.scorer = ThemeScorer(self.database)
        self.test_pool = PaperTradeTracker(self.database)
        self.explainer = OpenAIThemeExplainer(
            settings.openai_api_key,
            settings.openai_model,
            settings.openai_base_url,
            timeout=settings.openai_timeout_seconds,
            usage_callback=self.database.record_ai_usage,
        )
        self.notifier = FeishuNotifier(
            settings.feishu_bot_webhook, secret=settings.feishu_bot_secret,
        )
        self.clock = MarketClock()
        self.display = DisplaySnapshots(self.database, self.clock)
        self.data_readiness = DiscoveryDataReadiness(self)
        self.market_cycles = MarketCycleTracker(self.database)
        self.direction_pool = ThemeDirectionPool(self.database)
        self.leaders = LeaderPool(self.database)
        self._collector_lock = threading.Lock()
        self._discovery_lock = threading.Lock()
        self._ai_lock = threading.Lock()
        self._fund_flow_lock = threading.Lock()
        self._ai_inflight: set[int] = set()
        self._discovery_inflight: set[str] = set()
        self._fund_flow_inflight: set[str] = set()
        self._source_inflight: set[str] = set()
        self._startup_backfill_pending = True
        self._stop_event = asyncio.Event()

    def _ai_model_for_task(self, task_type: str) -> str:
        resolver = getattr(self.explainer, "model_for_task", None)
        if callable(resolver):
            return str(resolver(task_type))
        return self.settings.openai_model

    def initialize(self) -> None:
        self.initialize_storage()
        self.initialize_reference_data()

    def initialize_storage(self) -> None:
        self.settings.ensure_directories()
        self.database.initialize()
        self.direction_pool.normalize_existing(self.clock.china_now())
        self.database.prune_direction_members(
            self.clock.china_now().strftime("%Y%m%d"), self.clock.china_now(),
        )
        recovered_ai = self.database.recover_interrupted_ai_analyses()
        if recovered_ai:
            self.database.set_metadata(
                "last_ai_recovery",
                f"{self.clock.china_now().isoformat(timespec='seconds')}|recovered={recovered_ai}",
            )
            logger.warning("Recovered %s interrupted AI admission analyses", recovered_ai)
        if not self.database.get_metadata("admission_v2_legacy_reclassified"):
            result = self.database.reclassify_legacy_pending(self.settings.minimum_limit_touches)
            self.database.set_metadata(
                "admission_v2_legacy_reclassified",
                f"awaiting_ai={result['awaiting_ai']},failed={result['failed']}",
            )

    def initialize_reference_data(self) -> None:
        self.bootstrap_reference_data()
        now = self.clock.china_now()
        repaired = self.database.repair_recent_cohort_feedback(now.strftime("%Y%m%d"))
        logger.info("Recent next-day feedback repaired: %s observations", repaired)
        self.refresh_test_pool_prices(now)

    def bootstrap_reference_data(self) -> None:
        now = self.clock.china_now()
        compact = now.strftime("%Y%m%d")
        calendar_status = self.database.calendar_status(compact)
        if calendar_status is None:
            try:
                self.sync_calendar(now)
            except Exception:
                logger.exception("Initial calendar sync failed; collector remains fail-closed")
        universe_last = self.database.get_metadata("universe_synced_at")
        if not universe_last or datetime.fromisoformat(universe_last).date() < now.date():
            try:
                self.sync_universe()
            except Exception:
                logger.exception("Initial universe sync failed")
        previous_date = self.database.previous_trade_date(compact)
        if (
            previous_date
            and self.database.get_metadata("kpl_concepts_synced_date") != previous_date
        ):
            self.sync_kpl_concepts(previous_date)
        if self.database.calendar_status(compact):
            self.data_readiness.ensure_limits(compact, now)
        recent_dates = self.database.open_trade_dates(compact, 6)
        current_metrics_ready = bool(
            self.database.calendar_status(compact) and now.time() >= time(17, 0)
        )
        reference_date = (
            compact
            if current_metrics_ready
            else previous_date or (recent_dates[0] if recent_dates else None)
        )
        if (
            reference_date
            and self.database.get_metadata("daily_metrics_synced_date") != reference_date
        ):
            self.sync_daily_metrics(reference_date)
        if (
            recent_dates
            and self.database.get_metadata("kpl_history_bootstrapped") != recent_dates[0]
        ):
            for trade_date in reversed(recent_dates[:5]):
                if not self.database.has_kpl_events_for_date(trade_date):
                    self.data_readiness.kpl_for_date(trade_date, now)
            self.database.set_metadata("kpl_history_bootstrapped", recent_dates[0])

    def sync_calendar(self, now: datetime | None = None) -> int:
        now = now or self.clock.china_now()
        run_id = self.database.begin_run("sync_calendar")
        try:
            rows = self.provider.trade_calendar(f"{now.year}0101", f"{now.year}1231")
            if len(rows) < 200:
                raise RuntimeError(f"Trading calendar coverage abnormal: {len(rows)} rows")
            self.database.replace_calendar(rows)
            self.database.finish_run(run_id, "success", len(rows))
            return len(rows)
        except Exception as error:
            self.database.finish_run(run_id, "failed", detail=str(error))
            self._data_pull_failure("sync_calendar", error)
            raise

    def sync_universe(self) -> int:
        run_id = self.database.begin_run("sync_universe")
        try:
            rows = self.provider.stock_basic()
            count = self.database.upsert_stocks(rows)
            if count < 2000:
                raise RuntimeError(f"Main-board universe coverage abnormal: {count}")
            self.database.set_metadata(
                "universe_synced_at", datetime.now().astimezone().isoformat()
            )
            self.database.finish_run(run_id, "success", count)
            return count
        except Exception as error:
            self.database.finish_run(run_id, "failed", detail=str(error))
            self._data_pull_failure("sync_universe", error)
            raise

    def sync_daily_limits(self, now: datetime | None = None) -> int:
        now = now or self.clock.china_now()
        compact = now.strftime("%Y%m%d")
        run_id = self.database.begin_run("sync_daily_limits")
        try:
            rows = self.provider.stock_limits(compact)
            rows = [row for row in rows
                    if str(row.get("trade_date") or "").replace("-", "") == compact
                    and self.data_readiness._valid_upper(row.get("up_limit"))
                    and self.data_readiness._valid_upper(row.get("down_limit"))]
            if not rows:
                raise RuntimeError(f"Official daily limits unavailable for {compact}")
            count = self.database.upsert_daily_limits(now.date().isoformat(), rows)
            self.database.finish_run(run_id, "success", count)
            return count
        except Exception as error:
            # Limit data improves accuracy but quote collection can still run without it.
            self.database.finish_run(run_id, "degraded", detail=str(error))
            logger.warning("Daily limit sync degraded: %s", error)
            self._data_pull_failure("sync_daily_limits", error)
            return 0

    def sync_daily_metrics(self, trade_date: str) -> int:
        run_id = self.database.begin_run("sync_daily_metrics")
        try:
            rows = self.provider.daily_basic(trade_date)
            count = self.database.upsert_daily_metrics(rows)
            if count < 2000:
                raise RuntimeError(f"Daily metric coverage abnormal: {count}")
            self.database.set_metadata("daily_metrics_synced_date", trade_date)
            self.database.finish_run(run_id, "success", count)
            return count
        except Exception as error:
            self.database.finish_run(run_id, "degraded", detail=str(error))
            logger.warning("Daily metric sync degraded: %s", error)
            self._data_pull_failure("sync_daily_metrics", error)
            return 0

    def sync_daily_prices(self, trade_date: str) -> int:
        run_id = self.database.begin_run("sync_daily_prices")
        try:
            rows = self.provider.daily_prices(trade_date)
            count = self.database.upsert_daily_bars(rows)
            if count < 2000:
                raise RuntimeError(f"Daily price coverage abnormal: {count}")
            self.database.set_metadata(f"daily_prices_synced:{trade_date}", "true")
            self.database.settle_cohort_next_day_returns(trade_date)
            self.database.finish_run(run_id, "success", count)
            return count
        except Exception as error:
            self.database.finish_run(run_id, "degraded", detail=str(error))
            logger.warning("Daily price sync degraded for %s: %s", trade_date, error)
            self._data_pull_failure("sync_daily_prices", error)
            return 0

    def sync_chinext_growth_signals(self, trade_date: str) -> int:
        # Compatibility entry point: main-board-only operation never backfills ChiNext.
        return 0

    def refresh_test_pool_prices(self, now: datetime | None = None) -> dict[str, Any]:
        now = self.clock.normalize(now or self.clock.china_now())
        compact = now.strftime("%Y%m%d")
        calendar_open = self.database.calendar_status(compact)
        if calendar_open and now.time() < time(17, 0):
            ready_through = self.database.previous_trade_date(compact)
        else:
            dates = self.database.open_trade_dates(compact, 1)
            ready_through = dates[0] if dates else None
        passes: list[dict[str, int]] = []
        synced: list[str] = []
        attempted: set[str] = set()
        for _ in range(15):
            settled = self.test_pool.settle()
            passes.append(settled)
            newly_synced = []
            if ready_through:
                for trade_date in self.database.pending_test_pool_price_dates(ready_through):
                    if trade_date in attempted:
                        continue
                    if self.database.get_metadata(f"daily_prices_synced:{trade_date}") == "true":
                        continue
                    attempted.add(trade_date)
                    if self.sync_daily_prices(trade_date) >= 2000:
                        synced.append(trade_date)
                        newly_synced.append(trade_date)
            if not newly_synced and not any(settled.values()):
                break
        return {
            "ready_through": ready_through,
            "synced_dates": synced,
            "passes": passes,
        }

    def add_test_pool_stock(
        self, theme_id: int, code: str, now: datetime | None = None
    ) -> tuple[dict[str, Any], bool]:
        current = self.clock.normalize(now or self.clock.china_now())
        return self.test_pool.add(theme_id, code, current)

    def refresh_fund_flows(self, slot: str, now: datetime | None = None) -> dict[str, Any]:
        from .fund_flow import SOURCES, aggregate, normalize, report

        started = elapsed_time.monotonic()
        current = self.clock.normalize(now or self.clock.china_now())
        trade_date = current.strftime("%Y%m%d")
        due = self._due_fund_flow_slots(current, self.database.calendar_status(trade_date))
        if slot == "intraday":
            slot = next((s for s in due if s != "close"), "intraday")
        if slot not in due:
            return {"status": "idle", "reason": "outside_fund_flow_window", "slot": slot}
        with self._fund_flow_lock:
            run_id = self.database.begin_run(f"fund_flow_{slot}")
            try:
                themes = [t for t in self.database.list_themes(
                    status="confirmed", focus_only=True, include_research=False,
                ) if t.get("status") == "confirmed"]
                stamp = current.isoformat(timespec="microseconds")
                reports, failures = {}, {}
                probe_error = None
                members_by_theme = {
                    t["id"]: [m for m in t.get("members", []) if m.get("active", 1)] for t in themes
                }
                # Freeze membership at the first close report for this date.
                if slot == "close":
                    for theme in themes:
                        prior = self.database.flow_history("theme", str(theme["id"]), trade_date)
                        original = next(
                            (r for r in reversed(prior) if r.get("slot") == "close"), None
                        )
                        if original is not None:
                            members_by_theme[theme["id"]] = original["members"]
                codes = sorted(
                    {m["code"] for members in members_by_theme.values() for m in members}
                )
                for code in codes:
                    previous = self.database.flow_history("stock", code, trade_date)
                    cached = next((r for r in previous if r.get("slot") == slot), None)
                    sources = dict((cached or {}).get("sources", {}))
                    if slot == "close":
                        for source, api_name in zip(
                            SOURCES, ("moneyflow", "moneyflow_dc", "moneyflow_ths"), strict=True
                        ):
                            if sources.get(source, {}).get("status") == "available":
                                continue
                            try:
                                rows = self.provider.call(
                                    api_name, {"ts_code": code, "trade_date": trade_date}
                                )
                                exact = [
                                    r
                                    for r in rows
                                    if r.get("ts_code") == code
                                    and str(r.get("trade_date")) == trade_date
                                ]
                                if len(exact) != 1:
                                    raise ValueError("当日资金数据未发布或返回重复记录")
                                sources[source] = normalize(source, exact[0], code, trade_date)
                            except Exception as error:
                                sources[source] = {
                                    "source": source,
                                    "status": "unavailable",
                                    "error": _safe_error(error),
                                    "main_net": None,
                                }
                                failures[f"{code}:{source}"] = _safe_error(error)
                        result = report(sources, trade_date, stamp)
                    else:
                        try:
                            if probe_error:
                                raise ValueError(probe_error)
                            snapshot = self.flow_provider.snapshot(code, current)
                            self.database.set_metadata(
                                "eastmoney_intraday_probe", "available:" + stamp
                            )
                        except Exception as error:
                            if not reports:
                                probe_error = _safe_error(error)
                            failures[code] = _safe_error(error)
                            self.database.set_metadata(
                                "eastmoney_intraday_probe", "unavailable:" + _safe_error(error)
                            )
                            snapshot = {
                                "status": "unavailable",
                                "main_net": None,
                                "error": _safe_error(error),
                            }
                        result = report({"eastmoney": snapshot}, trade_date, stamp)
                        result.update(
                            main_net=snapshot.get("main_net"),
                            large_net=snapshot.get("large_net"),
                            extra_large_net=snapshot.get("extra_large_net"),
                        )
                    stamp = (
                        current + timedelta(seconds=elapsed_time.monotonic() - started)
                    ).isoformat(timespec="microseconds")
                    result.update(code=code, slot=slot, captured_at=stamp)
                    reports[code] = result
                    self.database.save_flow("stock", code, trade_date, slot, stamp, result)
                for theme in themes:
                    members = members_by_theme[theme["id"]]
                    stamp = (
                        current + timedelta(seconds=elapsed_time.monotonic() - started)
                    ).isoformat(timespec="microseconds")
                    result = aggregate(members, reports, trade_date, stamp)
                    if slot != "close":
                        result.update(
                            {
                                k: result["sources"]["eastmoney"].get(k)
                                for k in ("main_net", "large_net", "extra_large_net")
                            }
                        )
                    result.update(theme_id=theme["id"], slot=slot, members=members)
                    self.database.save_flow(
                        "theme", str(theme["id"]), trade_date, slot, stamp, result
                    )
                status = "degraded" if failures else "success"
                self.database.finish_run(
                    run_id, status, len(codes), json.dumps(failures, ensure_ascii=False)
                )
                return {
                    "status": status,
                    "stock_count": len(codes),
                    "theme_count": len(themes),
                    "failures": failures,
                    "slot": slot,
                    "trade_date": trade_date,
                }
            except Exception as error:
                self.database.finish_run(run_id, "failed", detail=_safe_error(error))
                raise

    def _fund_flow_targets(self) -> list[dict[str, Any]]:
        return [
            dict(owner_type="theme", owner_id=t["id"], **m)
            for t in self.database.list_themes(status="confirmed", focus_only=True,
                                               include_research=False)
            if t.get("status") == "confirmed"
            for m in t.get("members", [])
            if m.get("active", 1)
        ]

    def fund_flow_display_context(self, now: datetime | None = None) -> tuple[str, str]:
        current = self.clock.normalize(now or self.clock.china_now())
        compact = current.strftime("%Y%m%d")
        dates = self.database.open_trade_dates(compact, 1)
        return (dates[0] if dates else compact, "close")

    @staticmethod
    def _due_fund_flow_slots(now: datetime, is_open_day: bool | None) -> list[str]:
        current = MarketClock.normalize(now)
        if is_open_day is not True:
            return []
        if current.time() >= time(17, 10):
            return ["close"]
        if MarketClock.session_name(current) in {"morning", "afternoon"}:
            return [current.replace(minute=current.minute // 15 * 15).strftime("%H:%M")]
        return []

    def _run_scheduled_fund_flow(self, slot: str, now: datetime, schedule_key: str) -> None:
        try:
            result = self.refresh_fund_flows(slot, now)
            # Missing end-of-day sources are retried in the next 15-minute retry window.
            if result["status"] == "success":
                self.database.set_metadata(schedule_key, json.dumps(result, ensure_ascii=False))
        except Exception:
            logger.exception("Scheduled fund-flow update failed: %s", slot)
        finally:
            self._fund_flow_inflight.discard(schedule_key)

    def sync_kpl_events(self, trade_date: str) -> int:
        run_id = self.database.begin_run("sync_kpl_events")
        try:
            rows = []
            for tag in ("涨停", "炸板", "跌停"):
                rows.extend(self.provider.kpl_list(trade_date, tag))
            count = self.database.upsert_kpl_events(rows)
            universe = self.database.active_stock_map()
            boards = Counter(str(row.get("tag") or "") for row in rows
                             if row.get("ts_code") in universe)
            coverage = {
                "trade_date": trade_date, "row_count": count, "boards": dict(boards),
                "state": "available" if boards["涨停"] or boards["炸板"] else "empty_strong_feed",
                "checked_at": self.clock.china_now().isoformat(timespec="seconds"),
            }
            detail = json.dumps(coverage, ensure_ascii=False)
            self.database.set_metadata(f"kpl_event_coverage:{trade_date}", detail)
            self.database.finish_run(
                run_id, "success" if coverage["state"] == "available" else "degraded",
                count, detail,
            )
            return count
        except Exception as error:
            safe = _safe_error(error)
            self.database.finish_run(run_id, "degraded", detail=safe)
            self.database.set_metadata(f"kpl_event_coverage:{trade_date}", json.dumps({
                "trade_date": trade_date, "state": "unavailable", "error": safe,
                "checked_at": self.clock.china_now().isoformat(timespec="seconds"),
            }, ensure_ascii=False))
            logger.warning("KPL event sync degraded: %s", safe)
            self._data_pull_failure("sync_kpl_events", error)
            return -1

    def sync_kpl_concepts(self, trade_date: str) -> int:
        run_id = self.database.begin_run("sync_kpl_concepts")
        try:
            rows = self.provider.kpl_concept_members(trade_date)
            count = self.database.upsert_kpl_concept_members(rows)
            if rows and count == 0:
                raise RuntimeError(
                    "KPL concept rows returned but none mapped to active stocks; "
                    "check kpl_concept_cons field mapping and universe"
                )
            self.database.set_metadata("kpl_concepts_synced_date", trade_date)
            self.database.set_metadata(
                "kpl_concepts_may_be_truncated", "true" if len(rows) >= 3000 else "false"
            )
            self.database.set_metadata(f"kpl_concept_coverage:{trade_date}", json.dumps({
                "trade_date": trade_date, "state": "available" if count else "empty",
                "row_count": count, "checked_at": self.clock.china_now().isoformat(),
            }))
            self.database.finish_run(run_id, "success", count)
            return count
        except Exception as error:
            self.database.set_metadata(f"kpl_concept_coverage:{trade_date}", json.dumps({
                "trade_date": trade_date, "state": "unavailable", "error": _safe_error(error),
                "checked_at": self.clock.china_now().isoformat(),
            }))
            self.database.finish_run(run_id, "degraded", detail=str(error))
            logger.warning("KPL concept sync degraded: %s", error)
            self._data_pull_failure("sync_kpl_concepts", error)
            return 0

    def discover_trade_date(
        self, trade_date: str, now: datetime | None = None
    ) -> list[int]:
        """Discover threshold candidates using a cached event-level semantic clustering pass."""
        observed_at = self.clock.normalize(now or self.clock.china_now())
        with self._discovery_lock:
            events = self.database.limit_touch_events(trade_date)
            known_directions = self.direction_pool.observe(trade_date, observed_at, events)
            local = structured_event_clusters(events, include_broad_parents=True)
            limit_readiness = json.loads(self.database.get_metadata(
                f"daily_limit_readiness:{trade_date}") or "null")
            signal_coverage = json.loads(self.database.get_metadata(
                f"market_signal_coverage:{trade_date}") or "null")
            kpl_coverage = json.loads(self.database.get_metadata(
                f"kpl_event_coverage:{trade_date}") or "null")
            complete = (signal_coverage or {}).get("mainboard_available")
            if complete is None and (kpl_coverage or {}).get("state") == "available":
                complete = True
            self.market_cycles.observe(
                trade_date, observed_at, events, [*local, *known_directions],
                coverage_complete=complete,
            )
            coverage = {
                "source_counts": dict(Counter(e.get("signal_source", "unknown") for e in events)),
                "mainboard_count": sum(e.get("market") == "主板" for e in events),
                "chinext_count": sum(e.get("market") == "创业板" for e in events),
                "kpl_sync": kpl_coverage,
                "daily_limits": limit_readiness,
                "market_signals": signal_coverage,
            }
            if len(events) < self.settings.minimum_limit_touches:
                self.database.set_metadata(
                    f"discovery_trace_latest:{trade_date}", "below_discovery_floor",
                )
                self.database.set_metadata(
                    f"discovery_trace:{trade_date}:below_discovery_floor",
                    json.dumps({"trade_date": trade_date, "strong_stock_count": len(events),
                                "local_clusters": [], "bridge_candidate_count": 0,
                                "input_coverage": coverage,
                                "final_reject_reason": "below_discovery_floor"}),
                )
                return []
            self.explainer.verification_cache = VerificationCache(self.database, observed_at)
            signature_events = _semantic_signature_events(
                events, self.settings.minimum_limit_touches
            )
            input_signature = _semantic_event_signature(signature_events)
            if known_directions:
                input_signature = hashlib.sha256(json.dumps({
                    "events": input_signature, "direction_policy": 1,
                    "nodes": [{k: c.get(k) for k in (
                        "tag", "member_codes", "known_direction_id", "archive_epoch",
                    )} for c in known_directions],
                }, sort_keys=True).encode()).hexdigest()
            cached = self.database.semantic_cluster_run(trade_date, input_signature)
            trace_key = f"discovery_trace:{trade_date}:{input_signature}"
            self.database.set_metadata(f"discovery_trace_latest:{trade_date}", input_signature)
            from .event_bridge import EventBridgeDetector
            detector = EventBridgeDetector()
            bridges = detector.detect(trade_date, events, local)
            local_early_now = [c for c in local if not c.get("parent_only")
                               and 2 <= len(c["member_codes"]) <= 3]
            if local_early_now:
                states = self.database.discovery_states_for_date(trade_date)
                local_early_now = [c for c in local_early_now if (
                    not (state := states.get(self.discovery.fingerprint_for_date(
                        trade_date, c["tag"])))
                    or (state["status"] == "pending"
                        and state["admission_status"] == "early_observation")
                )]
                # Observations reach storage/UI/notifications before any slower AI work.
                self._save_discovery(trade_date, observed_at, local_early_now)
            has_verification_input = bool(bridges or known_directions) or any(
                len(c["member_codes"]) >= 4 and c["tag"] not in {"文化传媒", "传媒"}
                for c in local
            )
            review_key = f"discovery_negative_reviews:{trade_date}:{input_signature}"
            reviews = int(self.database.get_metadata(review_key) or 0)
            previous_trace = json.loads(self.database.get_metadata(trace_key) or "{}")
            review_scope = {
                "anchors": sorted({v["anchor_tag"] for v in previous_trace.get(
                    "single_node_verifications", []) if v.get("reject_reason")}),
                "bridges": [b["nodes"] for b in previous_trace.get("bridges", [])
                            if b.get("ai_bridge_decision") == "reject"
                            or (b.get("final_reject_reason")
                                and b.get("final") != "superseded_same_anchor")],
            }
            previous_formal = [c for c in (cached or {}).get("clusters") or []
                               if len(set(c.get("member_codes") or [])) >= 4]
            unresolved = bool(review_scope["anchors"] or review_scope["bridges"])
            recheck = bool(
                self.explainer.enabled and cached and cached.get("status") == "success"
                and (not previous_formal or unresolved)
                and has_verification_input
                and trade_date == observed_at.strftime("%Y%m%d")
                and self.clock.session_name(observed_at) in {"morning", "afternoon"}
                and reviews < MAX_NEGATIVE_REVIEWS_PER_INPUT
                and not _within_retry_cooldown(cached.get("created_at"), observed_at,
                                              minutes=NEGATIVE_REVIEW_MINUTES)
            )
            if not self.database.get_metadata(trace_key):
                self.database.set_metadata(trace_key, json.dumps({
                    "trade_date": trade_date, "strong_stock_count": len(events),
                    "input_coverage": coverage,
                    "local_clusters": [{"tag": c["tag"], "touch_count": c["touch_count"]}
                                       for c in local],
                    "bridge_candidate_count": len(bridges), "bridge_screening": detector.trace,
                    "bridges": [], "final_reject_reason": (
                        "ai_disabled" if not self.explainer.enabled else "verification_pending"),
                }, ensure_ascii=False))
            semantic_clusters: list[dict[str, Any]] | None = None
            if cached and cached.get("status") == "success" and not recheck:
                semantic_clusters = list(cached.get("clusters") or [])
            recent_failed_run = bool(
                cached
                and cached.get("status") == "failed"
                and _within_retry_cooldown(cached.get("created_at"), observed_at, minutes=30)
            )
            if semantic_clusters is None and self.explainer.enabled and not recent_failed_run:
                review_run = None
                if recheck:
                    reviews += 1
                    self.database.set_metadata(review_key, str(reviews))
                    self.database.set_metadata(
                        f"discovery_review_history:{trade_date}:{input_signature}:{reviews}",
                        self.database.get_metadata(trace_key) or "{}",
                    )
                    review_run = self.database.begin_run("discovery_ai_recheck")
                try:
                    semantic_clusters = self.explainer.cluster_limit_events(
                        trade_date,
                        events,
                        self.settings.minimum_limit_touches,
                        **({"review_scope": review_scope} if recheck and unresolved else {}),
                        **({"known_direction_clusters": known_directions}
                           if known_directions else {}),
                    )
                    if recheck and previous_formal:
                        new_tags = {c["tag"] for c in semantic_clusters}
                        semantic_clusters.extend(
                            c for c in previous_formal if c["tag"] not in new_tags)
                    trace = getattr(self.explainer, "last_discovery_trace", None)
                    if trace:
                        trace["input_coverage"] = coverage
                        if recheck:
                            trace["retained_verified_clusters"] = [
                                {"tag": c["tag"], "member_codes": c["member_codes"],
                                 "retained_from_cache": True} for c in previous_formal
                            ]
                            trace["negative_cache_recheck"] = {
                                "reason": "new_catalyst_check_after_negative_cache",
                                "count": reviews, "previous_run_at": cached.get("created_at"),
                                "observed_at": observed_at.isoformat(timespec="seconds"),
                            }
                        self.database.set_metadata(
                            f"discovery_trace:{trade_date}:{input_signature}",
                            json.dumps(trace, ensure_ascii=False),
                        )
                        self.database.set_metadata(
                            f"discovery_trace_latest:{trade_date}", input_signature,
                        )
                    self.database.save_semantic_cluster_run(
                        trade_date,
                        input_signature,
                        self._ai_model_for_task("semantic_event_clustering"),
                        "failed" if trace and trace.get("verification_failed") else "success",
                        semantic_clusters,
                    )
                    if review_run is not None:
                        self.database.finish_run(
                            review_run,
                            "failed" if trace and trace.get("verification_failed") else "success",
                            len(semantic_clusters), json.dumps({
                                "trade_date": trade_date, "input_signature": input_signature,
                                "recheck_count": reviews,
                            }),
                        )
                except Exception as error:
                    safe = _safe_error(error)
                    self.database.save_semantic_cluster_run(
                        trade_date,
                        input_signature,
                        self._ai_model_for_task("semantic_event_clustering"),
                        "failed",
                        [],
                        safe,
                    )
                    self._data_pull_failure("semantic_event_clustering", error, observed_at)
                    if review_run is not None:
                        self.database.finish_run(review_run, "failed", detail=safe)
                    logger.warning("Semantic event clustering failed: %s", safe)

            if semantic_clusters is None and self.explainer.enabled:
                semantic_clusters = list(cached.get("clusters") or []) if recent_failed_run else []
            if semantic_clusters is None:
                # Resilient fallback when AI is disabled or unavailable. It is marked
                # explicitly so the audit page never presents exact-tag grouping as semantic.
                return self._save_discovery(trade_date, observed_at)

            local_early = [cluster for cluster in structured_event_clusters(
                events, minimum_members=self.settings.minimum_limit_touches,
            ) if 2 <= len(cluster["member_codes"]) <= 3]
            semantic_tags = {cluster["tag"] for cluster in semantic_clusters}
            semantic_clusters = [*semantic_clusters, *(cluster for cluster in local_early
                                                      if cluster["tag"] not in semantic_tags)]
            event_by_code = {str(event["code"]): event for event in events}
            enriched = []
            for cluster in semantic_clusters:
                members = [
                    event_by_code[code]
                    for code in cluster.get("member_codes", [])
                    if code in event_by_code
                ]
                if len(members) < self.settings.minimum_limit_touches:
                    continue
                enriched.append(
                    {
                        **cluster,
                        "members": members,
                        "touch_count": len(members),
                        "sealed_count": sum(
                            member.get("board_tag") == "涨停" for member in members
                        ),
                        "growth_count": sum(
                            member.get("board_tag") == "创业板涨幅超10%"
                            for member in members
                        ),
                        "failed_count": sum(
                            member.get("board_tag") == "炸板" for member in members
                        ),
                    }
                )
            return self._save_discovery(
                trade_date,
                observed_at,
                semantic_clusters=enriched,
            )

    def _save_discovery(
        self, trade_date: str, observed_at: datetime,
        semantic_clusters: list[dict[str, Any]] | None = None,
    ) -> list[int]:
        # Local early_observation is page-only, even during a live trading session.
        if semantic_clusters is not None:
            semantic_clusters = self.direction_pool.prepare_clusters(
                trade_date, observed_at, semantic_clusters,
            )
        return self.discovery.discover_for_date(
            trade_date, observed_at, semantic_clusters=semantic_clusters,
        )

    def backfill_recent_trade_days(
        self,
        now: datetime | None = None,
        *,
        refresh_sources: bool = True,
        source: str = "startup",
    ) -> dict[str, Any]:
        """Replay discovery for the latest two open days without touching realtime rt_k."""
        observed_at = self.clock.normalize(now or self.clock.china_now())
        compact = observed_at.strftime("%Y%m%d")
        trade_dates = self.database.open_trade_dates(compact, 2)
        run_id = self.database.begin_run("discovery_backfill")
        candidate_ids: list[int] = []
        failures: list[str] = []
        for trade_date in reversed(trade_dates):
            try:
                if refresh_sources:
                    if self.data_readiness.kpl_for_date(trade_date, observed_at) < 0:
                        raise RuntimeError(f"KPL events unavailable for {trade_date}")
                    self.sync_kpl_concepts(trade_date)
                    completed_day = trade_date < compact or observed_at.time() >= time(16, 0)
                    if completed_day:
                        self.data_readiness.ensure_limits(trade_date, observed_at)
                        price_key = f"daily_prices_synced:{trade_date}"
                        if self.database.get_metadata(price_key) != "true":
                            self.sync_daily_prices(trade_date)
                        self.database.backfill_mainboard_limit_events(trade_date, observed_at)
                candidate_ids.extend(self.discover_trade_date(trade_date, observed_at))
            except Exception as error:
                failures.append(f"{trade_date}:{_safe_error(error)}")
                self._data_pull_failure("discovery_backfill", error, observed_at)
        candidate_ids = list(dict.fromkeys(candidate_ids))
        if candidate_ids and self.explainer.enabled:
            self._assess_and_admit_candidates(candidate_ids)
        status = "success" if not failures else "degraded"
        detail = (
            f"source={source},dates={','.join(trade_dates)},candidates={len(candidate_ids)}"
            + (f",failures={' | '.join(failures)}" if failures else "")
        )
        self.database.finish_run(run_id, status, len(candidate_ids), detail)
        self.database.set_metadata(
            "last_discovery_backfill",
            f"{observed_at.isoformat(timespec='seconds')}|{detail}",
        )
        return {
            "status": status,
            "trade_dates": trade_dates,
            "candidate_ids": candidate_ids,
            "failures": failures,
        }

    def _discover_and_assess_date(self, trade_date: str, now: datetime) -> None:
        try:
            candidate_ids = self.discover_trade_date(trade_date, now)
            if candidate_ids and self.explainer.enabled:
                self._assess_and_admit_candidates(candidate_ids)
        finally:
            self._discovery_inflight.discard(trade_date)

    def _startup_backfill(self, now: datetime) -> None:
        try:
            self.backfill_recent_trade_days(now, refresh_sources=True, source="startup")
        finally:
            self._discovery_inflight.discard("startup_backfill")

    def _board_status(self, now, stats, status, reason=""):
        value = {
            "at": now.isoformat(timespec="seconds"), "status": status, "reason": reason,
            "slot": stats.get("slot"), "source": stats.get("source"),
            "date_verified": stats.get("date_verified", False),
            "reason_audit": stats.get("reason_audit"),
            "fallback_reason": stats.get("fallback_reason"), "finished": stats.get("finished"),
        }
        self.database.set_metadata("board_pipeline", json.dumps(value))
        return value

    def consume_board(self, now):
        """Called by the scheduler; never contact an upstream from a dashboard GET."""
        if not self.settings.board_quotes_enabled or not minute_slot(now):
            return {"status": "idle"}
        db = self.database
        if not db.calendar_status(now.strftime("%Y%m%d")):
            return {"status": "idle"}
        try:
            # Repair missing reference prices even when no previous scan was usable.
            report = read_board(db, self.settings, now)
            job = report.get("job") or {}
            if job.get("state") == "collecting":
                return {"status": "collecting"}
            if job.get("accepted", 0) and job["bounded"] < job["accepted"] * 0.98:
                self.data_readiness.ensure_limits(now.strftime("%Y%m%d"), now)
            reason = usable(job, now)
            if reason:
                return self._board_status(now, job, "paused", reason)
            key = f"{now.date().isoformat()}-{job['slot']}"
            if db.get_metadata("last_quote_slot") == key:
                return {"status": "duplicate_skipped"}
            batch = read_board(db, self.settings, now, include_rows=True)
            if batch.get("snapshot") != job or batch.get("job") != job:
                return {"status": "collecting"}
            captured = self.clock.normalize(datetime.fromisoformat(job["finished"]))
            limits = db.daily_limit_map(now.date().isoformat())
            quotes = convert(batch["rows"], captured, limits)
            if len(quotes) < max(2000, 0.95 * job["expected"]):
                return self._board_status(now, job, "paused", "quote_coverage")
            self._board_status(now, job, "processing")
            details = {c: r["limit_detail"] for c, r in batch["rows"].items()
                       if r.get("limit_detail") and r.get("limit") == 1}
            result = self.collect_once(captured, board_quotes=quotes, details=details)
            self._board_status(now, job, result["status"])
            return result
        except Exception as exc:
            logger.warning("Board pipeline paused (%s)", type(exc).__name__)
            return self._board_status(now, {}, "paused", "pipeline_error")

    def collect_once(self, now: datetime | None = None, *, board_quotes=None,
                     details=None) -> dict[str, Any]:
        with self._collector_lock:
            started = self.clock.normalize(now or self.clock.china_now())
            compact = started.strftime("%Y%m%d")
            state = self.clock.state(started, self.database.calendar_status(compact))
            board = board_quotes is not None
            if board:
                state = replace(state, slot=minute_slot(started))
            elif self.settings.board_quotes_enabled:
                return {"status": "idle", "reason": "board_worker_only"}
            elif not self.settings.tushare_rt_k_enabled:
                return {
                    "status": "idle",
                    "reason": "rt_k_disabled_by_configuration",
                    "session": state.session,
                }
            if not state.in_realtime_window:
                return {"status": "idle", "reason": state.reason, "session": state.session}
            if not state.slot:
                return {"status": "idle", "reason": "no_valid_slot"}
            slot_key = f"{started.date().isoformat()}-{state.slot}"
            if self.database.get_metadata("last_quote_slot") == slot_key:
                return {"status": "duplicate_skipped", "slot": state.slot}

            run_id = self.database.begin_run("collect_quotes")
            try:
                raw_quotes = board_quotes if board else self.provider.realtime_quotes(started)
                universe = self.database.active_stock_map()
                supported_quotes = [quote for quote in raw_quotes if quote.code in universe]
                minimum_coverage = max(2000, int(len(universe) * 0.8))
                if len(supported_quotes) < minimum_coverage:
                    raise RuntimeError(
                        "Quote coverage abnormal: "
                        f"raw={len(raw_quotes)}, supported={len(supported_quotes)}, "
                        f"required={minimum_coverage}"
                    )
                invalid_quotes = [
                    quote for quote in supported_quotes if quote.pre_close <= 0 or quote.close <= 0
                ]
                quotes = [
                    quote
                    for quote in supported_quotes
                    if quote.pre_close > 0 and quote.close > 0
                ]
                if (
                    state.session in {"morning", "afternoon"}
                    and len(quotes) < minimum_coverage
                ):
                    raise RuntimeError(
                        "Valid quote coverage abnormal: "
                        f"valid={len(quotes)}, invalid={len(invalid_quotes)}, "
                        f"required={minimum_coverage}"
                    )
                if not quotes:
                    # No indicative prices at 09:15 can be a normal auction state.
                    # Close the slot without creating fake -100% records or a fault alert.
                    self.database.set_metadata("last_quote_slot", slot_key)
                    self.database.finish_run(
                        run_id,
                        "degraded",
                        0,
                        f"auction_prices_unavailable={len(invalid_quotes)}",
                    )
                    return {
                        "status": "degraded",
                        "slot": state.slot,
                        "quotes": 0,
                        "invalid_quotes": len(invalid_quotes),
                        "candidate_ids": [],
                        "scored_ids": [],
                    }
                signature = hashlib.sha256(
                    f"{sum(q.amount for q in quotes):.0f}|{sum(q.volume for q in quotes)}".encode()
                ).hexdigest()
                previous_signature = self.database.get_metadata("last_quote_signature")
                unchanged = previous_signature == signature
                if (
                    unchanged
                    and state.session in {"morning", "afternoon"}
                    and state.slot not in {"09:30", "13:00"}
                ):
                    self._data_stale_alert(started, state.slot)
                    raise RuntimeError("Full-market cumulative amount and volume did not change")

                trade_date = started.date().isoformat()
                self.data_readiness.ensure_limits(compact, started)
                history = (five_minute_history(self.database, started) if board
                           else self.database.latest_quote_history(trade_date, depth=2))
                limits = self.database.daily_limit_map(trade_date)
                anomalies = []
                for quote in quotes:
                    upper, lower = limits.get(quote.code, (None, None))
                    stock = universe[quote.code]
                    anomalies.extend(
                        self.detector.detect(
                            quote,
                            StockContext(
                                code=quote.code,
                                name=quote.name,
                                list_date=str(stock.get("list_date") or ""),
                                upper_limit=upper,
                                lower_limit=lower,
                            ),
                            history.get(quote.code, []),
                        )
                    )
                self.database.save_quotes(quotes, trade_date, state.slot)
                mainboard_touch_count = self.database.upsert_mainboard_limit_events(
                    compact, quotes, limits, history,
                    source="local_board_limit" if board else "local_rt_k_limit",
                    details=details if board else None,
                )
                chinext_growth_count = 0  # Kept in service-run schema for old clients.
                live_pool = {} if board else self.test_pool.update_realtime(
                    quotes,
                    compact,
                    {code: values[0] for code, values in limits.items()},
                    {code: values[1] for code, values in limits.items()},
                )
                self.database.save_anomalies(anomalies)
                self.database.set_metadata("last_quote_slot", slot_key)
                self.database.set_metadata("last_quote_signature", signature)
                self.database.set_metadata(
                    "last_fresh_quote_at", started.isoformat(timespec="seconds")
                )

                candidate_ids: list[int] = []
                discovery_trade_date: str | None = None
                if board or started.minute % self.settings.cluster_interval_minutes == 0:
                    kpl_count = self.data_readiness.kpl_for_date(compact, started)
                    if kpl_count >= 0 or mainboard_touch_count or chinext_growth_count:
                        discovery_trade_date = compact
                signal_coverage = self.data_readiness.signal_coverage(
                    compact, started, quotes, limits,
                )
                events = self.database.limit_touch_events(compact)
                self.direction_pool.observe(compact, started, events)
                try:
                    self.leaders.observe(
                        started, quotes, limits, events, universe,
                        coverage_complete=signal_coverage["mainboard_available"],
                    )
                except Exception:
                    logger.exception("Leader watchlist refresh failed")
                    if board:
                        raise
                scored_ids = self.scorer.score_confirmed(started)
                stale = not signal_coverage["mainboard_available"]
                if board:
                    current = self.clock.china_now()
                    stale = (stale or not minute_slot(current)
                             or not 0 <= (current-started).total_seconds() <= MAX_AGE)
                self._evaluate_theme_alerts(
                    started, scored_ids, stale=stale,
                )
                self.database.finish_run(
                    run_id,
                    "success" if signal_coverage["mainboard_available"] else "degraded",
                    len(quotes),
                    f"internal_events={len(anomalies)}, invalid_quotes={len(invalid_quotes)}, "
                    f"chinext_growth={chinext_growth_count}, "
                    f"mainboard_touches={mainboard_touch_count}, "
                    f"candidates={len(candidate_ids)}, live_pool={live_pool}",
                )
                return {
                    "status": "success" if signal_coverage["mainboard_available"] else "degraded",
                    "slot": state.slot,
                    "quotes": len(quotes),
                    "internal_events": len(anomalies),
                    "invalid_quotes": len(invalid_quotes),
                    "chinext_growth_signals": chinext_growth_count,
                    "mainboard_touch_signals": mainboard_touch_count,
                    "discovery_coverage": signal_coverage,
                    "candidate_ids": candidate_ids,
                    "discovery_trade_date": discovery_trade_date,
                    "scored_ids": scored_ids,
                    "live_test_pool": live_pool,
                }
            except Exception as error:
                self.database.finish_run(run_id, "failed", detail=str(error))
                logger.exception("Quote collection failed")
                self._data_pull_failure("collect_quotes", error, started)
                return {"status": "failed", "slot": state.slot, "error": str(error)}

    def _assess_and_admit_candidates(self, theme_ids: list[int]) -> None:
        if not self.explainer.enabled:
            return
        with self._ai_lock:
            selected = [
                theme_id
                for theme_id in dict.fromkeys(theme_ids)
                if theme_id not in self._ai_inflight
            ]
            self._ai_inflight.update(selected)
        themes = {int(item["id"]): item for item in
                  self.database.list_themes(theme_ids=selected)}
        try:
            for theme_id in selected:
                theme = themes.get(theme_id)
                if not theme or theme.get("status") not in {"pending", "watching"}:
                    continue
                if len({m["code"] for m in theme.get("members", []) if m.get("active", 1)}) < 4:
                    continue
                compact = str(theme["day1_date"]).replace("-", "")
                sealed = self.database.sealed_codes_for_date(
                    compact, [m["code"] for m in theme["members"] if m.get("active", 1)],
                )
                if len(sealed) < MINIMUM_FORMAL_LIMIT_UPS:
                    reason = f"等待正式准入：当日实际涨停{len(sealed)}只，需至少4只；炸板不计入"
                    if theme.get("admission_reason") != reason:
                        self.database.set_admission_status(theme_id, "awaiting_ai", reason)
                    self.database.set_metadata(f"admission_market_gate:{theme_id}", json.dumps({
                        "trade_date": compact, "sealed_codes": sorted(sealed),
                        "reason": "fewer_than_four_sealed_limit_ups",
                    }))
                    continue
                try:
                    if not self._admission_budget_available(theme):
                        continue
                    direction_context = self.direction_pool.admission_context(
                        theme, self.clock.china_now(),
                    )
                    theme["direction_context"] = direction_context
                    self.database.set_admission_status(
                        theme_id, "analyzing", "正在进行60交易日新颖性与持续性审查"
                    )
                    compact = str(theme["day1_date"]).replace("-", "")
                    dates = self.database.open_trade_dates(
                        compact, self.settings.novelty_lookback_trade_days + 1
                    )
                    cutoff = (
                        f"{dates[-1][:4]}-{dates[-1][4:6]}-{dates[-1][6:8]}T00:00:00"
                        if dates
                        else (self.clock.china_now() - timedelta(days=120)).isoformat()
                    )
                    trigger_codes = [
                        str(member["code"])
                        for member in theme.get("members", [])
                        if member.get("active", 1)
                    ]
                    history = self.database.historical_theme_matches(
                        theme_id=theme_id,
                        shared_tag=str(theme["shared_tag"]),
                        member_codes=trigger_codes,
                        since_date=cutoff,
                    )
                    # Current strong trigger members suffice. Never expand to quiet concept peers.
                    stock_pool = []
                    item = self.explainer.assess_for_admission(theme, history, stock_pool)
                    # A manual archive while AI is running must survive this response.
                    with self.database.connect() as con:
                        current_status = con.execute(
                            "SELECT status FROM candidate_themes WHERE id=?", (theme_id,),
                        ).fetchone()[0]
                    if current_status not in {"pending", "watching"}:
                        continue
                    item["event_name"] = (item.get("event_name")
                        or direction_context.get("event_name") or item["suggested_name"])
                    item["suggested_name"] = direction_context.get("name") or item["suggested_name"]
                    continuation = bool(direction_context.get("target_id"))
                    valid_history_ids = {int(match["id"]) for match in history}
                    cited_history_ids = {
                        int(value)
                        for value in item.get("within_window_match_ids", [])
                        if int(value) in valid_history_ids
                    }
                    if (not item.get("is_new_theme") and not cited_history_ids
                            and item.get("novelty_mode") != "old_rotation"):
                        item["is_new_theme"] = True
                        item["novelty_confidence"] = max(
                            float(item.get("novelty_confidence") or 0),
                            self.settings.novelty_confidence_threshold,
                        )
                        item["novelty_reason"] = (
                            "按60交易日（约90自然日）窗口规则撤销旧题材否决：AI未引用任何"
                            "系统窗口内历史题材；更早网页历史仅作为产业背景。原判断："
                            + str(item.get("novelty_reason") or "未提供")
                        )
                        item["novelty_policy_override"] = True
                    item["within_window_match_ids"] = sorted(cited_history_ids)
                    pool_by_code = {str(member["code"]): member for member in stock_pool}
                    validated_members = []
                    for proposal in item.get("proposed_members", []):
                        code = str(proposal.get("code") or "")
                        if code in trigger_codes or code not in pool_by_code:
                            continue
                        deterministic = pool_by_code[code]
                        validated_members.append(
                            {
                                "code": code,
                                "name": deterministic["name"],
                                "role": proposal.get("role"),
                                "evidence": {
                                    "shared_tag": theme["shared_tag"],
                                    "matched_tags": deterministic.get("matched_tags", []),
                                    "tag_source": deterministic.get("source"),
                                    "tag_confidence": deterministic.get("confidence"),
                                    "ai_reason": proposal.get("reason"),
                                    "validation": "high_confidence_theme_tag_whitelist",
                                },
                            }
                        )
                    valid_codes = set(trigger_codes) | {
                        str(member["code"]) for member in validated_members
                    }
                    source_count = len(
                        {
                            str(source.get("url"))
                            for source in item.get("sources", [])
                            if source.get("url")
                        }
                    )
                    duration_gate = (
                        int(item.get("expected_duration_days") or 0)
                        >= self.settings.minimum_expected_duration_days
                    )
                    upside_gate = (
                        float(item.get("leader_upside_scenario_pct") or 0)
                        >= self.settings.leader_upside_threshold_pct
                    )
                    core_checks = {
                        "new_theme": continuation or bool(item.get("is_new_theme")),
                        "novelty_confidence": float(item.get("novelty_confidence") or 0)
                        >= self.settings.novelty_confidence_threshold or continuation,
                        "catalyst_confidence": float(item.get("catalyst_confidence") or 0)
                        >= self.settings.catalyst_confidence_threshold,
                        "source_available": source_count >= 1,
                        "duration_or_upside": duration_gate or upside_gate,
                        "valid_leader": str(item.get("leader_candidate_code") or "") in valid_codes,
                        "market_breadth": len(self.database.sealed_codes_for_date(
                            compact, trigger_codes,
                        )) >= MINIMUM_FORMAL_LIMIT_UPS,
                    }
                    evidence_grade = _admission_evidence_grade(item.get("catalysts", []))
                    core_passed = all(core_checks.values())
                    formal_evidence = evidence_grade in {"official", "multi_source"}
                    previous_watching = theme.get("status") == "watching"
                    if core_passed and formal_evidence:
                        decision_level = "formal"
                        evidence_reason = (
                            "官方/公司披露证据"
                            if evidence_grade == "official"
                            else "多源产业证据交叉验证"
                        )
                        decision_reason = (
                            ("正式方向延续/再发酵：当日共振、关系与持续性通过，沿用已有方向；"
                             if continuation else "正式题材：市场共识、持续性与新颖性通过，且已有")
                            + evidence_reason
                        )
                    elif core_passed:
                        decision_level = "early_watch"
                        decision_reason = (
                            "早期观察：市场共识、新颖性和持续性通过；当前仅有供应链、"
                            "研报或单一来源信息，等待官方确认或多源交叉验证"
                        )
                    elif previous_watching:
                        decision_level = "early_watch"
                        failed = _failed_check_labels(core_checks)
                        decision_reason = (
                            "继续早期观察：本轮复核仍未满足正式升级条件；"
                            + "、".join(failed)
                        )
                    else:
                        decision_level = "rejected"
                        failed = _failed_check_labels(core_checks)
                        decision_reason = "未纳入：" + "、".join(failed)
                    admitted = decision_level == "formal"
                    outcome = None
                    if admitted:
                        self.database.add_validated_members(
                            theme_id, validated_members, self.clock.china_now().isoformat(),
                        )
                        # Finalize before recording a successful admission. A changed
                        # archive must leave a deferred trace rather than a false formal review.
                        outcome = self.direction_pool.admit(
                            theme, direction_context, item, self.clock.china_now(),
                        )
                    self.database.set_metadata(
                        f"admission_trace:{theme_id}",
                        json.dumps({"trade_date": compact, "theme_id": theme_id,
                                    "novelty_mode": item.get("novelty_mode"),
                                    "admission_route": (
                                        "direction_continuation" if direction_context.get(
                                            "known_formal") else "direction_reactivation"
                                        if continuation else "new_direction"),
                                    "novelty_required": not continuation,
                                    "direction_context": direction_context,
                                    "admission_result": decision_level,
                                    "checks": core_checks, "final_reject_reason": (
                                        decision_reason if not admitted else ""),
                                    "discovery_trace_signature": self.database.get_metadata(
                                        f"discovery_trace_latest:{compact}")},
                                   ensure_ascii=False),
                    )
                    self.database.save_admission_review(
                        theme_id,
                        item,
                        history,
                        validated_members,
                        admitted,
                        decision_level,
                        decision_reason,
                    )
                    explanation = {
                        "model": item["model"],
                        "suggested_name": item["suggested_name"],
                        "explanation": (
                            f"新颖性：{item['novelty_reason']}\n"
                            f"持续性：{item['duration_reason']}\n"
                            f"空间情景：{item['upside_scenario_reason']}"
                        ),
                        "catalyst_summary": item["catalyst_summary"],
                        "catalyst_duration": f"预估{item['expected_duration_days']}个交易日",
                        "merge_suggestions": [],
                        "sources": item.get("sources", []),
                        "raw": item.get("raw", {}),
                    }
                    self.database.save_ai_explanation(theme_id, explanation)
                    self.database.save_theme_catalysts(theme_id, item.get("catalysts", []))
                    self.database.set_suggested_name(theme_id, item["suggested_name"])
                    if decision_level in {"formal", "early_watch"}:
                        if not admitted:
                            self.database.add_validated_members(
                                theme_id, validated_members,
                                self.clock.china_now().isoformat(timespec="seconds"),
                            )
                        if decision_level == "formal":
                            target_id = outcome["theme_id"]
                            if target_id != theme_id:
                                saved_trace = json.loads(self.database.get_metadata(
                                    f"admission_trace:{theme_id}") or "{}")
                                self.database.set_metadata(
                                    f"admission_trace:{target_id}", json.dumps({
                                    **saved_trace, "theme_id": target_id,
                                    "event_candidate_id": theme_id,
                                        "reentry_key": outcome["reentry_key"],
                                    }, ensure_ascii=False))
                                self.database.save_ai_explanation(target_id, explanation)
                                self.database.save_theme_catalysts(
                                    target_id, item.get("catalysts", []),
                                )
                                self.database.save_admission_review(
                                    target_id, item, history, validated_members, admitted,
                                    decision_level, decision_reason,
                                )
                            self.database.set_admission_status(
                                target_id, "admitted", decision_reason, evidence_grade
                            )
                            confirmed = self.database.get_theme(target_id) or {}
                            score = self.scorer.calculate(confirmed, self.clock.china_now())
                            if score:
                                self.database.save_score(target_id, score)
                            if outcome["activated"]:
                                item["reentry_key"] = outcome["reentry_key"]
                                item["formal_reentry"] = outcome["reactivated"] and bool(
                                    direction_context.get("known_formal"))
                                self._send_new_theme_alert(target_id, item, confirmed, "formal")
                        else:
                            self.database.set_theme_status(
                                theme_id,
                                "watching",
                                item["suggested_name"],
                                float(item.get("catalyst_confidence") or 0),
                                f"预估{item['expected_duration_days']}个交易日",
                            )
                            self.database.set_admission_status(
                                theme_id, "early_watch", decision_reason, evidence_grade
                            )
                            watching = self.database.get_theme(theme_id) or {}
                            self._send_new_theme_alert(theme_id, item, watching, "early_watch")
                    else:
                        self.discovery.reject(theme_id)
                        self.database.set_admission_status(
                            theme_id, "not_admitted", decision_reason, evidence_grade
                        )
                except DirectionDeferred as error:
                    self.database.set_admission_status(theme_id, "direction_deferred", str(error))
                    self.database.set_metadata(f"admission_trace:{theme_id}", json.dumps({
                        "theme_id": theme_id, "admission_result": "direction_deferred",
                        "final_reject_reason": str(error),
                    }))
                except Exception as error:
                    self.database.set_admission_status(
                        theme_id, "analysis_failed", _safe_error(error)
                    )
                    self.database.set_metadata(
                        f"admission_trace:{theme_id}",
                        json.dumps({"theme_id": theme_id, "trade_date": theme["day1_date"],
                                    "admission_result": "analysis_failed",
                                    "final_reject_reason": _safe_error(error)}),
                    )
                    self._data_pull_failure("ai_admission_analysis", error)
                    logger.warning("AI admission analysis failed for theme %s: %s", theme_id, error)
        finally:
            with self._ai_lock:
                self._ai_inflight.difference_update(selected)
            self.database.prune_direction_members(
                self.clock.china_now().strftime("%Y%m%d"), self.clock.china_now(),
            )

    def _admission_budget_available(self, theme: dict) -> bool:
        now = self.clock.china_now()
        day = now.strftime("%Y%m%d")
        evidence = {
            "members": sorted(
                (m["code"], m.get("evidence", {}).get("limit_reason"),
                 m.get("evidence", {}).get("common_logic"))
                for m in theme.get("members", []) if m.get("active", 1)
            ),
            "catalysts": sorted(
                (str(c.get("source_url") or c.get("url") or ""),
                 str(c.get("summary") or "")) for c in theme.get("catalysts", [])
            ),
            "direction": theme.get("direction_context"),
        }
        signature = hashlib.sha256(
            json.dumps(evidence, sort_keys=True, ensure_ascii=False).encode()
        ).hexdigest()[:24]
        key = f"admission_budget:{day}:{theme['id']}:{signature}"
        budget = json.loads(self.database.get_metadata(key) or "{}")
        attempts = int(budget.get("attempts", 0))
        if attempts >= 3 or (attempts and _within_retry_cooldown(
            budget.get("at"), now, minutes=30 * 2 ** (attempts - 1),
        )):
            self.database.set_metadata(f"admission_deferred:{theme['id']}", json.dumps({
                "trade_date": day, "reason": "same_evidence_retry_budget",
                "attempts": attempts, "input_signature": signature,
            }))
            return False
        self.database.set_metadata(key, json.dumps({
            "attempts": attempts + 1, "at": now.isoformat(),
        }))
        return True

    def refresh_theme_catalysts(
        self, limit: int = 8, slot: str | None = None
    ) -> dict[str, Any]:
        if not self.explainer.enabled:
            return {"status": "disabled", "updated": 0, "new_catalysts": 0}
        themes = [
            item
            for status in ("confirmed", "watching")
            for item in self.database.list_themes(status=status, focus_only=True)
            if any(m.get("active", 1) for m in item.get("members", []))
        ]
        configured_slots = sorted(
            value.strip()
            for value in self.settings.catalyst_refresh_hours.split(",")
            if value.strip()
        )
        if slot and configured_slots:
            first_slot = configured_slots[0]
            last_slot = configured_slots[-1]
            themes = [
                item
                for item in themes
                if (
                    item.get("status") == "watching"
                    and slot in {first_slot, last_slot}
                )
                or (item.get("status") == "confirmed" and slot == last_slot)
            ]
        themes.sort(
            key=lambda item: (
                item.get("status") in {"watching", "confirmed"},
                item.get("status") == "watching",
                sum(bool(member.get("signal_active")) for member in item.get("members", [])),
                float((item.get("score") or {}).get("heat") or 0),
                float((item.get("market_summary") or {}).get("current_average_pct") or 0),
            ),
            reverse=True,
        )
        themes = themes[:limit]
        names = [
            str(item.get("final_name") or item.get("suggested_name") or item["provisional_name"])
            for item in themes
        ]
        with self._ai_lock:
            selected = [theme for theme in themes if int(theme["id"]) not in self._ai_inflight]
            self._ai_inflight.update(int(theme["id"]) for theme in selected)
        started_at = self.clock.china_now().isoformat()
        self.database.set_metadata("last_catalyst_refresh_started_at", started_at)

        def update_one(theme: dict[str, Any]) -> tuple[int, int]:
            theme_id = int(theme["id"])
            existing = [
                {
                    "title": item.get("title"),
                    "url": item.get("source_url"),
                    "published_at": item.get("published_at"),
                }
                for item in theme.get("catalysts", [])[:12]
            ]
            item = self.explainer.explain(theme, names, existing)
            self.database.save_ai_explanation(theme_id, item)
            inserted_count = self.database.save_theme_catalysts(theme_id, item.get("catalysts", []))
            self.database.set_suggested_name(theme_id, item["suggested_name"])
            return theme_id, inserted_count

        updated = 0
        inserted = 0
        failures = 0
        reassess_ids: list[int] = []
        selected_by_id = {int(theme["id"]): theme for theme in selected}
        try:
            with ThreadPoolExecutor(max_workers=min(3, max(1, len(selected)))) as executor:
                futures = {
                    executor.submit(update_one, theme): int(theme["id"]) for theme in selected
                }
                for future in as_completed(futures):
                    theme_id = futures[future]
                    try:
                        _, inserted_count = future.result()
                        inserted += inserted_count
                        updated += 1
                        if (
                            inserted_count > 0
                            and selected_by_id[theme_id].get("status") == "watching"
                        ):
                            reassess_ids.append(theme_id)
                    except Exception as error:
                        failures += 1
                        self._data_pull_failure("refresh_theme_catalysts", error)
                        logger.warning("Catalyst refresh failed for theme %s: %s", theme_id, error)
        finally:
            with self._ai_lock:
                self._ai_inflight.difference_update(int(theme["id"]) for theme in selected)
        if reassess_ids:
            self._assess_and_admit_candidates(reassess_ids)
        completed_at = self.clock.china_now().isoformat()
        self.database.set_metadata("last_catalyst_refresh_at", completed_at)
        self.database.set_metadata(
            "last_catalyst_refresh_result",
            f"updated={updated},new={inserted},failed={failures}",
        )
        return {
            "status": "success" if updated else ("skipped" if not selected else "degraded"),
            "updated": updated,
            "new_catalysts": inserted,
            "failed": failures,
            "reassessed": len(reassess_ids),
            "slot": slot,
        }

    def _catalyst_refresh_slot(self, now: datetime) -> str | None:
        slots = sorted(
            value.strip()
            for value in self.settings.catalyst_refresh_hours.split(",")
            if value.strip()
        )
        current = now.strftime("%H:%M")
        due = [slot for slot in slots if slot <= current]
        return due[-1] if due else None

    def _send_new_theme_alert(
        self,
        theme_id: int,
        review: dict[str, Any],
        theme: dict[str, Any],
        level: str = "formal",
    ) -> None:
        name = str(
            theme.get("final_name")
            or theme.get("suggested_name")
            or theme.get("provisional_name")
            or "新重点题材"
        )
        members = [member for member in theme.get("members", []) if member.get("active", 1)]
        members.sort(
            key=lambda member: (
                int(member.get("board_height") or 0),
                float(member.get("current_pct") or 0),
            ),
            reverse=True,
        )
        stock_text = "、".join(f"{member['name']}({member['code']})" for member in members[:8])
        leader_code = str(review.get("leader_candidate_code") or "")
        leader = next(
            (member for member in members if str(member.get("code")) == leader_code),
            {},
        )
        leader_text = f"{leader.get('name', '')}({leader_code})" if leader_code else "未确认"
        body = (
            f"级别：{'正式题材' if level == 'formal' else '早期观察（证据待确认）'}\n"
            f"触发：共同事件当日至少{MINIMUM_FORMAL_LIMIT_UPS}只股票实际涨停（炸板不计入）\n"
            f"核心股票：{stock_text or '等待行情补全'}\n"
            f"催化：{review.get('catalyst_summary') or '未提供'}\n"
            f"预估持续：{int(review.get('expected_duration_days') or 0)}个交易日\n"
            f"龙头候选：{leader_text}，情景空间"
            f"{float(review.get('leader_upside_scenario_pct') or 0):.1f}%\n"
            f"查看：{self.settings.public_base_url}"
        )
        self._send_alert(
            dedupe_key=f"theme_level:{level}:{theme_id}"
            + (f":reentry:{review['reentry_key']}" if review.get("reentry_key") else ""),
            category="formal_theme" if level == "formal" else "early_watch_theme",
            severity="critical" if level == "formal" else "high",
            title=(f"正式题材重新入池：{name}" if review.get("formal_reentry")
                   else f"正式题材：{name}" if level == "formal" else f"早期观察：{name}"),
            body=body,
            theme_id=theme_id,
        )

    def _data_pull_failure(
        self, job_name: str, error: Exception, now: datetime | None = None
    ) -> None:
        current = self.clock.normalize(now or self.clock.china_now())
        self._send_alert(
            dedupe_key=f"data_failure:{job_name}:{current.strftime('%Y%m%d%H')}",
            category="data_pull_failed",
            severity="critical",
            title=f"数据任务失败：{job_name}",
            body=f"{_safe_error(error)}\n时间：{current.isoformat(timespec='seconds')}",
        )

    def _evaluate_theme_alerts(self, now: datetime, theme_ids: list[int], stale: bool) -> None:
        themes = {int(item["id"]): item for item in self.database.list_themes(
            status="confirmed", theme_ids=theme_ids, focus_only=True, include_research=False,
        )}
        for theme_id in theme_ids:
            theme = themes.get(theme_id)
            if not theme or not theme.get("score"):
                continue
            score = theme["score"]
            details = score.get("details") or {}
            name = (
                theme.get("final_name") or theme.get("suggested_name") or theme["provisional_name"]
            )
            if (
                not stale
                and details.get("quote_feedback_ready")
                and details.get("market_environment", {}).get("feedback_ready")
                and float(score["heat"]) >= 55
                and float(score["persistence"]) >= 70
                and float(score["entry_risk"]) <= 45
            ):
                self._send_alert(
                    dedupe_key=f"opportunity:{theme_id}:{now.strftime('%Y%m%d%H')}",
                    category="high_value_opportunity",
                    severity="high",
                    title=f"题材机会：{name}",
                    body=(
                        f"Heat {score['heat']} · Persistence {score['persistence']} · "
                        f"Risk {score['entry_risk']} · {score['lifecycle']}"
                    ),
                    theme_id=theme_id,
                )
            if float(score["entry_risk"]) >= 75 or score["leader_theme_divergence"]:
                warning = "龙头—板块背离" if score["leader_theme_divergence"] else "接盘风险过高"
                self._send_alert(
                    dedupe_key=f"risk:{theme_id}:{now.strftime('%Y%m%d%H')}",
                    category="high_risk",
                    severity="critical",
                    title=f"题材风险：{name}",
                    body=f"{warning}，Entry Risk {score['entry_risk']}，当前不宜追高。",
                    theme_id=theme_id,
                )

    def _data_stale_alert(self, now: datetime, slot: str) -> None:
        self._send_alert(
            dedupe_key=f"stale:{now.strftime('%Y%m%d')}:{slot}",
            category="data_stale",
            severity="critical",
            title="行情数据陈旧",
            body="全市场累计成交量与成交额未变化，已熔断本周期机会信号。",
        )

    def _send_alert(
        self,
        *,
        dedupe_key: str,
        category: str,
        severity: str,
        title: str,
        body: str,
        theme_id: int | None = None,
        code: str | None = None,
    ) -> None:
        if category == "local_observation":
            return
        if self.settings.board_quotes_enabled and category in OPPORTUNITY_ALERT_CATEGORIES:
            now = self.clock.china_now()
            if minute_slot(now) or category == "high_value_opportunity":
                batch = read_board(self.database, self.settings, now)
                job = batch.get("job") or {}
                current = json.loads(self.database.get_metadata("board_pipeline") or "{}")
                if (usable(job, now) or current.get("status") not in {"processing", "success"}
                        or current.get("finished") != job.get("finished")):
                    return
                source = "TCP，源时间未核实" if not job["date_verified"] else "HTTPS"
                body += f"\n主板行情 {job['slot']} · {source}"
        alert_id = self.database.create_alert(
            dedupe_key, category, severity, title, body, theme_id, code
        )
        if alert_id is None:
            return
        if category not in OPPORTUNITY_ALERT_CATEGORIES:
            self.database.set_metadata(f"alert_push_policy:{alert_id}", json.dumps({
                "delivery": "local_only", "reason": "opportunities_only", "category": category,
            }))
            return
        self.database.set_metadata(f"alert_push_channel:{alert_id}", "feishu")
        if not self.notifier.enabled:
            return
        try:
            self.notifier.send_text(title, body)
            self.database.mark_alert_pushed(alert_id)
            self.database.set_metadata("last_feishu_error", "")
            self.database.set_metadata(
                "last_feishu_success_at", self.clock.china_now().isoformat(timespec="seconds")
            )
        except Exception as error:
            safe = _safe_error(error)
            self.database.mark_alert_pushed(alert_id, safe)
            self.database.set_metadata("last_feishu_error", safe)
            logger.warning("Feishu push failed: %s", safe)

    def end_of_day(self, now: datetime | None = None) -> dict[str, Any]:
        now = self.clock.normalize(now or self.clock.china_now())
        compact = now.strftime("%Y%m%d")
        if not self.database.calendar_status(compact):
            return {"status": "idle", "reason": "exchange_closed"}
        run_key = f"eod_completed:{now.date().isoformat()}"
        if self.database.get_metadata(run_key):
            return {"status": "duplicate_skipped"}
        run_id = self.database.begin_run("end_of_day")
        try:
            self.data_readiness.ensure_limits(compact, now)
            self.data_readiness.kpl_for_date(compact, now)
            self.sync_kpl_concepts(compact)
            self.sync_daily_metrics(compact)
            backfill = self.backfill_recent_trade_days(
                now, refresh_sources=False, source="end_of_day"
            )
            cohort_count = self._record_daily_cohorts(now)
            backup = self.database.backup()
            database_integrity = self.database.integrity_check()
            self.database.set_metadata(
                "last_database_integrity_check",
                f"{now.isoformat()}|{database_integrity}",
            )
            if database_integrity != "ok":
                raise RuntimeError(
                    f"Database integrity check failed: {database_integrity}"
                )
            self.database.prune_backups()
            archived = self.database.archive_quotes_before(now.date() - timedelta(days=120))
            self.database.set_metadata(run_key, now.isoformat())
            self.database.finish_run(
                run_id,
                "success",
                len(archived),
                f"backup={backup.name}, cohorts={cohort_count}, "
                f"backfill_candidates={len(backfill['candidate_ids'])}",
            )
            return {
                "status": "success",
                "backup": backup.name,
                "archived": len(archived),
                "cohorts": cohort_count,
                "backfill": backfill,
            }
        except Exception as error:
            self.database.finish_run(run_id, "failed", detail=str(error))
            self._data_pull_failure("end_of_day", error, now)
            return {"status": "failed", "error": str(error)}

    def _record_daily_cohorts(self, now: datetime) -> int:
        compact = now.strftime("%Y%m%d")
        trade_date = now.date().isoformat()
        self.database.settle_cohort_next_day_returns(compact)
        with self.database.connect() as con:
            quotes = day_prices(con, compact, as_of=now, close_only=True)
            limits = day_limits(con, compact)
            boards = latest_boards(con, compact)
        total = 0
        for theme in self.database.direction_tracking_rows():
            if theme["status"] != "confirmed":
                continue
            members = [member for member in theme["members"] if member.get("active", 1)]
            cohort = []
            for member in members:
                code = str(member["code"])
                quote = quotes.get(code)
                event = boards.get(code) or {}
                outcome = price_board(quote, limits.get(code, (None, None))) if quote else None
                if outcome == "普通" and quote["pct_change"] <= -5:
                    outcome = "大幅负反馈"
                cohort.append(
                    {
                        "code": code,
                        "board_level": _parse_board_height(event.get("status"))
                        if outcome == "涨停" else 0,
                        "outcome": outcome or "待结算",
                    }
                )
            self.database.record_cohort(int(theme["id"]), trade_date, cohort)
            total += len(cohort)
        return total

    async def run_scheduler(self) -> None:
        while not self._stop_event.is_set():
            now = self.clock.china_now()
            compact = now.strftime("%Y%m%d")
            calendar = self.database.calendar_status(compact)
            if calendar is None:
                try:
                    await asyncio.to_thread(self.sync_calendar, now)
                    calendar = self.database.calendar_status(compact)
                except Exception:
                    logger.exception("Calendar unavailable; collector remains fail-closed")
            state = self.clock.state(now, calendar)
            # Delayed daily sources are reconciled independently of the realtime clock;
            # Saturday can publish Friday's KPL data. Never call rt_k from this job.
            for day in self.data_readiness.due_completed_dates(now):
                if day not in self._source_inflight:
                    self._source_inflight.add(day)
                    asyncio.create_task(
                        asyncio.to_thread(self._reconcile_completed_sources, day, now),
                        name=f"completed-sources-{day}",
                    )
            candidate_ids: list[int] = []
            if self._startup_backfill_pending and calendar is not None:
                self._startup_backfill_pending = False
                self._discovery_inflight.add("startup_backfill")
                asyncio.create_task(
                    asyncio.to_thread(self._startup_backfill, now),
                    name="startup-discovery-backfill",
                )
            board = self.settings.board_quotes_enabled
            if state.in_realtime_window and (
                (board and minute_slot(now)) or
                (not board and self.settings.tushare_rt_k_enabled and state.slot
                 and now.second < 25)
            ):
                work = self.consume_board if board else self.collect_once
                result = await asyncio.to_thread(work, now)
                candidate_ids.extend(result.get("candidate_ids", []))
                discovery_date = result.get("discovery_trade_date")
                if discovery_date and discovery_date not in self._discovery_inflight:
                    self._discovery_inflight.add(discovery_date)
                    asyncio.create_task(
                        asyncio.to_thread(self._discover_and_assess_date, discovery_date, now),
                        name=f"semantic-discovery-{discovery_date}",
                    )
            elif calendar and time(15, 5) <= now.time() <= time(15, 20):
                await asyncio.to_thread(self.end_of_day, now)
            if (calendar and time(9, 15) <= now.time() <= time(15, 30)
                    and now.second < 25):
                admission_states = await asyncio.to_thread(self.database.list_admission_states)
                candidate_ids.extend(
                    int(theme["id"])
                    for theme in admission_states
                    if _admission_candidate_due(theme, now)
                )
                candidate_ids = list(dict.fromkeys(candidate_ids))
                if candidate_ids and self.explainer.enabled:
                    asyncio.create_task(
                        asyncio.to_thread(self._assess_and_admit_candidates, candidate_ids),
                        name=f"theme-admission-{now.strftime('%H%M')}",
                    )
            catalyst_slot = self._catalyst_refresh_slot(now) if calendar else None
            if catalyst_slot and now.second < 25:
                refresh_key = f"catalyst_refresh:{now.date().isoformat()}:{catalyst_slot}"
                if not self.database.get_metadata(refresh_key):
                    self.database.set_metadata(refresh_key, now.isoformat())
                    asyncio.create_task(
                        asyncio.to_thread(self.refresh_theme_catalysts, 8, catalyst_slot),
                        name=f"catalyst-refresh-{catalyst_slot.replace(':', '')}",
                    )
            settlement_slot = now.strftime("%H:%M")
            if settlement_slot in {"08:35", "17:10"} and now.second < 25:
                refresh_key = f"test_pool_refresh:{now.date().isoformat()}:{settlement_slot}"
                if not self.database.get_metadata(refresh_key):
                    self.database.set_metadata(refresh_key, now.isoformat())
                    asyncio.create_task(
                        asyncio.to_thread(self.refresh_test_pool_prices, now),
                        name=f"test-pool-refresh-{settlement_slot.replace(':', '')}",
                    )
            if now.second < 25:
                for fund_slot in self._due_fund_flow_slots(now, calendar):
                    schedule_key = (
                        f"moneyflow_v1_refresh:{now.date().isoformat()}:{fund_slot}"
                    )
                    if (
                        schedule_key not in self._fund_flow_inflight
                        and not self.database.get_metadata(schedule_key)
                        and not self.database.get_metadata(
                            schedule_key + ":attempt:" + now.strftime("%H") + str(now.minute//15)
                        )
                    ):
                        self._fund_flow_inflight.add(schedule_key)
                        self.database.set_metadata(
                            schedule_key + ":attempt:" + now.strftime("%H") + str(now.minute//15),
                            now.isoformat(),
                        )
                        asyncio.create_task(
                            asyncio.to_thread(
                                self._run_scheduled_fund_flow,
                                fund_slot,
                                now,
                                schedule_key,
                            ),
                            name=f"fund-flow-{fund_slot}-{now.strftime('%Y%m%d')}",
                        )
            current = self.clock.china_now()
            delay = max(0.25, 10.0 - (current.second % 10) - current.microsecond / 1_000_000)
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=delay)
            except TimeoutError:
                pass

    def stop(self) -> None:
        self._stop_event.set()
        self.display.stop()

    def _reconcile_completed_sources(self, day: str, now: datetime) -> None:
        try:
            self.data_readiness.reconcile(day, now)
        finally:
            self._source_inflight.discard(day)

    def health(self) -> dict[str, Any]:
        now = self.clock.china_now()
        compact = now.strftime("%Y%m%d")
        state = self.clock.state(now, self.database.calendar_status(compact))
        latest = self.database.latest_run("collect_quotes")
        database_ready = self.database.ping()
        board = self.settings.board_quotes_enabled
        pipeline = json.loads(self.database.get_metadata("board_pipeline") or "{}") if board else {}
        realtime_enabled = state.in_realtime_window and (
            bool(minute_slot(now)) if board else self.settings.tushare_rt_k_enabled
        )
        if board and realtime_enabled:
            when = pipeline.get("finished")
            if not when or not 0 <= (now-datetime.fromisoformat(when)).total_seconds() <= MAX_AGE:
                pipeline.update(status="paused", reason=pipeline.get("reason") or "waiting")
        market_reason = (
            state.reason
            if board or self.settings.tushare_rt_k_enabled
            else "rt_k_disabled_by_configuration"
        )
        kpl_coverage = json.loads(self.database.get_metadata(
            f"kpl_event_coverage:{compact}") or "null")
        limit_readiness = json.loads(self.database.get_metadata(
            f"daily_limit_readiness:{compact}") or "null")
        signal_coverage = json.loads(self.database.get_metadata(
            f"market_signal_coverage:{compact}") or "null")
        missing_mainboard = (
            (limit_readiness is not None and not limit_readiness.get("ready"))
            or (signal_coverage is not None and not signal_coverage.get("mainboard_available"))
        )
        warnings = self.settings.validate_integrations()
        if missing_mainboard and state.is_open_day and now.time() >= time(9, 30):
            warnings.append("主板行情或涨停价覆盖不完整，主板发现输入可能缺失；正在按交易日重试")
        if (kpl_coverage and kpl_coverage.get("state") in {"empty_strong_feed", "unavailable"}
                and state.is_open_day and now.time() >= time(9, 35)):
            warnings.append("KPL强势股数据为空或不可用；主板覆盖依赖本地行情触板记录，请检查数据源")
        return {
            "status": "ok" if database_ready and not (
                (missing_mainboard and state.in_realtime_window and now.time() >= time(9, 30))
                or (board and realtime_enabled and pipeline.get("status") in {"paused", "failed"})
            ) else "degraded",
            "version": __version__,
            "display_snapshots": self.display.status(),
            "china_time": now.isoformat(timespec="seconds"),
            "database": "reachable" if database_ready else "unavailable",
            "market": {
                "is_open_day": state.is_open_day,
                "session": state.session,
                "realtime_collection_enabled": realtime_enabled,
                "board_pipeline": pipeline if board else None,
                "reason": market_reason,
            },
            "universe_count": self.database.active_stock_count(),
            "latest_quote_run": latest,
            "discovery_input_coverage": kpl_coverage,
            "daily_limit_readiness": limit_readiness,
            "market_signal_coverage": signal_coverage,
            "integrations": {
                "tushare": True,
                "tushare_transport": self.provider.transport,
                "tushare_rt_k_enabled": self.settings.tushare_rt_k_enabled,
                "observation_interval_seconds": 60,
                "board_quotes_enabled": self.settings.board_quotes_enabled,
                "ccw_limit_pool_enabled": bool(
                    board and self.settings.radar_enabled and self.settings.ccw_radar_enabled
                    and self.settings.ccw_api_key and self.settings.ccw_limit_pool_enabled
                ),
                "ccw_radar": bool(self.settings.radar_enabled and self.settings.ccw_api_key
                                  and self.settings.ccw_radar_enabled),
                "openai": self.explainer.enabled,
                "eastmoney_intraday": self.database.get_metadata("eastmoney_intraday_probe"),
                "feishu_group_robot": self.notifier.enabled,
                "notification_channel": "feishu",
                "notification_policy": "opportunities_only",
                "wecom_group_robot": False,
                "apns": False,
            },
            "latest_catalyst_refresh_at": self.database.get_metadata("last_catalyst_refresh_at"),
            "test_pool": {
                "total_count": self.database.test_pool_summary()["total_count"],
                "latest_price_sync": self.database.latest_run("sync_daily_prices"),
            },
            "fund_flow": {
                "schedule": ["交易时段每15分钟", "17:10起每15分钟重试缺源"],
                "scope": "recent_five_day_mainboard_limit_up_members",

                "latest_close": self.database.latest_run("fund_flow_close"),
            },
            "latest_catalyst_refresh_started_at": self.database.get_metadata(
                "last_catalyst_refresh_started_at"
            ),
            "latest_catalyst_refresh_result": self.database.get_metadata(
                "last_catalyst_refresh_result"
            ),
            "latest_ai_recovery": self.database.get_metadata("last_ai_recovery"),
            "ai_usage": {
                "last_24h": self.database.ai_usage_summary(
                    (now - timedelta(days=1)).isoformat(timespec="seconds")
                ),
                "last_7d": self.database.ai_usage_summary(
                    (now - timedelta(days=7)).isoformat(timespec="seconds")
                ),
                "policy": {
                    "semantic_cluster_cache": "per_node_and_bridge_persistent_metadata",
                    "discovery_research": DISCOVERY_AI_OPTIONS,
                    "negative_cache_recheck_minutes": NEGATIVE_REVIEW_MINUTES,
                    "negative_cache_max_extra_reviews_per_input": MAX_NEGATIVE_REVIEWS_PER_INPUT,
                    "semantic_signature_scope": "graph_candidate_members",
                    "admission_attempts_per_day_and_evidence": 3,
                    "quiet_stock_expansion": False,
                    "watching_catalyst_refreshes_per_day": 2,
                    "confirmed_catalyst_refreshes_per_day": 1,
                    "pending_separate_catalyst_refresh": False,
                    "reassess_only_when_new_catalyst": True,
                    "admission_reuses_verified_catalysts": True,
                    "admission_can_supplement_search": True,
                    "streaming_requests": True,
                    "read_timeout_immediate_retries": 0,
                    "timeout_seconds": self.settings.openai_timeout_seconds,
                    "models": {
                        "catalyst_refresh": self._ai_model_for_task("catalyst_refresh"),
                        "admission_analysis": self._ai_model_for_task(
                            "admission_analysis"
                        ),
                        "semantic_event_clustering": self._ai_model_for_task(
                            "semantic_event_clustering"
                        ),
                    },
                },
            },
            "daily_metrics_trade_date": self.database.get_metadata("daily_metrics_synced_date"),
            "latest_wecom_error": self.database.get_metadata("last_wecom_error"),
            "latest_feishu_error": self.database.get_metadata("last_feishu_error"),
            "last_feishu_success_at": self.database.get_metadata("last_feishu_success_at"),
            "last_database_integrity_check": self.database.get_metadata(
                "last_database_integrity_check"
            ),
            "latest_discovery_backfill": self.database.get_metadata(
                "last_discovery_backfill"
            ),
            "admission_policy": {
                "minimum_limit_touches": self.settings.minimum_limit_touches,
                "failed_boards_count": True,
                "semantic_event_clustering": True,
                "covered_boards": ["sh_main_board", "sz_main_board"],
                "member_focus": "last_five_trade_days_limit_up",
                "member_scope_status": json.loads(
                    self.database.get_metadata("direction_member_scope") or "{}"),
                "chinext_growth_signal_pct": None,
                "backfill_trade_days": 2,
                "levels": ["early_watch", "formal"],
                "analysis_failure_retry_minutes": 30,
                "novelty_lookback_trade_days": self.settings.novelty_lookback_trade_days,
                "novelty_window_approx_calendar_days": 90,
                "minimum_expected_duration_days": (self.settings.minimum_expected_duration_days),
                "leader_upside_threshold_pct": self.settings.leader_upside_threshold_pct,
                "pool_identity": "investable_direction",
                "archived_directions_keep_tracking": True,
                "archived_tracking_max_age_days": ARCHIVED_TRACKING_DAYS,
                "archived_tracking_age_basis": "original_discovered_at",
                "formal_minimum_sealed_stocks": MINIMUM_FORMAL_LIMIT_UPS,
                "continuation_novelty_veto": False,
                "archived_reentry_minimum_strong_stocks": 4,
                "automatic_member_addition": "local_graph_and_same_day_strength",
            },
            "warnings": warnings,
        }


def _parse_board_height(status: Any) -> int:
    return consecutive_boards(status)


def _semantic_event_signature(events: list[dict[str, Any]]) -> str:
    """Cache semantic membership while allowing live board status to update separately."""
    local = structured_event_clusters(events)
    bridge_codes = {code for c in local if 2 <= len(c["member_codes"]) <= MAX_BRIDGE_MEMBERS
                    for code in c["member_codes"]} if sum(
        2 <= len(c["member_codes"]) <= MAX_BRIDGE_MEMBERS for c in local
    ) >= 2 else set()
    payload = sorted(
        (
            {
                "code": event.get("code"),
                "market": event.get("market"),
                "limit_up_time": event.get("limit_up_time"),
                "limit_time_basis": event.get("limit_time_basis"),
                "bridge_board_tag": event.get("board_tag") if event.get("code") in bridge_codes
                else None,
                "knowledge_graph_tags": event.get("knowledge_graph_tags", []),
                "themes": sorted(str(value) for value in event.get("themes", []) if value),
                "limit_reason": str(event.get("limit_reason") or "")[:240],
                "concept_tags": sorted(
                    (str(item.get("tag")), str(item.get("reason") or "")[:600],
                     str(item.get("source_trade_date") or ""))
                    for item in event.get("concept_tags", [])
                    if item.get("tag")
                ),
            }
            for event in events
        ),
        key=lambda item: str(item.get("code") or ""),
    )
    return hashlib.sha256(
        ("mainboard-research-v1|"
         + json.dumps(payload, ensure_ascii=False, sort_keys=True)).encode()
    ).hexdigest()


def _semantic_signature_events(
    events: list[dict[str, Any]], minimum_members: int = 2
) -> list[dict[str, Any]]:
    """Ignore isolated stocks once local graph candidates exist.

    The graph is still rebuilt from every event on every collection pass. A new stock
    that forms a two-member relationship therefore enters the signature immediately,
    while unrelated one-off movers no longer invalidate a successful AI cache entry.
    """
    codes = {
        str(event.get("code") or "").strip()
        for event in events
        if str(event.get("code") or "").strip()
    }
    clusters = structured_event_clusters(
        events,
        minimum_members=max(2, minimum_members),
        include_broad_parents=len(codes) >= 4,
    )
    candidate_codes = {
        str(code)
        for cluster in clusters
        for code in cluster.get("member_codes", [])
        if str(code) in codes
    }
    if not candidate_codes:
        return events
    return [
        event for event in events if str(event.get("code") or "").strip() in candidate_codes
    ]


def _safe_error(error: Exception) -> str:
    message = redact_feishu_webhook(str(error))
    message = re.sub(r"(?i)(access_token=)[^&\s]+", r"\1***", message)
    message = re.sub(r"(?i)(corpsecret=)[^&\s]+", r"\1***", message)
    message = re.sub(r"(?i)([?&]key=)[^&\s]+", r"\1***", message)
    message = re.sub(
        r'(?i)(["\']?(?:apikey|API_KEY)["\']?\s*[:=]\s*)[^,}\s]+',
        r"\1***",
        message,
    )
    message = re.sub(r"(?i)(bearer\s+)[A-Za-z0-9._~-]+", r"\1***", message)
    return (message or type(error).__name__)[:500]


def _normalize_stock_code(value: str) -> str:
    cleaned = value.strip().upper()
    match = re.fullmatch(r"(\d{6})(?:\.(SH|SZ))?", cleaned)
    if not match:
        raise ValueError("股票代码必须是6位代码或带.SH/.SZ后缀")
    symbol, exchange = match.groups()
    exchange = exchange or ("SH" if symbol.startswith(("5", "6", "9")) else "SZ")
    return f"{symbol}.{exchange}"



def _within_retry_cooldown(value: Any, now: datetime, *, minutes: int) -> bool:
    try:
        created_at = datetime.fromisoformat(str(value))
        if created_at.tzinfo is None:
            created_at = created_at.replace(tzinfo=now.tzinfo)
        return now - created_at.astimezone(now.tzinfo) < timedelta(minutes=minutes)
    except (TypeError, ValueError):
        return False


def _admission_candidate_due(
    theme: dict[str, Any],
    now: datetime,
    *,
    retry_minutes: int = 30,
    analyzing_timeout_minutes: int = 15,
) -> bool:
    status = str(theme.get("admission_status") or "")
    if status == "awaiting_ai":
        return True
    if status == "analyzing":
        reviewed_at = theme.get("admission_reviewed_at")
        if not reviewed_at:
            return True
        return not _within_retry_cooldown(
            reviewed_at, now, minutes=analyzing_timeout_minutes
        )
    if status != "analysis_failed":
        return False
    reviewed_at = theme.get("admission_reviewed_at")
    if not reviewed_at:
        return True
    return not _within_retry_cooldown(reviewed_at, now, minutes=retry_minutes)


def _admission_evidence_grade(catalysts: list[dict[str, Any]]) -> str:
    evidenced = [item for item in catalysts if item.get("url")]
    if any(
        str(item.get("evidence_level") or "") == "官方确认"
        or str(item.get("source_kind") or "")
        in {"official", "company_disclosure", "regulator"}
        for item in evidenced
    ):
        return "official"
    cross_sources = [
        item
        for item in evidenced
        if str(item.get("evidence_level") or "") == "多源交叉验证"
        or str(item.get("source_kind") or "")
        in {
            "industry_primary",
            "authoritative_media",
            "brokerage_research",
            "supply_chain_report",
        }
    ]
    domains = {
        urlsplit(str(item.get("url") or "")).netloc.lower().removeprefix("www.")
        for item in cross_sources
        if urlsplit(str(item.get("url") or "")).netloc
    }
    if len(domains) >= 2:
        return "multi_source"
    if evidenced:
        return "supply_chain_unconfirmed"
    return "weak"


def _failed_check_labels(checks: dict[str, bool]) -> list[str]:
    labels = {
        "new_theme": "不属于首次广泛发酵",
        "novelty_confidence": "新颖性置信度不足",
        "catalyst_confidence": "催化可信度不足",
        "source_available": "没有可核验新闻来源",
        "duration_or_upside": "未满足持续3日或龙头30%情景空间",
        "valid_leader": "龙头候选缺少确定性股票证据",
        "market_breadth": "当日强势股不足4只",
    }
    return [labels.get(key, key) for key, passed in checks.items() if not passed]
