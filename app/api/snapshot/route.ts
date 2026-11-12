import { DownloadError } from "@/lib/errors"
import { saveHtmlSnapshot } from "@/lib/snapshot"

export async function POST(request: Request) {
  let payload: unknown
  try {
    payload = await request.json()
  } catch {
    return Response.json({ error: "Некорректный запрос." }, { status: 400 })
  }

  const record = payload && typeof payload === "object" ? (payload as Record<string, unknown>) : {}
  const html = record.html
  const pageUrl = record.url
  if (typeof html !== "string" || typeof pageUrl !== "string") {
    return Response.json({ error: "Нужны HTML вкладки и её адрес." }, { status: 400 })
  }

  try {
    const saved = await saveHtmlSnapshot(html, pageUrl)
    return Response.json(saved)
  } catch (error) {
    const message = error instanceof DownloadError ? error.message : "Не удалось сохранить слепок."
    return Response.json({ error: message }, { status: 400 })
  }
}
