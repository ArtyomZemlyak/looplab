# Operator guide

Start with the [CPU quickstart](../README.md). Use `ll serve` for the protocol
API (`/v1/start`, `/v1/submit`, `/v1/ack`, `/v1/finish`, `/v1/status`,
`/v1/next`) and `ll ui` for the same protocol API plus the dashboard, Director
shelves (`ll pipeline`), manual blade triggers, and approval endpoints. For browser
access prefer loopback HTTPS (`--cert`, `--key`, and `LOOPLAB_OWNER_TOKEN`).
Point CLI clients to the listener using `LOOPLAB_SOCKET` (defaults to
`$LOOPLAB_STATE_DIR/control.sock`) or `LOOPLAB_URL`. Configure trusted agent
executables with `ll serve --agent-registry /path/to/owner-backends.yaml` (or on
`ll ui`). The installed protocol schema advertises `looplab/v2`; HTTP command
routes retain the `/v1/` path prefix for client compatibility.

| Task | Command |
| --- | --- |
| Read the installed guide | `ll guide` |
| Start, submit, acknowledge, or finish | `ll start --request @request.json` and the corresponding `submit`, `ack`, and `finish` verbs |
| Inspect compact `<= 2 KiB` meter or full snapshot | `ll status study-id` or `ll status study-id --detail full --json` |
| Claim an obligation (default 120 s lease or custom up to 8 h) | `ll next study-id --claim --lease-ttl-s 3600` |
| Renew an active obligation lease | `ll next study-id --claim --renew-obligation-id ob-id --claim-rev 1 --lease-ttl-s 3600` |
| Wait reactively for settlement | `ll wait target-id --timeout-s 120` |
| Submit and wait for managed stages | `ll run --study-id study-id --stages-file stages.yaml` |
| Run or resume a local Stage DAG outside the ledger | `ll run --study-id study-id --detached --stages-file stages.yaml [--resume-of ATTEMPT --resume-from STAGE]` |
| Observe a shell command or adopt existing work | `ll wrap --study-id study-id -- bash run.sh` or `ll adopt /path/to/output --study-id study-id` |
| Inspect or toggle pinned blades (requires `ll ui`) | `ll pipeline --study-id study-id show` / `ll pipeline --study-id study-id set blade-id advisory` |
| Trigger an enabled manual blade (requires `ll ui`) | `ll pipeline --study-id study-id run blade-id --action-id action-1 --request @inputs.json` |
| Reconcile an interrupted local stage with listener stopped | `ll recover-local INVOCATION [--cancel] [--factory MODULE:CALLABLE]` |
| Test a built-in port adapter | `ll port-test authority sqlite` |
| Serve the zero-dependency MCP surface over stdio | `ll mcp` |

## Управление долгим запуском и восстановление

**Два способа подключения.** По умолчанию работает локальный Unix-сокет с проверкой
пользователя ОС. Для второго слушателя задайте токен владельца или рабочего процесса
в окружении сервиса и выполните
`ll ui --host 127.0.0.1 --port 8794 --allow-loopback-http`.
При этом CLI продолжает использовать сокет. Для одного TCP-слушателя добавьте
`--no-unix-socket`. TLS с парой `--cert` и `--key` использует отдельный TCP-режим
без Unix-сокета. Не задавайте `LOOPLAB_SOCKET` в этом режиме.
Без TLS и явного согласия на локальный HTTP запуск TCP завершается ошибкой.
Права Unix-пользователя действуют только на сокете. Браузер без сессии проверяет
доступ к обзору, при ответе 401 доступна форма входа.

**Постановка в очередь.** В активной версии протокола нужен контракт оценки.
Если список пуст, добавьте его явной поправкой протокола через `ll submit --kind amend`.
Для нескольких контрактов передайте `--eval-contract-id`. Только наблюдение
через `wrap` и `adopt` может автоматически выбрать единственный открытый
исследовательский контракт из нескольких. Для повторной отправки той же работы
передайте прежний `--idempotency-key` с неизменными аргументами и исходниками.

```bash
ll run --study-id trial --stages-file stages.yaml --idempotency-key trial-fit-1 --no-wait
ll status trial --detail full --json
ll adopt 12345 --study-id trial --run-dir ./output --max-artifact-bytes 33554432
```

Команда `run --no-wait` возвращает идентификатор попытки после приёма заявки.
Обычный `run` ждёт короткими запросами до завершения. `--wait-timeout-s`
ограничивает суммарное время ожидания клиента, ноль снимает этот предел.
Истечение срока не останавливает стадию. Владелец может продлить аренду через
`LoopLabClient.renew_driver(study_id)`. Поле `env` стадии содержит строковые пары
и входит в отпечаток конфигурации. Переменные `LOOPLAB_*` и привязки устройств
устанавливает среда исполнения. Максимум на один управляемый выход по умолчанию
составляет 512 МиБ. Большие веса храните отдельно, в выходах объявляйте квитанции.

**Наблюдение за внешней работой.** Повторите `adopt` для обновления показателей.
LoopLab сверяет загрузку ОС, PID и время рождения процесса. Он не получает права
на остановку или повторный запуск. Числовые поля читаются из `metrics.json`,
при его отсутствии из `PROGRESS.json`, либо из файла `--metrics-file`.
Суммарные часы устройств `gpu_hours_cum` учитываются по максимуму наблюдений.
Для логов и файлов результатов действует лимит 32 МиБ на файл. Для более крупных
файлов остаются путь, размер, время изменения и причина пропуска. У JSON с метриками
отдельный предел 1 МиБ. Внешние показатели остаются неподтверждёнными.
После остановки повторите команду с известным `--exit-code`. Если код неизвестен,
результат останется `UNKNOWN`. При завершении исследования можно закрыть прежнее
наблюдение. Новые попытки в этот момент запрещены.

**Восстановление на том же узле.** При остановленном слушателе используйте его
каталог состояния, сокет и при необходимости ту же фабрику. Команда
`ll recover-local --list` показывает кандидатов. Команда `ll recover-local --all`
сверяет процессы и освобождение ресурсов без повторного запуска. Ошибка одной
стадии возвращается отдельно. `--cancel` запрашивает остановку, применяйте его
только намеренно. Локальный исполнитель обновляет файл `.heartbeat` каждые
30 секунд. При утрате финальной записи время из последнего сигнала даёт нижнюю
оценку расхода. Само отсутствие сигнала не доказывает остановку.

**Перенос журналов.** Активную SQLite и WAL держите на локальном диске
(в контейнерах с локальным корнем `overlay` включите `LOOPLAB_ALLOW_OVERLAY_LOCAL=1`,
при этом FUSE и сетевые монтирования для активной БД по-прежнему отклоняются).
Для регулярного копирования вызывайте первую команду из внешнего расписания.
Переменная `LOOPLAB_BACKUP_DIR` задаёт каталог по умолчанию.

```bash
ll backup --state-dir /local/state --to /archive/study --timeout-s 60 --keep-last 5
ll restore /archive/study --to /local/new-state --timeout-s 60
```

Копии отдельных БД согласованы каждая на свой момент. Общей транзакции между
ними нет. На FUSE передаётся закрытый архив. Указатель `LATEST_SNAPSHOT.json`
обновляется после проверки размера и контрольных сумм. Чтение через точку
монтирования не подтверждает завершение записи на удалённом сервере.
Вместо каталога можно передать путь к конкретному архиву. Целевой каталог
должен быть новым и локальным. У прежних занятых резервов сохраняется журнал
в `prior-incarnation`. Новая база требует `reconcile_restore` с независимыми
подтверждениями доверенного оценщика и исполнения. Проверьте прежние процессы,
освобождение ресурсов и затраты до продолжения. Содержимое CAS, рабочие каталоги,
веса, защищённые метки и журнал статистических расходов восстанавливаются отдельно.

## Изменить приоритет, сохранив текущие запуски

Посмотрите `ll lineage --study trial`. Владелец может изменить очередь и стратегию одной
поправкой. Например, пока идут замеры двух моделей, отложить третью и подготовить
проверку ускоренного кода. Сначала посмотрите запрос с `--preview`, затем отправьте
его без этого флага. Проверку возможности перехода сервер выполняет при записи.

```bash
ll amend --study trial --expected-rev 3 --reason 'Сначала проверить ускорение' --preview \
  --plan '{"attempts":{"wave33":{"action":"park"}},"cards":{"speed":{"action":"reprioritize","priority":20}},"strategy":{"anchor_attempt_id":"base","selection_notes":"Сравнить время шага"}}'
```

- В `attempts` и `cards` ключом служит идентификатор. Положительные значения
  `priority` идут раньше нуля, отрицательные позже. Допускаются целые от −10000 до
  10000. Действия `park`, `resume`, `reprioritize` и `supersede` применяются только
  до первой выдачи ресурсов. У `supersede` необязательное поле `replacement`
  указывает другую существующую ветку того же типа. Замещение окончательно.
- У отложенной попытки остаются исходная конфигурация и резерв бюджета. Карты
  освобождаются для других работ. Для смены исходников замещайте старую попытку
  и создавайте новую. Для будущих идей удобнее отложить карточку до подачи заявки.
  Перед завершением исследования возобновите либо заместите отложенные попытки.
- Поле `strategy` обновляет выбранные настройки. Успешная попытка из этого же
  исследования может стать ориентиром графа. Значение `anchor_attempt_id: null`
  возвращает выбор по фактам продвижения. Проверенное продвижение базы выполняется
  отдельно через `promote_base`.
- `ll status trial` выводит краткую сводку в пределах бюджета ответа. В
  `ll lineage --study trial --json` и разделе Lineage доступны причины изменений,
  отложенные карточки, приоритеты, Git и сведения о проверке исходников.

### Привязка следующей серии к проверенным исходникам

Запустите обычную управляемую стадию с ролью `preflight` из чистой рабочей копии Git.
Объявите два разных файла выходами `reference` и `candidate`. Сохраните в них
детерминированные результаты эталонной и новой реализации на одинаковых входах.
После успешного завершения укажите идентификатор попытки проверки.

```bash
ll amend --study trial --expected-rev 4 --reason 'Использовать проверенную реализацию' \
  --plan '{"runtime_gate":"speed-check","attempts":{"wave33":{"action":"supersede"}}}'
```

Сервер сверяет непустые файлы в хранилище по отпечаткам. Для последующих
управляемых экспериментов должны совпадать снимок исходников и чистая Git-ревизия.
Следующую проверочную попытку с единственной ролью `preflight` можно запустить на новой
ревизии без предварительного снятия действующей привязки, после чего переключить
`runtime_gate` одной поправкой. Владелец может снять привязку явной поправкой
`{"runtime_gate":null}`. Смена привязки требует сначала отложить или заместить
несовместимые ожидающие попытки. Допускается сделать это той же поправкой. Идущие
стадии сохраняют свои условия. Проверка охватывает предоставленные выходы. Выбор входов,
полнота сравнения и измерение ускорения остаются задачей автора эксперимента.

### Две независимые пары на одном узле

Укажите в двух отдельных заявках `resources.accelerator_count: 2` и
`resources.gpu_indices: [0, 1]` либо `[2, 3]`. Это множество физических индексов
NVIDIA в доступном инвентаре узла. Без индексов распределитель выберет доступную
пару сам. Стадии получают устройства из резерва, а локальный супервизор процессов
автоматически выделяет непересекающиеся порты `MASTER_PORT` / `LOOPLAB_MASTER_PORT`
на `127.0.0.1` и передаёт `LOOPLAB_GPU_INDICES`. Не задавайте переменные
видимости устройств вручную. Для Slurm, Kubernetes и Ray используйте требования
к ресурсам без локальных индексов.

В пакете UT1 вызовы `stage_plan` и `submit_experiment` принимают
`gpu_indices=(2, 3)`, `fit_overrides={"--cat-id-dropout": 0.0}` и
`predict_overrides={"--lc_full_contract": 1}`. Задавайте прямой вектор аргументов
(не `sh -c`) и точное имя длинной опции со скалярным значением. Для переключателей без
значения используйте исходный список аргументов. Для выбора зарегистрированного оценщика
передайте `eval_contract_id` в `submit_experiment`. При продолжении обучения команда
восстановления передаётся отдельно через `resume_argv`.

## Acceptance verifiers, leases, and recovery

`build_local_runtime` wires four built-in acceptance verifiers out of the box:

1. `HUMAN_APPROVAL` — owner-authenticated approval checks;
2. `KERNEL_RECOMPUTE` — deterministic paired Parquet comparison (`LocalComparison`);
3. `SCHEMA_READBACK` — stdlib JSON Schema subset validation and optional CAS artifact readback (`SchemaReadbackVerifier`; packs register domain schemas via `runtime.register_schema(...)`);
4. `WAVE_MANIFEST` — heterogeneous quorum, provider-family diversity, and CAS manifest verification (`WaveManifestVerifier`), enabling built-in `research_wave` obligations from `pack:novelty` without external glue.

Blocking domain gates using `BLADE_RECEIPT` require an owner-supplied trusted
verifier at the composition root (for example, `samokat_ut1.composition.build_runtime`).

Keep the exact request body, idempotency key, `protocol_rev`, `driver_term`,
`claim_rev`, and invocation identity with recovery evidence. A lost reply can be
replayed safely with the identical body and key; a mutated payload on the same
key is rejected with `409 IDEMPOTENCY_PAYLOAD_MISMATCH`.

Obligation claims default to `CLAIM_TTL_S = 120` seconds. Multi-wave agent jobs
(such as multi-hour review panels) must request `--lease-ttl-s` (up to `28,800`
seconds) and renew through authority `next(..., claim=True,
renew_obligation_id=..., claim_rev=...)` before launching each wave; each renewal
advances `claim_rev` and fences prior claim tokens. `ExecBackend` and
`WorkerPool` persist native session PIDs, process start times, `boot_id`, and
`WaveManifest` records in SQLite (`agent_invocations.sqlite` and `waves.sqlite`),
enabling post-restart process-group cancellation and custody reconciliation
before admitting retries.

To reconcile a local compute stage while the listener is stopped, run
`ll recover-local INVOCATION` (add `--cancel` to terminate surviving descendants
before releasing allocator custody). Managed score-only evaluation submits
`kind="eval"` bound to a settled parent's verified prediction manifest without
re-running `fit`.

## Protected scoring

Configure `verify_protected` at the service composition root and keep the
`ProtectedVault`, `AlphaSpendingLedger`, signing key, and holdout labels in a
trusted scorer boundary outside participant workspaces:

- **Strict private file permissions:** Both `ProtectedVault` and
  `AlphaSpendingLedger` enforce owner-only `0600` regular-file permissions and
  reject symlinks (`O_NOFOLLOW`) on the SQLite database and its `-wal`/`-shm`
  sidecars during initial creation (`create=True`) and on **every** subsequent
  reopen and transaction. Any `0644` or symlinked vault fails closed immediately.
- **Unified statistical ledger:** Attach `AlphaSpendingLedger` to
  `ProtectedVault(..., alpha_ledger=ledger)` to bind physical release
  disjointness (`development`, `confirmatory`, `lockbox`), sequential 5-wave
  α-spending (`0.011 + 0.004 + 0.004 + 0.003 + 0.003 = 0.025`), Holm step-down
  family control, typed `{"score": float, "p_value": float}` validation, and the
  one-shot `FINAL_LOCKBOX` (`α = 0.025`) in a single non-bypassable workflow.
- **Embargo, pre-read burn, and concurrent invalidation:** Confirmatory waves
  require all preregistered slots to be registered before reading. Every ticket
  commits `PRE_READ_BURNED` durably before invoking the scorer; scorer crashes
  or invalid outputs never refund the ticket. If an owner invalidates a slot
  concurrently while a scorer is running, `ProtectedVault.score` detects the
  state change and raises `503 EXECUTION_UNKNOWN` rather than returning silent
  success. Once all wave slots are `SCORED` or `INVALIDATED`, submit the signed
  `protected_disclosure` receipt to settle `wait` targets and unblock
  `DRAINING -> COMPLETED`.

Public event cursors are contiguous per namespace and omit embargoed/restricted
journal rows. Keep raw operator SQLite backups and direct database file access
inside the trusted owner boundary.

## Publication

Approve immutable previews through `/api/approvals/publications` (or the UI
Approvals screen). `PublicationOutbox` serializes delivery with a local file lock
and records a durable `write_intent` immediately after verifying the remote base
state and before issuing the network write. `ConfluenceREST` attaches a
deterministic causal action marker (`LoopLab publication <sha256(action_id)>`) to
page updates (`version.message`) and new-page creations (`looplab-publication`
content property).

If a worker crashes during delivery, `PublicationOutbox` reconciles by readback:
- Updates recover to `PUBLISHED` only when identity, direct parent, incremented
  version, content SHA-256, and causal marker match.
- Crashed new-page creations (`page_id=None`) **require** both `write_intent` and
  the matching causal `action_marker`. A pre-existing foreign page with identical
  XHTML is flagged `CONFLICT` (if crashed before `write_intent`) or held
  `UNKNOWN` (if causal marker is unconfirmed), never falsely marked `PUBLISHED`.

## Verification boundaries (CPU vs live infrastructure)

- **Verified end-to-end on CPU:** Microkernel state machines and leases, SQLite
  authority (`synchronous=FULL` + schema migrations + restore fencing), stage DAG
  and score-only reuse, simulated `4xH200` (`2+2` and `4`-rank) gang allocation
  with `CUDA_VISIBLE_DEVICES=""`, `ProtectedVault` + `AlphaSpendingLedger` 5-wave
  Holm & one-shot lockbox, `ExecBackend` + `WorkerPool` + `ReviewWorker` lease
  renewal and post-restart process-group cleanup, `SchemaReadbackVerifier` &
  `WaveManifestVerifier`, `ConfluencePublisher` causal recovery against a REST v2
  double, and `samokat_ut1` CLI daemon simulation (`ll ui --factory` + `SIGTERM`
  + `ll recover-local`).
- **Requires live target environment at cutover:** Physical `4xH200` NVLink/NCCL
  runs, live PostgreSQL cluster server, live Confluence Cloud space/tokens, live
  S3 bucket object versioning, OS-level `L2-Host`/`L2-Container` sandboxes, and
  live external LLM provider credentials.
