"""Shared Pydantic schemas for warehouse domain and API boundaries (ARCH-04)."""

from __future__ import annotations

from pydantic import BaseModel


class InventoryItemUpdate(BaseModel):
    name: str | None = None
    unit: str | None = None
    sku: str | None = None
    min_qty: float | None = None
    location: str | None = None
    notes: str | None = None
