# Audit protocol: Machine-enforced Kill-List and Bug Registry stage admission lock

- **Slug:** `bug-registry-stage-lock-and-killlist-admission-missing`
- **Priority:** `P0`
- **Origin:** 10-agent audit `LL-01..LL-10` (2026-11-29), mapped to `LL05-F02, LL05-F03` (see [doc 85](../85-external-agent-audit-skills-synergy-and-open-reconciliation-2026-11-29.md)).
- **Status:** implemented and verified on CPU; no live GPU deployment is claimed here.

## Problem

Убитые гипотезы (Kill-List, 50 записей) и критические баги стадий (Bug Registry) хранятся в текстовых документах и не проверяются программно при admission новых попыток, что допускает повторную трату GPU на уже закрытые ветки или непочиненные стадии.

## Required acceptance evidence

1. Добавить структурированные реестры Kill-List и Bug Registry с проверкой на этапе admission: затронутая стадия блокируется до привязки подтверждённого фикса/теста, а повтор убитой гипотезы требует явного нового фактора или решения оператора.
2. Admission отклоняет запуск на стадии с открытым критическим багом и отклоняет дубликат закрытой гипотезы без нового фактора; после фикса и теста блокировка снимается с сохранением истории.
3. Include both positive path and at least one negative/failure-injection verification proving the guard rejects invalid states without silent fallback.

## Recording closure

Append one dated line per verified acceptance run (`RESULT <date>: commit=<sha> tests=<passed>/<total> scope=<summary>`).

RESULT 2026-12-01: commit=92b93fa2d tests=2/2 scope=pre-lease Bug Registry stage locks, fix+test reopenings, and title-invariant Kill-List factor admission with technical-retry and audited override semantics.
