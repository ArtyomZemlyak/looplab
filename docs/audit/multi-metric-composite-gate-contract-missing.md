# Audit protocol: Declarative multi-metric / multi-cohort composite gate and paired stats

- **Slug:** `multi-metric-composite-gate-contract-missing`
- **Priority:** `P0`
- **Origin:** 10-agent audit `LL-01..LL-10` (2026-11-29), mapped to `LL06-04, LL09-05, LL09-11, LL10-F10` (see [doc 85](../85-external-agent-audit-skills-synergy-and-open-reconciliation-2026-11-29.md)).
- **Status:** implemented and verified on CPU; no live GPU deployment is claimed here.

## Problem

Ранжирование и принятие решений ориентированы на одну скалярную метрику, тогда как реальный RecSys/Search/LLM-ресерч требует одновременного прохождения N метрик на нескольких когортах и срезах с guardrails, парным/кластерным бутстрэпом и факториальными контрастами.

## Required acceptance evidence

1. Ввести декларативный Composite Gate Contract (множественные метрики, когорты, жёсткие пороги, парные и кластерные доверительные интервалы с поправкой на множественное тестирование и факториальные 2x2 контрасты), отделяющий gate-вердикт от единого скаляра.
2. Декларативный профиль гейта (например, 12 условий по нескольким когортам и срезам) вычисляется воспроизводимо из первичных предсказаний, фиксирует частичный провал (например, guardrail дублей) и блокирует промоушен без ручного разбора.
3. Include both positive path and at least one negative/failure-injection verification proving the guard rejects invalid states without silent fallback.

## Recording closure

Append one dated line per verified acceptance run (`RESULT <date>: commit=<sha> tests=<passed>/<total> scope=<summary>`).

RESULT 2026-12-01: commit=<pending> tests=31/31 scope=12-condition BLOCKING/INFO verdicts, paired CIs and complete Holm families, GT/cohort/weight refusal, 2x2 interaction, signed project validator and identical CLI/MCP/HTTP verdict digests; scalar champion remains separate.
