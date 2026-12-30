# Как подключить команды боту

Вы пишете боту → посредник на Cloudflare запускает проверку на GitHub → бот отвечает вам в личные сообщения.
Ноутбук нужен только для настройки. Ключи никому не присылайте и не вставляйте в файлы репозитория.

## 1. Познакомить бота с собой

1. Напишите боту в личные сообщения (не в канал) любое слово.
2. На ноутбуке в папке проекта запустите `.venv/bin/python -m agent.tools.connect_bot`.
   В файле `.env` появятся две строки: `TG_OWNER_ID` (ваш номер в Telegram) и `TG_WEBHOOK_SECRET` (пароль посредника).

## 2. Добавить номер в GitHub

Репозиторий → Settings → Secrets and variables → Actions → New repository secret.
Имя `TG_OWNER_ID`, значение — из `.env`.

## 3. Создать ключ GitHub для посредника

1. На GitHub: фото профиля → Settings → Developer settings → Personal access tokens → Fine-grained tokens → Generate new token.
2. Название любое. Срок (Expiration) — самый длинный из предложенных: когда он закончится, бот об этом напишет, и ключ нужно будет заменить.
3. Repository access → Only select repositories → `Agent_FI_analyst`.
4. Permissions → Repository permissions → **Actions: Read and write**. Больше ничего не включать.
5. Generate token. Ключ показывают один раз: он понадобится в следующем шаге.

## 4. Создать посредника на Cloudflare

1. Зарегистрируйтесь на cloudflare.com (бесплатный тариф) и откройте раздел Workers & Pages.
2. Create application → простой шаблон «Hello World» → назовите `agent-bot` → Deploy.
3. Edit code: удалите всё, вставьте содержимое файла `cloudflare/worker.js` → Deploy.
4. Settings → Variables and Secrets → Add, тип **Secret**, четыре штуки:

| Имя | Значение |
|---|---|
| `OWNER_ID` | `TG_OWNER_ID` из `.env` |
| `WEBHOOK_SECRET` | `TG_WEBHOOK_SECRET` из `.env` |
| `GITHUB_TOKEN` | ключ из шага 3 |
| `TG_TOKEN` | `TG_TOKEN` из `.env` |

5. Нажмите Deploy и скопируйте адрес посредника вида `https://agent-bot.….workers.dev`. Адрес не секретный.

## 5. Включить

`.venv/bin/python -m agent.tools.connect_bot https://agent-bot.….workers.dev`

Нажмите в чате с ботом «/» и выберите компанию. Под сообщением «Вы выбрали …» будут кнопки: «Посмотреть отчёт» (приходит сразу),
«Запустить проверку» (итог примерно через минуту) и «Полный отчёт» (два файла, PDF и Excel, тоже придётся немного подождать).
`/check` проверяет все компании. Слова «проверь», «проверь МТС», «полный МТС» тоже работают.

## Обновить посредника

Файл `cloudflare/worker.js` сам на Cloudflare не попадает. Если он изменился: Cloudflare → Workers & Pages → `agent-bot` → Edit code →
удалить всё → вставить новое содержимое файла → Deploy. Значения из шага 4 вводить заново не нужно.

## Продлить ключ GitHub

Когда срок ключа из шага 3 закончится, бот ответит «GitHub не принял ключ». Автоматические проверки и кнопка «Посмотреть отчёт» продолжат работать.

1. GitHub → фото профиля → Settings → Developer settings → Personal access tokens → Fine-grained tokens → ваш ключ → Regenerate token.
2. Выберите срок подольше, например год, и скопируйте новый ключ: его показывают один раз.
3. Cloudflare → Workers & Pages → `agent-bot` → Settings → Variables and Secrets → `GITHUB_TOKEN` → вставьте новое значение → Deploy.

## Если бот молчит

- Не отвечает совсем: проверьте `OWNER_ID`, `WEBHOOK_SECRET` и `TG_TOKEN` на Cloudflare.
- Написал «Проверяю», а итога нет: откройте на GitHub Actions → «Команда боту», ошибка будет в последнем запуске.
