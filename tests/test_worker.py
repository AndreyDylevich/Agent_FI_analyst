"""Посредник cloudflare/worker.js с подменённой сетью. Нужен node (есть на GitHub) или jsc (есть в macOS)."""

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from agent.config import ROOT
from agent.tools.bot_menu import BUTTONS

JSC = "/System/Library/Frameworks/JavaScriptCore.framework/Versions/Current/Helpers/jsc"
ENGINE = shutil.which("node") or (JSC if Path(JSC).exists() else None)
pytestmark = pytest.mark.skipif(ENGINE is None, reason="нет node и jsc")

HARNESS = """
globalThis.Response = class { constructor(b, o = {}) { this.body = b; this.status = o.status || 200; this.ok = this.status < 300; }
  async json() { return JSON.parse(this.body); } };
const calls = [];
globalThis.fetch = async (url, o = {}) => {
  if (url.includes("raw.github")) { if (CASE.offline) throw new Error("net"); return new Response(JSON.stringify(DATA)); }
  calls.push([url.split("/").pop(), JSON.parse(o.body)]);
  return new Response("", { status: url.includes("api.github") ? CASE.status : 200 });
};
(0, eval)(SOURCE.replace("export default", "globalThis.WORKER ="));
WORKER.fetch({ method: "POST", headers: { get: () => CASE.secret }, json: async () => CASE.update },
  { OWNER_ID: "42\\n", WEBHOOK_SECRET: "s", GITHUB_TOKEN: "g", TG_TOKEN: "t" })
  .then((a) => (globalThis.print || console.log)(JSON.stringify({ body: a.body, calls })));
"""
DATA = {"buttons": BUTTONS, "companies": [
    {"ticker": "MTSS", "command": "mtss", "name": "МТС", "period": "9 месяцев 2026", "report": ["<b>1</b>", "2"]},
    {"ticker": "NEW", "command": "new", "name": "Новая", "period": None, "report": []}]}


def run(tmp_path, update, *, secret="s", status=204, offline=False):
    case = {"update": update, "secret": secret, "status": status, "offline": offline}
    source = (ROOT / "cloudflare" / "worker.js").read_text(encoding="utf-8")
    script = tmp_path / "case.js"
    script.write_text(f"const SOURCE = {json.dumps(source)}, DATA = {json.dumps(DATA)}, CASE = {json.dumps(case)};\n{HARNESS}",
                      encoding="utf-8")
    result = json.loads(subprocess.run([ENGINE, str(script)], capture_output=True, text=True, timeout=30, check=True).stdout)
    assert result["body"] == "ok"   # иначе Telegram повторял бы сообщение
    return result["calls"]


def text(value, user=42, chat="private"):
    return {"message": {"text": value, "chat": {"id": user, "type": chat}, "from": {"id": user}}}


def press(data, user=42):
    return {"callback_query": {"id": "q", "data": data, "from": {"id": user}, "message": {"chat": {"id": user, "type": "private"}}}}


@pytest.mark.parametrize("written", ["/mtss", "/mtss@some_bot", "мтс", "МТС"])
def test_company_shows_buttons(tmp_path, written):
    [(method, body)] = run(tmp_path, text(written))
    assert method == "sendMessage" and body["text"] == "Вы выбрали <b>МТС</b>\nПоследний отчёт: 9 месяцев 2026"
    assert [row[0]["callback_data"] for row in body["reply_markup"]["inline_keyboard"]] == ["report:MTSS", "full:MTSS", "check:MTSS"]


def test_buttons(tmp_path):
    calls = run(tmp_path, press("report:MTSS"))
    assert calls[0][0] == "answerCallbackQuery" and [c[1]["text"] for c in calls[1:]] == ["<b>1</b>", "2"]
    assert "ещё нет" in run(tmp_path, press("report:NEW"))[-1][1]["text"]
    calls = run(tmp_path, press("check:MTSS"))
    assert calls[1] == ["dispatches", {"ref": "main", "inputs": {"text": "проверь MTSS"}}]
    assert "Проверяю: МТС" in calls[2][1]["text"]
    calls = run(tmp_path, press("full:MTSS"))
    assert calls[1][1]["inputs"]["text"] == "полный MTSS" and "Собираю полный отчёт: МТС" in calls[2][1]["text"]
    assert len(run(tmp_path, press("unknown:MTSS"))) == 1   # кнопки больше нет: только убираем «часики»
    assert "Вы выбрали <b>Новая</b>" == run(tmp_path, press("company:NEW"))[-1][1]["text"]
    assert "больше нет" in run(tmp_path, press("report:OLD"))[-1][1]["text"]


def test_other_texts(tmp_path):
    assert run(tmp_path, text("/check"))[0][1]["inputs"]["text"] == "проверь"
    assert run(tmp_path, text("проверь МТС"))[0][1]["inputs"]["text"] == "проверь МТС"
    assert len(run(tmp_path, text("/start"))[0][1]["reply_markup"]["inline_keyboard"]) == 2


def test_strangers_are_ignored(tmp_path):
    for update, secret in ((text("/mtss", user=7), "s"), (press("check:MTSS", user=7), "s"), (text("/mtss"), "x"),
                           (text("/mtss", chat="group"), "s"), ({"edited_message": {}}, "s")):
        assert run(tmp_path, update, secret=secret) == []


def test_failures_are_explained(tmp_path):
    assert "закончился срок" in run(tmp_path, press("check:MTSS"), status=401)[-1][1]["text"]
    assert "ответил 404" in run(tmp_path, press("check:MTSS"), status=404)[-1][1]["text"]
    assert "нет связи" in run(tmp_path, text("/mtss"), offline=True)[-1][1]["text"]
