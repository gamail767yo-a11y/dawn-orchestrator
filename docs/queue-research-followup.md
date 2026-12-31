# DAWN: очередь, восстановление, изоляция (31 декабря 2026)

Это отдельный кандидат, не интеграция в master. В существующем проекте
найдены docs/research-matrix.md и docs/market-evidence.md, где предыдущая
выборка сведена в матрицу. Полного списка примерно 70 первичных URL в этих
двух документах нет; число не подтверждаю. Ниже повторяющиеся боли и свежие
проверенные обсуждения (качественные отчёты авторов, не рыночная статистика
и не наши измерения; конкурентные закрытые баги не считаются актуальными).

## Повторяющиеся боли: конкретные основания

| Боль | Первичные обсуждения и комментарии |
| --- | --- |
| Десять вопросов останавливают ночь | [r/ClaudeCode, 30.12](https://www.reddit.com/r/ClaudeCode/comments/1yxego3/last_night_i_lost_4_hours_because_claude_code_was/): автор сообщает о потере более 4 часов; отдельные комментаторы предлагают парковать вопрос, снимать только перечисленные препятствия, а не разрешать всё. |
| Агент сам бросает очередь; утром приходится изучать логи | [r/ClaudeCode, декабрь](https://www.reddit.com/r/ClaudeCode/comments/1ydgm1q/getting_overnight_runs_to_reliably_complete/): в ответе автор описывает 42 оставленных элемента без crash; отдельный комментатор желает короткий итог «done / parked / failed», другой — список пропущенных проверок. |
| Потеря команды и неопределённость доставки после restart | [Codex #71660, 30.12](https://github.com/openai/codex/issues/71660): автор сообщает, что после restart отправка не создала turn, черновик свыше 900 слов оказался восстановим только через live DOM. Явно просит ровно один turn или unconfirmed status и запрет silent resend; воспроизведение дважды, не детерминированный repro. [Codex #31128](https://github.com/openai/codex/issues/31128): отдельный более ранний отчёт и комментарий о потере follow-up. |
| Параллельные заявки дублируются, ветки и кэш сталкиваются | [r/ClaudeAI, декабрь](https://www.reddit.com/r/ClaudeAI/comments/1ygfu79/running_3_coding_agent_sessions_solo_kept/): автор сообщает о двух triggers на одну задачу, перезаписи shared cache и переносе контекста веток; комментатор подтверждает пользу worktree. [r/ClaudeCode, 28.12](https://www.reddit.com/r/ClaudeCode/comments/1yv27pn/the_slowness_of_running_several_sessions_in/): комментарий сообщает о ложных падениях тестов при одновременном запуске Mac + контейнер; другой замечает устаревшие в ожидании queue сборки. |
| Завершённая работа и очистка ресурса — разные состояния | [Orca #63773, 11–16.12](https://github.com/stablyai/orca/issues/63773): два независимых участника оставили автоматическое удаление выключенным из-за гонки между проверкой освобождения и повторным назначением рабочей копии; реальная потеря данных не наблюдалась. [Orca #79741, 24.12](https://github.com/stablyai/orca/issues/79741): автор сообщает о 81 застрявшем terminal resource и 67 сохранённых workspace; issue **closed completed**. [Orca #67115, 13.12](https://github.com/stablyai/orca/issues/67115): потеря ссылки на уникальный commit при whitespace-ignore сравнении, AI-assisted reproduction описано автором; issue **closed completed**, окончательная потеря объекта не проверена. Это регрессионный урок, не жалоба на текущую версию. |
| Избыточное ночное творчество увеличивает утреннее ревью | [HN 47327559](https://news.ycombinator.com/item?id=47327559): участники спорят о бесполезной автономной трате времени/денег, поэтому важнее проверенная работа и время ревью, чем число агентов. |

## Предлагаемые функции (без обещаний о будущей экономии)

| Приоритет | Функция | Метрика и acceptance |
| --- | --- | --- |
| P0, кандидат реализован | Карта причин ожидания DAG + ранжированный утренний список вопросов. Не считать каждую косвенную зависимость отдельным человеческим вопросом; указывать и открытые вопросы, и blocked без вопросов, где нужен отдельный review остановки/прогресса. Список ограничен, число скрытых вопросов видно. | 100% записей валидного DAG в итоговом снимке; 42 ожидающие задачи остаются в отчёте; независимая задача ready; diamond root не завышает число ожидающих; 0 вызовов модели/исполнительных действий; malformed snapshot не признаётся ready. |
| P0, дальше | Явная устойчивая квитанция intake/ack: queued → dispatching → acknowledged/uncertain; неизменяемый идемпотентный идентификатор, восстановимая подготовленная заявка с указанием точного run/turn. Секреты и raw prompts не сохранять в audit; хранить только безопасный указатель на запись, разрешённую владельцем. | Fault injection до отправки, после отправки и до записи ack: 0 silent resend, 0 потерянных *подтверждённых* заявок в тесте, 0 повторных dispatch при том же event id; uncertain явно виден. У существующего shift journal часть этой механики есть, но live транспорт и auth не реализованы. |
| P1, дальше | Очередь сборок с точной идентичностью commit/check и ресурсной блокировкой: переоценка актуальности непосредственно перед началом, stale отмечать отдельно. Не выбрасывать older queued task автоматически и не переносить PASS на новый commit. | 0 старых PASS как доказательства нового commit; два competing request на один exact task/revision/check key дают не более одного admission; измерять долю stale задач и сэкономленное время только после реальных воспроизводимых экспериментов; текущие provider и acceptance проверки остаются обязательными. |
| P1, дальше | Безопасный preview хранения/освобождения рабочих копий: почему сохранить, точный dispatch/checkout и HEAD, stopped witness, dirty/untracked/unknown session reasons. Не удалять автоматически; сохранение ветки по умолчанию. | 0 фактических удалений в preview; regenerated same path, reuse после release, unmerged branch, dirty и неизвестная liveness → keep. Для реального cleanup нужен новый отдельный подтверждённый протокол, атомарная reservation и независимые тесты против TOCTOU; сейчас не реализовывать удаление. |

## Что сделано в этой копии

dawn/queue_insight.py: чистая функция inspect_queue(tasks, questions,
review_preview_limit=10, review_capacity=None) на существующих Task и Question.
Она принимает согласованный снимок доверенного scheduler, находит причины
ожидания и уникальные frontier ancestors, сортирует review по количеству
pending задач, также ожидающих blocked root; не выдаёт это за гарантированное
разблокирование. Capacity — только advisory threshold, не auto-stop и не
permission. Ни одна задача не переведена автоматически, native разрешения не
затронуты, нет файловых/сетевых вызовов. Тесты в tests/test_queue_insight.py.

Не интегрировано: сбор согласованного атомарного снимка из активной смены,
вывод в мобильный интерфейс, настоящая отправка уведомлений, resource lease и
автоматическая очистка. Рабочая DAWN папка не менялась. Интегратор может
перенести только модуль, тесты и данную исследовательскую записку, затем
подключить функцию к своему supervisor status snapshot.

### Independent-review corrections

Candidate v2 caps iterator materialization at limit+1 (1000 tasks, 10000
questions), graph edges at 10000, total frontier entries at 10000, and summed
root-merge work at 50000. Oversized sets fail closed, no latency guarantee.
Mixed legacy blocked dependencies explicitly retain both the blocked task and
upstream unresolved roots; task total remains unique. Every returned task and
question ID must match the scheduler's canonical ID vocabulary; raw text
cannot be used as an identifier. Five extra regression tests, 11 total.

Proposed integration (not applied): inside shift._summary, after the existing
q.list_tasks() and q.blocked_questions() and before review[:10] truncation,
construct inspect_queue(tasks, review), check that its ready IDs equal the
existing scheduler snapshot's ready list, and add an asdict(view) field named
queue_insight. This preserves existing JSON keys and avoids reconstructing the
review priorities from incomplete status JSON. Existing controller ownership
lock protects trusted CLI operations; this is not an OS security boundary.
No config/schema change, permission, provider action, or dispatcher change.

### v0.4 integration-only review change

Before integration, independent review found that forged open questions could
carry choice/answer metadata and resolved questions could lack a decision.
The v0.4 integration copy now rejects inconsistent state/choice/ref combinations,
using the exact DecisionStore rules: provider-native only resolves to skip;
recovery only reconciled; other project questions answered or skipped; open
has no choice or answer reference. A new regression covers all cases. The
original isolated candidate is retained as the earlier review snapshot.
