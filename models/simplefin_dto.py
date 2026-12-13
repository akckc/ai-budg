from dataclasses import dataclass, field
from datetime import date, datetime
from typing import List, Optional


@dataclass
class SimpleFINTransaction:
    id: str
    posted: Optional[date]          # None for pending transactions (posted == 0)
    amount: float
    description: str
    payee: Optional[str] = None
    memo: Optional[str] = None
    pending: bool = False


@dataclass
class SimpleFINAccount:
    id: str
    name: str
    org_name: Optional[str]
    balance: float
    available_balance: Optional[float]
    balance_date: datetime          # naive UTC, matches DuckDB TIMESTAMP
    transactions: List[SimpleFINTransaction] = field(default_factory=list)


@dataclass
class SimpleFINAccountsResponse:
    accounts: List[SimpleFINAccount] = field(default_factory=list)
    errors: List[str] = field(default_factory=list)
