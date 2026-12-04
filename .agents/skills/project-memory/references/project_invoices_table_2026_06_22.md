---
name: project-invoices-table-2026-06-22
description: "Раздел «Счета» — все извлечённые поля в каталоге, изменяемая ширина столбцов, бэкфилл notes→special_marks (2026-06-22)"
metadata: 
  node_type: memory
  type: project
  originSessionId: 1f15ec20-9e94-415c-b0a9-4a752dc41ec0
---

Доработка раздела Счета. Продолжение [[project-document-upload-refactor-2026-06-21]].

**Why:** notes показывал AI-текст у исторических счетов (бэкфилл не делали), нужны все извлечённые поля в настройке столбцов и excel-подобная регулировка ширины.

**How to apply:** при работе с invoices-таблицей помнить о выполненных изменениях.

## Изменения
- **backend/app/api/tables.py** — в `INVOICE_COLUMNS` добавлены: `validity_date`, `supplier_kpp`, `supplier_address`, `buyer_name`, `buyer_inn`, `payment_id`; в `_query_invoices` добавлен `selectinload(Invoice.buyer)` и соответствующие ключи в data-dict. Каталог = источник столбцов для ColumnManager → новые поля появляются автоматически (скрыты по умолчанию).
- **frontend/lib/invoice-columns.ts** — `DEFAULT_WIDTHS` (px на колонку), `columnWidth()`, `MIN_COLUMN_WIDTH`. `ColumnPrefs.widths` теперь реально используется.
- **frontend/app/invoices/page.tsx** — TanStack `enableColumnResizing`+`columnResizeMode:"onChange"`; `columnSizing` state = `prefs.widths`, `onColumnSizingChange`→setPrefs (persist в localStorage). `DraggableHeader` получил resize-ручку (span у правой границы, `getResizeHandler`, stopPropagation чтобы не конфликтовать с dnd-kit drag и sort). Таблица: `table-fixed` + `width:getTotalSize()`, sticky thead, zebra, контейнер `overflow-auto max-h-[calc(100vh-300px)]`. Ширины применяются через `header.getSize()`/`cell.column.getSize()`.
- **backend/migrations/versions/20260622_0001_backfill_special_marks.py** — UPDATE invoices SET special_marks=notes, notes=NULL WHERE special_marks IS NULL AND notes<>'' (чистит исторический AI-текст из Примечания, не трогает post-split user-notes).

DEFAULT_ORDER не менялся (notes остаётся видимым, но пустым для пользователя). Extraction давно пишет только в special_marks (extraction.py:1996).
