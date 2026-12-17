// One repository-wide verifier. No agents, issue-supplied commands or approval shortcuts.
import { execFile } from "node:child_process"
import { dirname, join } from "node:path"
import { readFileSync } from "node:fs"
import { promisify } from "node:util"

const name = __NAME__
const config = __CONFIG__
const home = dirname(config)
const { workflow, step, store, ask, skip } = T3
const check = Effect.tryPromise(async () => {
  const { repo } = JSON.parse(readFileSync(config, "utf8"))
  const { stdout } = await promisify(execFile)("python3", ["-I", join(home, "workers.py"), "run", "verify"], {
    cwd: home, timeout: 900000,
    env: { PATH: process.env.PATH, HOME: process.env.HOME, LANG: process.env.LANG, GH_TOKEN: process.env.GH_TOKEN },
  })
  return JSON.stringify({ repo, rows: JSON.parse(stdout) })
})

workflow(name, {
  version: 1, payload: T3.Tick, triggers: [T3.every("30 minutes")], concurrency: 1,
  asks: { evidence: "Production verification" },
}, Effect.fn(function* () {
  const run = yield* step.try("check", { returns: Schema.String }, check)
  const { repo, rows } = run.outcome === "failed"
    ? { repo: name, rows: [{ result: "access" }] } : JSON.parse(run.value)
  const notices = yield* step("changes", { returns: Schema.Array(Schema.String) }, Effect.gen(function* () {
    const seen = store.entry(name + "/attention", Schema.Array(Schema.String))
    const previous = Option.getOrElse(yield* seen.get, () => [])
    const current = []
    const alerts = []
    if (run.outcome === "failed") {
      if (!previous.includes("access")) alerts.push("Check verifier settings and GitHub access")
      yield* seen.set([...new Set([...previous, "access"])])
      return alerts
    }
    for (const { number, result, merge } of rows) {
      if (result !== "manual" && result !== "failed") continue
      const key = number + "/" + merge + "/" + result
      current.push(key)
      if (!previous.includes(key)) alerts.push("#" + number + (result === "manual" ? " needs a live check" : " failed verification"))
    }
    yield* seen.set(current)
    return alerts
  }))
  if (notices.length) {
    yield* ask("attention", { kind: "evidence", title: repo + " · " + notices.slice(0, 4).join(", "),
      data: { notices }, choices: ["Acknowledge"], timeout: "25 minutes" })
  }
  const pending = rows.filter(row => row.result === "waiting").map(row => "#" + row.number)
  if (!rows.some(row => row.result === "verified")) {
    return yield* skip(pending.length ? "Waiting for deployment of " + pending.join(", ") : "No new verification evidence")
  }
  return rows
}))
