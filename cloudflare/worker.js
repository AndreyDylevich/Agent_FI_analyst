// Посредник между Telegram и GitHub: получает сообщение боту и запускает workflow commands.yml.
// Секреты (Settings → Variables and Secrets): OWNER_ID, WEBHOOK_SECRET, GITHUB_TOKEN.
// Чужие сообщения и запросы не от Telegram молча пропускаются.

const WORKFLOW = "https://api.github.com/repos/AndreyDylevich/Agent_FI_analyst/actions/workflows/commands.yml/dispatches";

export default {
  async fetch(request, env) {
    const done = new Response("ok");
    if (request.method !== "POST" || !env.WEBHOOK_SECRET ||
        request.headers.get("X-Telegram-Bot-Api-Secret-Token") !== env.WEBHOOK_SECRET) return done;

    const { message } = await request.json();
    if (!message || !message.text || message.chat.type !== "private" ||
        String(message.from.id) !== String(env.OWNER_ID).trim()) return done;

    let reply = "Принял. Отвечу примерно через минуту.";
    try {
      const answer = await fetch(WORKFLOW, {
        method: "POST",
        headers: {
          "Authorization": `Bearer ${env.GITHUB_TOKEN.trim()}`,
          "Accept": "application/vnd.github+json",
          "User-Agent": "telegram-relay",
        },
        body: JSON.stringify({ ref: "main", inputs: { text: message.text.slice(0, 100) } }),
      });
      if (answer.status === 401) reply = "Не получилось: GitHub не принял ключ. Возможно, у него закончился срок.";
      else if (!answer.ok) reply = `Не получилось запустить проверку: GitHub ответил ${answer.status}.`;
    } catch {
      reply = "Не получилось связаться с GitHub. Попробуйте чуть позже.";
    }
    // Ответ Telegram на его же запрос: токен бота посреднику не нужен.
    return Response.json({ method: "sendMessage", chat_id: message.chat.id, text: reply });
  },
};
