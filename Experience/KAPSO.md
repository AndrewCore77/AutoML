# Использование научного графа в Kapso

Мост предоставляет Kapso инструмент `search_literature` через stdio MCP. Он обращается к `POST /v1/search` на компьютере с графом. Опубликованные результаты приходят с источниками. Измерения собственных экспериментов Kapso по-прежнему загружает из своего банка.

## Подключение на Mac или VPS

Запустите HTTP-сервер по [инструкции Experience](README.md). Поставляемый harness рассчитан на сервер с графом по адресу `127.0.0.1:8765`, запущенный в режиме loopback. В активированном Python-окружении Kapso, из корня репозитория, выполните команды ниже.

```sh
python3 -m pip install -e ./Experience
kapso harness check ./Experience/kapso-harness
python3 -m experience.kapso context "forecast calibration under distribution shift" --limit 3
```

В отдельном окружении MCP-клиента можно установить `python3 -m pip install -e './Experience[mcp]'`. Для команд `context` и `hypothesis` достаточно стандартной библиотеки Python. Kapso уже включает совместимую версию MCP SDK. Команда `python3` в PATH сессии Kapso должна видеть установленный пакет `experience`.

**Граф слушает Tailscale-адрес.** Экспортируйте `EXPERIENCE_URL` с адресом HTTP-сервера и `EXPERIENCE_TOKEN` с токеном, который вы задали при его запуске. Чтобы Kapso передал обе переменные процессу инструмента, добавьте поле ниже **внутрь** объекта `mcpServers.literature` в используемом `mcp.json`. В файле останутся только ссылки на переменные окружения.

```json
"env": {
  "EXPERIENCE_URL": "${EXPERIENCE_URL}",
  "EXPERIENCE_TOKEN": "${EXPERIENCE_TOKEN}"
}
```

```python
from kapso import Budget, Kapso

k = Kapso()
k.load_harness("./Experience/kapso-harness")
k.load_experience("mine")  # Если уже есть банк измеренных экспериментов.
solution = k.build(
    "Снизить MAE прогноза на отложенном временном отрезке. При подборе "
    "методов используй search_literature и запиши источники гипотез.",
    repo="./my-forecast-project", output="./campaign", budget=Budget(minutes=60),
)
```

Для первого запуска с пустым банком опустите `load_experience("mine")`. После завершения эксперимента `k.learn(solution)` обновляет собственный банк Kapso. Показанные пути проекта, кампании и бюджет — параметры примера.

Если уже используется свой harness, перенесите запись `literature` из [mcp.json](kapso-harness/mcp.json) в его `mcpServers`. Добавьте `literature` в списки `modules.ideation.mcp_servers` и `modules.implementation.mcp_servers`. Положения о цитатах можно взять из [guardrails.md](kapso-harness/instructions/guardrails.md). Это сохраняет существующую предметную настройку кампании. Формат взят из [контракта harness этого репозитория](../docs/reference/harness.mdx) и [Python API Kapso](../docs/reference/kapso-api.mdx).

## Локальная LLM без Kapso

Передайте пакету вопрос и, по желанию, короткие заметки о собственных экспериментах. `context` возвращает JSON для любой локальной LLM. `hypothesis` отправляет этот пакет на указанный сервер Ollama и проверяет источники ответа. Подставьте имя уже установленной модели из `ollama list`.

```sh
python3 -m experience.kapso context "forecast calibration under distribution shift" --limit 3
python3 -m experience.kapso hypothesis "forecast calibration under distribution shift" \
  --model YOUR_LOCAL_MODEL --limit 3 --ollama http://127.0.0.1:11434
```

Обе команды принимают `--lessons previous-experiments.txt` (UTF-8, до 8 000 символов). Результаты поиска, включая имеющиеся датасеты, метрики, условия измерения, связи и пути по графу, находятся в `literature`. Присланные заметки находятся в `local_experiment_notes`. Сгенерированная `proposal` содержит прогноз, проверенные дословные выдержки, ограничения и план опровержимого теста. Если публикаций недостаточно, предусмотрен ответ `insufficient_evidence`. Неизвестный идентификатор, придуманная цитата и отсутствие плана вызывают ошибку. Совпадение текста цитаты проверяется программно. Оценка применимости вывода и измерение эффекта остаются задачей эксперимента.

```python
from experience.kapso import propose_hypothesis, research_context

context = research_context(
    "forecast calibration under distribution shift", limit=3,
    lessons="Текущий baseline использует окно 28 дней.",
)
for paper in context["literature"]:
    print(paper["uri"], paper["citations"])
# proposal = propose_hypothesis(context, model="YOUR_LOCAL_MODEL")
```

Для заранее вычисленного вектора передайте в `research_context` аргумент `embedding={"model": model_name, "vector": vector}` из той же эмбеддинговой модели, которой индексировались статьи. Идентификатор вида `S1.2` действует внутри одного ответа. Для журнала экспериментов сохраняйте URI, ссылку, раздел и выдержку. Зависимости локального графа и Ollama отделены от требований к выбранному агенту исполнения в самом Kapso.
