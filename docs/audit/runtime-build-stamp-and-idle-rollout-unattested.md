# Audit protocol: Embedded runtime build stamp and safe idle-window rollout contract

- **Slug:** `runtime-build-stamp-and-idle-rollout-unattested`
- **Priority:** `P1`
- **Origin:** Multi-model Wave 1–2 audit (2026-12-01), mapped to `OPEN-86-09` and `looplab/harness/progress.py:170-213` (see [doc 86](../86-looplab-vs-bash-openresearch-skills-harnesses-and-open-2026-12-01.md)).
- **Status:** implemented and verified on CPU; no live GPU deployment is claimed here.

## Problem

`runtime_build_info()` в `looplab/harness/progress.py:170-213` определяет версию кода чтением `.git/HEAD` с диска и кэширует результат на процесс: установленный без `.git` пакет отдаёт только статическую версию без дайджеста сборки, независимые версии API-сервера и фонового worker-процесса не привязываются к каждой попытке, а штатный контракт side-by-side обновления живого рантайма в подтверждённом `idle window` не аттестован.

## Required acceptance evidence

1. Встроить неизменяемый build stamp / digest пакета, доступный без каталога `.git`, и записывать фактические ревизии API-сервера и исполняющего worker-процесса в метаданные попытки и ответы прогресса.
2. Зафиксировать и проверить тестами контракт безопасного переключения сборки строго в подтверждённом `idle window` (без перезапуска или мутации активного здорового прогона и с квитанцией `old_build -> new_build` + readback).
3. Include both positive path and at least one negative/failure-injection verification proving moving `.git/HEAD` on disk does not spoof a loaded process's build stamp and incompatible runtime writes fail closed at an explicit boundary.

## Recording closure

Append one dated line per verified acceptance run (`RESULT <date>: commit=<sha> tests=<passed>/<total> scope=<summary>`).

RESULT 2026-12-01: commit=ca6014602 tests=22/22 scope=process-start package identity, API/worker receipts and offline rollout fencing.
