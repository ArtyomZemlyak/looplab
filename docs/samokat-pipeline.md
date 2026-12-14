# Unified-OneRec server pipeline (`looplab.packs.samokat_ut1`)

`looplab.packs.samokat_ut1` packages the chronological Unified-OneRec server
workflow as an opt-in LoopLab 2.0 pack with a turnkey runtime assembly
(`UT1Runtime`), cohesive runners, durable SQLite queues/ledgers, JSON schemas,
and role prompts/skills. `looplab/core/` and `looplab/protocol/` remain 100%
domain-free.

## Composition and CLI daemon startup

Build a `UT1Runtime` programmatically with
`looplab.packs.samokat_ut1.composition.build_runtime(state_dir, studies=frozenset({...}))`
or start a live control plane and UI daemon directly from the installed wheel:

```bash
export CUDA_VISIBLE_DEVICES=""
export LOOPLAB_STATE_DIR="/path/to/state"
export LOOPLAB_UT1_STUDIES="ut1-main"
export LOOPLAB_UT1_SIMULATE_H200="1"   # optional CPU-safe simulated 4xH200 (2+2) inventory
ll ui --factory looplab.packs.samokat_ut1.composition:from_env
```

`build_runtime` activates the four pack blades (`ut1-cpu-guards`, `ut1-redteam`,
`ut1-deep-research`, `ut1-reporting`) only on explicitly listed `studies` (which
must use the `heavy-gpu-ddp` preset), registers `samokat-review/v2` and
`samokat-literature/v2` schemas on `SchemaReadbackVerifier`, projects accepted
`RegistryJournal` heads into `SQLiteKnowledgeStore`, and attaches:

- `runtime.ut1_ml` (`UT1MLRunner`) and `runtime.ut1_pins` (`ArtifactPinRegistry`);
- `runtime.ut1_reviews` (`ReviewQueue`) and `runtime.ut1_review_worker` (`ReviewWorker`);
- `runtime.ut1_registries` (`dict[str, RegistryJournal]`) and `runtime.ut1_bundles` (`PublicationBundleCoordinator`);
- `runtime.ut1_vault` (`ProtectedVault`) and `runtime.ut1_alpha` (`AlphaSpendingLedger`) when `protected_signer` / `LOOPLAB_UT1_VAULT_KEY_HEX` is configured.

Callers may omit `services` to use the built-in default runners or inject custom
`Services` callbacks for deployment-specific checkouts and HTTP connectors.

## 1. ML pipeline, CPU guards, score-only reuse, and pin custody (`ml_pipeline.py`)

### Переход на пакет 2.0.2

При запуске регистрируются новые версии обработчиков. Старые ревизии исследования
сохраняют привязку к 2.0.1. Для перехода примените `heavy-gpu-ddp` через
`SubmitAmend` с текущей ревизией. До оценки проверьте наличие контракта оценки.
Если протокол требует доставку отчёта, перед `finish` подготовьте один черновик
`POST_RUN` на каждую цель. После одобрения исследование остаётся в `DRAINING`
до подтверждения `PUBLISHED`. При вызове `PublicationBundleCoordinator.settle`
передавайте два постоянных идентификатора `mirror_ids` в порядке зеркал.

### Профиль UT1-v4.0-7M-4B

Для длинного обучения ограничение в 600 секунд обрывало бы работу задолго до
первого снимка. Чтобы при продолжении не повторить уже оплаченные обновления,
владелец фиксирует профиль, манифест тензоров и доказательства восстановления.

| Профиль | Объём примеров | Число устройств | Обучение, с | Предсказание, с |
| --- | ---: | ---: | ---: | ---: |
| `pilot_2gpu` | 700 000 | 2 | 7 200 | 1 800 |
| `full_05b_2gpu` | 7 000 000 | 2 | 72 000 | 3 600 |
| `full_4b_4gpu` | 7 000 000 | 4 | 216 000 | 7 200 |

Для двух независимых пар устройств подавайте две отдельные задачи по две карты.
Профиль 4B резервирует весь узел в планировщике. Физическая изоляция требует
отдельного подтверждения. Состав оборудования и занятость различаются.
Появление процесса на первой паре сохраняет аренду второй пары.

1. Получите контракт через `ml_pipeline.load_param_contract(path)` из доверенного
   манифеста. В `FROZEN_ALL` входят `item_bias`, `query_bias`,
   `qwen.embed_tokens.weight`. Остальные пять групп содержат 589 уникальных
   обучаемых имён. Проверяются точные имена, отпечаток файла, четыре замера
   замороженных тензоров и изменение весов оптимизатором. Для старого режима
   без манифеста сохранена проверка 465 замороженных тензоров.
2. Передайте в `submit_experiment` профиль `full_4b_4gpu`, `param_contract`,
   команды `fit` и `predict`, при необходимости `fit_env` и `predict_env`.
   Для изменения маски укажите `require_packing_invariance=True`.
   При запуске обеих стадий проверяется закреплённая политика. Предварительная
   проверка должна подтвердить отсутствие новых связей с будущими событиями
   и совпадение графа внимания после удаления соседних примеров. Альтернатива
   при отсутствии сравнения графов требует нулевого отличия логитов и совпадения
   первых результатов. Для 4B нужно проверить минимум 1 536 примеров. Например,
   прогноз для покупателя, добавившего молоко, должен сохраняться, когда соседний
   запрос из общей последовательности убран.
3. Передавайте между стадиями четыре небольших файла из `RECEIPT_OUTPUTS`.
   Это подтверждение окончания, прогресс, манифест параметров и квитанция
   последнего снимка. Веса остаются у поставщика контрольных точек. Для оценки
   ёмкости перед выпуском вызывайте `open_loop_capacity_gate` отдельно.
   Нужны независимая подача запросов, целевая длина ответа, физическая проверка
   при потере одной реплики, восстановление с холодным кешем и минимум
   10 000 запросов за период от 24 часов. Для FP8 дополнительно подтвердите
   качество ответов. Для онлайн-версии UT1 задайте `max_p95_ms=20`.
   Положительный результат проверки сам по себе не запускает выпуск.

В обоих профилях на 7 млн примеров во всех четырёх квитанциях укажите
`attempt_id` из `LOOPLAB_ATTEMPT_ID`. В `progress`, `fit_complete` и
`checkpoint_receipt` должен совпасть `global_step`. Последние две квитанции
требуют `available=true` и доступных для чтения абсолютных путей. Для весов
нужны `weights_uri` и `weights_sha256`, для снимка нужны `path`, `sha256`,
`world_size`, `plan_contract_fp` и `config_fingerprint` из `LOOPLAB_CONFIG_DIGEST`.
Для сверки с планом задайте `plan_contract_fp` и при подаче задания.
В `param_manifest` укажите `manifest_sha256`. Необязательный `handoff_manifest`
внутри `fit_complete` связывает `attempt_id`, `last_step`, `checkpoint_sha256`,
`config_fingerprint`, `fact_refs` и заметку `agent_note`. Автозапуска он не даёт.

### Копирование и продолжение

Сохраняйте `VerifiedCheckpointReceipt` из доверенного процесса записи.
Функция `select_latest_verified_checkpoint` выбирает максимальный подтверждённый
шаг по квитанциям и проверяет размер, ZIP-структуру и SHA-256. Задайте
`min_step` по последней принятой вехе. Счётчики поступают из квитанции,
код не загружает Python-объекты из файла модели. Передайте запись зеркала
обратным вызовом в `ArtifactPinRegistry.mirror_checkpoint`. При ошибке
запрет очистки сохраняется. Для удаления используйте `prune_checkpoint`,
который повторно проверяет обе копии даже при `is_final=True`. При выборе снимка
указывайте ожидаемые `config_fingerprint`, `plan_contract_fp` и `world_size`.
Для снятия защиты задайте доверенный обработчик `confirm_storage` в
`ArtifactPinRegistry`. Он должен подтвердить запись объекта по полям `backend`
(`s3` либо `object_store`), `committed=true`, `store_id`, `key`, `version`, `size`
и `sha256`. Одного чтения файла с примонтированного диска недостаточно.

Для `resume_plan` передайте путь к проверенному файлу, карту сумм, подтверждение
завершения предыдущей попытки и результат пробного восстановления всех рангов.
При шаге 12 000 следующее обновление должно иметь номер 12 001. Аргумент
обучения по умолчанию равен `--resume-fullstate PATH`. Прежний вариант
`--next-update` включается только через `append_next_update=True` без пути.
Для продолжения с изменённой конфигурацией приложите `HybridContinuationPassport`
со счётчиками по рангам, остатком плана, проверками клиентов и персональных
временных отсечек на NEW19, MB3X и OOT. Такой результат характеризует всю
систему с историей обучения. Выделить из него чистое влияние размера модели нельзя.

Фабрика `from_env` принимает `LOOPLAB_UT1_OPEN_EVALUATORS_JSON` со словарём
открытых контрактов и списками аргументов команд. Сохраняется поддержка
`LOOPLAB_UT1_OPEN_EVAL_SH`. Явная запись в словаре имеет приоритет.
Для явного копирования журналов вызовите `runtime.backup_journals()`
с заданным `LOOPLAB_BACKUP_DIR` или используйте `ll backup`.
Периодичность задаётся внешним расписанием.

### Базовые правила

- **Pre-GPU blocking gate (`ut1-cpu-guards`):** Holds admission whenever
  `accelerator_count > 0` until bound CPU evidence for the exact frozen
  `envelope.input_digest` passes the following checks in `cpu_guards`:
  1. `step_0`: non-empty examples, input parity, and exact `max_abs == 0.0`;
  2. `gloo_ddp`: two disjoint-sample `gloo` ranks with zero exit and matching
     64-hex SHA-256 `gradient_digest` and `weights_digest`;
  3. `zero_leak`: live-cart truncation (`>32 -> <=32` with zero future/truncated
     hits) and banned-item checks with unique top-5 candidates;
  4. `bitwise_frozen`: all frozen tensor SHA-256 digests from the pinned manifest unchanged across 4
     steps, disjoint trainable `optimizer_tensors`, zero frozen gradients/shared
     storage, **and** verified `trainable_steps` before/after SHA-256 mutation
     proving the optimizer actually updated trainable parameters;
  5. `data_leak`: all 6 causal prefix-invariance cases (`late_event`,
     `future_label`, `future_catalog`, `future_join`, `test_popularity`,
     `gt_filter`);
  6. `disjoint_heads`: composition parity and zero head intersections.
  7. Для замороженных исходников укажите `train_contract` и `eval_contract`
     с совпадающими полями `event_order`, `max_input_length`, `max_output_length`,
     `readout`, `vocabulary`, `preprocessor`, `cohort` и, если задан, `latency_host`.
     Передавайте входы встроенных проверок через `builtin_inputs`. Каждый набор
     доказательств должен содержать исходные `input_digest` и `source_digest` из
     задания. Предварительная проверка запускается на копии замороженных исходников.
- **Turnkey execution (`UT1MLRunner`):**
  - `submit_experiment(...)` snapshots workspace source into CAS and builds
    `fit -> predict` stages (`PRESETS`: `pilot = 700,000`, `full = 7,000,000`)
    using `h200(2)`, `h200(4)`, or `h200(4, paired=True)` (`2+2`). On CPU-only
    hosts, `simulated_h200_inventory()` exercises real `2+2` and `4`-rank gang
    allocation while keeping `CUDA_VISIBLE_DEVICES=""` in every child process.
  - `satisfy_cpu_gates(...)` runs `run_cpu_preflight(...)` (or a deterministic
    evidence builder), persists traces in `ut1_cpu_evidence.sqlite` under
    `input_digest`, and acknowledges `blade_verdict` obligations. Corrupt
    evidence fails the gate and keeps GPU admission blocked.
  - `submit_score_only(...)` pins the settled parent's `predict` manifest in
    `ArtifactPinRegistry` and submits `kind="eval"` (`0` extra `fit` executions).
  - `ArtifactPinRegistry.cleanup_target(...)` refuses workspace/checkpoint
    deletion fail-closed (`423 RESOURCE_BUSY`) while any active pin holds the
    target, allowing cleanup only after `unpin(...)`.
  - `validate_resume` / `resume_plan` enforce all-rank `fullstate` SHA-256
    parity, dry-run restore proof, and confirmed termination of the prior
    attempt before continuation. `profile_gpu_json` parses `nvidia-smi dmon`
    (`SM%`, `mem%`, `VRAM`) into structured JSON telemetry, and
    `export_s3_release` / `verify_s3_release` verify remote object versions,
    sizes, and SHA-256 digests.

## 2. Statistical confirmatory waves and NEW19 lockbox

Use `ProtectedVault(..., alpha_ledger=AlphaSpendingLedger(..., family_id))` with
owner-only `0600` files (see [Protected scoring](operator-guide.md#protected-scoring)).
Register disjoint `val_explore` (`development`), `val_confirm` (`confirmatory`),
and `NEW19` (`lockbox`) releases. Up to five sequential confirmatory waves spend
`0.011 + 0.004 + 0.004 + 0.003 + 0.003 = 0.025` with Holm step-down over
preregistered arms; arbitrary opaque bytes without finite `{"score", "p_value"}`
are rejected. The final `NEW19` lockbox (`α = 0.025`) burns its single ticket
durably (`PRE_READ_BURNED`) before reading labels, withholds all signals from
`status` and `wait` under embargo, refuses any second read with
`423 LOCKBOX_EXHAUSTED`, and transitions `DRAINING -> COMPLETED` upon valid
signed `protected_disclosure`.

## 3. Eight-hour Red-Team cycle and Deep Research (`research_redteam.py`)

- **Queue and idempotency (`ReviewQueue`):** Triggered by cron (`0 */8 * * *`
  UTC) or `ll pipeline --study-id STUDY run ut1-redteam --action-id ID --request @slot.json`.
  `ReviewQueue.offer` treats identical frozen snapshots on the same 8-hour UTC
  slot as idempotent retries and rejects altered snapshots with
  `409 IDEMPOTENCY_PAYLOAD_MISMATCH`.
- **Supervised orchestrator & lease renewal (`ReviewWorker` + `RedTeam`):**
  `ReviewWorker.step(study_id)` reconciles any crashed `ACTIVE` review from a
  prior incarnation or expired lease (cancelling orphaned `ExecBackend` process
  groups via `WorkerPool.reconcile` before transitioning the slot to
  `NEEDS_BACKFILL`), claims the newest `PENDING` window, acquires an extended
  authority obligation lease for its exact cycle via `target_obligation_id`
  (`lease_ttl_s` up to 8 hours), and renews both the
  authority `ClaimToken` and `ReviewQueue` lease before **each** of the four
  sequential waves (`[5, 1, 5, 1]`: `3x Codex gpt-6.3-astra high + 2x Kimi k3.1-pro high → Carbon 4 High` in Round 1 and Round 2).
- **Schema and CAS verification (`ROLE_OUTPUT_SCHEMA`):** `role_output_verifier`
  validates every agent's JSON stdout against `samokat-review/v2` (rejecting
  non-JSON, unknown keys, missing `evidence_refs`, undisclosed refs, reused
  sessions, or leaked credential strings), stores all 12 role outputs in CAS,
  verifies the 12-slot archive manifest via `archive_wave`, and marks the cycle
  `ARCHIVED`.
- **Deep Research (`ut1-deep-research`):** `literature_runner` validates HTTPS
  `VERIFIED_PRIMARY` metadata **before** fetching bytes, verifies
  `material_sha256`, checks exact and mechanism overlaps against active
  `kill_list_registry` entries and authority guards, rejects duplicates or
  unresolved overlaps, and stores a `samokat-literature/v2` receipt in CAS.

## 4. Reporting, publication bundles, registries, and memory (`reporting_governance.py`)

- **Direct-parent routing (`publication_draft` / `ReportRunner`):** Enforces both
  the local comparison anchor (`RULE-LOCAL-PARENT-ANCHOR`) and Confluence's
  direct tree parent (`REDTEAM_PARENT = "4576592951"` for Red-Team reports,
  `PASSPORT_PARENT = "4575802152"` for model passports, and exact canonical page
  IDs in `REGISTRY_PAGES` for `bugs`, `problems`, `master_plan`, and `s3` —
  refusing attempts to place a Red-Team report under the Hub). Trigger via
  `ll pipeline --study-id STUDY run ut1-reporting --action-id ID --request @report.json`
  to validate XHTML (`0` errors) and enqueue an immutable `AWAITING_APPROVAL`
  preview.
- **Post-approval obligations (`PublicationBundleCoordinator.settle`):** After
  owner approval, delivers to Confluence once (with two-factor `write_intent` +
  causal `action_marker` recovery on lost replies), verifies every attachment
  (`verify_attachments`, 300-DPI PNG checks in `render_diagram`), syncs and
  byte-verifies **both** mirrors (`sync_mirrors` — recording
  `PARTIAL_OBLIGATIONS` if mirror #2 fails and repairing only the missing mirror
  on retry), atomically accepts the cycle's `RegistryJournal` transitions into
  `SQLiteKnowledgeStore` (`UT1Bug`, `UT1ProvenProblem`, `UT1KillList`,
  `UT1Hypothesis`, `UT1SkillRule`, `UT1Plan`, including `OPEN -> MITIGATED -> RESOLVED -> REOPENED` with mandatory regression evidence and 5-proof bug closure), and updates `current.md` via `update_memory` (flock + digest CAS + backup in `journal/` + hard `<= 12,000` UTF-8 byte cap).

## 5. Readiness boundary

All pack state machines, gates, schemas, simulated `2+2` gang waves, 5-wave
statistical vault + one-shot `NEW19` lockbox, 12-slot `ReviewWorker` lease
renewal & crash recovery, Confluence causal recovery, dual-mirror repair,
registry lifecycles, and CLI daemon restarts are verified on CPU (`0%` GPU).
Connecting physical `4xH200` training checkouts, live Confluence Cloud REST v2
credentials, production S3 buckets, and live Codex/Kimi/Carbon CLI credentials is
an external deployment configuration step.
