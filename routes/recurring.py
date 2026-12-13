import csv
import io

from fastapi import APIRouter, HTTPException
from fastapi.responses import HTMLResponse, StreamingResponse
from pydantic import BaseModel

from services.recurring_service import (
    add_recurring_event,
    edit_recurring_event,
    get_recurring_events,
    remove_recurring_event,
    toggle_recurring_event_active,
)

router = APIRouter()


class RecurringAddRequest(BaseModel):
    account_id: int
    name: str
    amount: float
    category: str | None = None
    frequency: str
    day_of_month: int | None = None
    anchor_date: str
    active: bool = True
    amount_tolerance_pct: float | None = None


class RecurringToggleRequest(BaseModel):
    active: bool


class RecurringEditRequest(BaseModel):
    account_id: int
    name: str
    amount: float
    category: str | None = None
    frequency: str
    day_of_month: int | None = None
    anchor_date: str
    active: bool = True


@router.get("/recurring", response_class=HTMLResponse)
def recurring_page():
    return """
    <!DOCTYPE html>
    <html>
    <head>
        <title>Recurring Events</title>
        <style>
            :root {
                --bg-main: #2F2F2F;
                --bg-card: #3A3A3A;
                --bg-card-hover: #444444;
                --border-default: #505050;
                --text-primary: #F2F2F2;
                --text-secondary: #C8C8C8;
                --text-muted: #9A9A9A;
                --color-income: #3FB950;
                --color-expense: #F85149;
                --color-budget: #58A6FF;
                --color-warning: #F2CC60;
            }

            body {
                font-family: Inter, -apple-system, BlinkMacSystemFont, 'Segoe UI', Arial, sans-serif;
                padding: 32px;
                background: var(--bg-main);
                color: var(--text-primary);
                margin: 0;
            }

            h2 {
                font-size: 28px;
                margin: 0 0 32px 0;
                color: var(--text-primary);
            }

            h3 {
                font-size: 16px;
                margin: 0 0 16px 0;
                color: var(--text-primary);
                font-weight: 600;
            }

            p, label {
                color: var(--text-secondary);
                font-size: 12px;
            }

            .card {
                background: var(--bg-card);
                border: 1px solid var(--border-default);
                border-radius: 8px;
                padding: 16px;
                margin-bottom: 24px;
            }

            .form-grid {
                display: grid;
                grid-template-columns: repeat(2, minmax(240px, 1fr));
                gap: 12px;
            }

            .field {
                display: flex;
                flex-direction: column;
                gap: 6px;
            }

            input, select {
                padding: 8px;
                background: var(--bg-main);
                border: 1px solid var(--border-default);
                color: var(--text-primary);
                border-radius: 6px;
                font-size: 14px;
            }

            input:focus, select:focus {
                outline: none;
                border-color: var(--color-budget);
            }

            .checkbox-row {
                display: flex;
                align-items: center;
                gap: 8px;
                margin-top: 4px;
            }

            .checkbox-row label {
                font-size: 14px;
                color: var(--text-primary);
            }

            .checkbox-row input {
                width: auto;
                margin: 0;
            }

            button {
                padding: 8px 14px;
                cursor: pointer;
                background: var(--color-budget);
                color: white;
                border: none;
                border-radius: 6px;
                font-weight: 600;
                font-size: 14px;
            }

            button:hover {
                background: #6CB6FF;
            }

            .secondary-btn {
                background: var(--bg-card);
                border: 1px solid var(--border-default);
                color: var(--text-primary);
            }

            .secondary-btn:hover {
                background: var(--bg-card-hover);
            }

            .status {
                margin-top: 10px;
                min-height: 20px;
                font-size: 14px;
            }

            .status.success {
                color: var(--color-income);
            }

            .status.error {
                color: var(--color-expense);
            }

            table {
                border-collapse: collapse;
                width: 100%;
                background: var(--bg-card);
                margin-top: 16px;
            }

            th {
                color: var(--text-secondary);
                font-weight: 600;
                padding: 12px 10px;
                text-align: left;
                border-bottom: 1px solid var(--border-default);
                font-size: 14px;
            }

            td {
                border-bottom: 1px solid var(--border-default);
                padding: 10px;
                color: var(--text-primary);
                font-size: 14px;
                vertical-align: middle;
            }

            tbody tr:hover {
                background: var(--bg-card-hover);
            }

            a {
                color: var(--color-budget);
                text-decoration: none;
            }

            a:hover {
                text-decoration: underline;
            }

            .muted {
                color: var(--text-muted);
                margin-top: 8px;
                margin-bottom: 0;
            }

            @media (max-width: 900px) {
                .form-grid {
                    grid-template-columns: 1fr;
                }

                body {
                    padding: 16px;
                }
            }

            .export-btn {
                display: inline-block;
                padding: 8px 14px;
                background: var(--color-budget);
                color: white;
                border-radius: 6px;
                font-weight: 600;
                font-size: 14px;
                text-decoration: none;
            }

            .export-btn:hover {
                background: #6CB6FF;
                text-decoration: none;
            }

            .danger-btn {
                background: var(--color-expense);
            }

            .danger-btn:hover {
                background: #ff6b6b;
            }

            #editCard {
                display: none;
            }
        </style>
    </head>
    <body>
        <h2>Recurring Events</h2>
        <a href="/dashboard">Back to Dashboard</a>

        <div class="card">
            <h3>Add Recurring Event</h3>
            <p class="muted">Biweekly anchor date: choose any real occurrence date; we repeat every 14 days from it.</p>

            <div class="form-grid">
                <div class="field">
                    <label for="account_id">Account ID</label>
                    <input id="account_id" type="number" value="1" min="1" required>
                </div>
                <div class="field">
                    <label for="name">Name</label>
                    <input id="name" type="text" placeholder="Paycheck" required>
                </div>
                <div class="field">
                    <label for="amount">Amount</label>
                    <input id="amount" type="number" step="0.01" placeholder="2500.00" required>
                </div>
                <div class="field">
                    <label for="category">Category (optional)</label>
                    <input id="category" type="text" placeholder="Income">
                </div>
                <div class="field">
                    <label for="frequency">Frequency</label>
                    <select id="frequency">
                        <option value="monthly">monthly</option>
                        <option value="biweekly">biweekly</option>
                    </select>
                </div>
                <div class="field">
                    <label for="day_of_month">Day of Month (monthly only)</label>
                    <input id="day_of_month" type="number" min="1" max="31" placeholder="1-31">
                </div>
                <div class="field">
                    <label for="anchor_date">Anchor Date</label>
                    <input id="anchor_date" type="date" required>
                </div>
                <div class="field">
                    <label>Active</label>
                    <div class="checkbox-row">
                        <input id="active" type="checkbox" checked>
                        <label for="active">Enabled</label>
                    </div>
                </div>
            </div>

            <div style="margin-top: 12px;">
                <button id="addBtn" onclick="addRecurringEvent()">Add Recurring Event</button>
            </div>
            <div id="status" class="status"></div>
        </div>

        <div class="card" id="editCard">
            <h3>Edit Recurring Event</h3>
            <input type="hidden" id="edit_event_id">
            <div class="form-grid">
                <div class="field">
                    <label for="edit_account_id">Account ID</label>
                    <input id="edit_account_id" type="number" min="1" required>
                </div>
                <div class="field">
                    <label for="edit_name">Name</label>
                    <input id="edit_name" type="text" required>
                </div>
                <div class="field">
                    <label for="edit_amount">Amount</label>
                    <input id="edit_amount" type="number" step="0.01" required>
                </div>
                <div class="field">
                    <label for="edit_category">Category (optional)</label>
                    <input id="edit_category" type="text">
                </div>
                <div class="field">
                    <label for="edit_frequency">Frequency</label>
                    <select id="edit_frequency">
                        <option value="monthly">monthly</option>
                        <option value="biweekly">biweekly</option>
                    </select>
                </div>
                <div class="field">
                    <label for="edit_day_of_month">Day of Month (monthly only)</label>
                    <input id="edit_day_of_month" type="number" min="1" max="31">
                </div>
                <div class="field">
                    <label for="edit_anchor_date">Anchor Date</label>
                    <input id="edit_anchor_date" type="date" required>
                </div>
                <div class="field">
                    <label>Active</label>
                    <div class="checkbox-row">
                        <input id="edit_active" type="checkbox">
                        <label for="edit_active">Enabled</label>
                    </div>
                </div>
            </div>
            <div style="margin-top: 12px; display: flex; gap: 8px;">
                <button onclick="saveEdit()">Save Changes</button>
                <button class="secondary-btn" onclick="cancelEdit()">Cancel</button>
            </div>
            <div id="editStatus" class="status"></div>
        </div>

        <div class="card">
            <div style="display: flex; justify-content: space-between; align-items: center; margin-bottom: 16px;">
                <h3 style="margin: 0;">Existing Recurring Events</h3>
                <a href="/recurring/export" class="export-btn">📥 Export to CSV</a>
            </div>
            <table>
                <thead>
                    <tr>
                        <th>ID</th>
                        <th>Account</th>
                        <th>Name</th>
                        <th>Amount</th>
                        <th>Category</th>
                        <th>Frequency</th>
                        <th>Day</th>
                        <th>Anchor Date</th>
                        <th>Active</th>
                        <th>Actions</th>
                    </tr>
                </thead>
                <tbody id="eventsTable"></tbody>
            </table>
        </div>

        <script>
            function formatAmount(value) {
                const amount = Number(value || 0);
                const color = amount >= 0 ? 'var(--color-income)' : 'var(--color-expense)';
                return `<span style="color: ${color};">${amount.toFixed(2)}</span>`;
            }

            async function loadRecurringEvents() {
                const res = await fetch('/recurring/list');
                const data = await res.json();

                const tbody = document.getElementById('eventsTable');
                tbody.innerHTML = '';

                data.events.forEach(event => {
                    const toggleTarget = !event.active;
                    const btnText = event.active ? 'Set Inactive' : 'Set Active';
                    const row = `
                        <tr>
                            <td>${event.id}</td>
                            <td>${event.account_name || event.account_id}</td>
                            <td>${event.name}</td>
                            <td>${formatAmount(event.amount)}</td>
                            <td>${event.category || ''}</td>
                            <td>${event.frequency}</td>
                            <td>${event.day_of_month ?? ''}</td>
                            <td>${event.anchor_date || ''}</td>
                            <td>${event.active ? 'Yes' : 'No'}</td>
                            <td style="display: flex; gap: 6px; flex-wrap: wrap;">
                                <button class="secondary-btn" onclick="toggleRecurringEvent(${event.id}, ${toggleTarget})">${btnText}</button>
                                <button class="secondary-btn" onclick="openEdit(${JSON.stringify(event).replace(/"/g, '&quot;')})">Edit</button>
                                <button class="danger-btn" onclick="deleteRecurringEvent(${event.id})">Delete</button>
                            </td>
                        </tr>
                    `;
                    tbody.innerHTML += row;
                });
            }

            async function addRecurringEvent() {
                const payload = {
                    account_id: Number(document.getElementById('account_id').value),
                    name: document.getElementById('name').value,
                    amount: Number(document.getElementById('amount').value),
                    category: document.getElementById('category').value || null,
                    frequency: document.getElementById('frequency').value,
                    day_of_month: document.getElementById('day_of_month').value
                        ? Number(document.getElementById('day_of_month').value)
                        : null,
                    anchor_date: document.getElementById('anchor_date').value,
                    active: document.getElementById('active').checked,
                };

                const status = document.getElementById('status');
                status.className = 'status';

                try {
                    const res = await fetch('/recurring/add', {
                        method: 'POST',
                        headers: { 'Content-Type': 'application/json' },
                        body: JSON.stringify(payload),
                    });
                    const data = await res.json();

                    if (!res.ok) {
                        throw new Error(data.detail || 'Failed to add recurring event');
                    }

                    status.textContent = `Created recurring event #${data.id}`;
                    status.classList.add('success');

                    document.getElementById('name').value = '';
                    document.getElementById('amount').value = '';
                    document.getElementById('category').value = '';
                    document.getElementById('day_of_month').value = '';
                    document.getElementById('anchor_date').value = '';
                    document.getElementById('active').checked = true;

                    await loadRecurringEvents();
                } catch (err) {
                    status.textContent = err.message;
                    status.classList.add('error');
                }
            }

            async function toggleRecurringEvent(eventId, active) {
                try {
                    const res = await fetch(`/recurring/${eventId}/toggle`, {
                        method: 'POST',
                        headers: { 'Content-Type': 'application/json' },
                        body: JSON.stringify({ active }),
                    });
                    if (!res.ok) {
                        const data = await res.json();
                        throw new Error(data.detail || 'Toggle failed');
                    }
                    await loadRecurringEvents();
                } catch (err) {
                    const status = document.getElementById('status');
                    status.textContent = err.message;
                    status.className = 'status error';
                }
            }

            function openEdit(event) {
                document.getElementById('edit_event_id').value = event.id;
                document.getElementById('edit_account_id').value = event.account_id;
                document.getElementById('edit_name').value = event.name;
                document.getElementById('edit_amount').value = event.amount;
                document.getElementById('edit_category').value = event.category || '';
                document.getElementById('edit_frequency').value = event.frequency;
                document.getElementById('edit_day_of_month').value = event.day_of_month ?? '';
                document.getElementById('edit_anchor_date').value = event.anchor_date || '';
                document.getElementById('edit_active').checked = event.active;
                document.getElementById('editStatus').textContent = '';
                document.getElementById('editStatus').className = 'status';
                document.getElementById('editCard').style.display = 'block';
                document.getElementById('editCard').scrollIntoView({ behavior: 'smooth', block: 'start' });
            }

            function cancelEdit() {
                document.getElementById('editCard').style.display = 'none';
            }

            async function saveEdit() {
                const eventId = document.getElementById('edit_event_id').value;
                const payload = {
                    account_id: Number(document.getElementById('edit_account_id').value),
                    name: document.getElementById('edit_name').value,
                    amount: Number(document.getElementById('edit_amount').value),
                    category: document.getElementById('edit_category').value || null,
                    frequency: document.getElementById('edit_frequency').value,
                    day_of_month: document.getElementById('edit_day_of_month').value
                        ? Number(document.getElementById('edit_day_of_month').value)
                        : null,
                    anchor_date: document.getElementById('edit_anchor_date').value,
                    active: document.getElementById('edit_active').checked,
                };

                const editStatus = document.getElementById('editStatus');
                editStatus.className = 'status';

                try {
                    const res = await fetch(`/recurring/${eventId}/edit`, {
                        method: 'POST',
                        headers: { 'Content-Type': 'application/json' },
                        body: JSON.stringify(payload),
                    });
                    const data = await res.json();
                    if (!res.ok) {
                        throw new Error(data.detail || 'Failed to save changes');
                    }
                    editStatus.textContent = 'Saved.';
                    editStatus.classList.add('success');
                    document.getElementById('editCard').style.display = 'none';
                    await loadRecurringEvents();
                } catch (err) {
                    editStatus.textContent = err.message;
                    editStatus.classList.add('error');
                }
            }

            async function deleteRecurringEvent(eventId) {
                if (!confirm(`Delete recurring event #${eventId}? This cannot be undone.`)) return;
                try {
                    const res = await fetch(`/recurring/${eventId}`, { method: 'DELETE' });
                    if (!res.ok) {
                        const data = await res.json();
                        throw new Error(data.detail || 'Delete failed');
                    }
                    await loadRecurringEvents();
                } catch (err) {
                    const status = document.getElementById('status');
                    status.textContent = err.message;
                    status.className = 'status error';
                }
            }

            loadRecurringEvents();
        </script>
    </body>
    </html>
    """


@router.get("/recurring/list")
def recurring_list():
    return get_recurring_events(include_inactive=True)


@router.post("/recurring/add")
def recurring_add(payload: RecurringAddRequest):
    try:
        new_id = add_recurring_event(payload.model_dump())
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return {"success": True, "id": new_id}


@router.post("/recurring/{event_id}/toggle")
def recurring_toggle(event_id: int, payload: RecurringToggleRequest):
    toggle_recurring_event_active(event_id=event_id, active=payload.active)
    return {"success": True}


@router.post("/recurring/{event_id}/edit")
def recurring_edit(event_id: int, payload: RecurringEditRequest):
    try:
        edit_recurring_event(event_id, payload.model_dump())
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return {"success": True}


@router.delete("/recurring/{event_id}")
def recurring_delete(event_id: int):
    remove_recurring_event(event_id)
    return {"success": True}


@router.get("/recurring/export")
def recurring_export():
    """Export all recurring events as a CSV download."""
    data = get_recurring_events(include_inactive=True)
    events = data["events"]

    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(["account_id", "name", "amount", "category", "frequency", "day_of_month", "anchor_date", "active"])
    for event in events:
        writer.writerow([
            event["account_id"],
            event["name"],
            event["amount"],
            event["category"] or "",
            event["frequency"],
            event["day_of_month"] if event["day_of_month"] is not None else "",
            event["anchor_date"] or "",
            event["active"],
        ])

    csv_bytes = io.BytesIO(output.getvalue().encode("utf-8"))
    return StreamingResponse(
        csv_bytes,
        media_type="text/csv",
        headers={"Content-Disposition": 'attachment; filename="recurring-events.csv"'},
    )
