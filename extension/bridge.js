const PAGE = "mangaparser-page"
const EXTENSION = "mangaparser-extension"

document.documentElement.dataset.mangaparserExtension = "1"
window.dispatchEvent(new Event("mangaparser-extension-ready"))

window.addEventListener("message", (event) => {
  if (event.source !== window || event.origin !== location.origin) return
  const data = event.data
  if (!data || data.source !== PAGE || typeof data.id !== "string" || typeof data.type !== "string") return

  chrome.runtime.sendMessage({ type: data.type, payload: data.payload }, (response) => {
    const runtimeError = chrome.runtime.lastError
    window.postMessage(
      {
        source: EXTENSION,
        id: data.id,
        ok: !runtimeError && Boolean(response?.ok),
        result: response?.result,
        error: runtimeError?.message || response?.error || "Расширение не ответило.",
      },
      location.origin,
    )
  })
})
