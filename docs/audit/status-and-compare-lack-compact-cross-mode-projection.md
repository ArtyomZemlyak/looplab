# Audit protocol: Compact cross-mode status/compare projection and pre-buffer stream bounds

- **Slug:** `status-and-compare-lack-compact-cross-mode-projection`
- **Priority:** `P1`
- **Origin:** Multi-model Wave 1–2 audit (2026-12-01), mapped to `OPEN-86-08` and `looplab/harness/mcp_server.py:208` (see [doc 86](../86-looplab-vs-bash-openresearch-skills-harnesses-and-open-2026-12-01.md)).
- **Status:** implemented and verified on CPU; no live GPU deployment is claimed here.

## Problem

Нативные прогоны, обёрнутые внешние команды и импортированные попытки не имеют единой компактной (`<= 4 KiB`) проекции `status` / `compare`, разделяющей выход процесса, освобождение GPU-аренды, долговечную публикацию артефактов и научный вердикт, а клиентский лимит `MAX_RESPONSE_BYTES` в `looplab/harness/mcp_server.py:208` проверяется уже после полной буферизации `response.content`.

## Required acceptance evidence

1. Ввести общую версионируемую проекцию `status` и `compare` для CLI, MCP и UI (работающую локально по `--run-root` без обязательного запущенного UI-сервера), явно различающую `native_verified`, `external_observed`, `artifact_verified` и `external_claimed`, а также сервисные записи `trace_export_health` и научную активность.
2. Ограничить потоковое чтение HTTP/MCP по времени и байтам до полной буферизации тела ответа и гарантировать быстрый `stale/unavailable` ответ при зависшем источнике без блокировки соседних прогонов и без автоматического повторного POST.
3. Include both positive path and at least one negative/failure-injection verification proving mismatched cohorts/GT/protocols are refused in `compare` and oversized or stalled responses terminate within the byte/wall-clock budget.

## Recording closure

Append one dated line per verified acceptance run (`RESULT <date>: commit=<sha> tests=<passed>/<total> scope=<summary>`).

RESULT 2026-12-01: commit=cb3364c84 tests=29/29 scope=bounded compact attempt status and streamed MCP responses.
