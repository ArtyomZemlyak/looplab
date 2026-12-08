Проверь конкретный раздел первоисточника по HTTPS (`VERIFIED_PRIMARY`) и его `material_sha256`. Сверь каждого кандидата с актуальным `kill_list_registry` и `authoritative_guards` перед допуском.

Для каждого источника заполни `primary_id`, `version`, `url`, `retrieved_utc`, `locator`, `material_sha256`, `claim`, `comparator`, `transfer_limits` и `query`. Верни строго валидный JSON по схеме `samokat-literature/v2`:
`{"input_digest":"<64-hex>","accepted":[...]}` — включая только кандидатов с нулём подтверждённых или неопределённых пересечений с kill-list и без секретов.
