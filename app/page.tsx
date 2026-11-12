"use client"

import { useCallback, useEffect, useState } from "react"

import { Button } from "@/components/ui/button"
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card"
import { captureTabHtml, extensionConnected, listBrowserTabs, type BrowserTab } from "@/lib/extension-bridge"

type Phase = "idle" | "running" | "done" | "error"

export default function HomePage() {
  const [connected, setConnected] = useState(false)
  const [tabs, setTabs] = useState<BrowserTab[]>([])
  const [selectedId, setSelectedId] = useState<number | null>(null)
  const [phase, setPhase] = useState<Phase>("idle")
  const [status, setStatus] = useState("")
  const [file, setFile] = useState("")
  const [count, setCount] = useState(0)
  const [error, setError] = useState("")

  const refreshTabs = useCallback(async () => {
    if (!extensionConnected()) {
      setConnected(false)
      setTabs([])
      return
    }
    setConnected(true)
    try {
      const nextTabs = await listBrowserTabs()
      setTabs(nextTabs)
      setSelectedId((current) => {
        if (current != null && nextTabs.some((tab) => tab.id === current)) return current
        return nextTabs[0]?.id ?? null
      })
    } catch (caught) {
      setError(caught instanceof Error ? caught.message : "Не удалось получить список вкладок.")
    }
  }, [])

  useEffect(() => {
    const refresh = () => {
      void refreshTabs()
    }
    refresh()
    const onReady = (event: MessageEvent) => {
      const data = event.data as { source?: string; type?: string } | null
      if (event.origin !== window.location.origin) return
      if (data?.source === "mangaparser-extension" && data.type === "ready") refresh()
    }
    window.addEventListener("message", onReady)
    const timer = window.setInterval(() => {
      if (!extensionConnected()) return
      window.clearInterval(timer)
      refresh()
    }, 500)
    return () => {
      window.removeEventListener("message", onReady)
      window.clearInterval(timer)
    }
  }, [refreshTabs])

  async function capture() {
    if (phase === "running" || selectedId == null) return
    const tab = tabs.find((item) => item.id === selectedId)
    if (!tab) return

    setPhase("running")
    setStatus("Беру HTML из вкладки…")
    setFile("")
    setCount(0)
    setError("")

    try {
      const html = await captureTabHtml(tab.id)
      setStatus("Сохраняю слепок…")
      const response = await fetch("/api/snapshot", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ html, url: tab.url }),
      })
      const data = (await response.json()) as { file?: string; count?: number; error?: string }
      if (!response.ok) {
        setPhase("error")
        setError(data.error ?? "Не удалось сохранить слепок.")
        setStatus("")
        return
      }
      setPhase("done")
      setFile(data.file ?? "")
      setCount(data.count ?? 0)
      setStatus("")
    } catch (caught) {
      setPhase("error")
      setError(caught instanceof Error ? caught.message : "Не удалось снять слепок.")
      setStatus("")
    }
  }

  return (
    <main className="flex flex-1 items-center justify-center px-4 py-10">
      <Card className="w-full max-w-lg">
        <CardHeader>
          <CardTitle className="text-xl">Скачать главу</CardTitle>
          <CardDescription>
            Откройте главу в браузере, выберите её вкладку и нажмите «Скачать». Программа сохранит HTML этой вкладки.
          </CardDescription>
        </CardHeader>
        <CardContent>
          {connected ? (
            <div className="flex flex-col gap-4">
              <div className="flex items-center justify-between gap-3">
                <p className="text-sm font-medium">Открытые вкладки</p>
                <Button type="button" variant="outline" size="sm" disabled={phase === "running"} onClick={() => void refreshTabs()}>
                  Обновить
                </Button>
              </div>
              {tabs.length > 0 ? (
                <ul className="flex max-h-72 flex-col gap-2 overflow-auto" aria-label="Открытые вкладки">
                  {tabs.map((tab) => {
                    const selected = tab.id === selectedId
                    return (
                      <li key={tab.id}>
                        <button
                          type="button"
                          aria-pressed={selected}
                          disabled={phase === "running"}
                          className={`w-full rounded-lg border px-3 py-2 text-left ${selected ? "border-foreground bg-muted" : "border-input"}`}
                          onClick={() => setSelectedId(tab.id)}
                        >
                          <span className="block truncate text-sm font-medium">{tab.title}</span>
                          <span className="block truncate text-xs text-muted-foreground">{tab.url}</span>
                        </button>
                      </li>
                    )
                  })}
                </ul>
              ) : (
                <p className="text-sm text-muted-foreground">
                  Других открытых вкладок нет. Откройте главу и нажмите «Обновить».
                </p>
              )}
              <Button type="button" size="lg" className="h-10 w-full" disabled={phase === "running" || selectedId == null} onClick={() => void capture()}>
                {phase === "running" ? "Скачивание…" : "Скачать"}
              </Button>
            </div>
          ) : (
            <div className="flex flex-col gap-2 text-sm">
              <p className="font-medium">Расширение не подключено</p>
              <p>Один раз установите его в Firefox, в том же окне, где открыта эта страница:</p>
              <ol className="list-decimal pl-5 text-muted-foreground">
                <li>Откройте about:debugging.</li>
                <li>Выберите «Этот Firefox».</li>
                <li>Нажмите «Загрузить временное дополнение» и укажите файл D:\Git\MangaParser\extension-firefox\manifest.json.</li>
                <li>Обновите эту страницу.</li>
              </ol>
              <p className="text-muted-foreground">После закрытия Firefox дополнение нужно загрузить снова тем же способом.</p>
            </div>
          )}

          {phase === "running" ? (
            <p className="mt-5 text-sm text-muted-foreground" aria-live="polite">
              {status}
            </p>
          ) : null}

          {phase === "done" ? (
            <div className="mt-5 rounded-lg bg-muted px-3 py-3 text-sm" aria-live="polite">
              <p className="font-medium">Готово</p>
              <p className="mt-1">
                Слепок: <span className="font-mono">{file}</span>
              </p>
              <p>Ссылок на картинки: {count}</p>
            </div>
          ) : null}

          {phase === "error" ? (
            <p className="mt-5 text-sm text-destructive" role="alert">
              {error}
            </p>
          ) : null}

          <p className="mt-5 text-xs text-muted-foreground">
            HTML берётся из уже открытой вкладки. Программа за главой на сайт не обращается.
          </p>
        </CardContent>
      </Card>
    </main>
  )
}
