# Agent_FI_analyst

Агент читает отчётность российских публичных компаний по МСФО, проверяет цифры бухгалтерскими равенствами,
считает показатели и отправляет короткий отчёт в Telegram.

Модель (GigaChat) только находит строки в отчёте. Каждое число сверяется с текстом PDF, все расчёты делает Python.

## Запуск

```
python3.12 -m venv .venv && .venv/bin/pip install -r requirements.txt
cp .env.example .env        # вписать ключи
.venv/bin/python -m agent.tools.check_keys
.venv/bin/python -m agent.tools.analyze PHOR свежий.pdf годовой.pdf          # показать на экране
.venv/bin/python -m agent.tools.analyze PHOR свежий.pdf годовой.pdf --send   # и отправить себе в Telegram
.venv/bin/python -m pytest -q
```

Для сканов нужны Poppler и Tesseract с русским языком. Компании — `config/watchlist.yaml`.
Требования к анализу — `docs/requirements.md`, решения и статус — `CLAUDE.md`.

## Автоматическая проверка

GitHub Actions раз в 3 часа открывает страницы компаний из `config/watchlist.yaml`. Вышел новый отчёт МСФО — агент
разбирает его и присылает его владельцу в личный чат с ботом. Запустить вручную: Actions → «Проверка отчётов» → Run workflow.

```
.venv/bin/python -m agent.monitor --dry     # посмотреть, что нового, ничего не записывая и не отправляя
```

Нужны секреты репозитория: `GIGACHAT_KEY`, `TG_TOKEN`, `TG_OWNER_ID`.

## Команды боту

В личных сообщениях бот отвечает только владельцу: «/» — список компаний, под выбранной кнопки «Посмотреть отчёт» и
«Запустить проверку»; `/check` — проверить все. Как подключить — `docs/bot.md`.
