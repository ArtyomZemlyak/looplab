# Audit protocol: Structured SSOT index of tested architectures and configs across runs and reports

- **Slug:** `experiment-config-ssot-index-missing`
- **Priority:** `P1`
- **Origin:** 10-agent audit `LL-01..LL-10` (2026-11-29), mapped to `LL07-F01, LL09-15` (see [doc 85](../85-external-agent-audit-skills-synergy-and-open-reconciliation-2026-11-29.md)).
- **Status:** implemented and verified on CPU; no live GPU deployment is claimed here.

## Problem

Исторические прогоны и внешние отчёты (например, более ранние тесты архитектур Qwen3/Qwen3.5/LFM) выпадают из машинного поиска по конфигурациям, из-за чего новые агенты повторно предлагают «впервые проверить» уже исследованные архитектуры и настройки.

## Required acceptance evidence

1. Построить структурированный Experiment Config & Lineage SSOT Index (архитектура, датасет, рецепт, метрики, статус `VALID/SUPERSEDED/INVALIDATED`, ссылка на отчёт и внешние артефакты) с компактным API/CLI-запросом «проверяли ли мы уже X?» для pre-proposal проверки.
2. Запрос по архитектуре/бэкбону/фиче возвращает все прошлые native и импортированные прогоны с их статусом сопоставимости и не позволяет агенту предложить дубликат без явного указания нового фактора.
3. Include both positive path and at least one negative/failure-injection verification proving the guard rejects invalid states without silent fallback.

## Recording closure

Append one dated line per verified acceptance run (`RESULT <date>: commit=<sha> tests=<passed>/<total> scope=<summary>`).

RESULT 2026-12-01: commit=92b93fa2d tests=1/1 scope=protocol-scoped native+imported+wrapped Config SSOT Index excluding invalidated runs from valid priors.
