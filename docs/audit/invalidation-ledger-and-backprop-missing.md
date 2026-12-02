# Audit protocol: Machine-readable invalidation ledger with automatic back-propagation

- **Slug:** `invalidation-ledger-and-backprop-missing`
- **Priority:** `P0`
- **Origin:** 10-agent audit `LL-01..LL-10` (2026-11-29), mapped to `LL04-01, LL07-F03, LL09-12, LL10-F11 (absorbs external OPEN-INVALIDATION-01)` (see [doc 85](../85-external-agent-audit-skills-synergy-and-open-reconciliation-2026-11-29.md)).
- **Status:** implemented and verified on CPU; no live GPU deployment is claimed here.

## Problem

При обнаружении бага, утечки или несопоставимой метрики отзыв результата ведётся внешним JSON-реестром вручную (78 записей в кампании MiniOneRec); граф нод, таблицы сравнения и опубликованные отчёты не получают автоматических обратных связей и статуса STALE/INVALIDATED.

## Required acceptance evidence

1. Встроить машиночитаемый Invalidation Ledger с двусторонними ссылками `artifact/node -> downstream tables/claims/reports`, автоматическим пометками `INVALIDATED/CAVEAT` и списком затронутых потребителей для обязательной ресинхронизации.
2. Отзыв одной ноды или артефакта автоматически помечает все зависимые сравнения, claims и экспортированные отчёты; валидатор публикации падает на любой несинхронизированной ссылке.
3. Include both positive path and at least one negative/failure-injection verification proving the guard rejects invalid states without silent fallback.

## Recording closure

Append one dated line per verified acceptance run (`RESULT <date>: commit=<sha> tests=<passed>/<total> scope=<summary>`).

RESULT 2026-12-01: commit=291c4a9b6 tests=23/23 scope=append-only revocations, incumbent exclusion and dependency-aware publication validation.
