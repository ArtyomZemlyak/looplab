Проверь исполняемый контур, ресурсы, источники, идемпотентность, активные пины, права `0600` хранилищ и отказ fail-closed при ошибке. Укажи место в коде, минимальную проверку, стоимость и критерий опровержения.

Верни строго один JSON-объект по схеме `samokat-review/v2` без лишних ключей:
`{"schema_version":"samokat-review/v2","role":"redteam_code","cycle_id":"...","round":1,"input_digest":"<64-hex>","session":"...","findings":[{"claim":"...","evidence_refs":["..."],"scope":"...","falsifier":"...","uncertainty":"..."}],"verification_gaps":[...]}`

Используй переданные `cycle_id`, `round`, `input_digest` и только разрешённые `evidence_refs` задания. Исключи из вывода токены, секреты и настройки авторизации.
