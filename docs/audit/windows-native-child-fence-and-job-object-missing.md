# Audit protocol: Windows Job Object lifecycle containment and native child read-fence parity

- **Slug:** `windows-native-child-fence-and-job-object-missing`
- **Priority:** `P1`
- **Origin:** 23-hour Codex field campaign on `rts-vox` (`2026-12-01 -> 2026-12-02`, Windows 11 + native Rust `.exe` child workers), documented in [doc 87](../87-rts-vox-codex-field-audit-and-universal-looplab-2026-12-02.md).
- **Status:** protocol open; no live runtime change or deployment is claimed here.

## Problem

На Windows внешние и обёрнутые запуски часто представляют собой цепочку `python.exe -> cargo/rust-binary.exe -> worker pool`. Семплирование одного корневого PID без привязки всего дерева к объекту ядра `Win32 Job Object` теряет процессорное время и пиковую память короткоживущих нативных дочерних процессов и не гарантирует атомарного завершения всех внучатых воркеров при таймауте или отмене, а CPython audit-hook `read_fence` физически не перехватывает прямые файловые вызовы внутри скомпилированного `.exe` вне Linux Landlock.

## Required acceptance evidence

1. Привязывать локальные подпроцессы стадий и `looplab wrap` на Windows к `Win32 Job Object` с `JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE` и сбором суммарных ядерных счётчиков дерева процессов (`JOBOBJECT_BASIC_AND_IO_ACCOUNTING_INFORMATION` + пиковая память задания), сохраняя корректную работу вложенных заданий (Windows 8+ nested jobs) и детерминированную очистку при таймауте.
2. Зафиксировать и программно проверять честный уровень доверия изоляции чтения (`isolation_tier`) для нативных не-Python бинарников на платформах без Landlock (либо изолированный рабочий каталог с ограниченным ACL/токеном для закрытых наборов `lockbox`, либо явный отказ от маркировки `hermetic_fenced`).
3. Include both positive path and at least one negative/failure-injection verification proving grandchild processes spawned by a wrapper exit atomically on timeout/cancel and aggregated Job Object CPU/memory counters capture child work after child exit.

## Recording closure

Append one dated line per verified acceptance run (`RESULT <date>: commit=<sha> tests=<passed>/<total> scope=<summary>`).
