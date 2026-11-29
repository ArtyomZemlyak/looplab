# Audit protocol: Post-b3981cd5b runtime hardening for DDP archives, GPU hold, tmpfs trace and event tail

- **Slug:** `ddp-archive-hold-and-tmpfs-trace-hardening-missing`
- **Priority:** `P0`
- **Origin:** 10-agent audit `LL-01..LL-10` (2026-11-29), mapped to `LL03-01, LL03-03, LL03-04, LL03-05, LL03-07, LL03-09, LL03-10, LL03-12, LL03-18, LL10-F19` (see [doc 85](../85-external-agent-audit-skills-synergy-and-open-reconciliation-2026-11-29.md)).
- **Status:** protocol open; no live runtime change or deployment is claimed here.

## Problem

Аудит коммитов до `b3981cd5b` и живого прогона выявил остаточные дефекты: отклонение валидного 4-rank DDP REC-архива как неполного, конкуренцию `spans.jsonl` (348 MiB) и `events.jsonl` (с битым хвостом из 1 неполной строки) за tmpfs, стирание GPU HOLD из памяти при ошибке чтения метаданных, непривязанный generation/status в event gate, неблокируемый 30s thread timeout, неполный контроль дочерних DDP-рангов по lease, риски блокировки/ротации fullstate и алиасы ролей в мониторинге.

## Required acceptance evidence

1. Закрыть пакет надёжности рантайма: поддержать 4-rank DDP-архивы, ввести ограничение/ротацию `spans.jsonl` и безопасное чтение неполного хвоста `events.jsonl`, сохранять GPU HOLD при ошибке чтения, привязать event gate к `(node_id, generation, terminal_status)`, унифицировать канонические `job_role` и обезопасить ротацию/копирование fullstate и проверку дочерних рангов.
2. Регрессионные тесты подтверждают приёмку 4-rank архива, устойчивость GPU HOLD к битым метаданным, ограниченное потребление tmpfs трассировкой, восстановление при неполной последней строке журнала и точную проверку дочерних DDP-рангов.
3. Include both positive path and at least one negative/failure-injection verification proving the guard rejects invalid states without silent fallback.

## Recording closure

Append one dated line per verified acceptance run (`RESULT <date>: commit=<sha> tests=<passed>/<total> scope=<summary>`).
