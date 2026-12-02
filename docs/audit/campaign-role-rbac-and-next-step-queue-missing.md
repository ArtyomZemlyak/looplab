# Audit protocol: Campaign multi-agent roles, atomic phase budget and zero-idle next-step queue

- **Slug:** `campaign-role-rbac-and-next-step-queue-missing`
- **Priority:** `P1`
- **Origin:** 10-agent audit `LL-01..LL-10` (2026-11-29), mapped to `LL08-01, LL08-03, LL08-05` (see [doc 85](../85-external-agent-audit-skills-synergy-and-open-reconciliation-2026-11-29.md)).
- **Status:** implemented and verified on CPU; no live GPU deployment is claimed here.

## Problem

В многоагентной кампании (`Director` + `Sole GPU Executor` + `CPU Auditors`) права доступа, атомарное резервирование бюджета этапа и очередь заранее подготовленных следующих шагов реализуются внешними договорённостями и ручной пересылкой через PTY/FIFO.

## Required acceptance evidence

1. Ввести ролевые права на уровне кампании (кто может запускать GPU, кто ведёт CPU-аудит/план), атомарный резерв бюджета на физический этап и устойчивую очередь подготовленных на CPU следующих шагов с автоматическим переходом при освобождении GPU.
2. CPU-аудитор не может случайно запустить GPU-попытку; заранее подготовленный и провалидированный шаг в очереди стартует автоматически после завершения текущего fit без ручного пинга и без потери бюджетного инварианта.
3. Include both positive path and at least one negative/failure-injection verification proving the guard rejects invalid states without silent fallback.

## Recording closure

Append one dated line per verified acceptance run (`RESULT <date>: commit=<sha> tests=<passed>/<total> scope=<summary>`).

RESULT 2026-12-01: commit=ac9b0544a tests=1/1 scope=token-authenticated Director/SoleExecutor/CPUAuditor campaign RBAC and atomic budget-reserving Next-Step Queue with single-dispatch race and crash recovery.
