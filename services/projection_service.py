from datetime import date, timedelta
from typing import Optional
from db import get_db
from services.balance_service import (
    filter_in_scope_events,
    get_in_scope_account_ids,
    get_starting_balance,
)
from services.forecast_service import (
    get_active_recurring_events,
    get_occurrences_between,
    get_occurrences_in_window,
)
from models.projection_dto import DailyProjection, ProjectionResult

# A4: unconsumed allow_consume occurrences in [today - N, today - 1] are
# carried forward onto today's bucket instead of silently dropping out.
OVERDUE_LOOKBACK_DAYS = 10


def _is_consumed(event_id: int, occ_date: date, consumed_map: dict) -> bool:
    """Return True if a transaction linked to event_id exists within ±3 days of occ_date."""
    tx_dates = consumed_map.get(event_id, [])
    for tx_date in tx_dates:
        if abs((tx_date - occ_date).days) <= 3:
            return True
    return False


def find_overdue_occurrences(events, consumed_map: dict, today: date) -> list:
    """Unconsumed allow_consume occurrences due in [today - OVERDUE_LOOKBACK_DAYS, today - 1].

    Pure. Returns [{event_id, name, amount, due_date}] sorted by due date.
    Variable-spend events (allow_consume = FALSE) are never carried. Only
    outflows (amount < 0) are carried: an unlinked paycheck (e.g. net pay off
    the template by more than the event's link tolerance) must not inflate
    Safe-to-Spend with income that may already be in the bank balance.
    """
    start = today - timedelta(days=OVERDUE_LOOKBACK_DAYS)
    end = today - timedelta(days=1)
    overdue = []
    for event in events:
        if not event.get('allow_consume', True) or event['amount'] >= 0:
            continue
        event_id = int(event['id'])
        for occ in get_occurrences_between(event, start, end):
            if _is_consumed(event_id, occ, consumed_map):
                continue
            overdue.append({
                'event_id': event_id,
                'name': event['name'],
                'amount': event['amount'],
                'due_date': occ,
            })
    overdue.sort(key=lambda o: (o['due_date'], o['name']))
    return overdue


def calculate_two_week_projection(as_of_date: Optional[date] = None, days: int = 14) -> ProjectionResult:
    """Deterministic N-day projection as defined by DA v1.1, scoped per DA v1.2.

    Pure function of ledger state, balance snapshots, recurring templates,
    account scope flags, and an optional reference date.
    Starting balance and recurring events come only from accounts with
    include_in_safe_to_spend = TRUE (DA v1.2 #3, #5).
    If ``as_of_date`` is not provided, defaults to ``date.today()``.
    ``days`` controls the forecast window length (default 14).
    No writes, no side effects, inclusive window definition.
    """
    today = as_of_date if as_of_date is not None else date.today()
    end_date = today + timedelta(days=days)

    # --- starting balance: bank snapshot or ledger sum, in-scope accounts only ---
    balances = get_starting_balance()
    starting_balance = balances["total"]
    in_scope_ids = get_in_scope_account_ids(balances)

    # --- fetch active recurring templates and consumed transactions ---
    conn = get_db()
    try:
        events = filter_in_scope_events(get_active_recurring_events(conn), in_scope_ids)

        # Transactions linked to recurring events, from the start of the overdue
        # lookback through the end of the window (±3 day buffer each side)
        consumed_rows = conn.execute("""
            SELECT recurring_event_id, date
            FROM transactions
            WHERE recurring_event_id IS NOT NULL
              AND date BETWEEN ? AND ?
        """, [today - timedelta(days=OVERDUE_LOOKBACK_DAYS + 3), end_date + timedelta(days=3)]).fetchall()
    finally:
        conn.close()

    # Build consumed map: {event_id: [date, ...]}
    consumed_map: dict = {}
    for event_id, tx_date in consumed_rows:
        consumed_map.setdefault(int(event_id), []).append(tx_date)

    # --- prepare daily buckets ---
    daily_deltas = {}
    daily_events = {}
    iter_day = today
    while iter_day <= end_date:
        daily_deltas[iter_day] = 0.0
        daily_events[iter_day] = []
        iter_day += timedelta(days=1)

    total_upcoming = 0.0

    # Overdue bills (A4): apply on today's bucket, once each.
    overdue = find_overdue_occurrences(events, consumed_map, today)
    for item in overdue:
        daily_deltas[today] += item['amount']
        daily_events[today].append({
            'name': item['name'],
            'amount': item['amount'],
            'overdue': True,
            'due_date': item['due_date'],
        })
        total_upcoming += item['amount']

    for event in events:
        allow_consume = event.get('allow_consume', True)
        occurrences = get_occurrences_in_window(event, today, window_days=days)
        for occ in occurrences:
            if allow_consume and _is_consumed(int(event['id']), occ, consumed_map):
                continue
            daily_deltas[occ] += event['amount']
            daily_events[occ].append({'name': event['name'], 'amount': event['amount']})
            total_upcoming += event['amount']

    # --- build timeline ---
    timeline = []
    running = starting_balance
    for d in sorted(daily_deltas.keys()):
        running += daily_deltas[d]
        timeline.append(DailyProjection(date=d, projected_balance=running, events=daily_events[d]))

    safe_to_spend = starting_balance + total_upcoming

    return ProjectionResult(
        start_date=today,
        end_date=end_date,
        starting_balance=starting_balance,
        timeline=timeline,
        safe_to_spend=safe_to_spend,
        overdue=overdue,
    )
