# Audit protocol: Authoritative resolved attempt config and portable DDP artifact contract

- **Slug:** `resolved-config-and-artifact-contract-heuristic`
- **Priority:** `P1`
- **Origin:** Multi-model Wave 1–2 audit (2026-12-01), mapped to `OPEN-86-10` and `looplab/core/effective_config.py:46-48` (see [doc 86](../86-looplab-vs-bash-openresearch-skills-harnesses-and-open-2026-12-01.md)).
- **Status:** implemented and verified on CPU; no live GPU deployment is claimed here.

## Problem

`looplab/core/effective_config.py:46-48` извлекает лишь 12 канонических ключей гиперпараметров из окружения и начального среза логов (где вывод кандидата остаётся самоотчётом), не формируя полного криптографического дайджеста разрешённой конфигурации попытки (`argv`, `cwd`, non-secret `env`, дерево конфигов, срез данных) и не предоставляя доменно-нейтрального контракта приёмки распределённых DDP-архивов (`consolidated` vs `sharded`) и безопасной ротации `fullstate`.

## Required acceptance evidence

1. Ввести полный редактируемый от секретов дайджест разрешённых входов попытки, явно отделяя захваченные движком параметры запуска и разрешённые носители конфигурации от самоотчёта в логе кандидата.
2. Реализовать универсальный доменно-нейтральный адаптер манифеста артефактов (`consolidated rank-0` и `sharded world_size=N`), проверяющий полноту ключей/рангов, совпадение `weights_sha256` между обучением и скорером и сохранение предыдущего валидного `fullstate` до полной верификации нового.
3. Include both positive path and at least one negative/failure-injection verification proving secret env values are never persisted, mismatched checkpoint digests or missing DDP shards/RNG states are rejected before scoring/resume, and failed uploads leave the prior verified fullstate intact.

## Recording closure

Append one dated line per verified acceptance run (`RESULT <date>: commit=<sha> tests=<passed>/<total> scope=<summary>`).

RESULT 2026-12-01: commit=469177caf tests=8/8 scope=resolved wrap launch identity, generic DDP manifests and atomic fullstate generations.
