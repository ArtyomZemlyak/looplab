# Аудит LoopLab по реальной кампании внешнего агента, синергия скиллов и сверка OPEN (29 ноября 2026)

Дата проверки: 29 ноября 2026. База аудита: **актуальный `master` `b3981cd5bbf38204c96caeb96135d604457fa125`** (сверка с живым runtime-снимком подтвердила совпадение `HEAD` и дерева), живой прогон `qwen-full2026-joint-query-sid-20261103`, полный транскрипт внешнего исполнителя `91431f95` за 18–29 ноября (`7 200` строк, `3 460` вызовов инструментов), а также скиллы `minionerec-reporting v2.22` и `minionerec-research-director-review v2.23`.

> **Граница документа:** это аналитический аудит и обновление канонического `OPEN`-индекса по результатам 10 независимых агентов (`LL-01..LL-10`, `~701 KiB` первичных разборов, `110` находок: `24 EXACT_MATCH`, `37 MERGE_INTO_EXISTING`, `49 NET_NEW`). Никакой live runtime, активный GPU-процесс или default-настройки движка этим документом не изменены.

---

## 1. Фактическое использование LoopLab внешним агентом (`LL-01`, `LL-02`, `LL-08`)

Количественный разбор транскрипта внешнего исполнителя (`2026-11-18T07:31Z .. 2026-11-29T12:54Z`, `7 200` строк JSONL, `3 460` tool calls) и журнала нативного прогона (`4 894` валидных события + `1` неполная хвостовая строка) показал резкий переход от смешанного использования LoopLab к прямому запуску bash-скриптов:

| Поверхность / событие | Измеренное значение (18–29 ноя) | Вывод |
|---|---|---|
| Прямые CLI-вызовы LoopLab | `58` | Использовались преимущественно 18–19 ноября |
| HTTP API вызовы | `128` | Использовались 18–19 ноября, затем упали до `0` |
| Нативные MCP-вызовы LoopLab | **`0`** | Клиент Antigravity фактически не был подключён к MCP-серверу LoopLab |
| Буквальные `agent_event` ACK | **`0`** (при `226` вызовах внешнего `schedule`) | Механизм пробуждения/доставки не заменил внешний таймер |
| Последнее научное событие в LoopLab | `2026-11-20T07:32:33Z` (`node 113`, `seq 4999`) | Все последующие прогоны 20–29 ноября (`UT1-v1.0 .. U3-UT-v2.0 7M`) пошли напрямую в bash |

**Главные причины обхода LoopLab:** (1) высокая цена ручной церемонии привязки многоэтапного плана (`source` / `protocol` / `budget` / `grant` / `admit`) по сравнению с одним bash-скриптом; (2) отсутствие zero-rewrite обёртки для готовых `torchrun`/DDP-команд и пост-фактум регистрации внешних результатов; (3) отсутствие нативного многокогортного composite gate (`12` условий поверх `8` когорт вместо одного скаляра); (4) отсутствие подтверждённого MCP-подключения и `ACK` у внешнего клиента.

---

## 2. Остаточные дефекты рантайма после коммитов до `b3981cd5b` (`LL-03`)

Проверка последних коммитов `c4acb2d29..b3981cd5b` подтвердила, что часть проблем из [doc 84](84-external-engine-idle-review-2026-11-17.md) закрыта в исходниках, но выявила остаточные дефекты в многопроцессном GPU-сценарии:

1. **4-rank DDP-архив (`LL03-01`, `P0`):** валидный REC-архив из четырёх рангов может отклоняться как неполный.
2. **Конкуренция трассировки за tmpfs и неполный хвост журнала (`LL03-03`, `LL10-F19`):** `spans.jsonl` вырос до `348 MiB` (`spans.index.jsonl` `90 MiB`), а в `events.jsonl` зафиксирована `1` неполная хвостовая строка.
3. **Уязвимость GPU HOLD и event gate (`LL03-04`, `LL03-05`):** ошибка чтения метаданных способна стереть действующий `GPU HOLD` из памяти; событийный gate не привязывает условие к конкретному `(node_id, generation, terminal_status)`.
4. **Таймауты, дочерние ранги, fullstate и роли (`LL03-07`, `LL03-09`, `LL03-10`, `LL03-12`, `LL03-18`):** 30-секундный таймер не прерывает блокирующий поток; lease движка не доказывает завершение всех дочерних DDP-рангов; копирование/ротация `fullstate` может блокировать ранги или удалить последнюю рабочую точку; role-aware мониторинг использует алиасы вне трёх канонических ролей.

Все эти дефекты консолидированы в один канонический пункт `ddp-archive-hold-and-tmpfs-trace-hardening-missing` в §6.

---

## 3. Универсальная синергия скиллов Reporting и Red-Team Review с LoopLab (`LL-04`, `LL-05`)

Два зрелых внешних скилла, отточенных за 24 цикла исследований, решают именно те задачи, где встроенный `harness_reviews` и отчёты LoopLab оказались недостаточны — и оба хорошо обобщаются до домено-независимых модулей движка:

- **Из скилла Reporting (`v2.22`):**
  1. Машиночитаемый **Invalidation Ledger** (`78` записей в кампании) с автоматическим **Back-Propagation** статусов `INVALIDATED/STALE` во все зависимые узлы, таблицы и опубликованные отчёты (поглощает внешний черновик `OPEN-INVALIDATION-01`).
  2. **Программный валидатор отчётов с negative self-tests** (проверка целостности ссылок, недопустимости смешения несопоставимых когорт, лимитов размера, валидности изображений и синхронизации с реестром инвалидации).
  3. **Адаптерный слой публикации** (Markdown/HTML/внешние wiki) поверх единого evidence-манифеста.
- **Из скилла Red-Team Review (`v2.23`):**
  1. **Периодическая или событийная многоагентная CPU-панель** (`0% GPU`: независимые аудиторы кода/данных, литературы и плана → арбитр) с сохранением одного владельца GPU-запуска.
  2. **Машиночитаемые `Kill-List` и `Bug Registry` в admission:** движок не допускает повторную трату GPU на закрытую гипотезу без нового фактора или на стадию с неподтверждённым фиксом критического бага.
  3. **Физически/программно изолированный однократный `Lockbox Guard`** и **версионируемые Rulepacks** (эволюция правил без хардкода под один домен).

---

## 4. Соответствие multi-stage / multi-metric ML-ресерчу и универсализация (`LL-06`, `LL-07`, `LL-09`)

Чтобы 100% промышленного ML/AI R&D (RecSys, Search/RAG, LLM pretrain/post-train, Multimodal, RL) естественно велось через LoopLab без ухода в ручные скрипты, движку не хватает пяти универсальных примитивов:

1. **Zero-rewrite command wrap + post-hoc ingest** — запуск любой существующей команды под управлением попытки/GPU-gate и подключение внешних результатов.
2. **Stage-DAG manifest + content-addressed shared cache** — цепочки `cache -> canary -> multi-arm pilot -> full fit -> multi-cohort eval` с проверяемыми зависимостями.
3. **Declarative Composite Multi-Metric Gate** — оценка сразу по вектору метрик, сплитам, guardrails и парной/кластерной статистике вместо единственного скаляра.
4. **Structured Experiment Config SSOT Index** — быстрый индекс всех проверенных архитектур/бэкбонов/конфигураций (включая исторические и импортированные отчёты), устраняющий «амнезию» агентов (кейс, когда агент не увидел ранее проведённые тесты `Qwen3-0.6B/1.7B` и `Qwen3.5-0.8B/2B/4B`).
5. **Campaign RBAC + Zero-Idle Next-Step Queue + Per-GPU Utilization Audit** — разделение ролей (`Director` / `Sole GPU Executor` / `CPU Auditor`), автопереход к подготовленному шагу при освобождении GPU и контроль `SM%/VRAM` каждого ускорителя.

---

## 5. Сверка и карта объединения с существующими `OPEN` из `master` (`LL-10`)

На `master` (`b3981cd5b`) проверены все **38** канонических `OPEN[...]` маркеров (все собственные предикаты `tests/test_open_item_index.py` выполняются; ни один существующий слаг здесь не дублируется). Ниже приведена карта объединения новых наблюдений Nov 18–29 с существующими `OPEN` (общая корневая причина → проектировать и закрывать совместно):

| Существующий канонический `OPEN` в `master` | С чем объединяется / чем уточняется по аудиту 29.11 |
|---|---|
| `evaluation-faithfulness-not-attested` ([doc 83](83-autoresearch-harness-ai-rd-2026-11-06.md)) | Дополнить строгим canary-контрактом (`LL06-03`: проверка реального сдвига курсора, а не просто rc0), семантикой сопоставимости когорт (`LL04-03`) и связкой с новым `multi-metric-composite-gate-contract-missing`. |
| `research-evidence-acceptance-missing` ([doc 83](83-autoresearch-harness-ai-rd-2026-11-06.md)) | Объединить с манифестом доказательств «нода → таблица → отчёт» (`LL04-02`, `LL07-F02`, `LL10-F09/F18`) и связать с новым `invalidation-ledger-and-backprop-missing`. |
| `external-report-presentation` & `external-russian-readability` ([doc 76](76-external-agent-ux-open-items-2026-10-13.md)) | Объединить в общий контур доказательной генерации и валидации отчётов вместе с `adversarial-redteam-panel-and-rulepacks-missing` (`LL10-F09`). |
| `experiment-runtime-parameters` & `experiment-resource-snapshot` ([doc 77](77-experiment-tracking-open-items-2026-10-13.md)) | Объединить с привязкой фактических выходов к весам (`LL03-02`, `LL10-F17`) и расширить за счёт `per-gpu-utilization-telemetry-and-audit-missing`. |
| `external-harness-version-and-spend-unrecorded` ([doc 83](83-autoresearch-harness-ai-rd-2026-11-06.md)) | Подтверждено на 12-дневной кампании Antigravity (`LL10-F06`): добавить учёт квот/токенов внешнего оркестратора и параллельных CPU-волн. |
| `research-acceleration-attribution-missing` ([doc 83](83-autoresearch-harness-ai-rd-2026-11-06.md)) | Связать с измерением реального времени между финишем попытки и стартом следующей (`LL01-02`, `LL10-F07`) и очередью `campaign-role-rbac-and-next-step-queue-missing`. |
| **Не OPEN:** `report-review-nominates-no-experiment` ([doc 67](67-external-works-synergy-2026-09-25.md)) | Исходная строка ошибочна: source gap закрыт 12.11 и опубликован в `c4acb2d29`; не реоткрывать. Качество ревью и production effect остаются неизмеренными и могут учитываться в `adversarial-redteam-panel-and-rulepacks-missing` (`LL10-F12`). |
| `no-cluster-executor` — действующий OPEN ([doc 70](70-external-works-and-operator-reports-2026-09-29.md)); **не OPEN:** `canary-never-reused-across-nodes` и `eval-parallelism-is-in-process-only` | Исходная строка ошибочна: canary reuse закрыт 18.11 (`canary_equivalence_digest`), а eval-parallelism объединён 10.11 в `no-cluster-executor`. Только последний учитывать совместно с `multi-stage-dag-and-manifest-execution-missing` и переносимыми стадиями (`LL10-F03`, `LL10-F14`). |

> **Аудит актуальности 2026-11-30:** две исправленные выше строки исходной редакции показывают ограничение structural-only сверки: `test_open_item_index` проверяет объявленные маркеры, но не slug, просто упомянутый в таблице. Эти три удалённых slug не входили в 38 старых и не входят в текущие 50 `OPEN`; повторно объявлять их не нужно.

---

## 6. Новые канонические `OPEN` (12 дедуплицированных пунктов `P0/P1`)

- *Закрыто 2026-12-01.* См. [протокол и результат](audit/external-command-wrap-and-ingest-missing.md).
- *Закрыто 2026-12-01.* См. [протокол и результат](audit/multi-stage-dag-and-manifest-execution-missing.md).
- *Закрыто 2026-12-01 (`OPEN-86-06`):* версионируемый Composite Gate Contract с `PASS/FAIL/UNKNOWN`, `BLOCKING/INFO`, полными семействами Холма, `2×2` interaction, GT/cohort/weight fences и подписанным project validator. CLI, MCP и HTTP выдают один digest; скалярный champion отделён. Доказательства: [протокол и RESULT](audit/multi-metric-composite-gate-contract-missing.md).
- *Закрыто 2026-12-01.* См. [протокол и результат](audit/invalidation-ledger-and-backprop-missing.md).
- *Закрыто 2026-12-01 (`OPEN-86-16`):* физически изолированный одноразовый `LockboxDisclosureGuard` (`core/lockbox.py`) с проверкой подписанного `Dev Composite Gate PASS`, защитой от чтения тренировочным принципалом, устойчивостью к гонкам/рестарту и аудируемым override. См. [протокол и результат](audit/lockbox-one-shot-disclosure-guard-missing.md).
- *Закрыто 2026-12-01 (`OPEN-86-13`):* пред-арендная проверка Bug Registry и Kill-List до захвата GPU lease (`core/admission_registry.py`, привязка `fix_commit` + `verification_test` и факторных отпечатков). См. [протокол и результат](audit/bug-registry-stage-lock-and-killlist-admission-missing.md).
- *Закрыто 2026-12-01.* См. [протокол и результат](audit/ddp-archive-hold-and-tmpfs-trace-hardening-missing.md).
  > **Аудит 2026-11-30:** базовый torn-tail read/heal уже реализован (`events/eventstore.py`, `tests/test_events_replay.py`); остаток надо принимать на проблемном tmpfs/mirror пути с source-health evidence. Пакет содержит независимые дефекты, поэтому один `RESULT` без покрытия каждого подпункта не закрывает его содержательно.
- *Закрыто 2026-12-01 (`OPEN-86-17`):* версионируемый доменно-нейтральный плагин-контракт `Rulepacks` с программными negative self-tests перед экспортом и приёмом квитанций внешней CPU Red-Team панели без выдачи прав на GPU и без мутации скиллов (`harness/rulepacks.py`). См. [протокол и результат](audit/adversarial-redteam-panel-and-rulepacks-missing.md).
- *Закрыто 2026-12-01 (`OPEN-86-13`):* единый протокольно-разделённый Experiment Config & Lineage SSOT Index по нативным, wrapped и импортированным попыткам (`harness/config_ssot.py`, `looplab config-ssot`), исключающий отозванные прогоны из валидных prior. См. [протокол и результат](audit/experiment-config-ssot-index-missing.md).
- *Закрыто 2026-12-01 (`OPEN-86-14`):* криптографически разведённые кампанийные роли (`director`, `sole_gpu_executor`, `cpu_auditor`) и атомарная очередь `CampaignNextStepQueue` с резервом бюджета и однократным автозапуском при освобождении GPU (`harness/campaign_rbac.py`). См. [протокол и результат](audit/campaign-role-rbac-and-next-step-queue-missing.md).
- *Закрыто 2026-12-01 (`OPEN-86-14`):* привязанная к попытке и фазе per-UUID телеметрия `SM%/mem%/VRAM`, интегрирование `gpu_hours` по фактическим интервалам резерва устройств и предупреждения о недозагрузке без авто-убийства fit (`harness/gpu_telemetry.py`). См. [протокол и результат](audit/per-gpu-utilization-telemetry-and-audit-missing.md).
- *Закрыто 2026-12-01 (`OPEN-86-15`):* сквозной stdio MCP preflight `looplab doctor` с проверкой `connection_check`, доставки адресного события, generation-bound `ACK` и зачисткой группы процессов notify-хука по таймауту (`harness/client_doctor.py`, `serve/agent_events.py`). См. [протокол и результат](audit/antigravity-mcp-wiring-and-live-handshake-unverified.md).

---

## 7. Приоритетная дорожная карта (`P0 -> P1`)

1. **Волна P0 (вернуть 100% реальных GPU-кампаний внутрь LoopLab и закрыть блокеры надёжности):**
   `external-command-wrap-and-ingest-missing`, `ddp-archive-hold-and-tmpfs-trace-hardening-missing`, `multi-stage-dag-and-manifest-execution-missing`, `multi-metric-composite-gate-contract-missing`, `invalidation-ledger-and-backprop-missing`, `lockbox-one-shot-disclosure-guard-missing`, `bug-registry-stage-lock-and-killlist-admission-missing`.
2. **Волна P1 (синергия Reporting/Red-Team, память SSOT и универсальная многоагентная платформа):**
   `adversarial-redteam-panel-and-rulepacks-missing`, `experiment-config-ssot-index-missing`, `campaign-role-rbac-and-next-step-queue-missing`, `per-gpu-utilization-telemetry-and-audit-missing`, `antigravity-mcp-wiring-and-live-handshake-unverified`.

---

## 8. Живая связка Codex ↔ LoopLab ↔ rts-vox (1 декабря 2026)

Проверены `master` `3b10c05e0`, HTTP Harness API на loopback и три завершённые серии внешней
сессии Codex. Скрипты вызывают `HarnessAPI` напрямую: это поддерживаемый путь, но он не доказывает
native MCP handshake. Все 13 узлов оценены, `source_health` полон, CLI `replay` для каждой серии
восстанавливает JSON с фактическим победителем. Процессы обучения/оценки после отчётов остановлены.

- `rts-vox-position-plans-v1`: 300 полных матчей, пять вариантов на одних 60 зеркальных стартах
  (сиды 20261490/91); `rts-vox-combined-engagement-v1`: 240 полных матчей, четыре варианта на
  других 60 стартах (20261493/94). В обеих сериях Rules выбран лучшим по основной
  `family_floor_score`; средние очки отдельных планов местами выше не меняют этот итог.
- `rts-vox-position-transfer-v1` оценивает 116 уже записанных исходов на 30 стартах 20261492,
  а не запускает новый бой в scorer. Фиксированные позиции лучше v6 на +6,67 п.п., обученные
  исключения +5 п.п.; поправленная значимость преимущества исключений над позициями отсутствует.
  Это перенос заранее проигранных альтернатив, не доказательство политики в новом полном матче.
  Независимый повтор тем же worker дал `FORMATION_TRIALS 116 30` и TSV побайтно с исходным
  (SHA-256 `5cb81d9f8a6b5c4294556a28e27b663814cb56cf51fe497665852fa2cb615abf`).
- По совокупности серий превосходство над Rules в каждом семействе не подтверждено. Приёмочные
  сиды из текстового протокола в проверенных сериях не использовались; это наблюдение не заменяет
  движковый Lockbox.

Найдены два дефекта представления/проверки доказательств, не меняющие сами исходы:

1. Все per-query выгрузки этих серий имели `consistency=unchecked`: внешние финализаторы не
   передавали `measured_check`. Сравнение теперь явно предупреждает также об `unchecked` и
   `no_measured_value`; руководство требует проверять `matches_measured`, когда метрики совпадают.
2. У всех 13 node-уведомлений отсутствовала agent-интерпретация. Это невыполнение контракта
   внешним Codex, а не ошибка измерения LoopLab; итоговый отчёт её не заменяет.

Повторная индексация дерева с учётом четырёх маркеров doc 86 дала 54 `OPEN` и 28 `DECLINED`,
устаревших предикатов нет. Для этой
связки актуальны уже существующие `lockbox-one-shot-disclosure-guard-missing`,
`multi-metric-composite-gate-contract-missing`, `external-harness-version-and-spend-unrecorded`,
`invalidation-ledger-and-backprop-missing`, `antigravity-mcp-wiring-and-live-handshake-unverified`
и Windows read-fence пункты: runtime честно предупреждает, что native child в `trusted_local`
может обойти read fence. Новых канонических маркеров по этим наблюдениям не добавлено.

Отдельный найденный тестовый дефект исправлен: на Windows семь проверок индекса падали на
ACL-недоступных scratch-каталогах других агентов. Общий walker пропускает такой вложенный каталог,
но по-прежнему падает на недоступном корне, чтобы не дать пустой ложный PASS.
