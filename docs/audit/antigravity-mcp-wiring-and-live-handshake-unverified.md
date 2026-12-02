# Audit protocol: Verified external client MCP wiring and live readiness/ACK handshake

- **Slug:** `antigravity-mcp-wiring-and-live-handshake-unverified`
- **Priority:** `P1`
- **Origin:** 10-agent audit `LL-01..LL-10` (2026-11-29), mapped to `LL01-03, LL09-01, LL10-F02` (see [doc 85](../85-external-agent-audit-skills-synergy-and-open-reconciliation-2026-11-29.md)).
- **Status:** implemented and verified on CPU; no live GPU deployment is claimed here.

## Problem

В реальной 12-дневной кампании внешний исполнитель сделал 0 MCP-вызовов и 0 буквальных `agent_event` ACK (компенсируя это 226 вызовами внешнего `schedule` и прямым чтением файлов), а готовность и подключение MCP-сервера со стороны клиента не подтверждались на старте сессии.

## Required acceptance evidence

1. Реализовать единый preflight-handshake внешнего клиента (Antigravity/Codex/Claude): проверка реальной доступности MCP-инструментов, двустороннего `agent_event` ACK и чтения причины отказа без немых таймаутов.
2. Холодный старт внешнего клиента подтверждает живой MCP-вызов, доставку и подтверждение события (`ACK`) и читаемый отказ при ошибке в сквозном тесте с воспроизводимой записью в аудит.
3. Include both positive path and at least one negative/failure-injection verification proving the guard rejects invalid states without silent fallback.

## Recording closure

Append one dated line per verified acceptance run (`RESULT <date>: commit=<sha> tests=<passed>/<total> scope=<summary>`).

RESULT 2026-12-01: commit=806c77acb tests=2/2 scope=live stdio MCP doctor preflight round-trip, generation-bound agent_event ACK verification, and notify-hook process-group cleanup on timeout.
