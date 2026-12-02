# Audit protocol: Content-addressed binary store and calibration-bridged evaluator epochs

- **Slug:** `evaluator-epoch-and-binary-cas-missing`
- **Priority:** `P1`
- **Origin:** 23-hour Codex field campaign on `rts-vox` (`2026-12-01 -> 2026-12-02`, `113` runs, `207` native `.exe` copies = `29.23 GB`), documented in [doc 87](../87-rts-vox-codex-field-audit-and-universal-looplab-2026-12-02.md).
- **Status:** protocol open; no live runtime change or deployment is claimed here.

## Problem

В кампаниях над компилируемыми симуляторами и движками (`Rust` / `C++` / `CUDA`) одновременно эволюционируют и веса/политика кандидата, и сам бинарный симулятор (`battle-ai-bench.exe`, `148 MB`). Текущая привязка скорера трактует любое изменение байтов бинарника как смену защищённого оценщика (из-за чего внешний агент дробит работу на десятки изолированных микро-ранов вместо одной сквозной кампании), а поузловое хранение бинарных файлов в каталогах попыток многократно дублирует идентичные `.exe`/`.so` артефакты (`29.23 GB` на `207` копий в полевом прогоне `rts-vox`).

## Required acceptance evidence

1. Ввести в уровне кампании явные эпохи протокола оценки (`protocol_epoch`) с обязательным повторным прогоном эталонного калибровочного рукава (`anchor/stock arm`) на границе смены бинарника симулятора, сохраняя непрерывную историю одного `run_id` без смешения сырых метрик разных эпох без калибровочного моста.
2. Ввести дедуплицированное content-addressed хранилище крупных неизменяемых бинарных артефактов (`cas/sha256/<digest>`) с read-only hardlink/reflink проекцией в рабочие каталоги стадий и проверкой неизменности `SHA256` перед запуском оценки.
3. Include both positive path and at least one negative/failure-injection verification proving unbridged cross-epoch scores cannot silently outrank an incumbent and mutated or mismatched CAS blobs are rejected before execution.

## Recording closure

Append one dated line per verified acceptance run (`RESULT <date>: commit=<sha> tests=<passed>/<total> scope=<summary>`).
