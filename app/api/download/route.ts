import path from "node:path"

import { importMangabuffCookies, NO_BROWSER_SESSION } from "@/lib/browser-session"
import { runDownload, type DownloadEvent } from "@/lib/download"
import { DownloadError } from "@/lib/errors"
import { readSessionCookie, sessionFilePath } from "@/lib/session"

let busy = false

export async function POST(request: Request) {
  if (busy) {
    return Response.json(
      { error: "Сейчас скачивается другая глава. Дождитесь окончания." },
      { status: 409 },
    )
  }

  let payload: unknown
  try {
    payload = await request.json()
  } catch {
    return Response.json({ error: "Некорректный запрос." }, { status: 400 })
  }

  const url = payload && typeof payload === "object" && "url" in payload ? String(payload.url ?? "") : ""
  busy = true

  const encoder = new TextEncoder()
  const stream = new ReadableStream({
    async start(controller) {
      const send = (event: DownloadEvent) => {
        controller.enqueue(encoder.encode(`${JSON.stringify(event)}\n`))
      }

      try {
        send({ type: "status", message: "Беру сессию из браузера…" })
        const localAppData = process.env.LOCALAPPDATA
        if (localAppData) {
          try {
            const picked = await importMangabuffCookies({
              localAppData,
              sessionFile: sessionFilePath(),
            })
            send({ type: "status", message: `Сессия взята из браузера ${picked.browser}.` })
          } catch (error) {
            if (!(error instanceof DownloadError) || error.message !== NO_BROWSER_SESSION) {
              const message =
                error instanceof DownloadError ? error.message : "Не удалось прочитать cookie браузера."
              send({ type: "status", message })
            }
            send({ type: "status", message: "Сессия не нужна: открываю главу без авторизации." })
          }
        }

        let sessionCookie: string | null = null
        try {
          sessionCookie = await readSessionCookie()
        } catch {
          send({ type: "error", message: "Не удалось прочитать session.txt." })
          return
        }

        await runDownload({
          chapterUrl: url,
          sessionCookie,
          outputRoot: path.join(process.cwd(), "downloads"),
          onEvent: send,
        })
      } catch {
        send({ type: "error", message: "Не удалось скачать главу." })
      } finally {
        busy = false
        controller.close()
      }
    },
    cancel() {
      busy = false
    },
  })

  return new Response(stream, {
    headers: {
      "Content-Type": "application/x-ndjson; charset=utf-8",
      "Cache-Control": "no-cache, no-transform",
      "X-Accel-Buffering": "no",
    },
  })
}
