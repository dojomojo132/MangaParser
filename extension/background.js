const APP_PORT = "43123"

function isAppPage(url) {
  try {
    const parsed = new URL(url)
    return (parsed.hostname === "localhost" || parsed.hostname === "127.0.0.1") && parsed.port === APP_PORT
  } catch {
    return false
  }
}

function allowedSender(sender) {
  return typeof sender.url === "string" && isAppPage(sender.url)
}

chrome.runtime.onMessage.addListener((message, sender, sendResponse) => {
  if (!allowedSender(sender)) {
    sendResponse({ ok: false, error: "Запрос пришёл не со страницы программы." })
    return
  }

  if (message?.type === "list-tabs") {
    chrome.tabs
      .query({})
      .then((tabs) => {
        const list = tabs
          .filter((tab) => tab.id != null && typeof tab.url === "string" && /^https?:\/\//.test(tab.url))
          .filter((tab) => !isAppPage(tab.url))
          .map((tab) => ({
            id: tab.id,
            title: tab.title || tab.url,
            url: tab.url,
          }))
          .sort((left, right) => {
            const leftRank = left.url.includes("mangabuff.ru") ? 0 : 1
            const rightRank = right.url.includes("mangabuff.ru") ? 0 : 1
            return leftRank - rightRank
          })
        sendResponse({ ok: true, result: list })
      })
      .catch(() => {
        sendResponse({ ok: false, error: "Не удалось получить список вкладок." })
      })
    return true
  }

  if (message?.type === "capture-tab") {
    const tabId = message.payload?.tabId
    if (!Number.isInteger(tabId)) {
      sendResponse({ ok: false, error: "Вкладка не выбрана." })
      return
    }

    chrome.scripting
      .executeScript({
        target: { tabId },
        func: () => (document.documentElement ? document.documentElement.outerHTML : ""),
      })
      .then((results) => {
        const html = results?.[0]?.result
        if (typeof html !== "string" || html.trim() === "") {
          sendResponse({ ok: false, error: "Вкладка прислала пустой HTML." })
          return
        }
        sendResponse({ ok: true, result: { html } })
      })
      .catch(() => {
        sendResponse({ ok: false, error: "Не удалось прочитать эту вкладку." })
      })
    return true
  }

  sendResponse({ ok: false, error: "Неизвестная команда." })
})
