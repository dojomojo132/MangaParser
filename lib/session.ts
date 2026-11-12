import fs from "node:fs/promises"
import path from "node:path"

export const SESSION_FILENAME = "session.txt"

export function sessionFilePath(root = process.cwd()): string {
  return path.join(root, SESSION_FILENAME)
}

export async function readSessionCookie(root = process.cwd()): Promise<string | null> {
  let text: string
  try {
    text = await fs.readFile(sessionFilePath(root), "utf8")
  } catch (error) {
    const code = (error as NodeJS.ErrnoException).code
    if (code === "ENOENT") return null
    throw new Error("Не удалось прочитать session.txt.")
  }

  const cookie = text
    .replace(/^\uFEFF/, "")
    .trim()
    .replace(/^cookie:\s*/i, "")
    .split(/\r?\n/)
    .map((line) => line.trim())
    .filter(Boolean)
    .join("; ")

  return cookie.length > 0 ? cookie : null
}
