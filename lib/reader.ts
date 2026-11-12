import * as cheerio from "cheerio"

import { DownloadError } from "./errors"

const READER_IMAGE_SELECTOR = ".reader__item img, .reader-item img, .reader__pages img"

const CLOSED_CHAPTER =
  /глава\s+закрыта|закрытая\s+глава|войдите,\s+чтобы|необходима\s+авторизация|доступна\s+только\s+после\s+входа/i

const ALLOWED_CHAPTER_HOSTS = new Set(["mangabuff.ru", "www.mangabuff.ru"])

export function parseChapterUrl(input: string): URL {
  let url: URL
  try {
    url = new URL(input.trim())
  } catch {
    throw new DownloadError(
      "Нужна ссылка на главу mangabuff.ru, например https://mangabuff.ru/manga/vetrolom/20/182",
    )
  }

  if (url.protocol !== "https:") {
    throw new DownloadError("Ссылка на главу должна начинаться с https://")
  }

  if (!ALLOWED_CHAPTER_HOSTS.has(url.hostname)) {
    throw new DownloadError("Нужна ссылка на главу с сайта mangabuff.ru.")
  }

  if (!url.pathname.startsWith("/manga/")) {
    throw new DownloadError(
      "Это не ссылка на главу. Нужен адрес вида https://mangabuff.ru/manga/название/том/глава",
    )
  }

  return url
}

export function chapterFolderName(pageUrl: string): string {
  const url = new URL(pageUrl)
  const parts = url.pathname.split("/").filter(Boolean).map((part) => {
    try {
      return decodeURIComponent(part)
    } catch {
      return part
    }
  })
  const mangaIndex = parts.findIndex((part) => part.toLowerCase() === "manga")
  const rest = (mangaIndex >= 0 ? parts.slice(mangaIndex + 1) : parts).filter(Boolean)
  const safe = rest
    .join("-")
    .replace(/[^a-zA-Z0-9._-]+/g, "-")
    .replace(/^-+|-+$/g, "")
    .slice(0, 120)

  return safe || "chapter"
}

function usefulImageAddress(value: string | undefined): string | null {
  const trimmed = value?.trim()
  if (!trimmed) return null
  if (trimmed.startsWith("data:") || trimmed.startsWith("blob:")) return null
  return trimmed
}

export function extractReaderImageUrls(html: string, pageUrl: string): string[] {
  const $ = cheerio.load(html)
  const urls: string[] = []
  const seen = new Set<string>()

  $(READER_IMAGE_SELECTOR).each((_, element) => {
    const node = $(element)
    const raw = usefulImageAddress(node.attr("data-src")) ?? usefulImageAddress(node.attr("src"))
    if (!raw) return

    let absolute: URL
    try {
      absolute = new URL(raw, pageUrl)
    } catch {
      return
    }

    if (absolute.protocol !== "http:" && absolute.protocol !== "https:") return

    const href = absolute.href
    if (seen.has(href)) return
    seen.add(href)
    urls.push(href)
  })

  return urls
}

export function isClosedChapter(html: string): boolean {
  const $ = cheerio.load(html)
  if ($(READER_IMAGE_SELECTOR).length > 0) return false
  return CLOSED_CHAPTER.test($("body").text().replace(/\s+/g, " "))
}

export function isGeoBlocked(status: number, html: string): boolean {
  return status === 403 && /geoblocked|ddos-guard|restricted access/i.test(html)
}
