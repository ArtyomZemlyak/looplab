# Audit protocol: Post-b3981cd5b runtime hardening for DDP archives, GPU hold, tmpfs trace and event tail

- **Slug:** `ddp-archive-hold-and-tmpfs-trace-hardening-missing`
- **Priority:** `P0`
- **Origin:** 10-agent audit `LL-01..LL-10` (2026-11-29), mapped to `LL03-01, LL03-03, LL03-04, LL03-05, LL03-07, LL03-09, LL03-10, LL03-12, LL03-18, LL10-F19` (see [doc 85](../85-external-agent-audit-skills-synergy-and-open-reconciliation-2026-11-29.md)).
- **Status:** implemented and verified on CPU; no live GPU deployment is claimed here.

## Problem

Аудит коммитов до `b3981cd5b` и живого прогона выявил остаточные дефекты: отклонение валидного 4-rank DDP REC-архива как неполного, конкуренцию `spans.jsonl` (348 MiB) и `events.jsonl` (с битым хвостом из 1 неполной строки) за tmpfs, стирание GPU HOLD из памяти при ошибке чтения метаданных, непривязанный generation/status в event gate, неблокируемый 30s thread timeout, неполный контроль дочерних DDP-рангов по lease, риски блокировки/ротации fullstate и алиасы ролей в мониторинге.

> **Аудит 2026-11-30:** базовый torn-tail контракт уже существует: `events/eventstore.py::read_all` игнорирует неполную последнюю строку, append восстанавливает границу (`tests/test_events_replay.py::test_torn_final_line_is_ignored`, `tests/test_append_critical_section_parity.py::test_torn_tail_is_healed_before_the_record_is_written`). Остаток надо принимать на проблемном tmpfs/mirror пути и с явной source-health диагностикой, а не переизобретать этот контракт. Пакет объединяет независимые дефекты: одна строка `RESULT` закрывает его только с перечислением доказательств по КАЖДОМУ пункту приёмки.

## Required acceptance evidence

1. Закрыть пакет надёжности рантайма: поддержать 4-rank DDP-архивы, ввести ограничение/ротацию `spans.jsonl` и безопасное чтение неполного хвоста `events.jsonl`, сохранять GPU HOLD при ошибке чтения, привязать event gate к `(node_id, generation, terminal_status)`, унифицировать канонические `job_role` и обезопасить ротацию/копирование fullstate и проверку дочерних рангов.
2. Регрессионные тесты подтверждают приёмку 4-rank архива, устойчивость GPU HOLD к битым метаданным, ограниченное потребление tmpfs трассировкой, восстановление при неполной последней строке журнала и точную проверку дочерних DDP-рангов.
3. Include both positive path and at least one negative/failure-injection verification proving the guard rejects invalid states without silent fallback.

## Recording closure

Append one dated line per verified acceptance run (`RESULT <date>: commit=<sha> tests=<passed>/<total> scope=<summary>`).

PROGRESS 2026-12-01: commit=42f8af0f5 tests=21/21 mirror+storage, 90/90 documentation scope=OPEN-86-03+04+05 strict GPU gates, descendant quarantine, post-eval fences, canonical roles, trace quotas and mirror generation/RPO; generic DDP artifact/fullstate validation remains OPEN-86-10, so this canonical item is not closed.

RESULT 2026-12-01: commit=469177caf tests=8/8 scope=resolved wrap launch identity, generic DDP manifests and atomic fullstate generations.
