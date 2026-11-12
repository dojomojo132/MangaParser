import fs from "node:fs/promises"
import path from "node:path"

import { DownloadError } from "./errors"
import { chapterFolderName, extractReaderImageUrls } from "./reader"

const HTML_LIMIT = 2_000_000

export async function saveHtmlSnapshot(html: string, pageUrl: string): Promise<{ file: string; count: number }> {
  if (html.trim() === "") {
    throw new DownloadError("Вкладка прислала пустой HTML.")
  }
  if (Buffer.byteLength(html) > HTML_LIMIT) {
    throw new DownloadError("HTML вкладки слишком большой, слепок не сохранён.")
  }

  let name = "snapshot"
  try {
    const folder = chapterFolderName(pageUrl)
    if (folder && folder !== "chapter") name = folder
  } catch {
    name = "snapshot"
  }

  const directory = path.join(process.cwd(), "snapshots")
  await fs.mkdir(directory, { recursive: true })
  const filename = `${name}.html`
  await fs.writeFile(path.join(directory, filename), html, "utf8")

  let count = 0
  try {
    const base = new URL(pageUrl).href
    count = extractReaderImageUrls(html, base).length
  } catch {
    count = extractReaderImageUrls(html, "https://mangabuff.ru/").length
  }

  return { file: `snapshots/${filename}`, count }
}
