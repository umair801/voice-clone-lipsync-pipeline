"""Plain data containers shared by the loaders, models and reports."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date

import numpy as np

DATA_SOURCE_SYNTHETIC = "synthetic"
DATA_SOURCE_USER = "user_data"


@dataclass(frozen=True)
class DemandSeries:
    sku: str
    start: date  # first period start
    units: np.ndarray  # one value per period, oldest first
    period_days: int = 7
    data_source: str = DATA_SOURCE_USER

    def __len__(self) -> int:
        return int(self.units.size)

    def period_start(self, i: int) -> date:
        from datetime import timedelta

        return self.start + timedelta(days=self.period_days * i)


@dataclass(frozen=True)
class Invoice:
    invoice_id: str
    customer: str
    issue_date: date
    due_date: date
    amount: float
    paid_date: date | None = None


@dataclass(frozen=True)
class Payable:
    due_date: date
    amount: float
    description: str = ""
    payable_id: str = ""
