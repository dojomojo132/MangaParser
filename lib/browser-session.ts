import { spawn } from "node:child_process"
import crypto from "node:crypto"
import fs from "node:fs/promises"
import os from "node:os"
import path from "node:path"

import { DownloadError } from "./errors"

export const NO_BROWSER_SESSION =
  "Войдите один раз в Chrome, Edge или Яндекс, затем нажмите кнопку снова."

export const APP_BOUND_SESSION =
  "Cookie mangabuff.ru зашифрованы защитой Chrome v20, DPAPI их не открывает."

const BROWSERS = [
  { browser: "Chrome", segments: ["Google", "Chrome", "User Data"] },
  { browser: "Edge", segments: ["Microsoft", "Edge", "User Data"] },
  { browser: "Яндекс", segments: ["Yandex", "YandexBrowser", "User Data"] },
  { browser: "Chromium", segments: ["Chromium", "User Data"] },
] as const

const SKIP_PROFILES = new Set(["System Profile", "Guest Profile", "Crashpad"])

const CHROME_EPOCH_US = BigInt("11644473600000000")
const ZERO = BigInt(0)
const THOUSAND = BigInt(1000)

type Unprotect = (blob: Buffer) => Promise<Buffer> | Buffer

type CookieRow = {
  host_key: string
  name: string
  value: string
  encrypted_value: Uint8Array | Buffer | null
  expires_utc: number | bigint | string | null
}

export type CookieDatabase = {
  rows: () => CookieRow[]
  close: () => void
}

export type ImportedSession = {
  browser: string
  profile: string
  count: number
}

type ImportOptions = {
  localAppData: string
  sessionFile: string
  unprotect?: Unprotect
  openDatabase?: (file: string) => Promise<CookieDatabase> | CookieDatabase
  now?: number
}

function isMangabuffHost(hostKey: string): boolean {
  const host = hostKey.trim().replace(/^\./, "").toLowerCase()
  return host === "mangabuff.ru" || host.endsWith(".mangabuff.ru")
}

function isExpired(expiresUtc: number | bigint | string | null, nowMs: number): boolean {
  if (expiresUtc == null || expiresUtc === "") return false
  let raw: bigint
  try {
    raw = BigInt(expiresUtc)
  } catch {
    return false
  }
  if (raw <= ZERO) return false
  const unixMs = Number((raw - CHROME_EPOCH_US) / THOUSAND)
  return unixMs <= nowMs
}

export function decryptChromiumValue(encrypted: Buffer, key: Buffer): string | null {
  if (encrypted.length < 3 + 12 + 16) return null
  const prefix = encrypted.subarray(0, 3).toString("utf8")
  if (prefix === "v20" || (prefix !== "v10" && prefix !== "v11")) return null

  const nonce = encrypted.subarray(3, 15)
  const tag = encrypted.subarray(encrypted.length - 16)
  const ciphertext = encrypted.subarray(15, encrypted.length - 16)
  try {
    const decipher = crypto.createDecipheriv("aes-256-gcm", key, nonce)
    decipher.setAuthTag(tag)
    const plain = Buffer.concat([decipher.update(ciphertext), decipher.final()]).toString("utf8")
    return plain.length > 0 ? plain : null
  } catch {
    return null
  }
}

export async function unwrapOsCryptKey(encryptedKeyBase64: string, unprotect: Unprotect): Promise<Buffer> {
  const raw = Buffer.from(encryptedKeyBase64, "base64")
  if (raw.subarray(0, 5).toString("utf8") !== "DPAPI") {
    throw new DownloadError(
      raw.subarray(0, 4).toString("utf8") === "APPB"
        ? APP_BOUND_SESSION
        : "Не удалось прочитать ключ cookie браузера.",
    )
  }

  const key = Buffer.from(await unprotect(raw.subarray(5)))
  if (key.length === 0) {
    throw new DownloadError("Не удалось расшифровать ключ cookie через DPAPI.")
  }
  return key
}

export function unprotectDpapi(blob: Buffer): Promise<Buffer> {
  if (process.platform !== "win32") {
    return Promise.reject(new DownloadError("Чтение cookie через DPAPI доступно только в Windows."))
  }

  const script = `
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Security
$b64 = [Console]::In.ReadToEnd().Trim()
$enc = [Convert]::FromBase64String($b64)
$dec = [System.Security.Cryptography.ProtectedData]::Unprotect($enc, $null, [System.Security.Cryptography.DataProtectionScope]::CurrentUser)
[Console]::Out.Write([Convert]::ToBase64String($dec))
`

  return new Promise((resolve, reject) => {
    const child = spawn("powershell.exe", ["-NoProfile", "-NonInteractive", "-Command", script], {
      windowsHide: true,
      stdio: ["pipe", "pipe", "pipe"],
    })
    const out: Buffer[] = []
    const timer = setTimeout(() => {
      child.kill()
      reject(new DownloadError("Не удалось расшифровать ключ cookie через DPAPI."))
    }, 15_000)

    child.stdout.on("data", (chunk: Buffer) => out.push(chunk))
    child.on("error", () => {
      clearTimeout(timer)
      reject(new DownloadError("Не удалось вызвать DPAPI."))
    })
    child.on("close", (code) => {
      clearTimeout(timer)
      if (code !== 0) {
        reject(new DownloadError("Не удалось расшифровать ключ cookie через DPAPI."))
        return
      }
      const key = Buffer.from(Buffer.concat(out).toString("utf8").trim(), "base64")
      if (key.length === 0) {
        reject(new DownloadError("Не удалось расшифровать ключ cookie через DPAPI."))
        return
      }
      resolve(key)
    })
    child.stdin.end(blob.toString("base64"))
  })
}

async function openSqlite(file: string): Promise<CookieDatabase> {
  const sqlite = (await import("node:sqlite")) as {
    DatabaseSync: new (
      location: string,
      options?: { readOnly?: boolean },
    ) => {
      prepare: (sql: string) => { all: () => CookieRow[] }
      close: () => void
    }
  }
  const db = new sqlite.DatabaseSync(file, { readOnly: true })
  return {
    rows: () =>
      db
        .prepare(
          "SELECT host_key, name, value, encrypted_value, CAST(expires_utc AS TEXT) AS expires_utc FROM cookies ORDER BY name",
        )
        .all(),
    close: () => db.close(),
  }
}

export async function copySqliteFile(source: string, destDir: string): Promise<string> {
  await fs.mkdir(destDir, { recursive: true })
  const dest = path.join(destDir, path.basename(source))
  await fs.copyFile(source, dest)
  for (const suffix of ["-wal", "-shm"]) {
    try {
      await fs.copyFile(source + suffix, dest + suffix)
    } catch (error) {
      if ((error as NodeJS.ErrnoException).code !== "ENOENT") throw error
    }
  }
  return dest
}

function cookieValue(row: CookieRow, key: Buffer): string | null {
  const encrypted = Buffer.from(row.encrypted_value ?? Buffer.alloc(0))
  if (encrypted.length === 0) {
    const plain = row.value?.trim() ?? ""
    return plain.length > 0 ? plain : null
  }
  return decryptChromiumValue(encrypted, key)
}

function headerValue(name: string, value: string): boolean {
  return !/[;\r\n]/.test(name) && !/[\r\n]/.test(value) && name.length > 0 && value.length > 0
}

async function cookieFile(profileDir: string): Promise<string | null> {
  const candidates = [path.join(profileDir, "Network", "Cookies"), path.join(profileDir, "Cookies")]
  for (const candidate of candidates) {
    try {
      const stat = await fs.stat(candidate)
      if (stat.isFile()) return candidate
    } catch (error) {
      if ((error as NodeJS.ErrnoException).code !== "ENOENT") throw error
    }
  }
  return null
}

async function readProfileCookies(
  dbPath: string,
  key: Buffer,
  now: number,
  openDatabase: (file: string) => Promise<CookieDatabase> | CookieDatabase,
): Promise<{ cookies: Array<{ name: string; value: string }>; sawAppBound: boolean }> {
  const temp = await fs.mkdtemp(path.join(os.tmpdir(), "mb-cookies-"))
  try {
    const copied = await copySqliteFile(dbPath, temp)
    const db = await openDatabase(copied)
    try {
      const cookies: Array<{ name: string; value: string }> = []
      let sawAppBound = false
      for (const row of db.rows()) {
        if (!isMangabuffHost(String(row.host_key ?? ""))) continue
        if (isExpired(row.expires_utc, now)) continue
        const encrypted = Buffer.from(row.encrypted_value ?? Buffer.alloc(0))
        if (encrypted.subarray(0, 3).toString("utf8") === "v20") {
          sawAppBound = true
          continue
        }
        const value = cookieValue(row, key)
        if (!value || !headerValue(String(row.name ?? ""), value)) continue
        cookies.push({ name: String(row.name), value })
      }
      return { cookies, sawAppBound }
    } finally {
      db.close()
    }
  } finally {
    await fs.rm(temp, { recursive: true, force: true })
  }
}

async function browserKey(userData: string, unprotect: Unprotect): Promise<Buffer | "app-bound" | null> {
  let text: string
  try {
    text = await fs.readFile(path.join(userData, "Local State"), "utf8")
  } catch (error) {
    if ((error as NodeJS.ErrnoException).code === "ENOENT") return null
    throw error
  }

  let encryptedKey = ""
  try {
    const parsed = JSON.parse(text) as { os_crypt?: { encrypted_key?: string } }
    encryptedKey = parsed.os_crypt?.encrypted_key ?? ""
  } catch {
    return null
  }
  if (!encryptedKey) return null

  const raw = Buffer.from(encryptedKey, "base64")
  if (raw.subarray(0, 4).toString("utf8") === "APPB") return "app-bound"
  return unwrapOsCryptKey(encryptedKey, unprotect)
}

export async function importMangabuffCookies(options: ImportOptions): Promise<ImportedSession> {
  const unprotect = options.unprotect ?? unprotectDpapi
  const openDatabase = options.openDatabase ?? openSqlite
  const now = options.now ?? Date.now()
  let best: (ImportedSession & { cookies: Array<{ name: string; value: string }> }) | null = null
  let sawAppBound = false
  let sawCopyError = false

  for (const browser of BROWSERS) {
    const userData = path.join(options.localAppData, ...browser.segments)
    let key: Buffer | "app-bound" | null
    try {
      key = await browserKey(userData, unprotect)
    } catch (error) {
      if (error instanceof DownloadError && error.message === APP_BOUND_SESSION) {
        sawAppBound = true
        continue
      }
      throw error
    }
    if (key === "app-bound") {
      sawAppBound = true
      continue
    }
    if (!key) continue

    let entries: string[]
    try {
      entries = await fs.readdir(userData)
    } catch (error) {
      if ((error as NodeJS.ErrnoException).code === "ENOENT") continue
      throw error
    }

    for (const profile of entries) {
      if (SKIP_PROFILES.has(profile)) continue
      const profileDir = path.join(userData, profile)
      let dbPath: string | null
      try {
        const dirStat = await fs.stat(profileDir)
        if (!dirStat.isDirectory()) continue
        dbPath = await cookieFile(profileDir)
      } catch (error) {
        if ((error as NodeJS.ErrnoException).code === "ENOENT") continue
        throw error
      }
      if (!dbPath) continue

      let read: { cookies: Array<{ name: string; value: string }>; sawAppBound: boolean }
      try {
        read = await readProfileCookies(dbPath, key, now, openDatabase)
      } catch (error) {
        if (error instanceof DownloadError) throw error
        sawCopyError = true
        continue
      }
      if (read.sawAppBound) sawAppBound = true
      if (read.cookies.length === 0) continue
      if (best && read.cookies.length <= best.count) continue
      best = { browser: browser.browser, profile, count: read.cookies.length, cookies: read.cookies }
    }
  }

  if (!best) {
    if (sawAppBound) throw new DownloadError(APP_BOUND_SESSION)
    if (sawCopyError) {
      throw new DownloadError("Не удалось скопировать базу cookie браузера. Нажмите кнопку снова.")
    }
    throw new DownloadError(NO_BROWSER_SESSION)
  }

  const header = best.cookies.map((cookie) => `${cookie.name}=${cookie.value}`).join("; ")
  await fs.mkdir(path.dirname(options.sessionFile), { recursive: true })
  await fs.writeFile(options.sessionFile, `${header}\n`, { mode: 0o600 })
  return { browser: best.browser, profile: best.profile, count: best.count }
}
