export type BrowserTab = {
  id: number
  title: string
  url: string
}

type BridgeResponse = {
  source: "mangaparser-extension"
  id: string
  ok: boolean
  result?: unknown
  error?: string
}

const PAGE = "mangaparser-page"

export function extensionConnected(): boolean {
  return document.documentElement?.getAttribute("data-mangaparser-extension") === "1"
}

function callBridge<T>(type: string, payload?: unknown): Promise<T> {
  return new Promise((resolve, reject) => {
    const id = crypto.randomUUID()
    const timer = window.setTimeout(() => {
      window.removeEventListener("message", onMessage)
      reject(new Error("Расширение не ответило."))
    }, 15000)

    function onMessage(event: MessageEvent<BridgeResponse>) {
      if (event.origin !== window.location.origin) return
      const data = event.data
      if (!data || data.source !== "mangaparser-extension" || data.id !== id) return
      window.clearTimeout(timer)
      window.removeEventListener("message", onMessage)
      if (data.ok) {
        resolve(data.result as T)
        return
      }
      reject(new Error(data.error || "Расширение не ответило."))
    }

    window.addEventListener("message", onMessage)
    window.postMessage({ source: PAGE, id, type, payload }, window.location.origin)
  })
}

export function listBrowserTabs(): Promise<BrowserTab[]> {
  return callBridge<BrowserTab[]>("list-tabs")
}

export function captureTabHtml(tabId: number): Promise<string> {
  return callBridge<{ html: string }>("capture-tab", { tabId }).then((result) => result.html)
}
