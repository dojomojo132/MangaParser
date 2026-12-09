/* Кнопка панели: текущая вкладка уходит в очередь MangaParser на localhost. */

const DEFAULT_BASE = "http://127.0.0.1:43125";

function baseUrl() {
  return browser.storage.local.get({ panelBase: DEFAULT_BASE }).then((v) => {
    const s = String(v.panelBase || DEFAULT_BASE).trim().replace(/\/+$/, "");
    return s || DEFAULT_BASE;
  });
}

function badge(text, color) {
  browser.action.setBadgeText({ text: text });
  browser.action.setBadgeBackgroundColor({ color: color });
  setTimeout(() => browser.action.setBadgeText({ text: "" }), 4000);
}

function note(message) {
  browser.notifications.create({
    type: "basic",
    iconUrl: browser.runtime.getURL("icons/icon-48.png"),
    title: "MangaParser",
    message: message
  });
}

async function sendUrl(raw) {
  const url = String(raw || "").trim();
  if (!url || /^(about:|moz-extension:|chrome:|view-source:)/i.test(url)) {
    badge("!", "#c62828");
    note("Эту страницу нельзя добавить в очередь.");
    return;
  }
  let base;
  try {
    base = await baseUrl();
    const r = await fetch(base + "/api/link-queue", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ op: "add", url: url })
    });
    let j = {};
    try { j = await r.json(); } catch (e) { j = {}; }
    if (!r.ok || j.ok === false || j.error) {
      throw new Error(j.message || j.error || ("ответ " + r.status));
    }
    badge("OK", "#2e7d32");
    note(j.requeued ? "Ссылка снова в очереди." : (j.deduped ? "Уже в очереди." : "Ссылка добавлена в очередь."));
  } catch (e) {
    badge("!", "#c62828");
    note("Панель не отвечает (" + (base || DEFAULT_BASE) + "). Запустите MangaParser. " + (e && e.message ? e.message : ""));
  }
}

function ensureMenu() {
  browser.contextMenus.create({
    id: "mp-queue-link",
    title: "Добавить ссылку в очередь MangaParser",
    contexts: ["link"]
  }).catch(() => {});
}
ensureMenu();
browser.runtime.onInstalled.addListener(ensureMenu);

browser.action.onClicked.addListener((tab) => sendUrl(tab && tab.url));

browser.contextMenus.onClicked.addListener((info) => {
  if (info.menuItemId === "mp-queue-link") sendUrl(info.linkUrl);
});
