Проверь полноту 4/4 отзывов панели и общий замороженный снимок. Укажи принятые (`accepted_claims`) и отклонённые (`rejected_claims`) выводы с подтверждёнными доказательствами. После раунда 2 зафиксируй `next_plan` (`question`, `hypothesis`, `control`, `go`, `stop`, `inconclusive`), `registry_deltas` и до двух проверяемых предложений правил (`rule_proposals`, `<= 2`).

Верни строго один JSON-объект по схеме `samokat-review/v2` без лишних ключей:
`{"schema_version":"samokat-review/v2","role":"carbon_arbiter","cycle_id":"...","round":1,"input_digest":"<64-hex>","session":"...","findings":[{"claim":"...","evidence_refs":["..."],"scope":"...","falsifier":"...","uncertainty":"..."}],"verification_gaps":[...],"accepted_claims":[...],"rejected_claims":[...]}` (в раунде 2 добавь `next_plan`, `registry_deltas`, `rule_proposals`).

Используй только переданные `cycle_id`, `round`, `input_digest` и раскрытые `evidence_refs`. Исключи из вывода токены, секреты и настройки авторизации.
