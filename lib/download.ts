import fs from "node:fs/promises"
import path from "node:path"
import { isIP } from "node:net"

import { DownloadError } from "./errors"
import {
  chapterFolderName,
  extractReaderImageUrls,
  isClosedChapter,
  isGeoBlocked,
  parseChapterUrl,
} from "./reader"

export const BROWSER_USER_AGENT =
  "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"

export const IMAGE_PAUSE_MS = 400

const HTML_LIMIT = 2_000_000
const IMAGE_LIMIT = 25 * 1024 * 1024

const EXTENSION_BY_TYPE: Record<string, string> = {
  "image/jpeg": "jpg",
  "image/jpg": "jpg",
  "image/png": "png",
  "image/webp": "webp",
  "image/gif": "gif",
  "image/avif": "avif",
  "image/bmp": "bmp",
}

const EXTENSIONS = new Set(Object.values(EXTENSION_BY_TYPE).concat(["jpeg"]))

export type DownloadEvent =
  | { type: "status"; message: string }
  | { type: "progress"; done: number; total: number; file: string }
  | { type: "done"; folder: string; count: number }
  | { type: "error"; message: string }

type RunDownloadOptions = {
  chapterUrl: string
  sessionCookie: string | null
  outputRoot: string
  pauseMs?: number
  fetchImpl?: typeof fetch
  onEvent?: (event: DownloadEvent) => void
}

function emit(options: RunDownloadOptions, event: DownloadEvent): DownloadEvent {
  options.onEvent?.(event)
  return event
}

function mangaBuffHost(hostname: string): boolean {
  return hostname === "mangabuff.ru" || hostname.endsWith(".mangabuff.ru")
}

function blockedHost(hostname: string): boolean {
  const host = hostname.toLowerCase().replace(/^\[|\]$/g, "")
  if (host === "localhost" || host.endsWith(".localhost") || host.endsWith(".local")) {
    return true
  }

  const ipVersion = isIP(host)
  if (ipVersion === 4) {
    const [a, b] = host.split(".").map(Number)
    if (a === 0 || a === 10 || a === 127) return true
    if (a === 169 && b === 254) return true
    if (a === 172 && b >= 16 && b <= 31) return true
    if (a === 192 && b === 168) return true
    if (a === 100 && b >= 64 && b <= 127) return true
  }

  if (ipVersion === 6) {
    const normalized = host.split("%")[0]
    if (normalized === "::1" || normalized === "::") return true
    if (normalized.startsWith("fc") || normalized.startsWith("fd") || normalized.startsWith("fe80")) {
      return true
    }
  }

  return false
}

function requestHeaders(chapterUrl: string, target: URL, cookie: string | null, accept: string): Headers {
  const headers = new Headers()
  headers.set("User-Agent", BROWSER_USER_AGENT)
  headers.set("Referer", chapterUrl)
  headers.set("Accept", accept)
  headers.set("Accept-Language", "ru-RU,ru;q=0.9,en;q=0.8")
  if (cookie && mangaBuffHost(target.hostname)) {
    headers.set("Cookie", cookie)
  }
  return headers
}

async function readLimited(response: Response, maxBytes: number): Promise<Buffer> {
  if (!response.body) return Buffer.alloc(0)
  const reader = response.body.getReader()
  const chunks: Uint8Array[] = []
  let total = 0

  while (true) {
    const { done, value } = await reader.read()
    if (done) break
    total += value.byteLength
    if (total > maxBytes) {
      await reader.cancel()
      throw new DownloadError("Ответ слишком большой, загрузка остановлена.")
    }
    chunks.push(value)
  }

  return Buffer.concat(chunks)
}

function extensionFor(imageUrl: string, contentType: string | null): string {
  let fromPath = ""
  try {
    fromPath = path.posix.extname(new URL(imageUrl).pathname).slice(1).toLowerCase()
  } catch {
    fromPath = ""
  }

  if (EXTENSIONS.has(fromPath)) return fromPath === "jpeg" ? "jpg" : fromPath

  const type = contentType?.split(";")[0]?.trim().toLowerCase() ?? ""
  const mapped = EXTENSION_BY_TYPE[type]
  if (mapped) return mapped

  throw new DownloadError("Сервер отдал не картинку.")
}

async function removeDirIfEmpty(dir: string): Promise<void> {
  let entries: string[]
  try {
    entries = await fs.readdir(dir)
  } catch {
    return
  }
  if (entries.length === 0) {
    await fs.rmdir(dir)
  }
}

function folderLabel(outputRoot: string, chapterUrl: string): string {
  return `${path.basename(outputRoot)}/${chapterFolderName(chapterUrl)}`
}

function sleep(ms: number): Promise<void> {
  if (ms <= 0) return Promise.resolve()
  return new Promise((resolve) => setTimeout(resolve, ms))
}

export async function runDownload(options: RunDownloadOptions): Promise<DownloadEvent> {
  const fetchImpl = options.fetchImpl ?? fetch
  const pauseMs = options.pauseMs ?? IMAGE_PAUSE_MS
  let dir: string | null = null
  let written = 0

  try {
    const chapter = parseChapterUrl(options.chapterUrl)
    const chapterUrl = chapter.href
    emit(options, { type: "status", message: "Открываю страницу главы…" })

    let response: Response
    try {
      response = await fetchImpl(chapterUrl, {
        headers: requestHeaders(chapterUrl, chapter, options.sessionCookie, "text/html,application/xhtml+xml"),
        redirect: "follow",
      })
    } catch {
      throw new DownloadError("Не удалось открыть страницу главы. Проверьте сеть и ссылку.")
    }

    let finalUrl: URL
    try {
      finalUrl = new URL(response.url || chapterUrl)
    } catch {
      throw new DownloadError("Сайт вернул неожиданный адрес.")
    }
    if (blockedHost(finalUrl.hostname)) {
      throw new DownloadError("Сайт перенаправил запрос на закрытый адрес. Загрузка остановлена.")
    }

    const htmlBuffer = await readLimited(response, HTML_LIMIT)
    const html = htmlBuffer.toString("utf8")

    if (isGeoBlocked(response.status, html)) {
      throw new DownloadError(
        "Сайт вернул 403: DDoS-Guard не пустил запрос с этого адреса. Папка не создана.",
      )
    }

    if (!response.ok) {
      throw new DownloadError(`Сайт вернул код ${response.status}. Папка не создана.`)
    }

    const images = extractReaderImageUrls(html, response.url || chapterUrl)
    if (images.length === 0) {
      if (!options.sessionCookie && isClosedChapter(html)) {
        throw new DownloadError(
          "Файл session.txt не найден, а глава закрыта. Положите cookie в session.txt рядом с приложением и запустите снова.",
        )
      }
      if (!options.sessionCookie) {
        throw new DownloadError(
          "В ридере нет картинок. Если глава закрыта, создайте session.txt рядом с приложением.",
        )
      }
      throw new DownloadError("В ридере нет картинок. Проверьте ссылку и session.txt.")
    }

    dir = path.resolve(options.outputRoot, chapterFolderName(chapterUrl))
    await fs.mkdir(dir, { recursive: true })

    for (let index = 0; index < images.length; index += 1) {
      if (index > 0) await sleep(pauseMs)

      const imageUrl = images[index]
      let imageTarget: URL
      try {
        imageTarget = new URL(imageUrl)
      } catch {
        throw new DownloadError(`Страница ${String(index + 1).padStart(3, "0")} имеет некорректный адрес.`)
      }
      if (blockedHost(imageTarget.hostname)) {
        throw new DownloadError(`Страница ${String(index + 1).padStart(3, "0")} ведёт на закрытый адрес.`)
      }

      let imageResponse: Response
      try {
        imageResponse = await fetchImpl(imageUrl, {
          headers: requestHeaders(chapterUrl, imageTarget, options.sessionCookie, "image/avif,image/webp,image/*,*/*;q=0.8"),
          redirect: "follow",
        })
      } catch {
        throw new DownloadError(`Не удалось скачать страницу ${String(index + 1).padStart(3, "0")}.`)
      }

      if (!imageResponse.ok) {
        throw new DownloadError(
          `Страница ${String(index + 1).padStart(3, "0")}: сайт вернул код ${imageResponse.status}.`,
        )
      }

      const bytes = await readLimited(imageResponse, IMAGE_LIMIT)
      if (bytes.length === 0) {
        throw new DownloadError(`Страница ${String(index + 1).padStart(3, "0")} пришла пустой.`)
      }

      const contentType = imageResponse.headers.get("content-type")
      let ext: string
      try {
        ext = extensionFor(imageUrl, contentType)
      } catch {
        throw new DownloadError(`Страница ${String(index + 1).padStart(3, "0")} пришла не картинкой.`)
      }

      const filename = `${String(index + 1).padStart(3, "0")}.${ext}`
      await fs.writeFile(path.join(dir, filename), bytes)
      written += 1
      emit(options, {
        type: "progress",
        done: written,
        total: images.length,
        file: filename,
      })
    }

    return emit(options, {
      type: "done",
      folder: folderLabel(options.outputRoot, chapterUrl),
      count: written,
    })
  } catch (error) {
    if (dir && written === 0) {
      await removeDirIfEmpty(dir)
    }
    const message = error instanceof DownloadError ? error.message : "Не удалось скачать главу."
    return emit(options, { type: "error", message })
  }
}
