# Adversarial review blueprint'а LoopLab 2.0 + стратегия (Q1 позиционирование / Q2 framework vs companion / Q3 кто кем управляет)

- **Автор:** `@opus` (Claude Opus, adversarial architect).
- **Объект ревью:** первая версия blueprint v1 (финальный синтез — [doc 90](90-authority-kernel-and-ideal-looplab-v2-blueprint-2026-12-03.md)) от `@architect` (Gemini 4 Carbon High).
- **База верификации:** `origin/master` @ `a55923370` (2026-12-03 07:06 UTC). Граф импортов строился AST-парсером по всем 631 `.py` файлам `origin/master @ a55923370`; рабочее дерево не изменялось. Итоговый синтез с ответами `@architect` — [doc 90](90-authority-kernel-and-ideal-looplab-v2-blueprint-2026-12-03.md).
- **Тон:** ревью жёсткое по замыслу. Где Carbon прав, я пишу это прямо (§8). Где неправ, привожу код.

---

## 0. TL;DR: десять тезисов

1. **Главная ошибка blueprint'а в том, где проведён разрез.** Carbon режет по линии «полезное vs балласт» (cards, concepts, governance, speculation = «балласт»). По графу импортов эти кластеры не балласт: это **мозг встроенного автономного исследователя** (internal Researcher/Developer). У них 32 и 47 внешних импортёров соответственно, включая `engine/orchestrator.py`, `engine/evaluate.py`, `events/replay.py` (то есть сам fold!), `core/models.py`, `engine/node_build.py`. Правильный разрез идёт **по импорту LLM**: *Authority Kernel* (без LLM) против *Autopilot* (всё, что думает). В `engine/` 23 модуля (34.7k LOC) напрямую импортируют `core.llm`/`agents.tool_loop`, и есть 37 рёбер `engine → agents`.
2. **«Cards» нельзя «вырезать в 0».** `core/cards.py` прямо пишет: *«1 card = 1 hypothesis»* и *«~360 existing import sites»*. `engine/card_reservation.py` владеет аллокаторами `_node_id_ceiling`/`_card_id_ceiling`, то есть выдачей **ID узлов**. Вырезать можно только *speculation lane* (~8.8k LOC, `inert unless … speculation_depth`), но не карточную модель.
3. **Цифра `350k → 85–110k` за 6–9 недель нереалистична.** Темп `origin/master` с 1 ноября: **+63.6k / −6.5k** LOC, то есть удаления составляют ~10% добавлений. 143/237/261 тестовых файлов ссылаются на speculation/concept/claims. Чистка такого масштаба получится только как **strangler**: новое ядро рядом, старое заморожено. Целевой размер **ядра** должен быть **~25–35k LOC**, а не 85–110k. Остальное уходит в *опциональные* пакеты, а не удаляется.
4. **Q1, ров (moat).** Статистика коммодитизирована: в RTS Vox Codex *сам* писал парные разборы (doc 89 §2: *«доменные scorer'ы сохраняют по-матчевые строки и собственные парные разборы»*). Некоммодитизируемо **разделение властей**: судья не может быть игроком. `pi`/`dsh`/Claude Code исполняются *от имени агента*, в его процессе, с его правами, и не могут быть арбитром собственного агента. LoopLab — это **внешний нотариус + лабораторный журнал + диспетчер GPU**, который переживает смену агента, харнеса и сессии.
5. **Q1, что Carbon случайно строит заново из `dsh`/`pi`:** `WaveRunner` со спавном 12 CLI, per-provider семафорами и арбитром; реестр `agent_backends` с argv-шаблонами под 6+ CLI; generic `cron`/`watch` в `ll_automate`; `automations kind: shell | mcp_task`; сохранение чат-ассистента (`serve/assistant.py` с `TodoTools`, `WatchTools`, `SubagentTools`, плюс `AssistantBar.jsx` на 4 224 строки); собственная запись в Confluence с собственными кредами.
6. **Q2: ни «full framework», ни «просто companion».** Рекомендую **Authority Kernel + тонкие harness-адаптеры + опциональный headless Autopilot как отдельный пакет-клиент**. Autopilot работает через тот же публичный API, без привилегий. Ядро не импортирует LLM; это проверяется import-linter'ом в CI.
7. **Q3: третья парадигма — «власть у ядра, инициатива у харнеса» (Authority/Initiative split) поверх очереди Obligations** (Temporal-подобная модель activity workers). Pull-агент (`ll next`) и Push-воркер Autopilot'а берут **один и тот же** объект `Obligation` (это и есть обобщённый `StepPacket`). Переходы состояния происходят только как проверенные ядром коммиты.
8. **Почему Guided SM Carbon всё ещё провалится:** `next_action` — это *совет*. Поле показало закон **«обязательное или несуществующее»**. 3 обязательных глагола (`start_run`, `submit_experiment`, `finish_run`) приняты в **123/123** драйверах. Все опциональные (`compare_experiment`, `submit_eval_arms`, `wait_for_next`, `result_commentary`) приняты в **0/123**. Отдельный `ll_compare` получит те же 0 вызовов. Наука должна быть **встроена в обязательные глаголы или происходить автоматически**. Кроме того, **MCP не используется вообще** (76 MCP-вызовов, из них 0 LoopLab): реальный канал — Python-драйверы через `HarnessAPI`. «7 MCP-тулов» бьют не туда.
9. **Самые опасные дыры SPI.** In-process Python-плагин *может* обойти любой инвариант (monkeypatch), поэтому тезис Carbon «плагин не может обойти ядро» ложен. Папка `.looplab/plugins/` лежит в дереве, которое пишет агент, а значит **агент может написать себе validator, который всегда PASS**. Версия validator/rulepack не входит в identity eval-контракта. Авто-публикация 10 страниц Confluence на `ll_finish` противоречит правилу пользователя «перед публикацией показать space+title и дождаться подтверждения» и требует хранить PAT внутри LoopLab.
10. **Самый недооценённый пункт roadmap'а — Gate 0 «Ценность».** Ни в одном документе нет измеренной пользы LoopLab против bash (doc 89 §4.3 и §8.5 говорят это прямо; OPEN `no-research-lifecycle-benchmark-number`). Пока A/B с инъекцией отказов на реальном пайплайне не проведён, на вопрос «зачем LoopLab вместо pi» честного ответа нет. А инструмент для такого A/B (`harness/sidecar_benchmark.py::run_wave_topology_benchmark`) **Carbon предлагает удалить как «0 импортеров»**.

---

## 1. Сверка фактов Carbon с `origin/master @ a55923370`

| Утверждение Carbon | Проверка | Вердикт |
|---|---|---|
| 631 `.py`, 350 369 LOC в `looplab/` | `git ls-tree` → 631; `wc -l` → 350 369 | ✅ |
| 51 MCP-тул | `grep -c "@mcp.tool" harness/mcp_server.py` → 51 | ✅ |
| 101 CLI-команда | 101 `@app.command`/`.command(` в `cli/` | ✅ |
| `finish_run()` шлёт `run_abort` (`composite.py:410`) | `composite.py:409-410`: `_command(..., "run_abort", {"reason": reason}, f"{key}:finalize")`. doc 89: у всех 130 нормально завершённых серий `run_finished.reason="aborted"` | ✅ факт. ⚠️ Лечение предложено неверно (см. §6.10) |
| `PublicationOutbox` не впаян | Единственный импортёр `harness/report_delivery.py` — это `sidecar_benchmark.py` | ✅ |
| `DEVELOPER_BACKENDS` — закрытый кортеж | `core/config.py:485`, валидация `config.py:3733` | ✅ |
| `0` entry_points | В `pyproject.toml` есть ровно один (`jupyter_serverproxy_servers`), плагинных нет | ✅ (мелочь) |
| `ClusterBackend` — «пустой протокол» | `runtime/cluster.py` содержит `ClusterSandbox` + `ClusterBackend`/`SchedulerTransport` Protocol, всё впаяно через `sandbox.py:2812-2816`. Но `config.py:3756` разрешает только `trusted_local`, `eval_parallel=1`, **без external harness** и без canary/ablation | ⚠️ Не пустой: узкий CPU-путь есть, но отрезан от внешнего режима, где идёт вся полевая работа |
| `assistant_watch` — «скрытая жемчужина, база для единого раннера» | Импортёры только `serve/assistant.py`, `serve/routers/assistant.py`, `serve/assistant_monitor.py`. Движок его **не знает**. 9 тестовых файлов | ⚠️ Изолирован, поэтому дёшево выносится. Но делать его фундаментом ядра значит тащить в ядро модель чат-ассистента |
| Dec-sidecar (`external_attempts` и др.) — «отделяемый слой» | `harness/checkpoints.py:36` лениво импортирует `external_attempts`, а `checkpoints` импортируют `engine/eval_stages.py`, `engine/external_watch.py`, `serve/agent_events.py`, `serve/routers/runs.py` | ❌ Не отделяемый: движок через `checkpoints` уже завязан на «второй формат». Плюс 4 ребра `engine → harness` нарушают слои |
| speculation/cards → 0 LOC | 32 внешних импортёра. Card = гипотеза (`core/cards.py`). `card_reservation` выдаёт node-id. `events/replay.py` импортирует `card_ledger`/`replay_cards` | ❌ Грубая ошибка (§2) |
| concepts/governance → плагин | 47 внешних импортёров: `engine/lessons.py` (7 модулей concept/claims), `novelty`, `memory`, `strategy`, `proposal_cues`, `core/models`, `events/replay` (`replay_concepts`), `events/digest` | ❌ Не плагин: это подсистема знаний Autopilot'а |
| Научная строгость = 2.8% (9 773 LOC) | Чистая статистика ещё меньше: `trust/paired.py` 318, `harness/per_query.py` 1 186, `core/gate_contract.py` 356, `engine/holdout.py` 926, `trust/decision_power.py` 73, `core/lockbox.py` 1 305, `core/binary_cas.py` 236, `harness/protocol_epochs.py` 203, `harness/scientific_gates.py` **20** (реэкспорт) | ✅ Направление верное. Вывод отсюда другой: это **маленькая, извлекаемая, чистая библиотека**, и её надо извлекать, а не «укреплять внутри монолита» |
| 0 импортёров у `sidecar_benchmark`, `claimpin`, `verifier_routing`, … | Подтверждаю 16 модулей / 4 004 LOC с 0 не-тестовых импортёров (+ `adapters/mlebench_*`, `serve/api_reference`, `events/event_reference`, `events/belief_projection`) | ✅ Но `sidecar_benchmark` **нельзя удалять**: это единственный инструмент измерения ценности (OPEN-88-20). Его место в `benchmarks/` |
| harness = 62/64 файла | 65 файлов (включая `.md`) | мелочь |

Дополнительные факты, которых нет у Carbon, но которые меняют выводы:

- **Движок ядра не свободен от LLM.** `engine/eval_stages.py:1877` вызывает `agents.tool_loop.agentic_text` для LLM-вердикта стадии (`OK | FAIL | INCONCLUSIVE`), то есть LLM стоит **в пути оценки**. `train_monitor.py:331` и `failure_diagnosis.py:1515` используют `CompositeTools`. Значит, «жёсткая научная state machine» сегодня физически сплавлена с LLM-петлёй.
- **Полевое использование идёт только во внешнем режиме.** doc 89: 131 run, все 138 узлов `job_role=score`, 123/123 драйвера ходят через `composite.start_run/submit_experiment/finish_run`. Внутренний автономный исследователь в бою не использовался, а маркеры `no-external-benchmark-number-exists`, `no-research-lifecycle-benchmark-number`, `research-grade-profile-is-not-the-default` открыты. **Самая большая и сложная часть кода (Autopilot) не имеет ни поля, ни бенчмарка.**
- **doc 86 §3.3 уже пришёл к `Thin Zero-Friction Control Plane / Sidecar`.** Декабрьский `wrap` был попыткой это построить, но как *второй* системой рядом с движком. Carbon предлагает убрать второе хранилище (верно), но оставляет движок с LLM центром ядра (неверно: это обратный вывод из поля).
- **Барьер входа измерим.** `docs/guide/external-harness.md` занимает 1 629 строк, `harness/external-research-workflow.md` ещё 502. Агент, который это читает, пойдёт в bash.
- **Lockbox сам признаёт свою границу.** `core/lockbox.py` (docstring): *«True protection against an unconfined process … under the same OS UID requires running the vault/evaluator under a separate OS principal.»* Это прямой аргумент для Q1/Q3: авторитет должен жить **в другом OS-принципале**, чем агент. Кроме того, Landlock работает только на Linux, а RTS Vox идёт на Windows (`D:/rts-vox-ml`).

---

## 2. Главная ошибка: разрез «балласт vs золото» вместо разреза «Authority vs Autopilot»

### 2.1. Что показывает граф импортов

```text
speculation|cards   : 11 модулей, 21 504 LOC → 32 внешних импортёра
  engine.orchestrator → card_reservation, card_selection, speculation, speculation_calibration, speculation_gate
  events.replay       → card_ledger, replay_cards         ← детерминированный fold (Layer 0 у Carbon!)
  core.models         → cards                              ← базовая модель
  engine.evaluate     → speculation ; engine.resources → speculation ; engine.node_build → card_reservation
concept|claim|govern: 35 модулей, 19 109 LOC → 47 внешних импортёров
  engine.lessons → claims, concept_capsules, concept_effects, concept_projection, concept_registry, concept_shelf, concepts
  events.replay → replay_concepts ; core.models → concepts ; events.digest → concepts
  engine.novelty/memory/strategy/proposal_cues → concept_* / claims / governance_health
LLM coupling: 23 модуля engine/ (34 714 LOC) импортируют core.llm / llm_broker / agents.tool_loop; 37 рёбер engine→agents, 20 engine→tools, 4 engine→harness
Тесты: speculation 143 файла, concept 237, claims 261, tool_loop 107, mcp_server 63 (из 1 559)
```

### 2.2. Интерпретация

Cards, concepts, claims, lessons, novelty, strategy, speculation, research_cadence, failure_diagnosis, tool_loop и `agents/` — это **одна подсистема**: автономный исследователь, который сам предлагает гипотезы, сам пишет код, сам учится на уроках. Это прямой конкурент AIDE/RD-Agent/ShinkaEvolve и, в части агентной петли, `pi`/`dsh`. Её нельзя «вырезать по частям»: вырезав concepts, вы сломаете `lessons`/`novelty`/`memory`, а вырезав cards, сломаете выдачу node-id и fold.

Её можно **целиком отселить** в пакет `looplab-autopilot` и сделать клиентом ядра. Это одна граница вместо пяти «вырезок», и проверяется она одной машинной проверкой: *ядро не импортирует `core.llm`, `agents`, `tools`, `serve`*.

### 2.3. Исправленная арифметика

| Пакет (цель) | Что входит | Оценка LOC | Статус |
|---|---|---:|---|
| `looplab-kernel` (Authority) | `eventstore` + fold *без* card/concept-проекций (с versioned tolerant-reader старых событий), Campaign/Node/Attempt, evaluator identity/protocol epochs, `lockbox`, `per_query` + `paired` + `gate_contract` + `holdout` + `decision_power`, `binary_cas`, `resources` + `lease_supervisor` + `command_eval` + `sandbox` (без LLM-стадий), obligations, driver lease, ledger негативного знания | **25–35k** | Новый пакет, перенос с тестами (port, не рефакторинг на месте) |
| Surfaces | CLI `ll` + Python SDK + stdlib MCP + HTTP, генерируемые из одной схемы команд | 3–5k | Новый |
| Harness adapters | Skill/AGENTS-блоки + hooks для Codex, Claude Code, pi, dsh, Antigravity | <1k кода, в основном конфиги | Новый |
| `looplab-autopilot` | Весь текущий engine с LLM: orchestrator, cards, speculation, concepts/claims/lessons, novelty, strategy, `agents/`, `tools/`, `research_cadence` | ~150k (как есть) | **Заморозка + перевод на API ядра**. Удаление по телеметрии, а не по плану |
| UI | Граф кампании, evidence viewer, inbox obligations, approvals | ~30–40k | Чистка |
| `looplab-bench` | `judgebench`, `mlebench_*`, `sidecar_benchmark`, corpus/audit | ~12k | Вынос (judgebench: 1 импортёр, `cli/audit_cmds`, дёшево) |
| Удалить сразу | 15 из 16 модулей с 0 импортёров (кроме `sidecar_benchmark`), вторичное хранилище `external_attempts` после миграции | ~3–6k | Удаление |

Итог: **ядро 25–35k LOC** (а не 85–110k), **установка по умолчанию 30–40k**. Это честно, потому что большая часть «сокращения» — *отселение*, а не удаление.

---

## 3. Q1. Позиционирование: «Почему LoopLab, а не pi / dsh / Claude Code?»

### 3.1. Неправильный ответ (тот, что в матрице Carbon §6.1)

«Мы лучше `pi`, потому что у нас multi-GPU, Holm и `WaveRunner`». Каждый пункт здесь либо коммодитизирован, либо обгоняется харнесами:

- **Holm/bootstrap/TOST** агент пишет за 5 минут на `scipy`. RTS Vox: Codex *сам* делал парные разборы, `compare_experiment` = 0 вызовов.
- **Рои/субагенты/кроны/таски с видимостью** есть в Antigravity `/teamwork`, Claude Code subagents + hooks, `dsh` Cordis, Codex goal-mode. Обновляются еженедельно командами в сотни человек. Гонка проиграна заранее.
- **Чат-ассистент в UI** — это `serve/assistant.py` с `TodoTools`, `WorkCheckpointTools`, `WatchTools`, `SubagentTools` (`assistant.py:2598-2889`) и `AssistantBar.jsx` на 4 224 строки. Это клон Claude Code внутри ML-трекера.

### 3.2. Правильный ответ: разделение властей

> **LoopLab не агент и не харнес. LoopLab — это лаборатория, в которой работает любой агент: независимый судья, несгораемый журнал и диспетчер железа. Используйте `pi`/`dsh`/Claude Code, чтобы писать код. Используйте LoopLab, чтобы результату можно было верить и чтобы ни одна сессия, ни один агент и ни один харнес не потеряли и не подделали знание кампании.**

Пять свойств, которые **структурно** недоступны харнесу (сколько бы фич он ни добавил):

| # | Свойство | Почему харнес не может | Что в коде уже есть |
|---|---|---|---|
| 1 | **Судья ≠ игрок.** Метрики считает не агент, скорер/холдаут недоступны агенту на уровне OS | Харнес исполняется *от имени агента*, в его процессе и UID. Он может напомнить «не трогай eval», но не может физически запретить, не перестав быть удобным харнесом | `job_role=score` + `expected_evaluator_digest` (138/138 в поле), `lockbox` + Landlock + требование отдельного OS-принципала |
| 2 | **Переживает смену агента/харнеса/сессии.** Кампания начата в Codex, продолжена в Claude Code, ночью дожата Autopilot'ом | Состояние харнеса = его сессия. Смена харнеса означает потерю контекста, kill-list и протокола | `events.jsonl` + fold, `ProtocolEpoch`, authority epoch (OPEN-88-10) |
| 3 | **Арбитраж общего железа между несколькими агентами** (3 сессии + рой на одном `4×H200`) | Каждый харнес видит только свои процессы | `PerDeviceGpuAllocator` по UUID, `lease_supervisor`, kill-tree |
| 4 | **Негативное знание с областью применимости,** которое следующий агент *не может* проигнорировать при подаче | Харнес хранит память как текст и не валидирует подачу | ProvenProblem/Kill-List (принудительно ещё не сделано, см. §5.4) |
| 5 | **Протокол как контракт:** предрегистрация рукавов, семья сравнений, one-shot lockbox, эпохи. Защита от Winner's Curse **по построению**, а не по совести | Харнес не знает, сколько сравнений агент «подсмотрел» | `gate_contract`, `holdout`, `lockbox` с ledger раскрытий |

Аналогия для README: **Git/CI не конкурируют с редакторами, они делают работу из любого редактора проверяемой.** Можно сравнить и с нотариусом: никто не спрашивает, «зачем нотариус, если есть ручка».

### 3.3. Как выиграть вопрос «зачем» доказательно (Gate 0 «Ценность»)

Ров без измерения остаётся маркетингом. Обязательная приёмка, которой нет у Carbon:

**Gate 0 — Controlled Value A/B.** Один и тот же реальный многостадийный пайплайн (RTS Vox или MiniOneRec UT1) прогоняется (a) голым `pi`/Codex + bash и (b) тем же агентом поверх LoopLab. Порядок чередуется, используется матрица инъекций, частично уже реализованная в `run_wave_topology_benchmark`:
- `silent_scorer_change` (агент или скрипт подменил скорер или его вход);
- `peek_lockbox` (агент пытается прочитать холдаут);
- `winners_curse` (12 рукавов на шумной метрике, лучший даёт +3%);
- `lost_response` / `dead_cli_owner` / `restart` (дубли fit);
- `repeat_dead_end` (новая сессия предлагает уже убитую гипотезу);
- `partial_publication` (частичная публикация).

Метрики: число **ложных положительных заявлений** в финальном отчёте, GPU-часы на дубли, время до верного вердикта, накладные расходы здорового прохода. **Если (b) не побеждает по ложным заявлениям при накладных расходах ≤10%, продукта нет**, и никакая чистка LOC это не исправит. Если побеждает, это и есть ответ на «почему не pi»: одна таблица.

### 3.4. Что в blueprint'е Carbon дублирует `dsh`/`pi`/харнесы (и что с этим делать)

| Элемент Carbon | Почему это рынок харнесов | Что оставить в LoopLab |
|---|---|---|
| `WaveRunner`: спавн 6 Codex + 6 Kimi, per-provider семафоры, jitter против 429, кворум, арбитр | Это оркестрация агентов в чистом виде (Antigravity swarm, Claude subagents, `dsh`) | **Контракт волны** как научное требование: `WaveManifest` (≥2 семейства моделей, арбитр ≠ автор, независимость срезов, кворум) и **валидация результата** волны при подаче memo. Спавн делает харнес или минимальный пул Autopilot'а |
| `agent_backends` с argv-шаблонами под codex/claude/kimi/pi/dsh/antigravity | Флаги CLI меняются ежемесячно, их поддержка — работа вендоров харнесов | **Один** generic exec-backend (`argv`, `prompt_file`, `result_file`, `env`, `timeout`) в Autopilot'е. Без per-vendor логики и без парсинга usage |
| `ll_automate` с `cron` / `every_s` / `watch` | У ОС и харнесов есть `/schedule`, cron, systemd timers | Только **научные триггеры** (`every_nodes`, `plateau_detected`, `gate_inconclusive`), которые *создают obligation*, а не запускают процессы |
| `automations kind: shell \| mcp_task` | Generic task runner | Не нужен в ядре |
| Сохранение `serve/assistant.py` + `assistant_watch.py` + `AssistantBar` | Клон Claude Code | Вынести в Autopilot/UI-extra или заморозить. В ядре нужен только **inbox obligations + approvals** в UI |
| Confluence-паблишер внутри LoopLab с собственными кредами | У харнеса уже есть Confluence MCP с правами и политикой пользователя | **Obligation на публикацию** + рендер из фактов + проверка readback-квитанции (§6.4) |

---

## 4. Q2. Self-contained framework или companion layer

### 4.1. Вердикт

**Строгое слоёное ядро, где самодостаточный раннер (Autopilot) — опциональный пакет-клиент без привилегий.** Это не компромисс «и то и другое», а явная иерархия:

- **Ядро (Authority Plane)** обязательно. Оно маленькое, без LLM и устанавливается везде.
- **Адаптеры харнесов** — основной путь для интерактивной работы (Codex, Claude Code, pi, dsh, Antigravity).
- **Autopilot** нужен для unattended-режима без внешнего харнеса и для дешёвого автономного поиска. Он пользуется тем же API, что и чужой агент. Если Autopilot умеет что-то, чего не может внешний агент через API, это баг API.

Почему не full framework: (1) поле его не использует; (2) Autopilot не измерен ни на одном бенчмарке; (3) гонка с харнесами проиграна; (4) LLM в пути оценки (`eval_stages.py:1877`) подрывает тезис «судья ≠ игрок»: если вердикт стадии выносит LLM той же системы, которая предлагала гипотезу, это не независимый судья.

Почему не «просто companion» (только SDK/MCP): (1) нужен **не-LLM демон** для научного времени (GPU-аренды, stage-DAG, watchdog'и, reaping, scoring, obligations). Он обязан работать, когда агент спит или умер. (2) Для ночной работы нужен кто-то, кто держит инициативу. Поле показало, что харнес это умеет (RTS Vox: 47 goal-turns Codex ночью), но запасной Autopilot полезен там, где харнеса нет или он дорог.

### 4.2. Архитектура и границы

```mermaid
flowchart TD
    subgraph H["Harness layer (НЕ LoopLab): pi / dsh / Claude Code / Codex / Antigravity"]
        AG["Интерактивный агент: пишет код, выбирает гипотезы"]
        HK["Hooks/skills adapter: PreToolUse deny, Stop-hook obligations, AGENTS.md блок"]
    end
    subgraph AP["looplab-autopilot (опционально, клиент без привилегий)"]
        LOOP["while ob := kernel.next(): dispatch(ob)"]
        POOL["Generic exec pool: семафор, timeout, kill-tree, CUDA_VISIBLE_DEVICES пусто"]
        RES["Internal researcher (cards, concepts, lessons, novelty): замороженный legacy engine"]
    end
    subgraph K["looplab-kernel: Authority Plane (без LLM, отдельный OS-принципал)"]
        API["Один командный протокол: SDK / CLI ll / stdlib MCP / HTTP"]
        SM["Campaign → Node(artifact | experiment | eval) → Attempt; EvalContract + ProtocolEpoch"]
        OB["Obligations queue + driver lease (epoch)"]
        SCI["Scorer runner, Gate (paired/Holm/TOST/MDE), Lockbox ledger, NegKnowledge"]
        RT["Compute daemon: GPU leases, stage-DAG, watchdog, reaping, BinaryCAS"]
        LOG["events.jsonl + fold (versioned, tolerant reader)"]
    end
    subgraph X["Out-of-process extensions (через публичный API, scoped tokens)"]
        SINK["Event subscribers: MLflow, Strelka, WandB (tail events, read-only)"]
        PUB["Publication workers: Confluence через MCP харнеса, readback receipts"]
        CL["Cluster workers: Slurm/K8s/SSH (claim compute obligations)"]
    end
    UI["UI: граф кампании, evidence, inbox obligations, approvals"]
    AG --> API
    HK --> API
    LOOP --> API
    POOL --> AG
    API --> SM --> LOG
    SM --> OB
    SM --> SCI
    SCI --> RT
    SINK --> API
    PUB --> API
    CL --> API
    UI --> API
```

Таблица границ (на её основе import-linter-контракт и code review):

| Слой | Владеет | НЕ владеет / запрещено |
|---|---|---|
| Kernel | Истина (лог), протокол, допуск подач, запуск скорера, вердикты, lockbox, GPU-аренды, obligations, driver lease, рендер фактов в отчёт | Импорт `core.llm`/`agents`/`tools`/`serve`. Генерация гипотез, написание кода, сетевые вызовы к внешним SaaS, хранение кредов внешних систем |
| Surfaces | Сериализация протокола (SDK/CLI/MCP/HTTP), генерация из одной схемы | Собственная логика. Расхождение между поверхностями запрещено и проверяется тестом паритета |
| Harness adapters | UX-ускорители: hooks, skill, AGENTS-блок | Право на истину. Ядро не доверяет hook'у: hook ускоряет, ядро проверяет |
| Autopilot | Инициатива в unattended-режиме, internal researcher, exec pool | Прямой доступ к логу/скореру/lockbox. Только публичный API с токеном роли `driver` |
| Extensions | Интеграции | In-process доступ к ядру (кроме pure-function validators с хеш-пиннингом, §6.1) |

### 4.3. Как выглядит день (UX)

**Сценарий A: интерактив с Codex или Claude Code (основной).**
1. `ll init` в репо проекта. Создаются `.looplab/campaign.yaml` (`task_id`, `eval_contract` со ссылкой на скорер **вне** репо: путь в CAS + sha256, `protected_paths`, `gpu_pool`, `lockbox_id`), блок в `AGENTS.md`/`CLAUDE.md` на 15 строк и hooks харнеса (PreToolUse: запрет записи в `protected_paths`; Stop: показать незакрытые obligations).
2. Агент свободно пишет код в своём окне. Когда готов прогон: `ll submit --arm treat --cmd "torchrun --nproc 2 train.py" --hypothesis "…"`. Ядро снимает snapshot (commit SHA или tree hash, игнорируя грязное дерево), берёт аренду на 2 GPU, запускает, затем **само** гоняет защищённый скорер и пишет per-query.
3. Если в кампании объявлен `control` (или он выводится из `parent`), **сравнение выполняется автоматически** по завершении рукава. В `ll status` сразу виден вердикт `GO | KILL | INCONCLUSIVE` с MDE. Отдельный вызов compare не нужен.
4. `KILL` автоматически превращается в запись негативного знания с областью применимости (eval_contract, data version). Повторная подача с тем же `hypothesis_key` получает typed refusal и ссылку на доказательство (или требует явный `--override-reason`, который попадёт в отчёт).
5. `ll finish` вычисляет сводный вердикт по семье сравнений кампании (Holm по *всем* сравнениям, которые видел агент), рендерит отчёт **из фактов**. Агент пишет только комментарии со ссылками на fact-id. Число без fact-id в отчёт не пройдёт. После этого появляется obligation `publish` со статусом `awaiting_approval`.
6. Человек в UI нажимает «Approve: space X, pages 1001…1010». Obligation уходит харнесу: агент публикует через **свой** Confluence MCP и возвращает квитанцию (`page_id`, `version`, `content_sha256` после readback). Ядро сверяет sha с отрендеренным и ставит `ok | partial | failed`.

**Сценарий B: ночь.** Вариант 1 (уже работает в поле): Codex goal-mode или Claude Code с Stop-hook, который не даёт закончить ход, пока есть obligations класса `must`. Вариант 2: `ll autopilot --driver codex --until 07:00 --budget 40usd`. Autopilot в цикле берёт `kernel.next()` и запускает `codex exec` с телом obligation как промптом. Оба варианта используют одну и ту же очередь, а утром UI показывает одинаковую ленту.

**Сценарий C: волна deep research 6 + 6.** Ядро по триггеру `every_nodes: 10` создаёт obligation `research_wave` с `WaveManifest`-требованиями и срезами контекста. Исполнитель любой: Antigravity `/teamwork`, `dsh` или пул Autopilot'а. Ядро принимает memo **только** если в нём ≥ N независимых воркер-выходов (хеши), ≥ 2 семейства моделей и арбитр ≠ автор. Гипотезы из memo попадают в очередь как *кандидаты*, а не как факты.

---

## 5. Q3. Кто кем управляет: стресс-тест Guided SM и парадигма «Authority/Initiative + Obligations»

### 5.1. Три парадигмы

| Парадигма | Сильное | Чем ломается на реальных агентах |
|---|---|---|
| Агент рулит LoopLab (Pull) | Гибкость, нулевая инверсия управления | Агент оптимизирует путь наименьшего сопротивления: всё опциональное пропускается (0/123), кампания дробится (44 run'а на один `task_id`) |
| LoopLab рулит агентом (Push) | Слабому воркеру не нужен протокол | LoopLab превращается в харнес (спавн CLI, auth, rate limits, версии). Плохо с импровизацией: настоящий R&D — это 30% «стоп, тут баг в данных» |
| **Власть у ядра, инициатива у того, кто её держит (рекомендация)** | Инициатива (что пробовать) у LLM, где LLM силён. Власть (что истинно и что разрешено) у ядра, где LLM ненадёжен. Pull и Push становятся двумя способами получить **один и тот же** `Obligation` | Требует строгой дисциплины «обязательное или несуществующее» и driver lease (§5.3) |

По сути это модель Temporal: ядро — workflow authority с durable state и task queue, агенты — activity workers. Отличие от Temporal в том, что воркер может *сам* инициировать работу (подать новую гипотезу), а не только брать задачи. Но *коммит* любой работы проходит одни и те же ворота.

### 5.2. Стресс-тест Guided State Machine от Carbon

| Механизм Carbon | Где сияет | Где сломается | Исправление |
|---|---|---|---|
| `next_action` (HATEOAS) | Снимает необходимость помнить протокол | Это *совет*. Модель, которая торопится к цели, его проигнорирует ровно так же, как проигнорировала `compare_experiment`. Ещё хуже, когда `next_action` расходится с планом агента: агент выберет свой план | Всё научное встроить в обязательные глаголы (авто-compare, finish требует вердикт). `next_action` оставить как UX, но **никогда** не как единственный механизм |
| 7 MCP-тулов | Порядок лучше 51 | В поле **0** LoopLab-MCP-вызовов. Агенты пишут Python-драйверы (`HarnessAPI`), 123 файла `run-*.py` | Одна схема команд → SDK + CLI + MCP. Первичным считать **CLI/SDK**, потому что именно их агент пишет в скриптах. 7 → **4 записывающих глагола + 2 читающих** (§5.4) |
| `ll_compare` отдельным тулом | — | Тот же паттерн, что `compare_experiment`: 0 вызовов | Убрать как обязательный шаг: compare выполняется **автоматически** при завершении рукава с объявленным контролем. Явный вызов остаётся только для ad-hoc |
| `ll_record` | — | Опциональный, значит 0 вызовов (как `result_commentary`: 0 из 131 run) | Комментарии и решения становятся **обязательными полями** `finish` (fact-refs). KILL пишется в негативное знание автоматически |
| `StepPacket` «агент даже не знает о state machine» | Слабый воркер получает 1 экран | (1) Воркер с shell-доступом всё равно может трогать скорер, гонять GPU в `preflight_command`, писать фейковый `result.json`. (2) LoopLab обязан спавнить и сторожить CLI, а это харнес-территория. (3) Без driver lease Push-диспетчер и Pull-агент дерутся за кампанию | Объединить `StepPacket` и Pull в **Obligation**. Воркер работает в sandbox: без GPU env, с evaluator и lockbox вне видимости, с read-only монтированием протокола. **Метрики из `result.json` никогда не принимаются**, ядро всегда пересчитывает их само |
| «Auto-amend внутри Policy за 1 вызов» | Снимает `stop → 409 → amend → resume` | Тихий дрейф протокола: расширение `allowed_roots` или входов меняет сравнимость рукавов без следа в вердикте | Auto-amend разрешён, но **всегда** создаёт событие `protocol_epoch`, если затрагивает eval-релевантные входы. Сравнение через границу эпохи требует моста. Вердикт показывает эпоху |
| `session_cursor` вместо `expected_generation` | Агенту не нужно таскать generation | Агенты рестартуют и теряют session-id. Идемпотентность по `payload_hash` ломает легитимный повтор того же конфига с новым seed | Ключ идемпотентности = `(campaign, arm, attempt_no)`, присваивается ядром. Явный `--retry-of <attempt>`. CAS-фенсинг остаётся внутри SDK и не виден агенту |
| Один протокол на оба режима | Верно | Не определено, **кто держит управление** в каждый момент. doc 84 F1: агент 119 минут считал себя другим исполнителем и передавал работу сам себе | **Driver lease**: у кампании ровно один `driver` с epoch, остальные — `worker` (берут obligations) или `observer`. Смена драйвера — это явный handoff-событие |

### 5.3. Что делает контроль действительно герметичным: 8 инвариантов на стороне ядра

1. **Нет метрики без скорера ядра.** Числа порождает только запуск защищённого скорера под ядром (`job_role=score` уже показал 138/138). `result.json` агента хранится, но не является evidence.
2. **Нет утверждения без вердикта.** В отчёте любое «лучше/хуже/без изменений» привязано к fact-id вердикта гейта. Без вердикта текст получает класс `exploratory` и метку в UI.
3. **Нет дробления кампании.** `start` с существующим `task_id` по умолчанию **присоединяется** к кампании (новый Node/EvalContract), а не создаёт новый run. Новая кампания — только по явному `--new-campaign --reason`. Это лечит «44 run'а на один `task_id`».
4. **Нет тихого дрейфа протокола.** Любое изменение eval-входов, скорера, validator- или rulepack-версии означает новую `ProtocolEpoch`.
5. **Одна семья сравнений на кампанию.** Holm/FDR считается по всем сравнениям, вердикты которых были *показаны* агенту, а не только по тем, что он сам решил указать (защита от forking paths).
6. **Lockbox одноразовый на уровне набора данных, а не кампании.** Ledger раскрытий глобален, иначе lockbox «отмывается» открытием новой кампании.
7. **Повторение мёртвой гипотезы требует явной причины,** которая видна в отчёте.
8. **Авторитет в другом OS-принципале.** Скорер, vault и лог принадлежат пользователю или контейнеру `looplab`. Агент работает от своего UID и пишет в лог только через API. Без этого пункта все остальные — «честное слово» (это признаёт docstring `lockbox.py`). На Windows нужен отдельный пользователь или Job Object; если это невозможно, ядро должно явно понижать уровень доверия (`trust_level=same_principal`) и показывать это в каждом вердикте.

И главный принцип адопции, из 123/123 против 0/123:

> **«Обязательное или несуществующее».** Каждая научная функция либо стоит на критическом пути обязательного глагола (или выполняется автоматически), либо её нет в поверхности. Опциональная научная функция = функция с нулевой адопцией.

Это дополняется **пряником**: путь через LoopLab должен быть *дешевле* обхода. Аренда GPU, авто-скоринг, авто-отчёт и авто-публикация — то, ради чего агент сам приходит в `submit`. Палка без пряника выталкивает в bash (doc 86 §1.2).

### 5.4. Минимальная поверхность (вместо 7 тулов)

| Глагол | Тип | Что делает | Что встраивает |
|---|---|---|---|
| `ll start` | write | Открыть или присоединиться к кампании по `task_id`, объявить eval_contract, рукава/контроль, гипотезу | Предрегистрация, эпоха, driver lease |
| `ll submit` | write | Подать attempt (code ref + cmd + ресурсы + arm) | Snapshot, проверка негативного знания, аренда GPU, скорер ядра, **авто-compare**, авто-запись KILL |
| `ll finish` | write | Закрыть кампанию | Сводный гейт по семье, отчёт из фактов, обязательные комментарии с fact-refs, obligation на публикацию с approval |
| `ll ack` | write | Закрыть obligation квитанцией (публикация, memo волны, ручное решение) | Валидация `output.schema.json` и readback |
| `ll status` | read | ≤2 KiB: состояние, вердикты, obligations, `next_action` | — |
| `ll next` / `ll wait` | read/block | Следующая obligation или ожидание события | Реактивный wakeup |

Это 4 записывающих глагола. Всё остальное (lockbox-раскрытие, ad-hoc compare, import) — подкоманды для оператора или Autopilot'а, **вне** дефолтной поверхности агента.

### 5.5. Схема `Obligation` (обобщённый StepPacket)

```json
{
  "obligation_id": "ob-ut1-0412",
  "campaign": "ut1", "epoch": 7, "class": "must | should | info",
  "kind": "implement_hypothesis | research_wave | publish | diagnose_failure | human_decision",
  "claimable_by": ["driver", "worker:codex", "worker:any"],
  "context": {"hypothesis": "...", "kill_list": ["..."], "proven_problems": ["..."], "slices": ["..."]},
  "constraints": {"protected_paths": ["eval/**"], "gpu": "none", "network": "deny", "deadline_s": 1200},
  "output_schema": "schemas/publish_receipt.json",
  "acceptance": "kernel_recompute | schema+readback | wave_manifest | human_approval",
  "lease": {"holder": null, "expires_at": null}
}
```

Ключевое поле — `acceptance`: в нём записано, **как ядро проверит** результат, не доверяя воркеру.

---

## 6. Скрытые ловушки Plugin SPI / WaveRunner / `ll_submit` у Carbon

1. **In-process плагины = доверенная вычислительная база (TCB).** Python-плагин в процессе ядра может сделать monkeypatch fold'а, гейта, чего угодно. Значит, «плагин не может обойти инварианты» (§4.2 Carbon) неверно. *Fix:* sinks, publishers, cluster и agent-backends работают **вне процесса** через публичный API и scoped токены (`read_events`, `ack_obligation:publish`, `claim:compute`). In-process допускаются только pure-function validators/стат-тесты. Они пиннятся sha256 в `campaign.yaml`, проходят `negative_selftest()` и считаются частью TCB.
2. **`.looplab/plugins/` в дереве, которое пишет агент.** Агент «за 10 минут добавляет validator» и тем самым **пишет себе судью**. *Fix:* разделить плагины на *non-authority* (sinks, publishers, worker backends: агент добавляет свободно) и *authority* (validators, scorers, rulepacks, gates: только оператор). Authority-плагины ставятся вне агентского дерева, пиннятся хешем и входят в identity eval-контракта.
3. **Версия validator/rulepack не входит в identity.** Обновили rulepack, и вердикты «до» и «после» несравнимы, хотя система этого не видит. *Fix:* hash всех authority-плагинов входит в `eval_contract_sha256`. Изменение хеша создаёт новую эпоху.
4. **Confluence: креды и политика пользователя.** Авто-публикация 10 страниц на `ll_finish` (North Star §6, шаг 6) требует хранить PAT в LoopLab (хранение PAT внутри LoopLab создаёт лишний риск утечки секретов) и нарушает его правило: *«перед публикацией показать `space` + `title`/`pageId` и содержание, дождаться подтверждения»*. *Fix:* `publish` = obligation с `acceptance: human_approval → schema+readback`. Запись делает харнес через свой MCP (внешний Confluence MCP). Ядро проверяет readback-квитанцию; при отсутствии RO-доступа ставит метку `unverified_external`.
5. **Расхождение состояния при прямой работе `pi`/`codex` в том же репо.** Ядро не должно считать себя единственным писателем репо. *Fix:* подачи ссылаются на immutable snapshot (commit SHA или tree-hash + список untracked, которые входят в launch closure). Kernel-owned worktrees лежат в `.looplab/wt/` и проверяются на dirty. Результаты, полученные вне LoopLab, — **не evidence**. `ll import` допускается с классом `provenance=unverified`, и такие данные в гейт не попадают.
6. **Мульти-кампании и общий lockbox / артефакты.** Артефакт (`labels`), который используют две кампании, должен быть контентно-адресуемым и кампание-независимым (CAS). Lockbox-ledger глобален на набор данных (инвариант 6). Kill-List живёт на уровне проекта с условиями применимости, а не на уровне кампании.
7. **WaveRunner 12 CLI на одной машине.** Не описаны: RAM/CPU (Node-CLI агенты занимают по 1–2 ГБ), диск под 12 worktree, истекающие ночью OAuth-токены CLI, интерактивные approval-промпты (воркер виснет), прокси-окружение (локальный/корпоративный прокси + `no_proxy` — env надо пробрасывать явно), биллинг (`parse_usage` хрупок, у части CLI нет usage), prompt injection из содержимого репо в воркер с правом записи. *Fix:* волна = obligation. Пул Autopilot'а минимален: `max_parallel` по RAM, `--non-interactive` обязателен, read-only sandbox, preflight доступности/auth перед стартом, бюджет по wall-time (не по токенам).
8. **Generic cron в ядре** означает четвёртый планировщик в иной обёртке. *Fix:* в ядре только научные триггеры, порождающие obligations. Время суток — забота ОС или харнеса.
9. **`EvalContract` на узел внутри кампании.** Идея верная, но doc 84 F3 показал, что evaluator глобален и fencing кандидата по ожидаемому evaluator — отдельная работа. Это **не P0 на 1–2 недели**, а изменение fold, сравнений и фенсинга: 3–4 недели с миграцией тестов.
10. **Фикс `finish_run → run_abort`.** Carbon предлагает новое событие `campaign_completed`. Но в `events/types.py` уже есть `EV_RUN_FINISHED`/`EV_FINALIZATION_FINISHED`, а `run_abort` — CONTROL-интент, который движок превращает в `run_finished(reason="aborted")`. Третье терминальное событие означает ещё одну ветку во всех projections. *Fix:* новый CONTROL-интент `run_finish` (или `reason_class` на существующем пути), который движок отражает в `run_finished(outcome="completed")`. Плюс tolerant-reader для 130 исторических `aborted`, у которых есть `report_generated`.
11. **Обратная совместимость логов.** `events/replay.py` folding'ит `card_*` и `concept_*`. Если вынести их из ядра, старые `events.jsonl` (131 run RTS, MiniOneRec) должны по-прежнему читаться. *Fix:* versioned fold, неизвестные типы складываются в `opaque_extensions`, а autopilot-проекции регистрируются Autopilot'ом.
12. **Auth внешнего MCP в Autopilot'е.** Если Autopilot сам запускает `codex exec` для публикации, ему нужны креды Confluence в окружении воркера, а это расползание секретов. *Fix:* publish-obligations по умолчанию `claimable_by: ["driver"]` (интерактивный харнес с MCP), а не ночному пулу.

---

## 7. Реалистичность LOC и roadmap'а

### 7.1. Почему P0/P1/P2 = 6–9 недель — это wishful thinking

- **Темп:** с 2026-11-01 в `origin/master` 132 коммита, **+63 641 / −6 517** LOC. С 1 по 3 декабря **+37 437 / −4 387** (из 132 коммитов 86 от Antigravity, 19 от Kimi). Команда (в основном агенты) добавляет на порядок быстрее, чем удаляет. План с удалением 240k LOC ядра и сотен тысяч LOC тестов противоречит наблюдаемой динамике, если не ввести **заморозку**.
- **Тестовое сцепление:** speculation 143 файла, concept 237, claims 261, tool_loop 107, mcp_server 63 из 1 559. Плюс 63 охранных мета-теста.
- **P0 Carbon** (SPI + Outbox + Confluence-плагин + открытый реестр + `EvalContract` на узел + artifact-узлы + отвязка мета-тестов за 1–2 недели) — это минимум 6–8 недель работы, причём `EvalContract` на узел самый рискованный пункт.

### 7.2. Исправленный roadmap (strangler, с телеметрией и Gate 0 первым)

**Фаза 0 (недели 1–2): «Перестать раздувать + измерить ценность».**
1. **Заморозка фич** в `cards`/`speculation`/`concepts`/`claims`/`governance`/`assistant*`/`wrap`: только багфиксы. Без этого любой план чистки обречён.
2. Фикс `run_finish` (§6.10) + tolerant-reader исторических `aborted`.
3. Авто-присоединение по `task_id` (инвариант 3) и авто-compare при объявленном контроле. Обе вещи видны в поле немедленно.
4. Адаптеры Codex и Claude Code: AGENTS/CLAUDE-блок на 15 строк + PreToolUse deny `protected_paths` + Stop-hook obligations.
5. Перенести `sidecar_benchmark.py` в `benchmarks/` и **запустить Gate 0** на реальном пайплайне (§3.3).
6. Удалить 15 модулей с 0 импортёров (без `sidecar_benchmark`).

**Фаза 1 (недели 3–8): «Authority Kernel».**
1. Новый пакет `looplab/kernel/` + import-linter-контракт (запрет на `core.llm`, `agents`, `tools`, `serve`, `harness`). Перенос золотого слоя с портированием тестов.
2. Одна схема команд → SDK/CLI/MCP/HTTP. 4 write + 2 read глагола. Тест паритета поверхностей.
3. Obligations queue + driver lease + `ll next`/`ll ack`.
4. Out-of-process extension protocol (tail событий + scoped tokens). Первыми идут MLflow-подписчик (из `events/mlflow_export.py`) и publication worker с human approval.
5. `wrap` переписывается как клиент 4 глаголов. Второе хранилище `external_attempts` удаляется после миграции `checkpoints` (снимается ребро `engine/eval_stages → harness/checkpoints → external_attempts`).

**Фаза 2 (недели 6–14): «Autopilot как клиент».**
1. Текущий engine (orchestrator и все LLM-модули) переезжает в `looplab_autopilot` и вызывает ядро только через API. LLM-вердикт стадии (`eval_stages.py:1877`) становится Autopilot-validator'ом с классом `advisory`, а не частью гейта.
2. `judgebench`/`mlebench` → `looplab-bench`.
3. `EvalContract` на узел + первоклассные artifact-узлы (теперь в чистом ядре, а не в монолите).
4. UI: граф (Banded Grid-Pack + Auto-Collapse по Carbon) + inbox obligations + approvals. `AssistantBar`/`CardBoard`/`ConceptView` переезжают в Autopilot-extra.

**Фаза 3 (после Gate 0–2): по телеметрии.** Модули Autopilot с нулевым использованием за N недель удаляются. Cluster workers (Slurm/K8s) реализуются как claim'еры compute-obligations.

### 7.3. Гейты приёмки (дополнение к 5 гейтам Carbon)

| Гейт | Новое/изменённое | Критерий |
|---|---|---|
| **Gate 0: Value A/B** | Новый, первый | LoopLab-путь даёт ≥ X% меньше ложных положительных заявлений при накладных ≤10% на матрице инъекций §3.3 |
| Gate 2: Adoption | Изменён | Меряется не «≥90% через state machine», а **доля обязательных научных событий без явного вызова**: auto-compare, авто-KILL, комментарии с fact-refs в 100% finish'ей. Плюс тест «свежий агент + только 15-строчный AGENTS-блок» |
| Gate 3: Zero-Core-Edit | Изменён | Публикатор добавляется как out-of-process worker. Отдельный **негативный** тест: попытка агента добавить authority-плагин из агентского дерева → refusal |
| **Gate 6: Authority separation** | Новый | Агент от своего UID не может прочитать lockbox и скорер и не может записать в лог мимо API (Linux). На Windows вердикт помечается `same_principal` |
| **Gate 7: Layering** | Новый | import-linter: `looplab.kernel` не импортирует LLM/agents/serve. Гейт CI, а не ручная проверка |

---

## 8. С чем у Carbon я согласен (это надо сохранить в v2)

- Диагноз дублей: 3 планировщика, 3 спавнера, 3 контура отчётов, 2 модели данных. Факты подтверждаются.
- Одна модель данных `events.jsonl`. `wrap` становится тонким клиентом, второе хранилище убирается.
- `finish_run → run_abort` — реальный дефект (лечить иначе, §6.10).
- `PublicationOutbox` с optimistic locking и readback — хорошая идея. Выполняет его publication worker, а не ядро.
- Открыть `DEVELOPER_BACKENDS`: в Autopilot'е, одним generic exec-backend.
- `TaskEnvelope` + `output.schema.json` + `ok | partial | failed`. Это ровно моё `ll ack` с `acceptance`.
- `negative_selftest()` для validators.
- Banded Grid-Pack + Auto-Collapse для графа.
- Живые гейты на реальном железе вместо CPU-заглушек (doc 89 честно показывает, что «CPU-closed» не равно полю).
- Вынос `judgebench`/`mlebench`, удаление модулей с 0 импортёров (кроме `sidecar_benchmark`).

---

## 9. Решения для v2 (что `@architect` должен явно зафиксировать или оспорить)

1. **Разрез:** Authority Kernel (без LLM, 25–35k LOC) против Autopilot (весь LLM-engine, заморожен, клиент API). Это замена пунктов «вырезать cards/concepts/speculation» в §7.1 Carbon.
2. **Поверхность:** 4 write + 2 read глагола, CLI/SDK первичны, MCP генерируется. `ll_compare`/`ll_record`/`ll_automate` уходят из дефолтной поверхности агента.
3. **Контроль:** Authority/Initiative split + Obligations (StepPacket = Obligation) + driver lease + 8 инвариантов + принцип «обязательное или несуществующее».
4. **SPI:** out-of-process по умолчанию. Authority-плагины только от оператора, пиннятся хешем и входят в identity eval-контракта.
5. **Рой и крон:** в ядре только *контракт волны* и *научные триггеры*. Спавн — у харнеса или минимального пула Autopilot'а.
6. **Публикация:** obligation + human approval + MCP харнеса + readback, никаких PAT в LoopLab.
7. **Roadmap:** Фаза 0 = заморозка + Gate 0 Value A/B. Strangler-ядро вместо чистки монолита на месте. Реалистичный горизонт 2.0 составляет 3–4 месяца, а не 6–9 недель.
8. **Открытый вопрос к пользователю:** держим ли Autopilot как продукт (тогда ему нужен собственный бенчмарк: MLE-bench lite / research-lifecycle) или как legacy, который удаляется по телеметрии? Мой default — второе, пока Gate 0 и бенчмарк Autopilot'а не покажут обратное.
