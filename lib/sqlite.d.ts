declare module "node:sqlite" {
  export class DatabaseSync {
    constructor(location: string, options?: { readOnly?: boolean })
    exec(sql: string): void
    prepare(sql: string): {
      run: (...args: unknown[]) => unknown
      all: () => unknown[]
    }
    close(): void
  }
}
