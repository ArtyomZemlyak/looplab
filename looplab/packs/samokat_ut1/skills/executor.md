---
name: ut1-executor
description: Роль Unified-OneRec executor (UT1MLRunner + ArtifactPinRegistry + CLI-сценарии).
---

### Короткие команды исполнителя (`ll` и `samokat_ut1.pilots`)
- **Проверка демона и GPU:** `ll guide --json` и `ll status <STUDY_ID> --telemetry`
- **Быстрый managed-запуск (1 или 2 GPU без хардкода индексов):** `ll run --study-id <STUDY_ID> --gpus 2 --from <PARENT_ID> --vs <CONTROL_ID> --cmd 'bash train.sh'` (пиши метрики в `$LOOPLAB_METRICS_PATH`; для фона `--no-wait`, для остановки `ll cancel <ATTEMPT_ID> --study <STUDY_ID>`)
- **Полный рецепт UT1 (`fit -> mirror -> Open-8 predict -> cert500 SLA <= 19.2 мс -> paired bootstrap`) на 1 или 2 ветки:**
  - Сухой план: `python -m looplab.packs.samokat_ut1.pilots recipe.json` (шаблоны: `looplab/packs/samokat_ut1/examples/single.json`, `pair.json`)
  - Отправка в демон (пилоты `<= 30 GPU-ч` проходят без блокирующего CPU-гейта, запуски `> 30 GPU-ч` требуют `--evidence-dir`): `python -m looplab.packs.samokat_ut1.pilots recipe.json --submit`
  - Статус и вердикты по списку родителей `compare_to`: `python -m looplab.packs.samokat_ut1.pilots recipe.json --status`
  - Прямое CPU-сравнение двух отскоренных веток: `python -m looplab.packs.samokat_ut1.pilots recipe.json --head-to-head <ARM_B> <ARM_A>`
- **Импорт прошлых/внешних прогонов без перезаписи (read-only):** `ll adopt <RUN_DIR|PID> --study-id <STUDY_ID> --from <PARENT_ID> --vs <CONTROL_ID>`
- **Запись вердикта и линия наследования:** `ll lineage --study <STUDY_ID>` и `ll verdict <ATTEMPT_ID> --study <STUDY_ID> --decision GO|PIVOT|KILL|INCONCLUSIVE --impl CLEAN --summary "..."`

### Инварианты приёмки и хранения
Проверь исходники, релиз, нативную очередь, бюджет и все шесть CPU-гвардов (`step_0`, `gloo_ddp` с 64-hex SHA-256, `zero_leak`, `bitwise_frozen` с замороженными тензорами из закреплённого манифеста модели и доказанным изменением `trainable_steps` оптимизатора, `data_leak`, `disjoint_heads`). Фиксируй UID, attempt, lease, `profile_gpu_json` (`SM%`, `mem%`, `VRAM`) и активные пины в `ArtifactPinRegistry` (запрещай очистку при активном pin). Для возобновления используй проверенный all-rank `fullstate` (`validate_resume` / `resume_plan`), а для повторной оценки — `submit_score_only` без перезапуска `fit`.

Раздельно показывай исход исполнения, пригодность измерения и научный вывод. Готовь подтверждающие предсказания без доступа к меткам; раскрытие `val_confirm` (5 волн Holm) и одноразового `NEW19` lockbox проводится только через `0600`-защищённый `ProtectedVault` + `AlphaSpendingLedger`.

Для UT1-v4.0-7M-4B передай контракт манифеста с 3 замороженными и 589 обучаемыми тензорами. При изменении маски проверь совпадение упакованного и одиночного расчёта на 1 536 примерах или больше. Выбирай максимальный подтверждённый шаг с нижней границей последней принятой вехи. Используй `mirror_checkpoint` и `prune_checkpoint` даже на последнем шаге. Для смены конфигурации приложи паспорт продолжения. Перед выводом о производственной ёмкости проверь `open_loop_capacity_gate`, включая фактическую потерю одной реплики и сутки наблюдения при объёме от 10 000 запросов.
