# Audit protocol: Executable multi-stage DAG manifest and content-addressed shared cache

- **Slug:** `multi-stage-dag-and-manifest-execution-missing`
- **Priority:** `P0`
- **Origin:** 10-agent audit `LL-01..LL-10` (2026-11-29), mapped to `LL02-01, LL06-01, LL06-02, LL09-07` (see [doc 85](../85-external-agent-audit-skills-synergy-and-open-reconciliation-2026-11-29.md)).
- **Status:** implemented and verified on CPU; no live GPU deployment is claimed here.

## Problem

Связанный исследовательский план (`cache -> canary -> multi-arm pilot -> full fit -> multi-cohort eval`) требует серии разрозненных ручных вызовов, а общие кэши данных не адресуются содержимым и контрактом схемы между узлами.

## Required acceptance evidence

1. Ввести единый декларативный манифест/Stage-DAG с исполняемыми зависимостями стадий поверх stage receipts и content-addressed кэшами (хеш данных, отсечка по дате, схема) с проверкой инвариантов перед запуском зависимых стадий.
2. Весь многоэтапный пайплайн описывается и валидируется одним манифестом; повторное использование кэша проверяет совпадение контракта данных и отклоняет несовместимый кэш до выделения GPU.
3. Include both positive path and at least one negative/failure-injection verification proving the guard rejects invalid states without silent fallback.

## Recording closure

Append one dated line per verified acceptance run (`RESULT <date>: commit=<sha> tests=<passed>/<total> scope=<summary>`).

RESULT 2026-12-01: commit=15edb770a tests=3/3 scope=operator Stage-DAG, verified producer reuse and schema, cutoff and checkpoint invalidation.
