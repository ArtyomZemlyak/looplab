# Audit protocol: Zero-rewrite command wrapper and post-hoc external result ingest

- **Slug:** `external-command-wrap-and-ingest-missing`
- **Priority:** `P0`
- **Origin:** 10-agent audit `LL-01..LL-10` (2026-11-29), mapped to `LL01-01, LL02-02, LL09-02, LL09-03, LL10-F04, LL10-F05` (see [doc 85](../85-external-agent-audit-skills-synergy-and-open-reconciliation-2026-11-29.md)).
- **Status:** implemented and verified on CPU; no live GPU deployment is claimed here.

## Problem

Нет штатного пути запустить существующую многостадийную команду (torchrun/DDP/eval) под нативным управлением попыткой без переписывания пайплайна и нет безопасного post-hoc подключения уже завершённых внешних запусков с сохранением provenance и привязки к графу.

> **Аудит 2026-11-30:** исходная формулировка слишком широка. `cmd.command`, операторские `cmd.stages` и `pre_stages` уже исполняют готовый argv, включая `torchrun` (с warning о необходимости явно защитить scorer). Актуальный остаток — zero-rewrite запуск ОДНОЙ управляющей командой без ручной церемонии candidate/task и post-hoc ingest завершённых внешних запусков, а не отсутствие самого механизма исполнения команд.

## Required acceptance evidence

1. Добавить управляемую обёртку существующей команды (без переписывания скрипта задачи) с привязкой attempt/lease/GPU-gate и контрактом пост-фактум регистрации внешних артефактов (SHA256, конфиг, метрики, статус comparability).
2. Внешняя multi-GPU команда регистрируется и управляется одной командой без ручной пересборки скриптов; уже завершённый внешний запуск импортируется в граф с честным флагом provenance и не путается с native-verified прогоном.
3. Include both positive path and at least one negative/failure-injection verification proving the guard rejects invalid states without silent fallback.

## Recording closure

Append one dated line per verified acceptance run (`RESULT <date>: commit=<sha> tests=<passed>/<total> scope=<summary>`).

PROGRESS 2026-12-01: commit=b1a718f9a tests=4/4 wrap acceptance scope=OPEN-86-01 zero-rewrite argv/cwd/exit preservation, secret redaction, per-UUID lease/budget refusal and exactly-once idempotent external_observed receipts; post-hoc ingest remains OPEN-86-07, so this canonical item is not closed.

RESULT 2026-12-01: commit=dfa3f6592 tests=2/2 scope=offline manifest ingest, artifact hashes and explicit trust, alongside the C1 wrapper.
