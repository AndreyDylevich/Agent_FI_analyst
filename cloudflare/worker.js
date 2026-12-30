// Посредник между Telegram и GitHub. Меню, кнопки и готовые отчёты берёт из data/bot.json и показывает сразу,
// остальное запускает на GitHub (workflow commands.yml). Новые кнопки добавляются в data/bot.json, этот файл менять не нужно.
// Секреты (Settings → Variables and Secrets): OWNER_ID, WEBHOOK_SECRET, GITHUB_TOKEN, TG_TOKEN.
// Чужие сообщения и запросы не от Telegram молча пропускаются.

const REPO = "AndreyDylevich/Agent_FI_analyst";
const DATA = `https://raw.githubusercontent.com/${REPO}/main/data/bot.json`;
const WORKFLOW = `https://api.github.com/repos/${REPO}/actions/workflows/commands.yml/dispatches`;

export default {
  async fetch(request, env) {
    const done = new Response("ok");
    if (request.method !== "POST" || !env.WEBHOOK_SECRET ||
        request.headers.get("X-Telegram-Bot-Api-Secret-Token") !== env.WEBHOOK_SECRET) return done;
    const { message, callback_query: button } = await request.json();
    const event = button || message;
    const chat = (button ? button.message : message)?.chat;
    if (!event || chat?.type !== "private" || String(event.from.id) !== String(env.OWNER_ID).trim()) return done;

    const telegram = (method, body) => fetch(`https://api.telegram.org/bot${env.TG_TOKEN.trim()}/${method}`, {
      method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body),
    });
    const say = (text, buttons) => telegram("sendMessage", {
      chat_id: chat.id, text, parse_mode: "HTML", link_preview_options: { is_disabled: true },
      ...(buttons && { reply_markup: { inline_keyboard: buttons } }),
    });
    try {
      if (button) {
        await telegram("answerCallbackQuery", { callback_query_id: button.id });   // убирает «часики» на кнопке
        await pressed(button.data || "", say, env);
      } else if (message.text) {
        await written(message.text.trim(), say, env);
      }
    } catch {
      await say("Не получилось: нет связи с GitHub. Попробуйте чуть позже.").catch(() => {});
    }
    return done;   // на ошибку Telegram присылал бы то же сообщение снова и снова
  },
};

async function menu() {
  const answer = await fetch(DATA);
  if (!answer.ok) throw new Error("нет данных");
  return answer.json();   // { buttons, companies }
}

const plain = (text) => text.toLowerCase().replaceAll("ё", "е").replace(/[^a-zа-я0-9]/g, "");

async function written(text, say, env) {
  if (/^\/check(@|$)/.test(text)) return start("проверь", "Проверяю все компании. Отвечу примерно через минуту.", say, env);
  const { buttons, companies: list } = await menu();
  const asked = plain(text.split("@")[0]);
  const company = list.find((c) => [c.command, c.name].some((name) => plain(name) === asked));
  if (company) {
    return say(`Вы выбрали <b>${company.name}</b>` + (company.period ? `\nПоследний отчёт: ${company.period}` : ""),
      buttons.map((b) => [{ text: b.text, callback_data: `${b.action}:${company.ticker}` }]));
  }
  if (text.startsWith("/")) {
    return say("Выберите компанию или нажмите «/» — там весь список.",
      list.slice(0, 90).map((c) => [{ text: c.name, callback_data: `company:${c.ticker}` }]));
  }
  return start(text, "Принял. Отвечу примерно через минуту.", say, env);   // «проверь МТС» разбирает GitHub
}

async function pressed(data, say, env) {
  const [action, ticker] = data.split(":");
  const { buttons, companies } = await menu();
  const company = companies.find((c) => c.ticker === ticker);
  if (!company) return say("Этой компании больше нет в списке.");
  if (action === "company") return written(`/${company.command}`, say, env);
  if (action !== "report") {
    const chosen = buttons.find((b) => b.action === action && b.command);
    const fill = (pattern) => pattern.replaceAll("{ticker}", ticker).replaceAll("{name}", company.name);
    return chosen && start(fill(chosen.command), fill(chosen.reply), say, env);
  }
  if (!company.report.length) return say(`По компании ${company.name} готового отчёта ещё нет.`);
  for (const part of company.report) await say(part);
}

async function start(text, reply, say, env) {
  const answer = await fetch(WORKFLOW, {
    method: "POST",
    headers: {
      "Authorization": `Bearer ${env.GITHUB_TOKEN.trim()}`,
      "Accept": "application/vnd.github+json",
      "User-Agent": "telegram-relay",
    },
    body: JSON.stringify({ ref: "main", inputs: { text: text.slice(0, 100) } }),
  });
  if (answer.status === 401) return say("Не получилось: GitHub не принял ключ. Возможно, у него закончился срок.");
  return say(answer.ok ? reply : `Не получилось запустить: GitHub ответил ${answer.status}.`);
}
