# Audit protocol: Per-device cross-process GPU allocator for independent runs

- **Slug:** `independent-runs-share-pool-wide-local-gpu-lock`
- **Priority:** `P0`
- **Origin:** Multi-model Wave 1–2 audit (2026-12-01), mapped to `OPEN-86-02` and `looplab/engine/resources.py:791-798` (see [doc 86](../86-looplab-vs-bash-openresearch-skills-harnesses-and-open-2026-12-01.md)).
- **Status:** implemented and verified on CPU; no live GPU deployment is claimed here.

## Problem

Внутри одного процесса `Engine` список `_free_gpus` позволяет параллельные оценки на разных картах, однако независимые процессы `looplab` одного пользователя сериализуются единым pool-wide `flock` (`/tmp/looplab-gpu-pool-<uid>.lock`, отмечено в `looplab/engine/resources.py:791-798`), блокируя параллельный скрининг `4× 1-GPU` или `2+2` даже на непересекающихся физических ускорителях.

## Required acceptance evidence

1. Реализовать атомарный межпроцессный резерв набора физических GPU по каноническим UUID (с нормализацией ordinal/UUID до захвата блокировки, упорядоченным захватом дескрипторов без дедлоков, ограничением starvation для `2+2` и `4-GPU` заявок и безопасным interlock с legacy pool-wide режимом).
2. Подтвердить интеграционным тестом, что четыре независимых процесса на четырёх различных устройствах выполняются параллельно без коллизий, пятый ждёт в очереди, а аварийное завершение одного процесса освобождает только его карту.
3. Include both positive path and at least one negative/failure-injection verification proving ordinal/UUID alias collisions, unknown device identities and legacy-lock contention fail closed without double allocation.

## Recording closure

Append one dated line per verified acceptance run (`RESULT <date>: commit=<sha> tests=<passed>/<total> scope=<summary>`).

RESULT 2026-12-01: commit=<pending> tests=76/76 scope=canonical ordinal/UUID aliases, fair all-or-nothing per-device leases, 4x1 overlap with fifth queued, 2+2 to 4 without starvation, crash-scoped release and legacy exclusive interlock; engine and wrap share the allocator.
