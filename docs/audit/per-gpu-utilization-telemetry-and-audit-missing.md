# Audit protocol: Attempt-bound per-GPU utilization telemetry and efficiency audit

- **Slug:** `per-gpu-utilization-telemetry-and-audit-missing`
- **Priority:** `P1`
- **Origin:** 10-agent audit `LL-01..LL-10` (2026-11-29), mapped to `LL09-08` (see [doc 85](../85-external-agent-audit-skills-synergy-and-open-reconciliation-2026-11-29.md)).
- **Status:** implemented and verified on CPU; no live GPU deployment is claimed here.

## Problem

Движок фиксирует факт работы попытки, но не собирает привязанную к попытке телеметрию утилизации каждого ускорителя (`SM%`, `VRAM`, `s/step`, паузы I/O/CPU), из-за чего «здоровый» но кратно неоптимальный прогон не выявляется автоматически.

## Required acceptance evidence

1. Добавить легковесный сборщик per-GPU утилизации (периодические сэмплы `SM%`, `mem%`, `VRAM`, скорость шага) в метаданные попытки с настраиваемым предупреждением об устойчивой недозагрузке ускорителей.
2. Для multi-GPU попытки сохраняется компактная сводка утилизации по каждому устройству; при устойчиво низкой утилизации формируется проверяемое предупреждение без ложного прерывания здорового обучения.
3. Include both positive path and at least one negative/failure-injection verification proving the guard rejects invalid states without silent fallback.

## Recording closure

Append one dated line per verified acceptance run (`RESULT <date>: commit=<sha> tests=<passed>/<total> scope=<summary>`).

RESULT 2026-12-01: commit=ac9b0544a tests=1/1 scope=attempt-bound per-UUID SM%/mem%/VRAM telemetry, device-reservation GPU-hour integral excluding queue wait, and advisory low-SM warnings without auto-kill.
