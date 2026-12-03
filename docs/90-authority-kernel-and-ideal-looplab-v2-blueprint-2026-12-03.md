# Master Blueprint v2: Идеальный LoopLab 2.0 — Authority Kernel, стратегия и план миграции

- **Статус:** финальный синтез после независимого adversarial review (`@architect` / Gemini 4 Carbon High + `@opus` / Claude Opus 5.5 High).
- **База верификации:** `origin/master` @ `a55923370` (2026-12-03 07:06 UTC), репозиторий `looplab` *(строго read-only, граф импортов проверен AST-парсером, все спорные места перепроверены по строкам кода)*.
- **Независимое ревью Opus:** [doc 91](91-opus-adversarial-review-and-strategy-2026-12-03.md).

---

## 0. Исполнительное резюме (6 главных решений v2)

1. **Позиционирование (Q1 — «Почему LoopLab, а не `pi` / `dsh` / Claude Code?»):**
   > **LoopLab — не агент и не харнес. LoopLab — это независимая научная лаборатория (судья + несгораемый журнал + диспетчер железа), в которой работает любой агент.**
   Статистика (`Holm`/`bootstrap`) и оркестрация субагентов коммодитизированы. Некоммодитизируемый ров LoopLab — **разделение властей («судья ≠ игрок» в отдельном OS-принципале)**, переживание смены агента/харнеса/сессии, арбитраж общего `4×H200` между конкурирующими агентами, принудительное негативное знание (`Kill-List` / `ProvenProblem`) и защита от *Winner's Curse* по построению.
2. **Форм-фактор (Q2 — Framework vs Companion):**
   **Тонкое без-LLM ядро `looplab-kernel` (Authority Plane, ~25–35k LOC) + тонкие адаптеры под харнесы (`Codex`/`Claude Code`/`pi`/`dsh`/`Antigravity`) + опциональный беспривилегированный клиент `looplab-autopilot` (разделённый на лёгкий `worker-pool` ~1.5k LOC для роев вроде `6 Codex + 6 Kimi` и замороженный `legacy-researcher` ~150k LOC).** Ядро не импортирует LLM — это проверяется `import-linter` в CI.
3. **Модель управления (Q3 — кто кем управляет):**
   Третья парадигма — **разделение власти и инициативы (`Authority / Initiative Split`) поверх единой очереди `Obligations` (модель Temporal) + `Driver Lease` (epoch) + 8 жёстких инвариантов ядра.**
   Главный закон поля из 131 прогона RTS Vox (`123/123` обязательных vs `0/123` опциональных): **«Обязательное или несуществующее»**. Поверхность агента сжимается до **4 записывающих глаголов (`ll start`, `ll submit`, `ll finish`, `ll ack`) + 2 читающих (`ll status`, `ll next`/`wait`)**, генерируемых из **одной схемы** (CLI `ll` + Python SDK + zero-dep stdlib MCP + HTTP). `compare` и запись `KILL` в негативное знание выполняются **автоматически внутри `ll submit`**.
4. **Правильный архитектурный разрез (исправление v1):**
   Граница проходит **не** между «балластом (cards/concepts/speculation) и золотом» (у `cards` 32 внешних импортёра, `card_reservation` выдаёт node-id, у `concepts/claims` 47 импортёров), а **по импорту LLM** (`Authority Kernel` без LLM vs `Autopilot` с LLM). Переход идёт через **Strangler-паттерн + немедленную заморозку фич**, а не удаление 240k LOC на месте.
5. **Безопасный Plugin SPI (Zero Core Edits без дыры в TCB):**
   Интеграции (`event_sinks` вроде MLflow, `publication workers` вроде Confluence, `cluster workers` вроде Slurm/K8s) работают **вне процесса ядра** через публичный API и scoped-токены. **Authority-плагины** (validators, scorers, rulepacks) ставит только оператор **вне агентского дерева**, их `SHA-256` пиннится в `eval_contract_sha256` и они проходят `negative_selftest()`. Публикация в Confluence идёт как `publish`-obligation с **обязательным `human_approval`**, выполняется через MCP харнеса (никаких PAT внутри LoopLab) и проверяется по `readback`-квитанции.
6. **Первый шаг — Gate 0 «Ценность A/B» (недели 1–2):**
   Перед 3–4-месячным strangler-переездом замораживаем фичи в старом движке, переносим `sidecar_benchmark.py` в `benchmarks/` (не удаляем!) и проводим контролируемый A/B «голый агент + bash vs агент + LoopLab» с инъекциями отказов. Если LoopLab не даёт измеримого снижения ложных положительных заявлений при оверхеде `≤ 10%` — продукта нет.

---

## 1. Кодовый диагноз `origin/master` (`a55923370`) — с учётом графа импортов

### 1.1. Масштаб и реальная структура монолита

| Слой репозитория | Файлы | LOC | Ключевые факты (`a55923370`) |
|---|---:|---:|---|
| Пакет `looplab/` | 631 `.py` | **350 369** | 101 CLI-команда, 51 MCP-тул, ~308 настроек (`config.py` 4 798 LOC), 65 файлов в `harness/` |
| Скрипты / бенчмарки | 74 `.py` | 26 723 | Вспомогательный код вне `looplab/` |
| Тесты (`tests/`) | 1 559 `.py` | **456 066** | ~19 029 `def test_` (~26k кейсов), **63 охранных мета-теста**; на `speculation`/`concept`/`claims` ссылаются **144 / 245 / 267** тестовых файлов |
| UI (`ui/src/`) | 326 файлов | **88 384** | `ru.json` 10 437 LOC, `AssistantBar.jsx` 4 224, `CardBoard.jsx` 2 255, `ConceptView.jsx` 1 542 |
| **ИТОГО** | **2 590** | **921 542** | Темп с 01.11.2026: **132 коммита, `+63 639 / −6 519` LOC** (добавляется в 10× больше, чем удаляется) |

### 1.2. Распределение 350 369 LOC `looplab/` и реальное сцепление

| Подсистема | Файлы | LOC | Доля | Внешнее сцепление (проверено AST / grep) | Истинная роль |
|---|---:|---:|---:|---|---|
| Базовый движок и поиск (`engine/`, `search/`) | 94 | 65 474 | 18.7% | **23 модуля `engine/` (34.7k LOC)** импортируют `core.llm`/`tool_loop`; 37 рёбер `engine→agents`, 20 `engine→tools`, 4 `engine→harness`; **`eval_stages.py:1877` вызывает LLM (`agentic_text`) прямо в пути оценки стадии** | Сплав детерминированной state machine и LLM-исследователя |
| Сервер API (`serve/`) | 91 | 50 359 | 14.4% | `run_commands.py` 4 525, `runs.py` 4 241, `control_validation.py` 3 078 | Раздутый HTTP-слой поверх обоих контуров |
| Примитивы, конфиг, LLM (`core/`) | 97 | 40 625 | 11.6% | `config.py` 4 798 (~308 полей), `models.py` 3 697, `llm.py` 3 420; закрытый кортеж `DEVELOPER_BACKENDS` (`config.py:485`) | Смешаны чистые модели ядра и настройки Autopilot |
| Карточки и спекуляция (`speculation`/`cards`) | 11 | 21 504 | 6.1% | **32 внешних импортёра** (`orchestrator`, `evaluate`, `resources`, `events/replay`, `core/models`, `node_build`). `core/cards.py`: *«1 card = 1 hypothesis, ~360 import sites»*; `card_reservation` выдаёт node-id | Не «отдельный балласт», а ядро внутреннего Autopilot |
| События и replay (`events/`) | 36 | 20 362 | 5.8% | `events/replay.py` (3 055) тянет `card_ledger`, `replay_cards`, `replay_concepts`; `mlflow_export.py` (378) уже умеет live tail | Хороший фундамент, но завязан на проекции Autopilot |
| Концепты, клеймы, governance (`concept*`/`claim*`) | 38 | 20 218 | 5.8% | **47 внешних импортёров** (`engine/lessons` тянет 7 модулей + `novelty`, `memory`, `strategy`, `core/models`, `events/replay`) | Подсистема знаний Autopilot + 22 CLI-команды |
| Внешний харнес, MCP (`harness/`) | 62 | 19 348 | 5.5% | `mcp_server.py` (1 767 / 51 тул), `composite.py` (1 032); `finish_run()` (`composite.py:410`) шлёт `run_abort`; `PublicationOutbox` вызывается **только** в `sidecar_benchmark.py` | Перегруженный внешний фасад; `docs/guide/external-harness.md` = 1 629 строк |
| Инструменты агентов (`tools/`) | 33 | 19 063 | 5.4% | `run_tools`, `log_tools`, `dev_probe`, `mcp_tools`, `skills` | Инструментарий внутреннего Autopilot / Assistant |
| Deep Research, память, уроки | 20 | 15 072 | 4.3% | `research_cadence.py` (2 332): ровно **1** цикл `deep_research_every` (12 файлов), `research_completed` (26 файлов) | Жёстко зашитый одиночный трек |
| **Runtime, GPU, песочница, кластер** | 15 | **14 864** | **4.2%** | `resources.py` (`PerDeviceGpuAllocator`), `lease_supervisor.py`, `sandbox.py:2812` (`ClusterSandbox` впаян, но `config.py:3752` отрезает его от `external_harness` и `eval_parallel > 1`!) | **Золотой инфраструктурный слой** (требует live GPU проверки) |
| Внутренние агенты (`agents/`) | 29 | 12 683 | 3.6% | `cli_agent.py` (750) умеет headless CLI, но привязан к `Developer` и закрытому `DEVELOPER_BACKENDS` | Часть Autopilot |
| Адаптеры задач (`adapters/`) | 15 | 10 106 | 2.9% | `repo_task.py` (2 940): `host_scorer`, `artifact`-узлы; `repo_developer.py` (4 003) | `RepoTask` — в ядро; `repo_developer` — в Autopilot |
| **Научная строгость (`trust`, `lockbox`, `per_query`, `gate`)** | 31 | **9 773** | **2.8%** | `lockbox.py` (1 305 — в docstring прямо требует отдельный OS-принципал!), `per_query.py` (1 186), `holdout.py` (926), `gate_contract.py` (356), `paired.py` (318), `binary_cas.py` (236), `protocol_epochs.py` (203), `decision_power.py` (73) | **Главное чистое ядро LoopLab — компактная извлекаемая библиотека** |
| CLI и maintenance (`cli/`, `maintenance/`) | 20 | 9 363 | 2.7% | 101 команда (17 `inspect`, 14 `governance`, 9 `wrap`, 9 `harness`, 8 `concept`…) | Расползшийся интерфейс |
| **Assistant + Watch + `bg_tasks`** | 9 | **8 315** | **2.4%** | `assistant_watch.py` (1 784) импортируют **только** `serve/assistant*` и `capability_store` (движок его не знает); `bg_tasks.py` (404) | Хорошо изолирован → легко выносится; **нельзя** тащить его чат-модель в Authority Kernel |
| Бенчмарки (`judgebench/`, `mlebench*`, `audit`/`corpus`) | 18 | 7 050 | 2.0% | У `judgebench` 1 импортёр (`cli/audit_cmds`) | Дёшево выносится в `looplab-bench` |
| Декабрьский sidecar (`wrap`, `external_attempts`, `campaign_rbac`) | 12 | 6 190 | 1.8% | `harness/checkpoints.py:36` лениво тянет `external_attempts`, а `checkpoints` импортируют `engine/eval_stages`, `engine/external_watch`, `serve/agent_events`, `serve/routers/runs` | Уже успел пустить корни в `engine/` через `checkpoints` (4 обратных ребра `engine→harness`); `sidecar_benchmark.py` (1 127) — 0 импортёров, но нужен для Gate 0 |

### 1.3. Главный системный вывод диагностики

В `a55923370` одновременно сломаны две вещи:
1. **Внутренний Autopilot (крупнейшая часть кода, ~150k+ LOC) физически сплавлен с научным ядром** (включая LLM-чек стадии в `eval_stages.py:1877`), при этом **в поле он не используется** и не имеет ни одного внешнего бенчмарка (`no-external-benchmark-number-exists`, `no-research-lifecycle-benchmark-number`).
2. **Внешний контур (единственный, где идёт 100% реальной полевой работы — 131 run RTS Vox, MiniOneRec) перегружен 51 MCP-тулом, 24 флагами `wrap` и 1 629 строками гайда**, из-за чего поле показало жёсткий закон: **обязательные глаголы приняты в `123/123` драйверах, все опциональные — в `0/123`**.

---

## 2. Ответ на три стратегических вопроса (Q1 / Q2 / Q3)

### 2.1. Q1 — Позиционирование против `pi` / `dsh` / Claude Code / Codex / Antigravity

Неправильный ответ — соревноваться с харнесами по статистическим скриптам, чату в UI, кронам или оркестрации субагентов. Статистику агент пишет на `scipy` за 5 минут (в RTS Vox Codex сам считал парные разборы при `0` вызовов `compare_experiment`), а харнесы (`pi`, `dsh`, Claude Code, Antigravity `/teamwork`) развиваются командами в сотни инженеров.

**Правильный ответ — Разделение властей («Судья ≠ Игрок»):**
> **Аналогия:** Git и CI не конкурируют с IDE — они делают работу из любой IDE проверяемой. **Используйте `pi` / `dsh` / Claude Code / Codex / Antigravity, чтобы думать и писать код. Используйте LoopLab, чтобы результату можно было верить, чтобы железо не сталкивало агентов лбами и чтобы ни одна сессия, агент или харнес не потеряли и не подделали знание кампании.**

Пять структурных свойств, которые **принципиально недоступны** ни одному кодинг-харнесу:

| # | Некоммодитизируемое свойство | Почему харнес (`pi`/`dsh`/Claude Code) структурно не может | Что уже есть в `a55923370` |
|---|---|---|---|
| 1 | **Судья ≠ игрок (другой OS-принципал).** Скорер, `Lockbox` и журнал недоступны агенту на уровне ОС | Харнес исполняется *от имени агента*, с его UID и правами. Он может *попросить* агента не трогать eval, но не может физически запретить | `job_role=score` + `expected_evaluator_digest` (138/138 в поле), `core/lockbox.py` + Landlock + прямое указание на отдельный OS-принципал |
| 2 | **Несгораемый контекст поверх смены агента, харнеса и сессии.** Кампанию начал Codex, продолжил Claude Code, ночью дожал пул воркеров | Состояние харнеса = его сессия. При смене харнеса/сессии теряются протокол, история сравнений и тупики | `events.jsonl` + `fold()`, `ProtocolEpoch`, `authority_epoch` |
| 3 | **Межагентный арбитраж общего GPU-железа.** 2 сессии + рой на одном `4×H200` без коллизий и утечек | Каждый харнес видит только свои дочерние процессы | `PerDeviceGpuAllocator` по UUID, POSIX `lease_supervisor`, Win32 Job Object |
| 4 | **Принудительное негативное знание (`Kill-List` / `ProvenProblem`).** Следующий агент не может молча повторить убитую ветку | Харнес хранит память как текст (`AGENTS.md`), но не валидирует подачу эксперимента | `admission_registry.py` (`ProvenProblem` / `Kill-List`) — нужно сделать обязательной проверкой на `ll submit` |
| 5 | **Протокол как математический контракт против *Winner's Curse*.** Одна семья сравнений на кампанию (Holm по *всем показанным* агенту вердиктам), one-shot `Lockbox` на уровне датасета | Харнес не ведёт глобальный учёт всех «подсмотренных» сравнений между сессиями | `per_query.py`, `gate_contract.py`, `decision_power.py`, `lockbox.py` |

**Что мы сознательно НЕ строим заново в ядре LoopLab** (убрано из v1 после ревью `@opus`):
- чат-ассистента (`serve/assistant.py` + `AssistantBar.jsx` 4 224 LOC — клон Claude Code);
- generic `cron` / `shell` / `mcp_task` планировщик;
- per-vendor парсеры/флаги для 6+ CLI-агентов внутри ядра;
- хранение чужих секретов (Confluence PAT) и прямую запись в SaaS из ядра.

### 2.2. Q2 — Self-contained framework или Companion layer?

**Вердикт: Строгое слоёное ядро (`Authority Kernel` без LLM) + тонкие адаптеры под харнесы + опциональный беспривилегированный клиент (`Autopilot` = лёгкий `worker-pool` + замороженный `legacy-researcher`).**

- **Почему не монолитный full framework:** (1) в бою используется только внешний режим; (2) внутренний Autopilot не имеет ни одного бенчмарка; (3) LLM в пути оценки (`eval_stages.py:1877`) разрушает тезис «судья ≠ игрок».
- **Почему не «просто пассивная библиотека/SDK»:** (1) нужен **не-LLM демон научного времени** (аренды GPU, stage-DAG, watchdog, reaping, защищённый скоринг, очередь `Obligations`), который живёт, когда агент уснул или умер; (2) для ночных кампаний и **гетерогенных роев `6 Codex + 6 Kimi`** (которые одиночный `Codex` или `Claude Code` сам спавнить не умеет!) нужен опциональный лёгкий **беспривилегированный `looplab-worker-pool`** (~1.5k LOC), который ставится отдельно (`pip install looplab[pool]`) и ходит в ядро строго через публичный API.

### 2.3. Q3 — Кто кем управляет? Парадигма «Authority / Initiative Split + Obligations»

Ни чистый Pull (агент пропускает всё опциональное: `0/123`), ни чистый Push (LoopLab превращается в харнес и ломает импровизацию R&D) сами по себе не работают.

**Рекомендуемая третья парадигма (по модели Temporal):**
- **Инициатива** (что пробовать, как дебажить баг в данных) — у **харнеса/агента** (или `worker-pool` ночью).
- **Власть** (что является истиной, какие переходы допустимы, кто держит GPU и права записи) — у **Authority Kernel**.
- **Связующий объект — единая очередь `Obligations` (обобщённый `StepPacket`):** и интерактивный Pull-агент (`ll next`), и ночной Push-воркер берут **один и тот же объект `Obligation`** с явным контрактом проверки `acceptance`.
- **Однозначное владение — `Driver Lease` (epoch):** в каждый момент у кампании ровно один `driver` с монотонным `epoch` (лечит `docs/84` F1, где агент 119 минут передавал работу сам себе); остальные участники — `worker` (берут obligations) или `observer`. Смена драйвера — явное событие `driver_handoff`.

#### Восемь жёстких инвариантов Authority Kernel (делают контроль герметичным)
1. **Нет метрики без скорера ядра.** Числа порождает только защищённый скорер ядра (`job_role=score`, уже 138/138 в поле). `result.json` воркера никогда не принимается как evidence.
2. **Нет научного утверждения без fact-id вердикта.** В отчёте любое «лучше/хуже/без изменений» привязано к `fact_id` вердикта гейта; без него текст маркируется `exploratory`.
3. **Нет дробления кампании.** `ll start` с существующим `task_id` по умолчанию **присоединяется** к текущей кампании (новый `Node`), а не создаёт новый run (лечит «44 рана на один `task_id`» из `docs/89`). Новая кампания — только по явному `--new-campaign --reason`.
4. **Нет тихого дрейфа протокола.** Любое изменение eval-входов, скорера, `validator` или `rulepack` (их SHA-256) создаёт новую `ProtocolEpoch`; сравнение через границу эпохи требует калибровочного моста.
5. **Одна семья сравнений на кампанию.** Holm/FDR считается по **всем** сравнениям, чьи вердикты были *показаны* агенту (защита от forking paths и *Winner's Curse*).
6. **Глобальный одноразовый `Lockbox` на уровне датасета**, а не кампании (иначе lockbox «отмывается» новым раном).
7. **Принудительное негативное знание.** Повторная подача с тем же `hypothesis_key` / попаданием в `Kill-List` (на уровне проекта с областью применимости) получает typed refusal и требует явного `--override-reason`, который попадает в финальный отчёт.
8. **Отдельный OS-принципал для Authority.** Скорер, `Lockbox` и `events.jsonl` принадлежат пользователю/контейнеру `looplab`; агент работает от своего UID и пишет в журнал только через API. На Windows (где отдельный UID недоступен) ядро честно понижает доверие в каждом вердикте до `trust_level=same_principal`.

#### Закон поля «Обязательное или несуществующее» → Минимальная поверхность (4 write + 2 read)

Любая научная функция либо **встроена в обязательный глагол / выполняется автоматически**, либо её нет на дефолтной поверхности агента. Все 4 транспорта (**CLI `ll`, Python SDK, zero-dep stdlib MCP, HTTP**) генерируются из **одной схемы команд** с CI-тестом паритета (CLI/SDK первичны для скриптовых драйверов `run-*.py`, 6-туловый stdlib MCP — для интерактивных чат-харнесов).

| Глагол | Тип | Что делает | Что происходит **автоматически** внутри ядра |
|---|---|---|---|
| `ll start` | write | Открыть или присоединиться к кампании по `task_id` (объявить `eval_contract`, `control`, гипотезу) | Авто-присоединение (инвариант 3), предрегистрация, `ProtocolEpoch`, захват `Driver Lease` |
| `ll submit` | write | Подать попытку (`--kind artifact \| experiment \| eval`, `--parent`, `--arms`, `--gpus 2+2`, `--cmd`, `--hypothesis`) | Immutable snapshot (commit SHA / tree-hash + closure), проверка `Kill-List`, `BinaryCAS`, аренда GPU (`PerDeviceGpuAllocator`), запуск + защищённый скорер ядра, **авто-compare** при объявленном контроле, **авто-запись `KILL`** в негативное знание |
| `ll finish` | write | Закрыть кампанию (`run_finish` → `EV_RUN_FINISHED(outcome="completed")`, никогда `run_abort`!) | Сводный `Composite Gate` по всей семье сравнений (Holm/TOST/MDE), рендер отчёта из `fact_id`, проверка обязательных комментариев с `fact_refs`, создание obligation `publish` в статусе `awaiting_approval` |
| `ll ack` | write | Закрыть `Obligation` квитанцией (результат `research_wave`, readback публикации Confluence, решение) | Валидация по `output.schema.json` + проверка поля `acceptance` (`kernel_recompute` / `schema+readback` / `wave_manifest` / `human_approval`) |
| `ll status` | read | Компактная сводка (`≤ 2 KiB`): состояние, вердикты, активные GPU/obligations, `next_action` (как UX-подсказка) | — |
| `ll next` / `ll wait` | read / block | Взять следующую `Obligation` (или реактивно дождаться завершения узлов/волн без `Start-Sleep`) | Реактивный wakeup + аренда obligation с TTL |

*(Операции `lockbox reveal`, `ll cancel <attempt>`, `ll trigger`, `ll import` с меткой `provenance=unverified`, ad-hoc `ll compare` вынесены в операторские/админские подкоманды вне дефолтной поверхности агента. Ключ идемпотентности — `(campaign, arm, attempt_no)` + явный `--retry-of <attempt>`, CAS-фенсинг скрыт внутри SDK.)*

---

## 3. Целевая архитектура «Идеальный LoopLab 2.0»

```mermaid
flowchart TD
    subgraph HARN["Harness Layer (НЕ LoopLab): pi / dsh / Claude Code / Codex / Antigravity"]
        AG["Интерактивный агент: пишет код, ведёт R&D, держит свой Confluence MCP"]
        HK["Тонкий адаптер (15 строк AGENTS.md + PreToolUse deny + Stop-hook obligations)"]
    end

    subgraph POOL["looplab-autopilot (опционально, клиент API БЕЗ привилегий)"]
        WP["looplab-worker-pool (~1.5k LOC): claim Obligations -> generic exec (6×Codex + 6×Kimi)"]
        LEG["looplab-legacy-researcher (~150k LOC, ЗАМОРОЖЕН): старый LLM-engine, cards, concepts, assistant"]
    end

    subgraph KERN["looplab-kernel: Authority Plane (~25-35k LOC, 0 импортов LLM, отдельный OS-принципал)"]
        SURF["Единая схема протокола (4 write + 2 read) -> CLI ll / Python SDK / stdlib MCP / HTTP"]
        SM["State Machine: Campaign -> Node(artifact | experiment | eval) -> Attempt + ProtocolEpoch"]
        OB["Obligations Queue + Driver Lease + Scientific Triggers (every_nodes, plateau, gate_inconclusive)"]
        SCI["Protected Scorer Runner + Composite Gate (Paired/Holm/TOST/MDE) + Global Lockbox + Kill-List"]
        DAEM["Non-LLM Compute Daemon: PerDeviceGpuAllocator (UUID), POSIX/Win32 Supervisor, Stage-DAG, BinaryCAS"]
        LOG["Single events.jsonl + Versioned Tolerant Fold (opaque_extensions для legacy-событий)"]
    end

    subgraph EXT["Out-of-Process Extensions (публичный API + scoped tokens)"]
        SINK["Event Sinks (read_events): MLflow LiveTracker, Strelka, WandB"]
        PUB["Publication Workers (ack:publish + human_approval): Confluence readback"]
        CL["Cluster Workers (claim:compute): Slurm / Kubernetes / SSH / Ray"]
    end

    UI["Focused UI (~30-40k LOC): Banded Grid-Pack + Auto-Collapse Graph, Evidence Viewer, Approvals"]

    AG --> SURF
    HK --> SURF
    WP --> SURF
    LEG --> SURF
    SURF --> SM --> LOG
    SM --> OB
    SM --> SCI
    SCI --> DAEM
    SINK --> SURF
    PUB --> SURF
    CL --> SURF
    UI --> SURF
```

### Контракт границ (проверяется `import-linter` в CI — Gate 7)

| Пакет / слой | Чем владеет | Что СТРОГО ЗАПРЕЩЕНО |
|---|---|---|
| **`looplab-kernel`** (~25–35k LOC) | `events.jsonl` + versioned tolerant `fold()`, Campaign/Node/Attempt, `EvalContract` + `ProtocolEpoch`, `PerDeviceGpuAllocator` + `lease_supervisor` + `sandbox` + `BinaryCAS`, защищённый скорер, `Composite Gate` (Holm/TOST/MDE), глобальный `Lockbox`, `Kill-List`, очередь `Obligations` + `Driver Lease`, рендер фактов отчёта | Любой импорт `core.llm`, `agents`, `tools`, `serve` (проверяет CI!). Спавн LLM/CLI-агентов, хранение PAT/кредов внешних SaaS, сетевые записи наружу |
| **Surfaces** (~3–5k LOC) | Генерация `CLI ll` + Python SDK + stdlib MCP + HTTP из одной спецификации команд | Расхождение логики между поверхностями (тест паритета в CI) |
| **Harness Adapters** (<1k LOC) | 15-строчный блок в `AGENTS.md`/`CLAUDE.md`, `PreToolUse` deny на `protected_paths`, `Stop-hook` на незакрытые `must`-obligations | Право утверждать истину (hook ускоряет UX, но ядро всегда проверяет само) |
| **`looplab-worker-pool`** (~1.5k LOC, opt-in) | Generic subprocess pool для `research_wave` (`6 Codex + 6 Kimi`) и ночного `ll autopilot --driver codex`: `max_parallel` по RAM, per-provider семафоры, `CUDA_VISIBLE_DEVICES=""`, read-only mount, проброс proxy/no_proxy, `--non-interactive`, wall-time cap, кворум, арбитр | Прямой доступ к `events.jsonl`, скореру или `Lockbox`; vendor-специфичные хрупкие парсеры |
| **`looplab-legacy-researcher`** (~150k LOC, заморожен) | Старый внутренний LLM-движок (`orchestrator`, `cards`, `speculation`, `concepts`, `claims`, `lessons`, `novelty`, `agents/`, `assistant*`) | Новые фичи (заморозка!), привилегированный доступ мимо API ядра. Удаляется по телеметрии в Фазе 3 |
| **Out-of-process Extensions** | `MLflow` tailer, Confluence publication worker, Slurm/K8s/SSH compute workers | In-process выполнение внутри процесса ядра |

---

## 4. Безопасный Plugin SPI и единый контур автоматизации / роев

### 4.1. Разделение плагинов на Non-Authority и Authority (закрытие дыр v1)

В v1 была критическая уязвимость: in-process Python-плагины внутри агентской папки `.looplab/plugins/` позволяли агенту «написать себе судью» (`validator → always PASS`) или monkeypatch'нуть `fold()`. В v2 эта дыра закрывается жёстко:

| Класс расширения | Как запускается | Кто устанавливает | Примеры | Как проверяется ядром |
|---|---|---|---|---|
| **Non-Authority Extensions** *(out-of-process)* | Отдельный процесс/демон, общается с ядром по HTTP/SDK с узким scoped-токеном (`read_events`, `ack:publish`, `claim:compute`) | Агент или оператор — свободно, **0 правок ядра, 0 прогонов 26k тестов** | `MLflow LiveTracker`, Strelka/Telegram, Confluence worker, `Slurm/K8s/SSH` worker, конфиги воркеров `kimi` | Scoped-токен не даёт прав менять оценки/вердикты/lockbox; `ll ack` валидирует `output.schema.json` и `acceptance` |
| **Authority Plugins** *(in-process TCB)* | Pure-function Python-валидаторы, стат-тесты, `host_scorer`, `Reporting Rulepack` | **ТОЛЬКО оператор**, физически **вне** дерева репо, куда пишет агент (например, `/etc/looplab/authority/` или read-only CAS) | CPU-гейт непустоты фич до GPU, доменный `host_scorer`, `Rulepack v3.2` | `SHA-256` файла входит в `eval_contract_sha256` (смена ⇒ новая `ProtocolEpoch`) + обязательный `negative_selftest()` (защита от деградации грейдера из *Who Verifies the Verifier?*) |

### 4.2. Универсальная схема `Obligation` + типизированный ответ (`TaskEnvelope` + `output.schema.json`)

Единый объект для **всех** задач (реализация гипотезы, волна deep research `6 Codex + 6 Kimi`, публикация 10 страниц Confluence, кластерный compute):

```json
{
  "obligation_id": "ob-ut1-0412",
  "campaign": "ut1",
  "epoch": 7,
  "class": "must | should | info",
  "kind": "implement_hypothesis | research_wave | publish | compute_job | diagnose_failure",
  "claimable_by": ["driver", "worker:pool", "worker:slurm"],
  "context": {
    "hypothesis": "Снять переобучение head-слоя через temperature annealing",
    "kill_list": ["НЕ трогать lr > 3e-4 (n04, n08)"],
    "proven_problems": ["PP-07: калибровка проседает на редких запросах"],
    "slices": ["cold_start", "long_tail", "ranking_head", "data_leaks", "loss_calibration", "speed_memory"]
  },
  "constraints": {
    "protected_paths": ["eval/**"],
    "gpu": "none",
    "repo_access": "read_only",
    "deadline_s": 900
  },
  "output_schema": "schemas/wave_memo.json",
  "acceptance": "wave_manifest | kernel_recompute | schema+readback | human_approval",
  "lease": {"holder": null, "expires_at": null}
}
```

### 4.3. Как работают multi-track Deep Research, крон и рой `6 Codex + 6 Kimi` без 4-го планировщика

1. **Научные триггеры живут в ядре (`every_nodes`, `plateau_detected`, `gate_inconclusive`):** когда наступает условие (например, каждые 3 узла для быстрого разбора ошибок, каждые 10 узлов для глубокого `6+6` роя), ядро **не спавнит процессы**, а просто кладёт в очередь типизированную `Obligation(kind="research_wave")` с `WaveManifest`-требованиями (`min_completed >= 8`, `require_families >= 2`, `arbiter != author`, `CUDA_VISIBLE_DEVICES=""`).
2. **Временные триггеры (`cron`, например ночной arXiv в 03:00) не дублируются в ядре:** ОС `cron` / `systemd timer` / Antigravity `/schedule` вызывает одну команду `ll trigger --campaign ut1 --track nightly_arxiv`, которая создаёт такую же `Obligation`.
3. **Исполнитель волны — взаимозаменяемый:**
   - Если у пользователя открыт **Antigravity `/teamwork`** или **`dsh`** — они сами забирают `Obligation` через `ll next` и раскладывают по своим воркерам.
   - Если пользователь работает с **Codex / Claude Code / в автономном ночном режиме** — опциональный **`looplab-worker-pool`** (~1.5k LOC) забирает `Obligation` через `ll next` и поднимает **6 Codex + 6 Kimi** через один generic exec-runner (переиспользуя `_resolve_launcher` и `LOOPLAB_TASK.md` из `cli_agent.py` + `kill-tree` из `bg_tasks.py`):
     - `max_parallel` ограничен по RAM и per-provider семафору (`codex: 3`, `kimi: 3`) + jitter;
     - `CUDA_VISIBLE_DEVICES=""`, read-only mount репо, обязательный `--non-interactive`, явный проброс `http_proxy`/`no_proxy`, preflight проверки auth до запуска, бюджет по wall-time (не хрупкий парсинг токенов);
     - после достижения кворума (`≥ 8/12`) вызывает арбитра и закрывает obligation через `ll ack` с `WaveManifest`.
4. **Confluence 10 страниц без хранения PAT и с соблюдением правила подтверждения:**
   - `ll finish` рендерит факты (`fact_id` + SHA-256 + 300-DPI схемы) и создаёт `Obligation(kind="publish", claimable_by=["driver"], status="awaiting_approval")`.
   - В UI / чате человеку показываются `space`, список из 10 `title`/`pageId` и превью содержания.
   - После явного `Approve` интерактивный харнес (`driver`) публикует через **свой** Confluence MCP (ноль PAT внутри LoopLab!) и вызывает `ll ack` с `TaskEnvelope` (`pages_expected: 10, pages_verified: 9, status: "partial", side_effects: [...]` после readback). Ядро сверяет SHA-256 readback с отрендеренными фактами и при `partial` переоткрывает obligation ровно на 1 упавшую страницу.

---

## 5. Матрица превосходства над альтернативами 2026 и «North Star» сценарий

### 5.1. Чем LoopLab 2.0 побеждает каждую систему 2026 года

| Система | Что берём и усиливаем | Где она структурно слабее | Чем LoopLab 2.0 однозначно побеждает |
|---|---|---|---|
| **Прямой `bash + Python + Git + Skills`** | Нулевой оверхед на `torchrun`/`2+2` DDP, полная свобода кода | Нет GPU-арбитража, нет `Lockbox` в другом UID, дубли при падениях, `Kill-List` — текст без принуждения | `PerDeviceGpuAllocator` + POSIX/Win32 supervisor + глобальный `Lockbox` + авто-compare + принудительный `Kill-List` при оверхеде `≤ 10%` |
| **`alphaXiv/OpenResearch` (`orx`)** | Git worktrees, локальная БД, плагинные compute-бэкенды (`Slurm/K8s/SSH/Ray`), дружба с Claude Code / Codex | Нет разделения «судья ≠ игрок», нет Holm/TOST/MDE по семье сравнений, нет `Lockbox`, нет защиты от *Winner's Curse* и тихой смены скорера | Те же worktrees + out-of-process `Slurm/K8s` воркеры, **плюс** Authority Kernel в отдельном OS-принципале и математическая защита от самообмана |
| **`DeepSeek Harness` (`dsh` / Cordis)** | Композируемость, чистые границы плагинов, оркестрация агентов | Это универсальный кодинг-харнес: исполняется от имени агента, нет научной state machine, GPU-аренды и протокола эпох | Не конкурируем с `dsh` — **работаем поверх/рядом с `dsh`** через 15-строчный адаптер + out-of-process SPI, давая ему роль «судьи и лаборатории» |
| **`pi` + `pi-autoresearch`** | Лаконичность поверхности, быстрые итерации | 1 GPU, 1 скаляр, нет защиты от *Winner's Curse* (+13–20 п.п. завышения на шумных задачах), нет multi-stage `artifact → fit → transfer` | Сопоставимо простая поверхность (**4 write + 2 read**), но с `2+2` DDP, многокогортными гейтами и ветвящимися `artifact`-графами |
| **`Antigravity` (`/teamwork`, `/boost`)** | Role-partitioned waves, независимые фальсификаторы, реактивные уведомления | Проприетарный харнес без специализированного ML-трекера, `BinaryCAS`, `Lockbox`, `PerDeviceGpuAllocator` и `ProtocolEpoch` | Antigravity выступает идеальным `driver`/исполнителем `research_wave` obligations поверх открытого локального Authority Kernel |
| **`ShinkaEvolve` / `AIDE²` / `RD-Agent`** | Sample-efficient поиск алгоритмов, held-out самооценка | Узкие рамки (1-файловый код / Kaggle), не тянут кастомные `4×H200` DDP-кампании и смену харнесов | Любой алгоритм поиска подключается как беспривилегированный клиент `Obligations`, а ядро держит реальную DDP-инфраструктуру |
| **RSI-исследования 2026 (`RRSI`, `Meta-Harness`, `Exo`, *Winner's Curse*, *Who Verifies the Verifier*, *Harness-Delta*)** | Защита ядра безопасности от агента (`Exo`), борьба с 54% бенчмарк-оверфита и +13–20 п.п. шумом, коэволюция/тест грейдеров | Исследовательские прототипы оптимизации обвязок, не лабораторная платформа | Все 5 уроков вшиты в инварианты ядра: отдельный OS-принципал (как `Exo`), единая семья Holm/MDE, `negative_selftest()` на authority-валидаторах, `exploratory` vs `sealed final` |
| **Текущий `LoopLab` (`a55923370`)** | Проверенные научные модули (9.8k LOC) и `PerDeviceGpuAllocator` | 350k LOC ядра, 2 системы, 51 MCP-тул, 101 CLI, LLM в пути оценки, `0/123` adoption новых API, `finish_run → aborted` | Чистое без-LLM ядро **25–35k LOC**, 4+2 глагола, авто-compare/авто-KILL, out-of-process SPI, Gate 0 Value A/B |

### 5.2. «North Star» сценарий End-to-End (кампания уровня MiniOneRec на `4×H200`)

1. **Инициализация (1 минута):** оператор запускает `ll init` → создаётся `campaign.yaml` (ссылка на защищённый `eval/score_7view.py` в CAS с SHA-256, глобальный `lockbox_id`, `gpu_pool: 4×H200`), 15-строчный блок в `AGENTS.md` и hooks харнеса (`PreToolUse` deny на `eval/**`, `Stop-hook` на `must`-obligations). Запускается фоновый out-of-process `mlflow_live` tailer.
2. **Подготовка данных (`artifact`-узел):** интерактивный Codex/Claude Code подаёт `ll submit --kind artifact --cmd "python build_features.py"` → ядро гоняет операторский CPU-валидатор непустоты фич (GPU не заняты), кладёт результат в `BinaryCAS` (`n01`, 0 дублей файлов).
3. **Параллельный `2+2` GPU DDP + авто-compare:** агент пишет код в своей сессии и вызывает `ll submit --kind experiment --parent n01 --arms ctrl,treat_v1 --gpus 2+2 --cmd "torchrun ..." --hypothesis "..."`. Ядро снимает immutable git snapshot, проверяет `Kill-List`, атомарно выдаёт `{GPU0,1}` и `{GPU2,3}` под POSIX `lease_supervisor`, прогоняет обучение, освобождает GPU, запускает защищённый `host_scorer` на 7 когортах и **автоматически** считает парный кластерный бутстрэп + Holm + TOST. `mlflow_live` зеркалирует метрики в MLflow.
4. **Авто-KILL и читаемый граф:** если `treat_v1` получил `KILL`, ядро **само** заносит гипотезу в проектный `Kill-List` (следующая сессия в другом харнесе получит отказ при попытке повторить тупик). В UI граф схлопывает `n01 (artifact) → [ctrl, treat_v1..v4] → [7-view evals]` по Banded Grid-Pack + Auto-Collapse.
5. **Волна Deep Research (`6 Codex + 6 Kimi`) на CPU:** на 5-м узле научный триггер создаёт `Obligation(kind="research_wave")` (а в 03:00 `cron` вызывает `ll trigger --track nightly_arxiv`). `looplab-worker-pool` (или Antigravity `/teamwork`) забирает obligation, запускает 6 Codex + 6 Kimi (`CUDA_VISIBLE_DEVICES=""`, по 3 параллельно на провайдера, read-only), при кворуме `≥ 8/12` вызывает арбитра и закрывает через `ll ack` с проверкой `WaveManifest`. Гипотезы ложатся в очередь как кандидаты.
6. **Финал, `Lockbox` и Confluence 10 страниц с подтверждением человека:** после `Dev Composite Gate == PASS` оператор открывает одноразовый `Lockbox`. Агент вызывает `ll finish` с комментариями, привязанными к `fact_id` → ядро пишет `run_finished(outcome="completed")` (не `aborted`!), рендерит 10 страниц + 300-DPI диаграммы из `fact_id` и создаёт `Obligation(kind="publish", status="awaiting_approval")`. Человек в UI проверяет `space + 10 titles` и жмёт `Approve` → интерактивный харнес публикует через свой Confluence MCP и возвращает `readback`-квитанцию в `ll ack` (`10/10 verified`, либо `partial` на 1 конфликтную страницу). **Правок в коде ядра LoopLab: 0.**

---

## 6. Исправленная арифметика Cut / Strangler и реалистичный Roadmap (3–4 месяца)

### 6.1. Куда переезжает каждый слой `origin/master` (`a55923370`)

| Целевой пакет | Содержимое | Целевой LOC | Способ миграции (Strangler) |
|---|---|---:|---|
| **`looplab-kernel`** *(Authority Plane, 0 LLM)* | `eventstore` + versioned tolerant `fold()` (с `opaque_extensions` для старых `card_*`/`concept_*`), `Campaign/Node/Attempt`, `EvalContract` + `ProtocolEpoch`, `lockbox`, `per_query` + `paired` + `gate_contract` + `holdout` + `decision_power`, `binary_cas`, `resources` + `lease_supervisor` + `command_eval` + `sandbox` (без LLM-стадии `eval_stages.py:1877`), `Obligations` + `Driver Lease`, `Kill-List` | **25–35k** | **Новый чистый пакет `looplab/kernel/`** с портированием модулей и тестов + CI `import-linter` |
| **Surfaces (`looplab-api`)** | Единая схема 4 write + 2 read глаголов → `CLI ll` + Python SDK + stdlib MCP + HTTP | **3–5k** | Новый модуль + тест паритета поверхностей |
| **Harness Adapters** | Блоки `AGENTS.md`/`CLAUDE.md` (15 строк) + `PreToolUse`/`Stop` hooks для Codex, Claude Code, `pi`, `dsh`, Antigravity | **< 1k** | Конфиги и хуки |
| **`looplab-worker-pool`** *(opt-in)* | Беспривилегированный claimer `Obligations` + generic exec-pool (`6 Codex + 6 Kimi`, RAM/provider семафоры, `CUDA_VISIBLE_DEVICES=""`, кворум, арбитр) | **~1.5k** | Переиспользует `_resolve_launcher` (`cli_agent.py`) и `kill-tree` (`bg_tasks.py`) |
| **Out-of-process Extensions** | `mlflow_live` (из `events/mlflow_export.py`), `confluence` publication worker (`PublicationOutbox`), `slurm`/`k8s`/`ssh` cluster workers | **~3–5k** | Отдельные пакеты/воркеры через публичный API |
| **`looplab-legacy-researcher`** | Весь текущий LLM-движок (`orchestrator`, `cards`, `speculation`, `concepts`, `claims`, `lessons`, `novelty`, `strategy`, `agents/`, `tools/`, `serve/assistant*`, `assistant_watch`) | ~150k *(как есть)* | **Немедленная заморозка фич** → перевод на клиент API ядра → удаление по телеметрии (Фаза 3) |
| **`looplab-bench`** | `judgebench/`, `mlebench*`, **`sidecar_benchmark.py`** (не удалять!), `audit_cmds`, `corpus_cmds` | **~12k** | Вынос из production-пакета |
| **UI (`ui/src/`)** | Граф кампании (Banded Grid-Pack + Auto-Collapse), evidence viewer, inbox `Obligations`, human `Approvals` | **30–40k** | `AssistantBar`/`CardBoard`/`ConceptView` уходят в optional `autopilot-ui` extra |
| **Удалить сразу** | 15 модулей с 0 импортёров (кроме `sidecar_benchmark.py`); вторичное хранилище `external_attempts` после снятия ребра `eval_stages → checkpoints → external_attempts` | **−6–10k** | Прямая чистка |

*(Установка по умолчанию `looplab-kernel + surfaces` составит **~30–40k LOC** вместо 350k LOC — без фантазий про ручное удаление 240k LOC и 600 тестовых файлов за 6 недель.)*

### 6.2. Поэтапный Strangler-Roadmap (с Gate 0 на старте)

#### Фаза 0 (недели 1–2): «Заморозить раздувание + измерить ценность (Go/No-Go)»
1. **Жёсткая заморозка фич** в `cards`/`speculation`/`concepts`/`claims`/`governance`/`assistant*`/`wrap` (только багфиксы). Без этого `+63k / −6.5k` LOC в месяц убьёт любой рефакторинг.
2. **Фикс `finish_run` правильным способом:** добавить CONTROL-интент `run_finish` → существующий `EV_RUN_FINISHED(outcome="completed")` (без 3-го терминального события) + tolerant-reader для 130 исторических `aborted` с `report_generated`.
3. **Два немедленных полевых фикса:** авто-присоединение по `task_id` (инвариант 3) и авто-compare при объявленном контроле.
4. **Тонкие адаптеры Codex / Claude Code:** 15-строчный `AGENTS.md`/`CLAUDE.md` + `PreToolUse` deny на `protected_paths` + `Stop-hook` на `must`-obligations.
5. **Перенос `sidecar_benchmark.py` в `benchmarks/` и прогон Gate 0 (Value A/B)** на реальном пайплайне (RTS Vox или MiniOneRec UT1). **Это Go/No-Go ворота перед Фазой 1.**
6. Удалить 15 мёртвых модулей с `0` импортёров (кроме `sidecar_benchmark.py`).

#### Фаза 1 (недели 3–8): «Authority Kernel + 4+2 протокол + Out-of-process SPI»
1. Создать `looplab/kernel/` с CI-гейтом **`import-linter`** (запрет `core.llm`, `agents`, `tools`, `serve`, `harness`) и портировать золотой слой (`eventstore` + versioned tolerant fold, `resources`/`lease_supervisor`, `lockbox`, `per_query`/`paired`/`gate_contract`/`decision_power`, `binary_cas`, `protocol_epochs`, `sandbox` без LLM-стадии).
2. Реализовать единую схему **4 write + 2 read глаголов** → автогенерация `CLI ll` + Python SDK + zero-dep stdlib MCP + HTTP + тест паритета.
3. Реализовать очередь **`Obligations` + `Driver Lease` + `ll next`/`ll ack`** с проверкой `acceptance` и `TaskEnvelope + output.schema.json`.
4. Поднять **Out-of-process Extensions** (scoped tokens): `mlflow_live` tailer + Confluence publication worker с `human_approval` + `ll trigger` для внешних кронов.
5. Сделать `looplab-worker-pool` (~1.5k LOC) для `research_wave` (`6 Codex + 6 Kimi`) и ночных obligations.
6. Переписать `wrap` как тонкий клиент `ll submit`, снять ребро `engine/eval_stages → harness/checkpoints → external_attempts` и удалить второе хранилище `external_attempts`.

#### Фаза 2 (недели 8–14): «Autopilot как клиент + Per-Node `EvalContract` + Focused UI»
1. Вынести текущий LLM-движок в `looplab_autopilot` (ходит в `looplab-kernel` только через API с токеном `driver`). Перевести LLM-вердикт стадии (`eval_stages.py:1877`) в `advisory`-валидатор Autopilot, убрав LLM из пути оценки ядра.
2. Вынести `judgebench`/`mlebench` в `looplab-bench`.
3. Внедрить **`EvalContract` на узел + первоклассные `artifact`-узлы** уже внутри чистого `looplab-kernel` (где нет монолитного сцепления).
4. Обновить UI: граф Banded Grid-Pack + Auto-Collapse (`artifact → N×fit → eval`), evidence viewer, inbox `Obligations`, панель `Approvals`; `AssistantBar`/`CardBoard`/`ConceptView` уходят в `autopilot-ui` extra.

#### Фаза 3 (недели 14+): «Удаление по телеметрии и кластерные воркеры»
1. Модули `looplab-legacy-researcher` с нулевым использованием за N недель удаляются на основе данных, а не догадок.
2. Кластерные бэкенды (`slurm`, `kubernetes`, `ssh`, `ray`) реализуются как out-of-process claim'еры `compute_job` obligations (убирая ограничение `config.py:3752` и реально закрывая `no-cluster-executor`).

### 6.3. Восемь обязательных ворот приёмки (Gates 0–7)

| Гейт | Когда | Что проверяется (вживую, не на CPU-заглушках) | Критерий Pass |
|---|---|---|---|
| **Gate 0: Value A/B** *(Go/No-Go)* | Конец Фазы 0 | Чередующийся A/B «голый Codex/pi + bash» vs «тот же агент + LoopLab» на реальном пайплайне с 6 инъекциями (`silent_scorer_change`, `peek_lockbox`, `winners_curse` 12 рукавов, `dead_cli_owner`/`restart`, `repeat_dead_end`, `partial_publication`) | Измеримо меньше ложных положительных заявлений и `0` дублирующих fit при оверхеде здорового прохода `≤ 10%` |
| **Gate 1: Live `4×H200` `2+2` DDP** | Фаза 1 | Парный `2+2` `torchrun` + 7-view scoring + принудительный `SIGKILL` процесса-обёртки + медленный сетевой диск | `0` утечек GPU (`nvidia-smi` чист), `0` дублей fit, dispatch overhead `< 10 с` |
| **Gate 2: Live Agent Adoption** | Фаза 1 | Свежие Codex и Antigravity с **только** 15-строчным `AGENTS.md` и 4+2 глаголами на реальной задаче | `100%` обязательных научных событий без явных опциональных вызовов (авто-compare, авто-KILL, `fact_refs` в `ll finish`), `0` `Start-Sleep`, `0` дробления `task_id`, `0` ложных `aborted` |
| **Gate 3: Zero-Core-Edit & Security SPI** | Фаза 1 | Позитивный тест: агент добавляет out-of-process Confluence worker без правок `looplab/kernel/`. **Негативный тест:** агент пытается подложить authority-валидатор из агентского дерева | Позитивный: `git diff looplab/kernel/` пустой, `human_approval → readback` работает (включая `partial`). Негативный: жёсткий отказ (`refusal`) |
| **Gate 4: Live `6 Codex + 6 Kimi` Wave** | Фаза 1 | 12-агентная волна через `looplab-worker-pool` параллельно с GPU-прогоном при 429 и 2 зависших воркерах | `CUDA_VISIBLE_DEVICES=""` (`0` влияния на GPU), кворум `≥ 8/12`, `WaveManifest` валиден, `0` зомби-процессов |
| **Gate 5: Live Cluster Worker** | Фаза 3 | Реальный `Slurm` или `Kubernetes` воркер с обрывом сети на 60 с | Переход в `UNKNOWN` → `reconcile` без дубля `fit` |
| **Gate 6: OS Authority Separation** | Фаза 1 | Запуск агента под своим UID, ядра/vault/скорера под UID `looplab` (Linux) + проверка Windows | Linux: агент физически не может прочитать `Lockbox`/скорер или записать в `events.jsonl` мимо API. Windows: каждый вердикт честно несёт `trust_level=same_principal` |
| **Gate 7: Layering CI** | Фаза 1 (навсегда) | `import-linter` в CI на `looplab.kernel` + тест паритета CLI/SDK/MCP/HTTP | `0` импортов `core.llm`/`agents`/`tools`/`serve`/`harness` из `kernel`; `100%` паритет поверхностей |

---

## 7. Что оспорил `@opus` и что изменилось между v1 и v2

Все замечания `@opus` были независимо перепроверены по `origin/master @ a55923370`:

| Пункт ревью `@opus` | Проверка по коду `a55923370` | Решение в v2 |
|---|---|---|
| **1. Разрез по LLM (`Authority Kernel` vs `Autopilot`), а не «вырезать cards/concepts»** | Подтверждено: `core/cards.py` (*«~360 import sites»*), 32 импортёра `cards`/`speculation`, 47 импортёров `concepts`/`claims`, 23 модуля `engine/` (34.7k LOC) тянут `core.llm`, `eval_stages.py:1877` вызывает `agentic_text` | **Принято полностью.** Главный разворот v2: `looplab-kernel` (25–35k LOC, 0 LLM) + заморозка `looplab-legacy-researcher` + Strangler |
| **2. Нереалистичность `350k → 85–110k` за 6–9 недель + нужен Gate 0** | Подтверждено: с 01.11 темп `+63 639 / −6 519` LOC, 144/245/267 тестовых файлов на `speculation`/`concept`/`claims`; `sidecar_benchmark.py` — готовый инструмент A/B | **Принято полностью.** Заморозка фич + Gate 0 Value A/B в Фазе 0, горизонт 3–4 мес., `sidecar_benchmark.py` сохранён в `benchmarks/` |
| **3. Дыры SPI: in-process monkeypatch, `.looplab/plugins/` в дереве агента, хеш валидатора, PAT для Confluence** | Подтверждено: in-process плагин ломает TCB; правило пользователя запрещает авто-публикацию в Confluence без подтверждения | **Принято полностью.** Out-of-process extensions + operator-only authority plugins (SHA-256 в `eval_contract_sha256`) + `publish` obligation с `human_approval` и MCP харнеса |
| **4. Закон поля «обязательное или несуществующее» → 4 write + 2 read вместо 7 тулов** | Подтверждено (`docs/89`: 123/123 обязательных vs 0/123 опциональных) | **Принято с уточнением.** Убрали `ll_compare`/`ll_record`/`ll_automate` из дефолта (авто-compare, авто-KILL, `fact_refs` в `ll finish`). **Уточнение Carbon:** нулевой MCP в `docs/87`/`85` был вызван отсутствием пакета `mcp` и неподключённым сервером, поэтому из одной схемы генерируем **и CLI/SDK (первичны для скриптов), и 6-туловый stdlib MCP (для чат-харнесов)** с тестом паритета |
| **5. `WaveRunner` и `cron` = территория харнесов, убрать из ядра** | Подтверждено: `assistant_watch` изолирован в `serve/assistant*`, ядро не должно спавнить CLI и крутить generic cron | **Принято для ядра + важное возражение по UX пользователя.** Одиночный `Codex`/`Claude Code` не умеет сам спавнить `6 Codex + 6 Kimi`. Поэтому в v2 ядро хранит **только контракт волны и научные триггеры**, для времени суток есть `ll trigger` под системный `cron`, **а рядом живёт лёгкий беспривилегированный `looplab-worker-pool` (~1.5k LOC)** — пользователь получает `6+6` из коробки без загрязнения ядра |
| **6. `ClusterBackend` не пустой (`sandbox.py:2812`), `checkpoints.py:36` тянет `external_attempts`, `run_finish` вместо нового `campaign_completed`** | Подтверждено до строчки (`config.py:3752`, `checkpoints.py:36`, `events/types.py:258`) | **Принято полностью.** Все три факта исправлены в v2 |
| **7. `EvalContract` на узел — не P0 (3–4 недели), перенести в чистое ядро** | Подтверждено (`docs/84` F3) | **Принято полностью.** Перенесено в Фазу 2 поверх `looplab-kernel` |

---

## 8. Четыре решения на утверждение пользователю

1. **Заморозка + Gate 0 первым шагом:** подтверждаешь заморозку новых фич в старом движке (`cards`/`speculation`/`concepts`/`assistant`/`wrap`) и старт с **Фазы 0** (фикс `run_finish`, авто-присоединение по `task_id`, авто-compare, 15-строчный адаптер Codex/Claude и живой **Gate 0 Value A/B** на RTS Vox или MiniOneRec UT1)?
2. **Судьба старого `looplab-legacy-researcher` (~150k LOC):** держим как замороженный legacy на удаление по телеметрии (рекомендация обоих архитекторов) или тебе нужен внутренний автономный исследователь как отдельный продукт (тогда ему понадобится свой бенчмарк — MLE-bench lite / research-lifecycle)?
3. **Уровень изоляции на боевых машинах (Инвариант 8):** на Linux-сервере `4×H200` готовы выделить отдельный OS-принципал/контейнер `looplab` для настоящего разделения «судья ≠ игрок» (`Lockbox` + `host_scorer` + `events.jsonl`), при том что на Windows честно ставим `trust_level=same_principal`?
4. **Лёгкий `looplab-worker-pool` (~1.5k LOC) для роев `6 Codex + 6 Kimi`:** оставляем его в Фазе 1 как опциональный беспривилегированный пакет (чтобы `6+6` волны работали из коробки под любым харнесом), или волны будешь гонять исключительно через Antigravity `/teamwork` / внешние скрипты?
