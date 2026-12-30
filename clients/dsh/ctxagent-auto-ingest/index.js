/**
 * Anamnesis DSH auto-ingest — запись истории DeepSeek Harness в память
 * Anamnesis после завершения ответа агента.
 *
 * Host-плагин слушает durable-событие `session/event`. Только на `turn/end`
 * с reason.kind = 'completed' он запускает локальный инкрементальный
 * индексатор из соседнего каталога ingest/. Таймера и опроса нет: запись
 * не начинается, пока ответ агента не завершён.
 *
 * Индексатор читает session.v4.jsonl.zstd, берёт новые события после своего
 * водяного знака, редактирует секреты и отправляет записи в Anamnesis через
 * POST /ingest. Одновременно может работать только один процесс; если за это
 * время завершился ещё один ход, после выхода выполняется ровно один
 * дополнительный прогон.
 */

import { spawn as nodeSpawn } from 'node:child_process'
import path from 'node:path'
import { fileURLToPath } from 'node:url'

export const name = 'ctxagent-auto-ingest'

const HERE = path.dirname(fileURLToPath(import.meta.url))
const DEFAULT_RUN_CMD = path.join(HERE, 'ingest', process.platform === 'win32' ? 'run.cmd' : 'run.sh')

const DEFAULTS = {
  enabled: true,
  runCmd: DEFAULT_RUN_CMD,
}

function asBool(value, fallback) {
  if (value === undefined || value === null || value === '') return fallback
  return !(value === false || value === 'false' || value === 0 || value === '0')
}

export function readConfig(raw) {
  const c = raw && typeof raw === 'object' ? raw : {}
  let runCmd = String(c.runCmd || DEFAULTS.runCmd).trim()
  if (!path.isAbsolute(runCmd)) runCmd = path.resolve(HERE, runCmd)
  const cfg = {
    enabled: asBool(c.enabled, DEFAULTS.enabled),
    runCmd,
  }
  // Memory scope for ingested facts: agentId -> ANAMNESIS_DSH_AGENT_ID,
  // metadata (object or JSON string) -> ANAMNESIS_DSH_METADATA.
  const agentId = String(c.agentId ?? c.agent_id ?? '').trim()
  if (agentId) cfg.agentId = agentId
  const metadata = c.metadata && typeof c.metadata === 'object'
    ? JSON.stringify(c.metadata)
    : String(c.metadata ?? '').trim()
  if (metadata) cfg.metadata = metadata
  return cfg
}

/** The assistant has finished a normal turn; only these durable events are ingested. */
export function isCompletedTurn(event) {
  return event?.type === 'turn/end' && event.data?.reason?.kind === 'completed'
}

export function shouldIngest(session, event) {
  // Subagent sessions are internal and intentionally skipped by the indexer.
  return Number(session?.header?.delegationDepth || 0) === 0 && isCompletedTurn(event)
}

function launch(cfg, spawnFn) {
  const env = { ...process.env }
  if (cfg.agentId) env.ANAMNESIS_DSH_AGENT_ID = String(cfg.agentId)
  if (cfg.metadata) env.ANAMNESIS_DSH_METADATA = String(cfg.metadata)
  if (process.platform === 'win32') {
    const command = process.env.ComSpec || 'cmd.exe'
    // `call` is required for a quoted .cmd path with spaces: cmd /c does not
    // reliably quote the executable path, while `call` does. Node quotes the
    // separate argument containing spaces.
    return spawnFn(command, ['/d', '/s', '/c', 'call', cfg.runCmd], {
      windowsHide: true,
      stdio: 'ignore',
      env,
    })
  }
  return spawnFn(cfg.runCmd, [], { stdio: 'ignore', env })
}

/**
 * @param {{runCmd: string}} cfg
 * @param {Function} [spawnFn] injected in tests
 */
export function createRunner(cfg, spawnFn = nodeSpawn) {
  let running = false
  let pending = false

  function start() {
    if (running) {
      pending = true
      return
    }
    running = true
    pending = false
    let child
    try {
      child = launch(cfg, spawnFn)
    } catch (error) {
      running = false
      console.warn(`[ctxagent-auto-ingest] spawn failed: ${error?.message || error}`)
      return
    }
    let settled = false
    const finish = (error, code, signal) => {
      if (settled) return
      settled = true
      running = false
      if (error) console.warn(`[ctxagent-auto-ingest] run failed: ${error?.message || error}`)
      else if (code !== 0) console.warn(
        `[ctxagent-auto-ingest] indexer exited code=${code} signal=${signal ?? ''}`)
      if (pending) {
        pending = false
        start()
      }
    }
    child.once('error', error => finish(error))
    child.once('exit', (code, signal) => finish(null, code, signal))
  }

  return {
    trigger() { start() },
    get running() { return running },
  }
}

/**
 * @param {import('@deepseek-ai/cordis').Context} ctx
 * @param {Record<string, unknown>} [rawConfig]
 */
export function apply(ctx, rawConfig = {}) {
  const cfg = readConfig(rawConfig)
  if (!cfg.enabled) return
  const runner = createRunner(cfg)

  ctx.on('session/event', (session, event) => {
    if (!shouldIngest(session, event)) return
    runner.trigger()
  })
}
