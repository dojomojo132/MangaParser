const PAGE = "mangaparser-page"
const EXTENSION = "mangaparser-extension"
const api = globalThis.browser ?? globalThis.chrome

function markReady() {
  const root = document.documentElement
  if (!root) return false
  root.setAttribute("data-mangaparser-extension", "1")
  window.postMessage({ source: EXTENSION, type: "ready" }, location.origin)
  return true
}

function watchReady() {
  if (markReady()) return
  const timer = setInterval(() => {
    if (markReady()) clearInterval(timer)
  }, 200)
  document.addEventListener("DOMContentLoaded", () => {
    if (markReady()) clearInterval(timer)
  })
  setTimeout(() => clearInterval(timer), 15000)
}

watchReady()

window.addEventListener("message", (event) => {
  if (event.origin !== location.origin) return
  const data = event.data
  if (!data || data.source !== PAGE || typeof data.id !== "string" || typeof data.type !== "string") return

  api.runtime
    .sendMessage({ type: data.type, payload: data.payload })
    .then((response) => {
      window.postMessage(
        {
          source: EXTENSION,
          id: data.id,
          ok: Boolean(response?.ok),
          result: response?.result,
          error: response?.error || "Расширение не ответило.",
        },
        location.origin,
      )
    })
    .catch((error) => {
      window.postMessage(
        {
          source: EXTENSION,
          id: data.id,
          ok: false,
          error: error instanceof Error ? error.message : "Расширение не ответило.",
        },
        location.origin,
      )
    })
})
