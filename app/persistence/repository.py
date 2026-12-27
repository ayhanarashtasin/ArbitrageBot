"""Database access. One short session per call keeps the engine free of ORM details.

Every state transition of a trade is validated against the state machine (section 63) and written to the
audit log in the same transaction, so history can always be reconstructed (section 43).
"""

import asyncio
import functools
import json
import logging
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

from sqlalchemy import create_engine, event, func, select, update
from sqlalchemy.exc import IntegrityError, InterfaceError, OperationalError
from sqlalchemy.exc import TimeoutError as PoolTimeoutError
from sqlalchemy.orm import Session, sessionmaker

from app.core.clock import Clock
from app.domain.trade import TERMINAL, InvalidTransition, TradeState, check_transition
from app.persistence import models as m


log = logging.getLogger(__name__)

# Connection-level failures only. Integrity errors are bugs and must never be swallowed.
DB_OUTAGE_ERRORS = (OperationalError, InterfaceError, PoolTimeoutError)
SQLITE_BUSY_TIMEOUT_SECONDS = 30
# Retention. A summary batch is about 2.3 MB an hour; nothing in the app reads one back, and the week-later
# assessment of a pick needs 7 days + 1 h, so 8 days keeps that window with a margin (10 days held ~0.5 GB).
# Equity snapshots are ~25,000 rows a day; the dashboard shows a trade's latest 400.
SUMMARY_BATCH_KEEP_DAYS = 8
EQUITY_SNAPSHOT_KEEP_DAYS = 30
# One-time conversion of selections saved before selection_scores existed (see models.SelectionScore): their scores
# move to that table and their evidence to the compact form. Until it is done no saved pick is treated as due, so an
# already-scored pick can never be scored a second time.
SELECTIONS_MIGRATION_KEY = "migration:selections_v2"
SELECTION_FORWARD_KEY = "selection_forward"


def _sqlite_wal(dbapi_connection, _record) -> None:
    """WAL journal: readers never block the bot's writes and the bot's writes never block readers.

    In the default rollback journal, any program holding a read transaction on the file (a review script, a DB
    browser) makes every writer wait and then fail with "database is locked". The mode is stored in the file, so
    this only has an effect the first time; if another process holds the file at that moment the mode stays as it is.
    """
    cursor = dbapi_connection.cursor()
    try:
        cursor.execute("PRAGMA journal_mode=WAL")
    except Exception:  # noqa: BLE001 - keep the current mode rather than refuse to connect
        log.warning("could not switch SQLite to WAL; keeping the current journal mode")
    finally:
        cursor.close()
MAX_BACKLOG = 20_000


def _iso_utc(dt) -> str:
    from app.persistence.models import as_utc
    return as_utc(dt).isoformat()


def _json_safe(value: Any) -> Any:
    """Round-trip through JSON so Decimals, datetimes and enums become plain strings."""
    return json.loads(json.dumps(value, default=str))


def selection_key(row: dict) -> str:
    """One pick of a selection: asset, long venue and short venue."""
    return f"{row.get('asset')}|{row.get('long')}|{row.get('short')}"


class Repository:
    def __init__(self, url: str, clock: Clock):
        if url.startswith("sqlite:///") and ":memory:" not in url:
            Path(url.removeprefix("sqlite:///")).parent.mkdir(parents=True, exist_ok=True)
        kwargs = {}
        file_sqlite = url.startswith("sqlite:///") and ":memory:" not in url
        if url in ("sqlite://", "sqlite:///:memory:"):
            from sqlalchemy.pool import StaticPool
            kwargs = {"poolclass": StaticPool, "connect_args": {"check_same_thread": False}}
        elif file_sqlite:
            # Wait up to 30 s for another writer instead of the 5 s default (senior review 2026-09-30: a sweep
            # died on "database is locked" while the file was being read by another program).
            kwargs = {"connect_args": {"timeout": SQLITE_BUSY_TIMEOUT_SECONDS}}
        self.engine = create_engine(url, **kwargs)
        # An in-memory SQLite database has ONE shared connection: its work must stay on the calling thread.
        self._inline = url in ("sqlite://", "sqlite:///:memory:")
        if file_sqlite:
            event.listen(self.engine, "connect", _sqlite_wal)
        m.Base.metadata.create_all(self.engine)
        # create_all builds indexes only for tables it creates. An index added to an existing table later (live
        # 2026-10-02: the time indexes behind the per-sweep prune) must be created on databases that already exist.
        for table in m.Base.metadata.sorted_tables:
            for index in table.indexes:
                index.create(self.engine, checkfirst=True)
        self._sessions = sessionmaker(self.engine, expire_on_commit=False)
        self.clock = clock
        # Database outage handling: writes are buffered in order and replayed when the database returns,
        # so risk management and exits never depend on the database being up (project.md section 68).
        self.db_ok = True
        self._backlog: list[tuple] = []
        self._flushing = False
        self._kv_cache: dict[str, dict] = {}
        self._pick_week: dict[int, dict | None] = {}  # selection id -> its frozen own-week replay {"net": ...}
        with self.session() as s:  # a database without saved picks has nothing to convert
            if s.get(m.KeyValue, SELECTIONS_MIGRATION_KEY) is None and s.scalar(select(m.Selection.id).limit(1)) is None:
                s.add(m.KeyValue(key=SELECTIONS_MIGRATION_KEY, value={"status": "done", "end_id": 0},
                                 updated_at=clock.now()))

    async def offload(self, fn, *args, **kwargs):
        """Run slow database work (large JSON rows, scans) in a worker thread so the event loop keeps managing trades.

        Audit 2026-11-13 (C1): synchronous database work in the sweep stopped every trade loop, the API and the kill
        switch for minutes. An in-memory database (tests) shares one connection, so its work stays inline.
        """
        if self._inline:
            return fn(*args, **kwargs)
        return await asyncio.to_thread(fn, *args, **kwargs)

    @contextmanager
    def session(self) -> Iterator[Session]:
        s = self._sessions()
        try:
            yield s
            s.commit()
        except Exception:
            s.rollback()
            raise
        finally:
            s.close()

    # ---- generic -------------------------------------------------------------------------------
    def add(self, model, **fields) -> Any:
        with self.session() as s:
            row = model(**fields)
            s.add(row)
            s.flush()
            return row

    def record(self, model, **fields) -> None:
        """Insert a row that nothing reads back at once (discovery, selections, raw history).

        Unlike add(), it is buffered during a database outage (see _resilient) and never raises for one: the
        scanner used add() for these rows, so one locked write aborted a whole sweep's selection and verification.
        """
        self.add(model, **fields)

    def record_many(self, rows: list[tuple[type, dict[str, Any]]]) -> None:
        """Like record(), for many rows in ONE transaction. The scanner writes about 4,200 discovery rows per sweep;
        one commit each meant one disk flush each, all on the event loop that also runs the trades."""
        if not rows:
            return
        with self.session() as s:
            s.add_all([model(**fields) for model, fields in rows])

    def audit(self, kind: str, data: dict, trade_id: str | None = None) -> None:
        self.add(m.AuditLog, trade_id=trade_id, kind=kind, data=_json_safe(data), recorded_at=self.clock.now())

    def get_kv(self, key: str) -> dict | None:
        with self.session() as s:
            row = s.get(m.KeyValue, key)
            return None if row is None else dict(row.value)

    def set_kv(self, key: str, value: dict) -> None:
        with self.session() as s:
            row = s.get(m.KeyValue, key)
            if row is None:
                s.add(m.KeyValue(key=key, value=_json_safe(value), updated_at=self.clock.now()))
            else:
                row.value, row.updated_at = _json_safe(value), self.clock.now()

    def delete_kv(self, key: str) -> bool:
        """Delete a key-value entry in one non-buffered transaction and evict its cache entry."""
        with self.session() as s:
            row = s.get(m.KeyValue, key)
            if row is None:
                deleted = False
            else:
                s.delete(row)
                deleted = True
        self._kv_cache.pop(key, None)
        return deleted

    def claim_telegram_open(self, bot_id: int, update_id: int, sent_at: int) -> bool:
        """Durable at-most-once claim before execution. Never buffer or defer a failed write."""
        key = f"telegram_open:{bot_id}"
        value = {"sent_at": str(sent_at), "update_id": str(update_id)}
        try:
            with self.session() as s:
                row = s.get(m.KeyValue, key)
                if row is None:
                    s.add(m.KeyValue(key=key, value=value, updated_at=self.clock.now()))
                    return True
                previous = row.value
                # After a long idle period Telegram can restart the update sequence at a smaller ID.
                if (sent_at, update_id) <= (int(previous["sent_at"]), int(previous["update_id"])):
                    return False
                result = s.execute(update(m.KeyValue).where(
                    m.KeyValue.key == key, m.KeyValue.value["sent_at"].as_string() == previous["sent_at"],
                    m.KeyValue.value["update_id"].as_string() == previous["update_id"],
                ).values(value=value, updated_at=self.clock.now()))
                return result.rowcount == 1
        except IntegrityError:
            return False  # another claimant inserted the same bot's state first

    def save_summary_batch(self, batch: dict) -> None:
        with self.session() as s:
            if s.get(m.ZeroDeltaSummaryBatch, batch["id"]) is None:
                s.add(m.ZeroDeltaSummaryBatch(id=batch["id"], as_of=datetime.fromisoformat(batch["as_of"]),
                    fetched_at=datetime.fromisoformat(batch["fetched_at"]), detail=_json_safe(batch)))

    # ---- decisions and alerts ------------------------------------------------------------------
    def add_decision(self, *, asset: str, long_venue: str, short_venue: str, outcome: str, checks: list[dict],
                     metrics: dict, trade_id: str | None = None) -> None:
        self.add(m.StrategyDecision, asset=asset, long_venue=long_venue, short_venue=short_venue, outcome=outcome,
                 checks=_json_safe(checks), metrics=_json_safe(metrics), trade_id=trade_id,
                 recorded_at=self.clock.now())

    def add_alert(self, kind: str, severity: str, message: str, trade_id: str | None = None,
                  delivered: bool = False) -> int:
        return self.add(m.Alert, kind=kind, severity=severity, message=message, trade_id=trade_id,
                        delivered=delivered, recorded_at=self.clock.now()).id

    def mark_alert_delivered(self, alert_id: int) -> None:
        with self.session() as s:
            s.execute(update(m.Alert).where(m.Alert.id == alert_id).values(delivered=True))

    def add_risk_event(self, trade_id: str | None, action: str, priority: int, reasons) -> None:
        self.add(m.RiskEvent, trade_id=trade_id, action=action, priority=priority, reasons=list(reasons),
                 recorded_at=self.clock.now())

    def add_provider_event(self, kind: str, message: str) -> None:
        self.add(m.ZeroDeltaProviderEvent, kind=kind, message=message, recorded_at=self.clock.now())

    # ---- trades --------------------------------------------------------------------------------
    def next_trade_id(self) -> str:
        with self.session() as s:
            ids = s.scalars(select(m.Trade.id).where(m.Trade.id.like("arb%")))
            # Removing old trades leaves gaps; the row count can no longer identify the next trade.
            suffixes = (trade_id[3:] for trade_id in ids)
            last = max((int(suffix) for suffix in suffixes if suffix.isdecimal()), default=0)
        return f"arb{last + 1:04d}"

    def create_trade(self, **fields) -> m.Trade:
        fields.setdefault("context", {})
        fields["context"] = _json_safe(fields["context"])
        trade = self.add(m.Trade, **fields)
        self.audit("trade_created", {"state": fields["state"]}, trade_id=fields["id"])
        return trade

    def get_trade(self, trade_id: str) -> m.Trade:
        with self.session() as s:
            row = s.get(m.Trade, trade_id)
            if row is None:
                raise KeyError(trade_id)
            return row

    def update_trade(self, trade_id: str, **fields) -> None:
        if "context" in fields:
            fields["context"] = _json_safe(fields["context"])
        with self.session() as s:
            s.execute(update(m.Trade).where(m.Trade.id == trade_id).values(**fields))

    def merge_context(self, trade_id: str, **items) -> None:
        with self.session() as s:
            row = s.get(m.Trade, trade_id)
            ctx = dict(row.context or {})
            ctx.update(_json_safe(items))
            row.context = ctx

    def set_state(self, trade_id: str, new: TradeState, reason: str = "") -> TradeState:
        """Validate and persist a transition. Raises InvalidTransition without changing anything."""
        with self.session() as s:
            row = s.get(m.Trade, trade_id)
            current = TradeState(row.state)
            if current is new:
                return current
            check_transition(current, new)  # raises InvalidTransition
            row.state = new.value
            if new in TERMINAL:
                row.closed_at = self.clock.now()
            s.add(m.AuditLog(trade_id=trade_id, kind="state_transition", recorded_at=self.clock.now(),
                             data={"from": current.value, "to": new.value, "reason": reason}))
            return current

    def unfinished_trades(self) -> list[m.Trade]:
        with self.session() as s:
            rows = s.scalars(select(m.Trade).where(m.Trade.state.notin_([t.value for t in TERMINAL]))).all()
            return list(rows)

    def all_trades(self) -> list[m.Trade]:
        with self.session() as s:
            return list(s.scalars(select(m.Trade).order_by(m.Trade.opened_at)).all())

    def trades_for_assets(self, assets) -> list[m.Trade]:
        """Trades of the given coins, oldest first (the selection view needs a handful, not every trade)."""
        assets = list(assets)
        if not assets:
            return []
        with self.session() as s:
            return list(s.scalars(select(m.Trade).where(m.Trade.asset.in_(assets)).order_by(m.Trade.opened_at)))

    # ---- legs, slices, orders, fills -----------------------------------------------------------
    def upsert_leg(self, trade_id: str, role: str, venue: str, symbol: str, **totals) -> None:
        with self.session() as s:
            row = s.scalar(select(m.TradeLeg).where(m.TradeLeg.trade_id == trade_id, m.TradeLeg.role == role))
            if row is None:
                s.add(m.TradeLeg(trade_id=trade_id, role=role, venue=venue, symbol=symbol, **totals))
            else:
                for k, v in totals.items():
                    setattr(row, k, v)

    def record_slice(self, trade_id: str, phase: str, index: int, planned: Decimal, status: str, **fields) -> None:
        with self.session() as s:
            row = s.scalar(select(m.TwapSlice).where(
                m.TwapSlice.trade_id == trade_id, m.TwapSlice.phase == phase, m.TwapSlice.slice_index == index))
            fields = {k: (_json_safe(v) if k == "detail" else v) for k, v in fields.items()}
            if row is None:
                s.add(m.TwapSlice(trade_id=trade_id, phase=phase, slice_index=index, planned_notional=planned,
                                  status=status, **fields))
            else:
                row.status = status
                for k, v in fields.items():
                    setattr(row, k, v)

    def slices(self, trade_id: str, phase: str) -> list[m.TwapSlice]:
        with self.session() as s:
            return list(s.scalars(select(m.TwapSlice).where(
                m.TwapSlice.trade_id == trade_id, m.TwapSlice.phase == phase).order_by(m.TwapSlice.slice_index)))

    def upsert_order(self, trade_id: str, leg: str, order, reduce_only: bool) -> None:
        """`order` is an OrderState from an adapter.

        `updated_at` moves only when something about the order changed. Audit 2026-11-13 (M1): after every restart the
        first sync rewrote every unchanged order with the restart time, so the dashboard showed fills hours late.
        """
        with self.session() as s:
            row = s.get(m.Order, order.client_order_id)
            values = dict(trade_id=trade_id, venue=order.venue, symbol=order.symbol, leg=leg,
                          side=order.side.value, requested_quantity=order.requested_quantity,
                          filled_quantity=order.filled_quantity, average_fill_price=order.average_fill_price,
                          fee_usd=order.fee_paid_usd, status=order.status.value, reduce_only=reduce_only)
            if row is None:
                s.add(m.Order(client_order_id=order.client_order_id, updated_at=self.clock.now(), **values))
            elif any(getattr(row, k) != v for k, v in values.items()):
                for k, v in values.items():
                    setattr(row, k, v)
                row.updated_at = self.clock.now()

    def add_fill(self, trade_id: str, cid: str, quantity: Decimal, price: Decimal, fee: Decimal,
                 reference_price: Decimal | None, when: datetime) -> None:
        with self.session() as s:
            exists = s.scalar(select(m.Fill.id).where(m.Fill.client_order_id == cid, m.Fill.quantity == quantity,
                                                      m.Fill.filled_at == when))
            if exists is None:
                s.add(m.Fill(client_order_id=cid, trade_id=trade_id, quantity=quantity, price=price, fee_usd=fee,
                             reference_price=reference_price, filled_at=when))

    def orders_for(self, trade_id: str) -> list[m.Order]:
        with self.session() as s:
            return list(s.scalars(select(m.Order).where(m.Order.trade_id == trade_id)))

    def upsert_fill_total(self, trade_id: str, cid: str, quantity: Decimal, price: Decimal, fee: Decimal,
                          reference_price: Decimal | None, when: datetime) -> None:
        """One cumulative execution aggregate per order; later partial fills replace, never double count."""
        with self.session() as s:
            rows = list(s.scalars(select(m.Fill).where(m.Fill.client_order_id == cid).order_by(m.Fill.id)))
            if len(rows) > 1:
                raise ValueError(f"multiple execution aggregates for {cid}; reconcile the ledger before updating")
            if not rows:
                s.add(m.Fill(client_order_id=cid, trade_id=trade_id, quantity=quantity, price=price,
                             fee_usd=fee, reference_price=reference_price, filled_at=when))
            else:
                row = rows[0]
                row.quantity, row.price, row.fee_usd = quantity, price, fee
                row.reference_price, row.filled_at = reference_price, when

    def order_exists(self, client_order_id: str) -> bool:
        with self.session() as s:
            return s.get(m.Order, client_order_id) is not None

    # ---- snapshots -----------------------------------------------------------------------------
    def add_equity_snapshot(self, trade_id: str, **fields) -> None:
        self.add(m.EquitySnapshot, trade_id=trade_id, recorded_at=self.clock.now(), **fields)

    def add_position_snapshot(self, trade_id: str, leg: str, quantity: Decimal, mark: Decimal | None,
                              exposure: Decimal) -> None:
        self.add(m.PositionSnapshot, trade_id=trade_id, leg=leg, quantity=quantity, mark_price=mark,
                 exposure_usd=exposure, recorded_at=self.clock.now())

    def add_funding_payment(self, trade_id: str, venue: str, symbol: str, when: datetime, rate: Decimal,
                            notional: Decimal, expected: Decimal, actual: Decimal | None) -> None:
        self.add(m.FundingPayment, trade_id=trade_id, venue=venue, symbol=symbol, timestamp=when, rate=rate,
                 notional=notional, expected_payment=expected, actual_payment=actual,
                 difference=None if actual is None else actual - expected)

    def funding_payments(self, trade_id: str) -> list[m.FundingPayment]:
        with self.session() as s:
            return list(s.scalars(select(m.FundingPayment).where(m.FundingPayment.trade_id == trade_id)))

    def add_live_funding(self, trade_id: str, role: str, venue: str, symbol: str,
                         when: datetime, amount: Decimal, reference: str, existing_payment_id: int | None = None) -> None:
        """Transaction-id deduplication and any post-close P&L correction are one transaction."""
        with self.session() as s:
            trade = s.get(m.Trade, trade_id)
            ctx = dict(trade.context or {})
            refs = {k: list(v) for k, v in ctx.get("live_funding_refs", {}).items()}
            if reference in refs.get(role, []):
                return
            refs.setdefault(role, []).append(reference)
            ctx["live_funding_refs"] = refs
            payment_ids = {k: dict(v) for k, v in ctx.get("live_funding_payment_ids", {}).items()}
            if existing_payment_id is not None:
                old = s.get(m.FundingPayment, existing_payment_id)
                if (old is None or old.trade_id != trade_id or old.venue != venue
                        or m.as_utc(old.timestamp) != when or old.actual_payment != amount):
                    raise ValueError("legacy funding reference does not match the saved payment")
                payment_ids.setdefault(role, {})[reference] = old.id
                ctx["live_funding_payment_ids"] = payment_ids
                trade.context = ctx
                return  # adopt an old timestamp-only payment, do not book it a second time
            payment = m.FundingPayment(trade_id=trade_id, venue=venue, symbol=symbol, timestamp=when,
                                       rate=Decimal(0), notional=Decimal(0), expected_payment=amount,
                                       actual_payment=amount, difference=Decimal(0))
            s.add(payment)
            s.flush()
            payment_ids.setdefault(role, {})[reference] = payment.id
            ctx["live_funding_payment_ids"] = payment_ids
            trade.context = ctx
            if trade.state == "CLOSED":
                pnl = dict(trade.pnl)
                for key, delta in (("funding_pnl", amount), ("total_realized_pnl", amount),
                                   ("funding_received", max(amount, Decimal(0))),
                                   ("funding_paid", max(-amount, Decimal(0)))):
                    pnl[key] = str(Decimal(pnl.get(key, "0")) + delta)
                trade.pnl = pnl
                s.add(m.AuditLog(trade_id=trade_id, kind="late_funding_reconciled",
                                data={"leg": role, "reference": reference, "amount": str(amount)},
                                recorded_at=self.clock.now()))

    def pending_funding_reconciliations(self, run_mode: str) -> list[m.Trade]:
        with self.session() as s:
            return list(s.scalars(select(m.Trade).where(m.Trade.state == "CLOSED", m.Trade.run_mode == run_mode,
                m.Trade.context["funding_reconciliation"]["status"].as_string() == "pending")))

    def close_trade(self, trade_id: str, pnl: dict, reason: str | None, max_delta: Decimal,
                    context_updates: dict) -> None:
        """A crash cannot leave a CLOSED trade without its final ledger or settlement work."""
        with self.session() as s:
            trade = s.get(m.Trade, trade_id)
            previous = TradeState(trade.state)
            if previous is not TradeState.CLOSED:
                check_transition(previous, TradeState.CLOSED)
                s.add(m.AuditLog(trade_id=trade_id, kind="state_transition", recorded_at=self.clock.now(),
                                data={"from": previous.value, "to": "CLOSED", "reason": reason or "closed"}))
            trade.state, trade.closed_at = "CLOSED", self.clock.now()
            trade.pnl, trade.exit_reason, trade.max_delta_imbalance_usd = _json_safe(pnl), reason, max_delta
            trade.context = {**(trade.context or {}), **_json_safe(context_updates)}

    def funding_observations(self, trade_id: str) -> list[m.ZeroDeltaObservation]:
        """Discovery history frozen when this trade was admitted."""
        with self.session() as s:
            return list(s.scalars(select(m.ZeroDeltaObservation)
                                 .where(m.ZeroDeltaObservation.trade_id == trade_id)
                                 .order_by(m.ZeroDeltaObservation.timestamp)))

    # ---- paper accounts ------------------------------------------------------------------------
    def save_paper_account(self, key: str, state: dict) -> None:
        with self.session() as s:
            row = s.get(m.PaperAccount, key)
            if row is None:
                s.add(m.PaperAccount(venue_key=key, state=_json_safe(state), updated_at=self.clock.now()))
            else:
                row.state, row.updated_at = _json_safe(state), self.clock.now()

    def load_paper_account(self, key: str) -> dict | None:
        with self.session() as s:
            row = s.get(m.PaperAccount, key)
            return None if row is None else dict(row.state)

    # ---- execution ownership (section 52) ------------------------------------------------------
    def acquire_lease(self, trade_id: str, owner: str, ttl_seconds: int = 60) -> bool:
        """Compare-and-set: succeeds if unowned, already ours, or the previous lease expired."""
        now = self.clock.now()
        with self.session() as s:
            result = s.execute(
                update(m.Trade).where(
                    m.Trade.id == trade_id,
                    (m.Trade.owner.is_(None)) | (m.Trade.owner == owner) | (m.Trade.lease_expires_at < now),
                ).values(owner=owner, lease_expires_at=now + timedelta(seconds=ttl_seconds)))
            return result.rowcount == 1

    def release_lease(self, trade_id: str, owner: str) -> None:
        with self.session() as s:
            s.execute(update(m.Trade).where(m.Trade.id == trade_id, m.Trade.owner == owner)
                      .values(owner=None, lease_expires_at=None))

    # ---- audit reads ---------------------------------------------------------------------------
    def audit_for(self, trade_id: str) -> list[m.AuditLog]:
        with self.session() as s:
            return list(s.scalars(select(m.AuditLog).where(m.AuditLog.trade_id == trade_id).order_by(m.AuditLog.id)))

    def alerts(self, kind: str | None = None) -> list[m.Alert]:
        with self.session() as s:
            q = select(m.Alert).order_by(m.Alert.id)
            if kind:
                q = q.where(m.Alert.kind == kind)
            return list(s.scalars(q))

    def risk_events(self, trade_id: str) -> list[m.RiskEvent]:
        with self.session() as s:
            return list(s.scalars(select(m.RiskEvent).where(m.RiskEvent.trade_id == trade_id).order_by(m.RiskEvent.id)))


    # ---- reads for the dashboard --------------------------------------------------------------
    def recent_decisions(self, limit: int = 60) -> list[m.StrategyDecision]:
        with self.session() as s:
            return list(s.scalars(select(m.StrategyDecision).order_by(m.StrategyDecision.id.desc()).limit(limit)))

    def recent_alerts(self, limit: int = 40) -> list[m.Alert]:
        with self.session() as s:
            return list(s.scalars(select(m.Alert).order_by(m.Alert.id.desc()).limit(limit)))

    def recent_risk_events(self, limit: int = 30) -> list[m.RiskEvent]:
        with self.session() as s:
            return list(s.scalars(select(m.RiskEvent).order_by(m.RiskEvent.id.desc()).limit(limit)))

    def equity_series(self, trade_id: str, limit: int = 400) -> list[m.EquitySnapshot]:
        with self.session() as s:
            rows = list(s.scalars(select(m.EquitySnapshot).where(m.EquitySnapshot.trade_id == trade_id)
                                  .order_by(m.EquitySnapshot.id.desc()).limit(limit)))
        return rows[::-1]

    def prune_discovery(self, keep_hours: int = 72, keep_batch_days: int = SUMMARY_BATCH_KEEP_DAYS,
                        keep_snapshot_days: int = EQUITY_SNAPSHOT_KEEP_DAYS) -> None:
        """Drop old per-scan discovery rows, old summary batches and old equity snapshots.

        Trades, decisions and selections are never pruned. The week-later assessment needs a batch for 7 days + 1 h, and
        the dashboard reads only the latest 400 snapshots of a trade, so neither of the other two is needed for long.
        """
        from datetime import timedelta
        from sqlalchemy import delete
        now = self.clock.now()
        cutoff = now - timedelta(hours=keep_hours)
        with self.session() as s:
            s.execute(delete(m.ZeroDeltaMarket).where(m.ZeroDeltaMarket.received_at < cutoff))
            s.execute(delete(m.ZeroDeltaHistory).where(m.ZeroDeltaHistory.recorded_at < cutoff))
            s.execute(delete(m.ZeroDeltaProviderEvent).where(m.ZeroDeltaProviderEvent.recorded_at < cutoff))
            s.execute(delete(m.EquitySnapshot)
                      .where(m.EquitySnapshot.recorded_at < now - timedelta(days=keep_snapshot_days)))
        # Summary batches are ~2.3 MB each: one per transaction, so no other writer waits behind a long delete
        # (2026-11-13: deleting two days of them in one statement held the write lock for close to a minute).
        with self.session() as s:
            old = list(s.scalars(select(m.ZeroDeltaSummaryBatch.id)
                                 .where(m.ZeroDeltaSummaryBatch.as_of < now - timedelta(days=keep_batch_days))))
        for batch_id in old:
            with self.session() as s:
                s.execute(delete(m.ZeroDeltaSummaryBatch).where(m.ZeroDeltaSummaryBatch.id == batch_id))

    def latest_selection(self) -> dict:
        """The most recent saved selection, rebuilt from the database (empty dict if none).

        Forward-trial statuses live in their own small record (see set_selection_forward) and are laid over it.
        """
        saved = self.get_kv("last_selection")
        if saved:
            out = {**saved, "from_database": True}
            forward = self.get_kv(SELECTION_FORWARD_KEY) or {}
            if forward.get("at") == out.get("at"):
                for kind in ("overall", "tradable"):
                    out[kind] = [{**row, "forward": forward["rows"][key]}
                                 if (key := selection_key(row)) in forward.get("rows", {}) else row
                                 for row in out.get(kind, [])]
            return out
        with self.session() as s:
            last = s.scalar(select(func.max(m.Selection.run_at)))
            if last is None:
                return {}
            rows = list(s.scalars(select(m.Selection).where(m.Selection.run_at == last)
                                  .order_by(m.Selection.kind, m.Selection.rank)))
        out: dict = {"at": _iso_utc(last), "overall": [], "tradable": [], "from_database": True}
        for r in rows:
            out[r.kind].append(r.detail)
        out["count"] = max(len(out["overall"]), len(out["tradable"]))
        return out

    def set_selection_forward(self, selection_at: str | None, rows: dict[str, dict]) -> None:
        """The forward-trial status of each pick of the current selection: a few hundred bytes.

        Audit 2026-11-13 (M3): every status change rewrote the whole 1.78 MB selection, once a minute per waiting pick.
        """
        self.set_kv(SELECTION_FORWARD_KEY, {"at": selection_at, "rows": rows})

    def selections_migrated(self) -> bool:
        return (self.get_kv(SELECTIONS_MIGRATION_KEY) or {}).get("status") == "done"

    def due_selections(self, limit: int = 200) -> list[m.Selection]:
        """Saved picks whose week-later window has passed and that have no assessment yet.

        An indexed join on selection_scores: no selection JSON is parsed to find them (audit 2026-11-13, C1: the
        JSON_EXTRACT scan this replaced froze the event loop for minutes every sweep). Nothing is due until the
        one-time migration of older picks has finished, so a pick scored before it can never be scored twice.
        """
        if not self.selections_migrated():
            return []
        cutoff = self.clock.now() - timedelta(days=7, hours=1)
        with self.session() as s:
            q = (select(m.Selection)
                 .outerjoin(m.SelectionScore, m.SelectionScore.selection_id == m.Selection.id)
                 .where(m.Selection.run_at <= cutoff, m.SelectionScore.selection_id.is_(None))
                 .order_by(m.Selection.id).limit(limit))
            return list(s.scalars(q))

    def score_selection(self, selection_id: int, result: dict) -> None:
        """Record a pick's assessment once; the large frozen selection row is never rewritten."""
        with self.session() as s:
            row = s.get(m.SelectionScore, selection_id)
            status = str(result.get("status") or "scored")[:16]
            if row is None:
                s.add(m.SelectionScore(selection_id=selection_id, status=status, scored_at=self.clock.now(),
                                       result=_json_safe(result)))
            else:
                row.status, row.scored_at, row.result = status, self.clock.now(), _json_safe(result)

    def selection_track_record(self, limit: int = 60) -> list[dict]:
        """Assessed picks, newest first. `kind` is the pick's list (overall | tradable); `score_kind` is the kind of
        assessment. Audit 2026-11-13: the assessment's own "kind" used to overwrite the pick's, so the dashboard's
        tradable track record never showed a scored pick."""
        if not self.selections_migrated():
            return self._legacy_track_record(limit)
        with self.session() as s:
            rows = s.execute(
                select(m.Selection.id, m.Selection.run_at, m.Selection.kind, m.Selection.asset, m.Selection.long_venue,
                       m.Selection.short_venue, m.Selection.score_apr, m.SelectionScore.result)
                .join(m.SelectionScore, m.SelectionScore.selection_id == m.Selection.id)
                .order_by(m.Selection.id.desc()).limit(limit)).all()
            self._load_pick_week(s, [row[0] for row in rows])
        out = []
        for sid, run_at, kind, asset, long_venue, short_venue, score_apr, result in rows:
            result = dict(result or {})
            score_kind = result.pop("kind", None)
            out.append({**result, "id": sid, "picked_at": _iso_utc(run_at), "kind": kind, "score_kind": score_kind,
                        "asset": asset, "long": long_venue, "short": short_venue, "score_apr": float(score_apr),
                        "predicted": self._pick_week.get(sid)})
        return out

    def _load_pick_week(self, s: Session, ids: list[int]) -> None:
        """The pick-week estimate beside each week-later result: the pick's own replay, frozen when it was picked
        (final check 2026-11-19: the track record's column was always n/a). A pick never changes, so its large JSON
        is read once per process, never on each dashboard refresh (audit 2026-11-13, C1/M2)."""
        missing = [sid for sid in ids if sid not in self._pick_week]
        if not missing:
            return
        found = dict(s.execute(select(m.Selection.id, m.Selection.detail["simulation"]["net"].as_float())
                               .where(m.Selection.id.in_(missing))).all())
        for sid in missing:
            net = found.get(sid)
            self._pick_week[sid] = None if net is None else {"net": net}

    def _legacy_track_record(self, limit: int) -> list[dict]:
        """Until the one-time migration has finished, assessments are read where they used to be (inside each saved
        pick's JSON: the old, slow scan). Nothing new is assessed meanwhile, because nothing is due yet."""
        with self.session() as s:
            rows = s.scalars(select(m.Selection).where(
                m.Selection.detail["forward_score"].as_string().is_not(None))
                .order_by(m.Selection.id.desc()).limit(limit)).all()
            out = []
            for r in rows:
                score = dict(r.detail["forward_score"])
                score_kind = score.pop("kind", None)
                net = (r.detail.get("simulation") or {}).get("net")
                out.append({**score, "id": r.id, "picked_at": _iso_utc(r.run_at), "kind": r.kind,
                            "score_kind": score_kind, "asset": r.asset, "long": r.long_venue,
                            "short": r.short_venue, "score_apr": float(r.score_apr),
                            "predicted": None if net is None else {"net": float(net)}})
        return out

    def migrate_selections_step(self, max_rows: int = 10) -> bool:
        """Convert the next few saved picks made before selection_scores existed. True when everything is done.

        Each pick's assessment (if any) is copied to selection_scores and its evidence is rewritten in the lossless
        compact form. Picks saved before frozen pairs existed can never be assessed and are recorded as unavailable.
        Small batches keep every write transaction short while the bot runs; progress survives a restart.
        """
        from app.persistence.evidence import compact, expand, sample_counts
        with self.session() as s:
            kv = s.get(m.KeyValue, SELECTIONS_MIGRATION_KEY)
            state = dict(kv.value) if kv is not None else {}
            if state.get("status") == "done":
                return True
            if "end_id" not in state:
                state = {"status": "running", "end_id": s.scalar(select(func.max(m.Selection.id))) or 0,
                         "next_id": 1, "compacted": 0, "scores": 0, "started_at": self.clock.now().isoformat()}
            rows = list(s.scalars(select(m.Selection)
                                  .where(m.Selection.id >= state["next_id"], m.Selection.id <= state["end_id"])
                                  .order_by(m.Selection.id).limit(max_rows)))
            scored = {sid for sid in s.scalars(select(m.SelectionScore.selection_id).where(
                m.SelectionScore.selection_id.in_([r.id for r in rows])))} if rows else set()
            for row in rows:
                detail = dict(row.detail or {})
                score = detail.get("forward_score")
                if row.id not in scored and (score is not None or not detail.get("pair")):
                    if score is None:
                        score = {"status": "unavailable", "reason": "saved before frozen pairs were recorded"}
                    try:
                        at = datetime.fromisoformat(str(score["scored_at"]))
                    except (KeyError, ValueError):
                        at = self.clock.now()
                    s.add(m.SelectionScore(selection_id=row.id, status=str(score.get("status") or "scored")[:16],
                                           scored_at=at, result=score))
                    state["scores"] += 1
                evidence = detail.get("funding_evidence")
                if "funding_evidence_format" not in detail and evidence:
                    packed = compact(evidence)
                    if packed is not None:
                        # The same pick saved in both lists of one sweep carries identical evidence: verified equal,
                        # the second copy becomes a pointer to the first (still lossless).
                        twin = s.scalar(select(m.Selection).where(
                            m.Selection.id < row.id, m.Selection.run_at == row.run_at, m.Selection.asset == row.asset,
                            m.Selection.long_venue == row.long_venue, m.Selection.short_venue == row.short_venue,
                        ).order_by(m.Selection.id).limit(1))
                        twin_detail = (twin.detail or {}) if twin is not None else {}
                        if twin is not None and twin_detail.get("funding_evidence") and expand(twin_detail) == evidence:
                            row.detail = {**{k: v for k, v in detail.items() if k != "funding_evidence"},
                                          "funding_evidence_in": f"selection {twin.id}",
                                          "evidence_samples": sample_counts(detail)}
                            state["deduplicated"] = state.get("deduplicated", 0) + 1
                        else:
                            row.detail = {**detail, **packed, "evidence_samples": sample_counts(detail)}
                            state["compacted"] += 1
            state["next_id"] = (rows[-1].id + 1) if rows else state["end_id"] + 1
            if state["next_id"] > state["end_id"]:
                state.update(status="done", finished_at=self.clock.now().isoformat())
            if kv is None:
                s.add(m.KeyValue(key=SELECTIONS_MIGRATION_KEY, value=state, updated_at=self.clock.now()))
            else:
                kv.value, kv.updated_at = state, self.clock.now()
        self._kv_cache[SELECTIONS_MIGRATION_KEY] = state
        return state["status"] == "done"

    # ---- light reads: the dashboard and the entry guards run them every few seconds ---------------
    def state_transitions_by_trade(self) -> dict[str, list[tuple[str, datetime]]]:
        """trade id -> [(state entered, when)], oldest first: one query instead of one per trade."""
        out: dict[str, list[tuple[str, datetime]]] = {}
        with self.session() as s:
            for trade_id, data, at in s.execute(
                    select(m.AuditLog.trade_id, m.AuditLog.data, m.AuditLog.recorded_at)
                    .where(m.AuditLog.kind == "state_transition").order_by(m.AuditLog.id)):
                if trade_id is not None:
                    out.setdefault(trade_id, []).append(((data or {}).get("to"), at))
        return out

    def entry_notional_by_trade(self) -> dict[str, Decimal]:
        """trade id -> the larger leg's filled entry notional (USD), from its non-reduce-only orders."""
        legs: dict[tuple[str, str], Decimal] = {}
        with self.session() as s:
            for trade_id, leg, qty, price in s.execute(
                    select(m.Order.trade_id, m.Order.leg, m.Order.filled_quantity, m.Order.average_fill_price)
                    .where(m.Order.reduce_only.is_(False))):
                if qty and price:
                    legs[(trade_id, leg)] = legs.get((trade_id, leg), Decimal(0)) + qty * price
        out: dict[str, Decimal] = {}
        for (trade_id, _), notional in legs.items():
            out[trade_id] = max(out.get(trade_id, Decimal(0)), notional)
        return out

    def fills_for(self, trade_id: str) -> list[m.Fill]:
        with self.session() as s:
            return list(s.scalars(select(m.Fill).where(m.Fill.trade_id == trade_id).order_by(m.Fill.id)))

    def closed_trade_outcomes(self, run_mode: str) -> list[dict]:
        """Closed trades as the entry guards need them, without loading each trade's ~14 KB context."""
        with self.session() as s:
            rows = s.execute(
                select(m.Trade.id, m.Trade.asset, m.Trade.run_mode, m.Trade.state, m.Trade.opened_at, m.Trade.closed_at,
                       m.Trade.context["shadow"].as_boolean(), m.Trade.context["manual"].as_boolean(),
                       m.Trade.pnl["total_realized_pnl"].as_string())
                .where(m.Trade.state == "CLOSED", m.Trade.run_mode == run_mode)).all()
        return [{"id": tid, "asset": asset, "run_mode": mode, "state": state, "opened_at": opened, "closed_at": closed,
                 "shadow": bool(shadow), "manual": bool(manual), "total_realized_pnl": total}
                for tid, asset, mode, state, opened, closed, shadow, manual, total in rows]

    def all_funding_payments(self) -> list[m.FundingPayment]:
        with self.session() as s:
            return list(s.scalars(select(m.FundingPayment).order_by(m.FundingPayment.timestamp)))

    def trade_legs(self, trade_id: str) -> list[m.TradeLeg]:
        with self.session() as s:
            return list(s.scalars(select(m.TradeLeg).where(m.TradeLeg.trade_id == trade_id)))

    def all_slices(self, trade_id: str) -> list[m.TwapSlice]:
        with self.session() as s:
            return list(s.scalars(select(m.TwapSlice).where(m.TwapSlice.trade_id == trade_id)
                                  .order_by(m.TwapSlice.phase, m.TwapSlice.slice_index)))

    # ---- outage handling ----------------------------------------------------------------------
    @property
    def backlog_size(self) -> int:
        return len(self._backlog)

    def flush_backlog(self) -> bool:
        """Replay buffered writes in order. Returns True when nothing is left."""
        if self._flushing or not self._backlog:
            return not self._backlog
        self._flushing = True
        try:
            while self._backlog:
                fn, args, kwargs = self._backlog[0]
                try:
                    fn(self, *args, **kwargs)
                except DB_OUTAGE_ERRORS:
                    self.db_ok = False
                    return False
                except Exception:  # noqa: BLE001 - a write that no longer applies must not wedge the replay
                    log.exception("dropping a buffered write that failed on replay: %s", getattr(fn, "__name__", fn))
                self._backlog.pop(0)
            self.db_ok = True
            return True
        finally:
            self._flushing = False


def _resilient(fn, default=None, *, buffer=True):
    """Wrap a write method: on a connection failure buffer it and return `default` instead of raising."""

    @functools.wraps(fn)
    def inner(self: Repository, *args, **kwargs):
        if self._backlog and not self._flushing:
            self.flush_backlog()
        try:
            result = fn(self, *args, **kwargs)
            if not self._backlog:
                self.db_ok = True
            return result
        except DB_OUTAGE_ERRORS as exc:
            if self.db_ok:
                log.error("database unavailable (%s): buffering writes, trading continues", type(exc).__name__)
            self.db_ok = False
            if buffer and len(self._backlog) < MAX_BACKLOG:
                self._backlog.append((fn, args, kwargs))
            return default() if callable(default) else default

    return inner


_ORIGINAL_SET_KV = Repository.set_kv
_ORIGINAL_GET_KV = Repository.get_kv


def _set_kv(self: Repository, key: str, value: dict) -> None:
    self._kv_cache[key] = _json_safe(value)
    _ORIGINAL_SET_KV(self, key, value)


def _get_kv(self: Repository, key: str) -> dict | None:
    try:
        value = _ORIGINAL_GET_KV(self, key)
        if value is not None:
            self._kv_cache[key] = value
        return value
    except DB_OUTAGE_ERRORS:
        self.db_ok = False
        return self._kv_cache.get(key)


Repository.set_kv = _resilient(_set_kv)  # type: ignore[method-assign]
Repository.get_kv = _get_kv  # type: ignore[method-assign]
for _name in ("record", "record_many", "save_summary_batch", "audit", "add_decision", "mark_alert_delivered", "add_risk_event", "add_provider_event", "update_trade",
              "merge_context", "upsert_leg", "record_slice", "upsert_order", "add_fill", "upsert_fill_total", "add_equity_snapshot",
              "add_position_snapshot", "add_funding_payment", "add_live_funding", "close_trade", "save_paper_account", "release_lease", "set_state"):
    setattr(Repository, _name, _resilient(getattr(Repository, _name)))
Repository.add_alert = _resilient(Repository.add_alert, default=-1)  # type: ignore[method-assign]
Repository.acquire_lease = _resilient(Repository.acquire_lease, default=True, buffer=False)  # type: ignore[method-assign]

__all__ = ["Repository", "InvalidTransition", "DB_OUTAGE_ERRORS"]
