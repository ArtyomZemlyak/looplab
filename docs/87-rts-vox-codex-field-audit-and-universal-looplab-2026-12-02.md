# 87. Полевой аудит 23-часовой кампании Codex в `rts-vox`, устранение трения и универсализация LoopLab (2026-12-02)

- **Статус:** полевой аудит + реализованный пакет универсальных доработок `P0/P1`; оба новых протокола закрыты 2026-12-02
- **Дата:** 2026-12-02
- **Продолжение:** повторная полевая проверка на этом `master` и актуализация OPEN — [doc 89](89-rts-vox-looplab-followup-field-audit-2026-12-03.md)
- **База аудита:** `master` @ `cb1270d84` (после закрытия волны `OPEN-86-01 .. OPEN-86-18` из [doc 86](86-looplab-vs-bash-openresearch-skills-harnesses-and-open-2026-12-01.md)) и фактический журнал 23-часовой кампании внешнего агента Codex над гибридным тактическим ИИ `rts-vox` (`D:/rts-vox-ml/runs`, `113` прогонов, `2026-12-01 -> 2026-12-02`).

---

## 1. Контекст и задача полевой проверки

После слияния пакетов `OPEN-86-01 .. OPEN-86-18` ([doc 86](86-looplab-vs-bash-openresearch-skills-harnesses-and-open-2026-12-01.md)) LoopLab впервые прошёл длительную реальную проверку в **неклассическом для Python-ML домене** — разработке и отборе гибридного боевого ИИ для детерминированной воксельной RTS на Rust (`rts-vox`, Windows 11, CPU-стенд `battle-ai-bench.exe`, симметричные парные матчи по семействам карт, целочисленный `int8` inference).

Цель этого документа троякая:
1. Зафиксировать точные количественные плюсы и минусы работы внешнего агента Codex с LoopLab по первичным журналам (`events.jsonl`, `client_actions.sqlite3`, артефактам `D:/rts-vox-ml/runs` и транскрипту сессии), без ретроспективных приукрашиваний.
2. Синхронизировать статусы протоколов в `docs/audit/*.md` с фактическим состоянием `master` и закрыть кодом в этом же коммите главные точки трения клиентского, `wrap`-, отчётного и файлового контуров, обнаруженные на реальном прогоне.
3. Оформить проверяемые протоколы `OPEN[...]` для двух оставшихся глубоких системных треков (межэпоховая калибровка меняющегося бинарного симулятора + CAS-дедупликация бинарников и ядерный `Win32 Job Object` для деревьев нативных процессов на Windows).

---

## 2. Количественные факты 23-часовой кампании Codex (`rts-vox`)

По прямому разбору `113` каталогов прогонов в `D:/rts-vox-ml/runs` и полного журнала инструментальных вызовов последней сессии Codex (`949` шагов, `~23 ч` настенного времени) получена следующая картина:

| Показатель | Измеренное значение | Инженерная интерпретация |
|---|---|---|
| Всего созданных прогонов (`runs/*`) | `113` (`112` завершены, `1` фоновый `rts-vox-opening-alternate-screen-v1` дождался `node_2` со счётом `metric=0.5125`, `mean_match_points=0.625`) | Агент не бросил LoopLab и довёл серию до проверяемого улучшения (`75%` против `42.5%` на открытом манёвре в `plan-search` и далее промоушен гибридного `v18` в движок). |
| Прямые вызовы MCP-инструментов LoopLab | `0` | В окружении воркера отсутствовал внешний пакет `mcp`, поэтому `looplab mcp` не поднимался, и агент написал собственный CLI-скрипт поверх `HarnessAPI`. |
| Ручное ожидание через `Start-Sleep` / `sleep` в shell | `223` вызова (`1 974 с` = `32.9 мин` чистого простоя сессии) | У агента не было единой блокирующей CLI-команды `looplab wait`, работающей одинаково для нативных узлов и `looplab wrap`. |
| Заполненность `result_commentary` у оценённых узлов | `0.9%` (`1` из `112`) | Написание осмысленного разбора требовало отдельного шага после поллинга; без черновика в квитанции ожидания агент его пропускал. |
| Копии скомпилированного `battle-ai-bench.exe` в `runs/` | `207` файлов = `29.23 GB` | Каждая попытка копировала `148 MB` бинарник целиком без селективного фильтра `seed_include`/`seed_exclude`, read-only hardlink или общего CAS. |
| Инцидент `client_request_conflict` (`ord=247`) | HTTP `422` при первой подаче `submit_experiment` заблокировал повтор с тем же `idempotency_key` после исправления тела | Локальный журнал `looplab/harness/client_requests.py::ClientActions` хранил отклонённый сервером (`400`/`422`) запрос как неразрешимый для нового payload под тем же ключом. |
| Фиктивная стадия `train` (`cmd /c exit 0`) ради оценки двух рук | `ratio=16534.654` (`score_s / train_s`) в `rts-vox-opening-alternate-screen-v1` | Для сравнения готовых политик без обучения внутри LoopLab агенту не хватало прямой составной операции `submit_eval_arms` (`job_role="score"`). |
| Телеметрия ресурсов при `gpus: 0` на Windows | `gpu_hours=0`, CPU/RAM = `null` | CPU-only запуски компилируемого симулятора на Windows не записывали `cpu_total_seconds` и `peak_rss_bytes` в квитанцию обёртки. |
| Загрузка стратифицированных когорт (`per_query`) | Ручной цикл `upload_per_query` по каждому семейству карт + `"all"` | Отсутствовала одношаговая операция разбиения единой таблицы боёв по `slice_key`. |
| Финализация отчёта (`finish_run`) | Отказ валидации при передаче плоского `report={summary, recommendation, ...}` без вложенного `campaign_overview` | Требовалось дублировать поля верхнего уровня внутрь `campaign_overview`. |

### Что в LoopLab отработало образцово (реальные плюсы)
1. **Честная парная статистика и защита от самообмана (`per_query` + парный бутстрап с поправкой Холма из [doc 81](81-campaign-in-one-run-2026-10-14.md)):** именно стратифицированный учёт по семействам карт (`open`, `urban`, ` elevated`, `chokepoint`, `close`) не позволил объявить локальный выигрыш на открытой карте универсальной победой на ближней дистанции (`43%` в close-quarters self-play) и направил архитектуру в сторону гибридного разделения (алгоритмическая геометрия/LOS/щиты + компактный линейный скоринг тактического фокуса).
2. **Журналирование протокола и предрегистрация гипотез:** даже при обходе MCP через Python-скрипт все `113` прогонов сохранили неизменяемые `events.jsonl`, точные сиды и таблицы по-матчевых исходов, что позволило независимо воспроизвести каждый бой.
3. **Идемпотентный фундамент `looplab wrap` и `Composite Gate` из волны `doc 86`:** архитектурный вектор `Thin Zero-Friction Sidecar` полностью подтвердился — внешнему coding-агенту нужен тонкий верификатор, аллокатор ресурсов и статистический судья, а не второй внутренний LLM-планировщик кода.

---

## 3. Реализованные в этом проходе универсальные доработки (`P0/P1`)

Чтобы устранить выявленные в полевой кампании `rts-vox` узкие места без утяжеления ядра, в `looplab/` внесены и покрыты сквозными тестами (`tests/test_universal_looplab_upgrades.py`) шесть универсальных улучшений:

1. **Безопасное погашение отклонённых `400/422` запросов (`looplab/harness/client_requests.py::ClientActions`, `looplab/harness/mcp_server.py::HarnessAPI`):**
   - Добавлен метод `retire_rejected`: когда сервер детерминированно отклоняет авторский запрос кодом `400` или `422` до выполнения побочных эффектов (`validation` / `precondition`), локальная запись `act_<hash>` переводится в `server_effects="rejected_retired"` вместо вечного конфликта.
   - Повторный вызов с тем же логическим ключом и исправленным payload штатно проходит, тогда как ответы `2xx`, `409`, `5xx` и обрывы транспорта сохраняют строгую блокировку от дублирующего `POST`.
2. **Встроенный zero-dependency stdio MCP-сервер (`looplab/harness/stdlib_mcp.py::StdlibMcpServer`, `looplab/harness/mcp_server.py::HarnessAPI`):**
   - Если в Python-окружении не установлен внешний SDK `mcp`, `looplab mcp` автоматически переключается на стандартный JSON-RPC 2.0 stdio-сервер на чистой стандартной библиотеке Python (поддерживаются ревизии протокола `2024-11-05` и `2025-03-26`, а также оба режима фрейминга — построчный JSON и `Content-Length`), экспортируя все инструменты харнеса без внешних зависимостей.
3. **Одношаговые составные операции для внешних оценщиков и отчётов (`looplab/harness/composite.py::submit_eval_arms`, `looplab/harness/composite.py::upload_per_query_slices`, `looplab/harness/composite.py::finish_run`, алиас `looplab/harness/composite.py::finalize_campaign`):**
   - `submit_eval_arms` подаёт сразу несколько готовых рук (`job_role="score"`, `files=...`) в рамках одного предзарегистрированного `experiment` без фиктивной стадии `train`.
   - `upload_per_query_slices` принимает один CSV/TSV/JSONL/JSON файл (или список словарей `rows`), автоматически загружая общий срез `"all"` и каждую когорту `row[slice_key]` одним вызовом.
   - `finish_run` (и экспортированный синоним `finalize_campaign`) автоматически проецирует плоские поля отчёта (`summary`, `objective`, `recommendation`, `key_findings`, `evidence`, `limitations`, `next_steps`) в `campaign_overview`, не требуя ручного дублирования структуры.
4. **Кроссплатформенный учёт CPU/RAM и автозахват метрик в `wrap` (`looplab/harness/external_attempts.py::wrap_command`):**
   - Добавлен кроссплатформенный трекер ресурсов подпроцесса (`Win32 OpenProcess + GetProcessTimes + K32GetProcessMemoryInfo` на Windows и `resource.getrusage` на POSIX), записывающий `resource_usage` (`cpu_user_seconds`, `cpu_system_seconds`, `cpu_total_seconds`, `peak_rss_bytes`) в каждую квитанцию `looplab wrap`, включая чисто процессорные прогоны `gpus="auto:0"`.
   - Добавлены опции автозахвата `--metrics-file`, `--per-query-file` и `--slice-key`, сразу сохраняющие сводку метрик и средние по когортам в долговечную квитанцию попытки.
5. **Блокирующее ожидание без sleep-поллинга (`looplab/cli/wrap_cmds.py::wait`, `looplab/harness/external_attempts.py::wait_for_target`, [CLI reference](guide/cli-reference.md)):**
   - Добавлена команда `looplab wait --run-dir <dir> [--target <id>] [--timeout <sec>]`, блокирующе ожидающая терминального статуса нативного прогона/эксперимента (`events.jsonl`) либо внешней обёрнутой попытки (`external_attempts`) и возвращающая компактную квитанцию с готовым шаблоном `commentary_draft`.
6. **Селективное и hardlink-копирование рабочих деревьев (`looplab/engine/workspace_seed.py::seed_repo_tree`, `looplab/adapters/repo_task.py::EditableSpec`):**
   - В `seed_repo_tree` и `EditableSpec` добавлены фильтры `seed_include` / `seed_exclude` и опция `hardlink_readonly`, позволяющие исключать тяжёлые артефакты сборки (`target/`, `*.exe`, кэши) либо проецировать неизменяемые read-only файлы жёсткими ссылками за миллисекунды и `0` дополнительных байт на диске.

Дополнительно устранены документационные рассинхроны в `docs/audit/*.md` (16 закрытых в волне `OPEN-86` протоколов переведены из `Status: protocol open` в `Status: implemented and verified on CPU` с фиксацией точных коммитов `commit=<sha>`) и уточнена историческая сноска в разделе 4.1 [doc 86](86-looplab-vs-bash-openresearch-skills-harnesses-and-open-2026-12-01.md).

---

## 4. Оставшиеся системные треки (`OPEN[...]`) для следующей итерации ядра

Два архитектурных вопроса, проявившихся на связке Windows + компилируемый Rust-симулятор, выходят за рамки точечного патча и требуют отдельных инженерных пакетов с проверкой инвариантов безопасности:

- *Закрыто 2026-12-02 (`evaluator-epoch-and-binary-cas-missing`):* добавлены дедуплицированное content-addressed хранилище неизменяемых бинарных артефактов `looplab/core/binary_cas.py::BinaryCAS` (`cas/sha256/<ab>/<digest>` с проверкой `SHA256` и read-only hardlink/copy проекцией) и реестр эпох оценщика `looplab/harness/protocol_epochs.py::ProtocolEpochLedger`, требующий калибровочного прогона эталонного рукава (`anchor`/`stock`) перед межэпоховым ранжированием внутри одного `run_id`. См. [протокол и результат](audit/evaluator-epoch-and-binary-cas-missing.md).

- *Закрыто 2026-12-02 (`windows-native-child-fence-and-job-object-missing`, одновременно с `windows-tree-kill-is-not-atomic`):* локальные подпроцессы на Windows в `looplab/runtime/sandbox.py::run_argv` и `looplab/harness/external_attempts.py::wrap_command` запускаются с `CREATE_SUSPENDED` внутри `Win32 Job Object` (`JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`), собирают суммарное процессорное время и пиковую память всего дерева процессов даже после завершения дочерних/внучатых воркеров, а нативные не-Python бинарники без Landlock честно получают `isolation_tier="unconfined_native_binary"` с запретом маркировки `hermetic_fenced` (`looplab/runtime/sandbox.py::require_hermetic_fence`). См. [протокол и результат](audit/windows-native-child-fence-and-job-object-missing.md).
