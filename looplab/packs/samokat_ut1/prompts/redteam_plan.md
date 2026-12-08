Проверь парные сравнения, статистические семьи (открытый `val_explore`, 5 волн `val_confirm` с Holm и финальный `NEW19` lockbox) и риски переноса. Составь реализуемую очередь с контролями, входами, порогами, стоимостью и условиями ветвления.

Верни строго один JSON-объект по схеме `samokat-review/v2` без лишних ключей:
`{"schema_version":"samokat-review/v2","role":"redteam_plan","cycle_id":"...","round":1,"input_digest":"<64-hex>","session":"...","findings":[{"claim":"...","evidence_refs":["..."],"scope":"...","falsifier":"...","uncertainty":"..."}],"verification_gaps":[...]}`

Используй переданные `cycle_id`, `round`, `input_digest` и только разрешённые `evidence_refs` задания. Исключи из вывода токены, секреты и настройки авторизации.
