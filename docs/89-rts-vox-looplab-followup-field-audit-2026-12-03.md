# 89. Повторный полевой аудит Codex/RTS Vox на новом `LoopLab master`: 131 run, интеграционный долг и `OPEN-89` (2026-12-03)

- **Статус:** датированный полевой аудит + 4 новых проверяемых маркера `OPEN-89-01 .. OPEN-89-04`; код и runtime LoopLab этим документом не меняются.
- **База полевой сессии LoopLab:** `master` @ `6070c95118966133cf4bed2720988bcb746065f0`, совпадающий с `origin/master` на начало разбора.
- **База итоговой актуализации:** `origin/master` @ `f10bc4ef4f0042d62a702c0ff3035463c475c58a`, полученный во время работы. В нём все `OPEN-88-01 .. OPEN-88-20` отмечены закрытыми на CPU (`dca488621`), umbrella-маркер удалён. Локальная Windows-проверка дополнительно выявила `OPEN-89-04`: полный R1 acceptance здесь не зелёный, поэтому заявленное CPU closure не воспроизводится целиком на этой машине.
- **База RTS Vox:** прочитаны результаты `f3066975 .. 90e46986`; активный на момент среза эксперимент не считается завершённым.
- **Граница среза:** `2026-12-02 13:07:56 UTC .. 2026-12-03 02:43:16 UTC` (16:07:56 .. 05:43:16 МСК). Более поздние правки RTS Vox не подмешиваются в выводы.
- **Связанные документы:** исходный аудит [doc 87](87-rts-vox-codex-field-audit-and-universal-looplab-2026-12-02.md), реестр [doc 88](88-minionerec-stack-vs-looplab-mega-analysis-and-open-2026-12-02.md), правило одной кампании [doc 81](81-campaign-in-one-run-2026-10-14.md), [external-harness guide](guide/external-harness.md).

---

## 1. Что именно проверено

Разобрана вся целевая сессия Codex `01a22ff1-1bad-7d23-9569-35a21589e1ab` после просьбы пользователя перейти на новые `rts-vox main` и `LoopLab master`:

- все **47 завершённых goal-turns** и их финальные ответы; активный 48-й turn не выдаётся за результат;
- **2 524** публичных `commandExecution`, включая **99** завершившихся со статусом `failed`; ошибки Rust/Python-драйверов отделены от отказов LoopLab;
- **76** MCP-вызовов: 57 служебных `update_running_summary` и 19 GitHub; **прямых LoopLab MCP-вызовов нет** — фактический канал остаётся `HarnessAPI` из Python;
- первичные `events.jsonl`, `task.snapshot.json` и `result_commentary.jsonl` в `D:/rts-vox-ml/runs` с unpack-обработкой `looplab.event-batch/v1`;
- 123 изменённых в срезе драйвера `D:/rts-vox-ml/run-*.py`, реализации `RunProposal`, `composite.start_run`, `ClientActions.save`, `HostScorerSpec` и stall-watchdog;
- все **25 канонических `OPEN[...]`** на базе полевой сессии и **24** после снятия umbrella `OPEN-88` в новом `origin/master`, найденных в tracked `docs/`, `looplab/` и `benchmarks/`; отдельно проверен реестр `OPEN-88-01 .. OPEN-88-20`. Штатный `tests/test_open_item_index.py` на исходном `master`: **13/13 passed**.

Это не независимое переигрывание всех боёв и не A/B «LoopLab против bash». Научные числа RTS Vox сверены с сохранёнными отчётами агента, а выводы о LoopLab — с первичными событиями и кодом.

---

## 2. Done / remaining на момент среза

| Слой | Подтверждённый факт | Что остаётся |
|---|---|---|
| Выполнение | 131 новый run; 138 узлов `job_role=score`; все 138 поданий связаны с `expected_evaluator_digest`; 130 `node_evaluated`, 8 `node_failed` | Один run с failed-узлом ещё не финализирован; активный эксперимент не оценивается |
| Отчётность | 130 `report_generated`; flat report через `finish_run` работает | Ни одного `result_commentary`; `run_finished.reason="aborted"` у всех 130 нормально финализированных серий неоднозначен для читателя |
| Идентичность | 123/123 драйвера используют `start_run`, `submit_experiment`, `finish_run` и `expected_evaluator_digest`; входные assets замораживаются SHA-256 | Нет `BinaryCAS`, `ProtocolEpochLedger`, полного source-closure launch identity и сквозных evidence edges между run’ами |
| Хранение | **0 скопированных `.exe` внутри новых run’ов**, против 207 копий / 29.23 GB в doc 87 | Это не CAS: host scorer и рабочие бинарники адресуются абсолютными внешними путями; переносимость и безопасная материализация не доказаны |
| Статистика | 7 драйверов вызывают `upload_per_query`; доменные scorer’ы сохраняют по-матчевые строки и собственные парные разборы | 0 `compare_experiment`, 0 `upload_per_query_slices`, 0 `submit_eval_arms`; встроенный paired/ Holm контур не является автором большинства ночных выводов |
| Ожидание | Только 4 команды с `Start-Sleep`, буквально 10 с против 223 вызовов / 1 974 с в doc 87 | 0 `looplab wait` и 0 `wait_for_next`; улучшение достигнуто ритмом goal-turns и проверками файлов, не принятием нового API |
| Публикация знаний | Отрицательные и положительные результаты сохраняются в RTS Vox; `v18` по умолчанию не меняется | Нет evidence-bound комментариев, lessons/ProvenProblem и единой кампании: 44 run’а повторяют `task_id=rts_vox_contact_followup_training_v1` |

---

## 3. Что работает хорошо

1. **Внешний executor не мешает длинной серии экспериментов.** За срез проведены десятки независимых labels/fit/transfer стадий; 130 отчётов финализированы, отрицательные результаты не исчезают. `finish_run` после перевода драйверов на composite стабильно публикует плоские отчёты.
2. **Score-only стал фактическим режимом.** Все 138 узлов имеют `job_role=score`; фиктивный `cmd /c exit 0` из doc 87 больше не нужен. Стадия `freeze-label-scope` пишет настоящий замороженный вход, а не имитирует обучение.
3. **Evaluator identity проверяется на каждой подаче.** Все 138 поданий связаны с `expected_evaluator_digest`; scorer и assets дополнительно фиксируются SHA-256. Это полезный барьер против случайного сравнения несовместимых бинарников.
4. **Прежний конфликт идемпотентности не повторился.** Два отказа `recommendation` в начале среза относятся к старым драйверам, которые обходили новую нормализацию flat report; после перехода на `finish_run` отчёты проходят. Это не новый OPEN.
5. **Дисковая нагрузка снизилась.** В новых run’ах нет копий `.exe`. Но это результат внешних абсолютных ссылок на scorer/worker, а не доказательство подключения `BinaryCAS`.
6. **LoopLab не подменяет научное решение.** Модели не промоутятся автоматически; Codex фиксирует и неудачные переносы, а RTS Vox оставляет `v18` по умолчанию. Для этого внешнего режима такое разделение правильное.

---

## 4. Что работает плохо: ядро, драйвер и модель — раздельно

### 4.1. Подтверждённые дефекты/пробелы LoopLab

- **Шесть успешных запусков изменили явно запрошенный `run_id`.** `RunProposal.start_body()` молча нормализует его до lowercase kebab и 40 символов; `composite.start_run()` не сообщает о подмене. Скрипт падает уже после запуска на `receipt["run_id"] == RUN`. Это `OPEN-89-01`.
- **Одна гонка запуска вывалилась сырым `InterprocessLockContended`.** `ClientActions.save()` использует non-blocking lock, а `start_run()` ловит только `OSError`/`ValueError`; `RuntimeError` уходит пользователю traceback’ом вместо typed, retryable receipt. Это `OPEN-89-02`.
- **Два native host-scorer узла убиты после 1 800 с тишины:** `rts-vox-v18-opening-diagnosis-v1` и `rts-vox-v18-reserve-labels-v1`. Общий `eval_stall_timeout_s` настраивается, но `HostScorerSpec` не принимает per-stage `stall_timeout`; нельзя ослабить watchdog только для длинного scorer’а, не меняя остальные стадии. Это `OPEN-89-03`.
- **Успешная финализация выглядит как abort.** `finish_run()` намеренно использует `run_abort`; затем `run_finished.reason="aborted"`. Все 130 отчётных серий — не сбои, но result notice не отличает их семантически от остановки. Это усиливает существующий `external-report-presentation`, новый маркер не создаётся.
- **Свежий `OPEN-88` lease-путь не работает на Windows.** После rebase на `f10bc4ef4` тест `test_campaign_queue_preserves_launch_inputs_and_fences_prespawn_epoch_race` воспроизводимо падает: `PerDeviceGpuAllocator.acquire` требует Linux для любого keyed attempt и возвращает `gpu_spec_invalid` до ожидаемого `executor_authority_stale`. Это `OPEN-89-04`; чужой GPU-код в документационной задаче не исправлялся.

### 4.2. Долг внешнего драйвера, а не дефект ядра

- **Кампания снова раздроблена.** `labels -> fit -> native smoke -> transfer` обычно становятся новыми run’ами с одним score-узлом. 44 run’а делят один `task_id`; lineage и сверки идут через ручные `PARENT`/пути к JSON. Это повторяет антипаттерн doc 81 и обходит встроенные сравнения и протокол эпох.
- **Новые API существуют, но не приняты.** В 123 драйверах нет `submit_eval_arms`, `upload_per_query_slices`, `compare_experiment`, `looplab wait`, `wait_for_next`, `result_commentary`, `eval_stall_timeout_s`, `seed_exclude`, `hardlink_readonly`, `BinaryCAS`, `ProtocolEpochLedger`. Наличие возможности в `master` не равно её полевому использованию.
- **MCP остаётся непроверенным в реальном клиенте.** Zero-dependency server устранил установочный барьер, но эта сессия по-прежнему использует `HarnessAPI` напрямую. Поэтому `external-harness-version-and-spend-unrecorded` не закрывается.
- **Комментарии к результатам не публикуются.** Подробные русские объяснения остаются в Codex и RTS Vox docs, а `result_commentary.jsonl` отсутствует у всех 131 run’ов. Руководство уже требует evidence-bound summary; нужна миграция драйвера, а не ещё один вид отчёта.
- **Ошибки предположений скриптов не являются багами API:** ожидание только node-notice после добавления run-notice, импорт несуществующего `looplab.harness.external`, `ModuleNotFoundError` собственных scorer-модулей, compile/linker ошибки Rust и сетевой GitHub timeout. Они классифицированы отдельно и в OPEN ядра не записаны.

### 4.3. Что показала модельная серия — и почему это не вердикт LoopLab

- Обученный отбор приказов не раз выигрывал **в среднем**, но преимущество меняло знак между сериями и семействами карт. Например, сильная learned slate набрала 72.71% против 67.92% у фиксированного отбора на 240 боях, а выборочная замена первого приказа не дала итогового прироста на 112 новых боях.
- Второй приказ после первого манёвра имел высокий oracle-потолок, но обученные правила не улучшили реальный счёт: три ранних прогноза 58.75%, лучшее повторное правило 55%. Причина была локализована в отсеивании полезных команд коротким прогнозом.
- GPU ускорял одни маленькие подгонки (11.4 ms против 45.9 ms CPU) и проигрывал на других (2.73 ms против 1.04 ms CPU). Заявлять универсальное GPU-ускорение нельзя.
- Эти результаты показывают ценность парных когорт, сохранения отрицательных исходов и разделения exploratory/final. Они **не доказывают**, что LoopLab улучшил модель по сравнению с bash: контрольного A/B не было.

---

## 5. Сверка с `OPEN-88-01 .. OPEN-88-20`

На базе полевой сессии `6070c9511` эти пакеты ещё были открыты. Новый `origin/master @ f10bc4ef4` отмечает **все 20/20 закрытыми на CPU**; эта RTS-сессия не является их доказательством. Umbrella-маркер остаётся удалённым, но найденная здесь Windows-регрессия keyed lease заведена отдельно как `OPEN-89-04` и не скрыта под общим статусом. В таблице сохранено, что именно ночной опыт подтверждает как оставшуюся полевую миграцию или внешний эксплуатационный пилот. Классы `Live-4GPU`, `Slurm/K8s`, `S3`, `Confluence` и живых CLI отделены от CPU closure в [обновлённом протоколе](audit/minionerec-wave-sidecar-and-open88-acceptance.md).

| ID | Статус на актуальном `origin/master` | Полевая сверка |
|---|---|---|
| `OPEN-88-01` | CPU-closed; Windows regression `OPEN-89-04` | POSIX DDP lease и гибель CLI не испытывались; keyed attempt на Windows отклоняется до spawn с `attempt adoption requires Linux...` |
| `OPEN-88-02` | CPU-closed; вне этой сессии | Нет вложенных GPU-групп и rendezvous-портов |
| `OPEN-88-03` | CPU-closed; вне этой сессии | Stage-DAG не использовался; цепочки разнесены по run’ам |
| `OPEN-88-04` | CPU-closed; важна миграция | SHA-256 assets и evaluator digest помогают, но полного `launch_sha256` со source closure нет |
| `OPEN-88-05` | CPU-closed; важна миграция | Два silence-stall и ручное восстановление; отдельно нужен per-host-scorer `stall_timeout` (`OPEN-89-03`) |
| `OPEN-88-06` | CPU-closed; вне этой сессии | По-канальные activity/data gates не запускались |
| `OPEN-88-07` | CPU-closed; вне этой сессии | Нет mid-run checkpoint/switch-runtime |
| `OPEN-88-08` | CPU-closed; вне этой сессии | Нет consolidated fullstate и remote durability acceptance |
| `OPEN-88-09` | CPU-closed; важна миграция | Парные разборы делает доменный Python; `compare_experiment`/Composite Gate не вызываются |
| `OPEN-88-10` | CPU-closed; вне этой сессии | Одна сессия без handoff не проверяет authority epoch |
| `OPEN-88-11` | CPU-closed; сильный сигнал миграции | Знаки эффектов меняются между 40/80/112-боевыми и узкими family-срезами; нужны power/MDE/TOST и честный exploratory split |
| `OPEN-88-12` | CPU-closed; важна миграция | 0 `.exe`-копий достигнуто без CAS; `BinaryCAS` и `ProtocolEpochLedger` не вызываются |
| `OPEN-88-13` | CPU-closed; сильный сигнал миграции | 131 run и 6 усечённых имён делают discovery/identity практическим узким местом |
| `OPEN-88-14` | CPU-closed; важна миграция | Связи labels/fit/transfer строятся вручную между run’ами, не постоянными evidence edges |
| `OPEN-88-15` | CPU-closed; важна миграция | 130 отчётов есть, но единого Fact Manifest для доменных метрик и result commentary нет |
| `OPEN-88-16` | CPU-closed; вне этой сессии | Confluence/S3 publication outbox не использовался |
| `OPEN-88-17` | CPU-closed; важна миграция | Отрицательное знание живёт в RTS docs, не в ProvenProblem/Kill-List с проверенными квитанциями |
| `OPEN-88-18` | CPU-closed; сильный сигнал миграции | «Свежие» серии затем используются для ретроспективной диагностики; sealed acceptance агент заявляет отдельно, но этот аудит её не вскрывал |
| `OPEN-88-19` | CPU-closed; вне этой сессии | Нет CPU agent-wave или кластерного backend |
| `OPEN-88-20` | CPU-closed; важна миграция | Большой реальный корпус есть, но контролируемого sidecar A/B с инъекциями отказов не было |

Канонический `minionerec-wave-sidecar-and-open88-acceptance` **отмечен закрытым на CPU в новом `origin/master`** и удалён из живого индекса. Полный UT1-wave этой RTS-сессией не запускался, а согласованный `Live-4GPU` и внешние стенды остаются отдельной эксплуатационной приёмкой. Локально на Windows R1 test `test_campaign_queue_preserves_launch_inputs_and_fences_prespawn_epoch_race` завершился `1 failed`; этот новый дефект учитывается в `OPEN-89-04`, а не замалчивается под удалённым umbrella.

---

## 6. Сверка остальных 24 канонических маркеров `master`

| Маркер(ы) | Итог после сессии |
|---|---|
| `external-report-presentation` | **Оставить и уточнить:** 130 отчётов опубликованы, но нет result commentary, а `finished/aborted` двусмысленно. Живые desktop/mobile снимки этим аудитом не сделаны |
| `external-harness-version-and-spend-unrecorded` | **Оставить:** прямой `HarnessAPI` без CLI telemetry; live adoption и independent billing не измерены |
| `external-russian-readability` | **Оставить:** русские отчёты читались в транскрипте, но Research/Report/Settings на desktop/mobile не проверялись |
| `experiment-runtime-parameters`, `experiment-artifact-previews`, `experiment-resource-snapshot` | **Оставить:** события и файлы RTS есть, но обязательная attempt-bound/UI приёмка (включая реальную 8-GPU попытку) не выполнялась |
| `eval-noise-floor-is-never-measured`, `smoke-full-rank-fidelity-unmeasured` | **Усилить мотивацию, не закрывать:** короткие прогнозы меняли ранжирование, но штатные `eval_noise_seeds`/profile fidelity instrument не запускались |
| `memory-injection-outcome-unmeasured` | **Оставить:** cross-run memory on/off не было |
| `metric-behavior-thresholds-unmeasured` | **Оставить:** автоматические scans есть, аннотированного corpus для sensitivity/specificity нет |
| `crash-predictability-unmeasured` | **Оставить:** пять crash-узлов могут пополнить corpus, но lead-time traceback не измерен |
| `read-fence-self-protection-ends-at-an-unfenced-child`, `landlock-is-opt-in-by-default` | **Оставить:** `trusted_local` Windows host-scoring не проверяет эти security-механизмы |
| `no-cluster-executor` | **Оставить:** всё локально, cross-machine приёмки нет |
| `research-grade-profile-is-not-the-default`, `embedding-novelty-gate-declined-on-one-incident`, `foresight-selective-accuracy-unmeasured` | **Оставить:** внутренние profiles/novelty/foresight не использовались |
| `belief-identity-text-keyed`, `categorical-leak-rung-never-measured`, `discarded-card-rebuild-cost-unmeasured`, `first-propose-runs-with-every-gpu-idle` | **Оставить:** внешний score-only путь не даёт нужных внутренних измерений |
| `developer-hack-rate-unmeasured`, `no-external-benchmark-number-exists`, `no-research-lifecycle-benchmark-number` | **Оставить:** RTS — реальная доменная кампания, но не MLE-bench, planted-bait или контролируемый research-lifecycle benchmark |

После снятия umbrella `OPEN-88` в новом `origin/master` и добавления четырёх пунктов ниже машинный индекс содержит **28 канонических маркеров**: 24 прежних + 4 новых. Число получено пересчётом tracked-файлов, а не перенесено из старого отчёта.

---

## 7. Новые проверяемые пункты `OPEN-89`

### `OPEN-89-01` · `P1` · Явный `run_id` меняется до запуска без отказа

*Реализовано (`900069ee3`, `tests/test_external_start_identity.py`):* `composite.start_run()` проверяет явно переданный `run_id` до preflight и сохранения start-body; при отличии от нормализованного значения (<= 40 символов, lowercase kebab) возвращает typed refusal `requested_run_id_mismatch` без `/api/start`, а при явном opt-in `allow_run_id_normalization=True` возвращает `requested_run_id` с предупреждением и отклоняет коллизии двух разных запросов после усечения.

**Решение:** для явно переданного ID до preflight и до сохранения start-body либо отклонять любое отличие нормализованного значения с typed `requested_run_id_mismatch`, либо требовать явного opt-in на нормализацию с возвратом `requested_run_id` и предупреждения. Автоматически сгенерированные ID могут нормализоваться как прежде. Коллизии двух разных requested ID после усечения должны отклоняться до побочных эффектов.

**Приёмка:** driven tests `tests/test_external_start_identity.py`: длинный/смешанный explicit ID даёт typed refusal и 0 `/api/start`; валидный normalized ID запускается с тем же ID; повтор с тем же key/idempotency сохраняется; generated ID работает; два requested ID с одинаковым 40-символьным prefix не могут адресовать один run.

### `OPEN-89-02` · `P1` · Гонка за lock запуска выходит как traceback

*Реализовано (`900069ee3`, `tests/test_external_start_lock_contention.py`):* `composite.start_run()` перехватывает `InterprocessLockContended` на save boundary и возвращает управляемый `save_request` с `outcome="not_sent"`, стабильным кодом и `retryable=True` в пределах конечного deadline без traceback и без слепого повторного POST.

**Решение:** поймать конкретный тип на save boundary и вернуть `save_request` с `outcome=not_sent`, стабильным кодом и `retryable=True`, либо ограниченно подождать lock с честным deadline. Нельзя маскировать это под успех или повторять POST вслепую.

**Приёмка:** два процесса конкурируют за один request root; один получает управляемый retryable/not_sent результат без `/api/start`, затем exact retry сохраняет тот же body и приводит ровно к одному запуску. Отсутствие кода возврата и неограниченное ожидание недопустимы.

### `OPEN-89-03` · `P1` · Native host scorer не принимает собственный `stall_timeout`

*Реализовано (`f010e51c9`, `tests/test_host_scorer_stall_timeout.py`):* в `HostScorerSpec` (`looplab/adapters/repo_task.py`) добавлен опциональный `stall_timeout`, сохранённый в snapshot/resume и проведённый через `looplab/engine/eval_stages.py::_host_scorer_stage` и `looplab/runtime/command_eval.py::_stall_window_for` (`None` сохраняет прежний расчёт, `0` отключает watchdog только для этого scorer'а, зависший процесс умирает с `STALLED`).

**Решение:** добавить опциональный `stall_timeout` в host-scorer declaration и провести его через существующий `runtime/command_eval.py::_stall_window_for`; `None` сохраняет текущий global/per-stage расчёт. Периодический stdout heartbeat остаётся рекомендуемым способом доказать прогресс; CPU activity не сбрасывает watchdog автоматически.

**Приёмка:** `tests/test_host_scorer_stall_timeout.py`: quiet длинный host scorer с явно увеличенным окном доходит до своего deadline/завершения; соседняя стадия сохраняет прежний cap; явный `0` отключает watchdog только для этого scorer’а; действительно зависший процесс по-прежнему умирает с `STALLED`; snapshot/resume сохраняет объявленное значение.

### `OPEN-89-04` · `P0` · Keyed GPU lease на Windows требует Linux

*Реализовано (`3ebf2a011`, `tests/test_platform_aware_attempt_lease.py`):* в `looplab/engine/resources.py` добавлен seam `platform_aware_attempt_lease`, отделяющий валидацию `attempt_id`/`incarnation` от требования Linux; POSIX adoption живого дерева остаётся Linux-only через `lease_supervisor`, свежий keyed GPU attempt на Windows не падает как `gpu_spec_invalid` и доходит до проверки `executor_authority_stale` без spawn, а несовпадающая инкарнация отклоняется.

**Решение:** отделить валидацию attempt/incarnation от права на FRESH lease. Требовать Linux только для POSIX adoption живого дерева через `lease_supervisor`; на Windows fresh keyed attempt должен использовать свой platform-aware lease/Job Object путь, а восстановление существующего record должно явно сверять evidence и инкарнацию. Нельзя возвращать `gpu_spec_invalid` лишь за `sys.platform != "linux"`. Предлагаемый новый seam называется `platform_aware_attempt_lease`; POSIX supervisor и его тесты сохраняются.

**Приёмка:** исходный `test_campaign_queue_preserves_launch_inputs_and_fences_prespawn_epoch_race` на Windows доходит до authority race, получает `executor_authority_stale`, не создаёт процесс и освобождает lease; простой keyed GPU wrap с fake inventory не отклоняется по платформе; существующий record с несовпадающей инкарнацией отклоняется без повторного spawn; `tests/test_posix_lease_supervisor.py` и `tests/test_realistic_wave_benchmark.py` сохраняют прежний результат. Все POSIX-only skips перечисляются в evidence, не выдаются за passed.

Закрытие каждого пункта — удаление маркера после driven test и краткая запись о реализации, а не добавление слова «closed» к этому документу.

---

## 8. Практический порядок следующих действий

1. **Сначала `OPEN-89-04` (`P0`) и `OPEN-89-01/02`:** первая блокирует GPU wrap на Windows, следующие две устраняют запуск под неожиданным ID и неуправляемый отказ до `/api/start`.
2. **Затем `OPEN-89-03` и миграция драйвера:** длинные scorer’ы получают явную политику stall; отчётный heartbeat не подменяется CPU-time.
3. **Свести одну связную RTS-цепочку в один run:** предрегистрированные arms через `submit_eval_arms`, поправки через `amend_protocol`, retry вместо нового run, загрузка cohorts через `upload_per_query_slices`, вывод через `compare_experiment`, комментарии через `result-notices`, ожидание через `looplab wait`/`wait_for_next`.
4. **Не смешивать exploratory и final:** любую просмотренную серию помечать exploratory; для final promotion — новый запечатанный набор, power/MDE и эквивалентность там, где заявляется «без изменений».
5. **После этого измерять ценность самого LoopLab:** сравнить один и тот же многостадийный RTS pipeline напрямую и через sidecar с отказами `silent scorer`, `lock contention`, `changed evaluator`, `lost response`, `partial report`, `restart`. Иначе у нас есть хорошая работа runner’а, но не измеренная цена/польза control plane.
