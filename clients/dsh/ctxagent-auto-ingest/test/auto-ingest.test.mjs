import test from 'node:test'
import assert from 'node:assert/strict'
import { EventEmitter } from 'node:events'
import os from 'node:os'
import path from 'node:path'
import { readConfig, isCompletedTurn, shouldIngest, createRunner } from '../index.js'

function fakeSpawn() {
  const calls = []
  const children = []
  function spawn(command, args, options) {
    const child = new EventEmitter()
    calls.push({ command, args, options })
    children.push(child)
    return child
  }
  return { calls, children, spawn }
}

test('readConfig defaults to enabled and the bundled launcher', () => {
  const cfg = readConfig({})
  assert.equal(cfg.enabled, true)
  assert.match(cfg.runCmd, /[\\/]ingest[\\/]run\.(?:cmd|sh)$/)
  assert.equal(readConfig({ enabled: 'false' }).enabled, false)
  const abs = path.join(os.tmpdir(), 'run.cmd')
  assert.equal(readConfig({ runCmd: ` ${abs} ` }).runCmd, abs)
})

test('only a completed turn/end is an ingest trigger', () => {
  assert.equal(isCompletedTurn({ type: 'turn/end', data: { reason: { kind: 'completed' } } }), true)
  for (const kind of ['aborted', 'blocked', 'error', 'max-tokens', 'interrupted', 'forked']) {
    assert.equal(isCompletedTurn({ type: 'turn/end', data: { reason: { kind } } }), false, kind)
  }
  // An assistant message inside a step is not the end of the agent's answer:
  // a turn can contain many assistant messages around tool calls.
  assert.equal(isCompletedTurn({ type: 'assistant/message', data: { turn: 1, step: 1 } }), false)
  assert.equal(isCompletedTurn({ type: 'step/end', data: { turn: 1, step: 1 } }), false)
  assert.equal(isCompletedTurn({ type: 'turn/start', data: { turn: 2 } }), false)
})

test('subagent sessions are ignored even if a completed event is emitted', () => {
  const event = { type: 'turn/end', data: { reason: { kind: 'completed' } } }
  assert.equal(shouldIngest({ header: {} }, event), true)
  assert.equal(shouldIngest({ header: { delegationDepth: 0 } }, event), true)
  assert.equal(shouldIngest({ header: { delegationDepth: 1 } }, event), false)
})

test('trigger spawns the launcher once and coalesces overlapping turns into one retry', () => {
  const fs = fakeSpawn()
  const runCmd = 'C:\\test\\run.cmd'
  const runner = createRunner({ runCmd }, fs.spawn)

  runner.trigger()
  assert.equal(fs.calls.length, 1)
  assert.equal(runner.running, true)
  if (process.platform === 'win32') {
    assert.equal(fs.calls[0].command, process.env.ComSpec || 'cmd.exe')
    assert.deepEqual(fs.calls[0].args, ['/d', '/s', '/c', 'call', runCmd])
    assert.equal(fs.calls[0].options.windowsHide, true)
    assert.equal(fs.calls[0].options.stdio, 'ignore')
  } else {
    assert.equal(fs.calls[0].command, runCmd)
    assert.deepEqual(fs.calls[0].args, [])
    assert.equal(fs.calls[0].options.stdio, 'ignore')
  }

  runner.trigger()
  runner.trigger()
  assert.equal(fs.calls.length, 1, 'must not run two indexers at once')

  fs.children[0].emit('exit', 0, null)
  assert.equal(fs.calls.length, 2, 'one pending run after the first exits')
  fs.children[1].emit('exit', 0, null)
  assert.equal(fs.calls.length, 2)
  assert.equal(runner.running, false)
})

test('a new trigger after an exit starts immediately', () => {
  const fs = fakeSpawn()
  const runner = createRunner({ runCmd: 'C:\\test\\run.cmd' }, fs.spawn)
  runner.trigger()
  fs.children[0].emit('exit', 0, null)
  runner.trigger()
  assert.equal(fs.calls.length, 2)
})

test('spawn errors and nonzero exits do not leave the runner stuck', () => {
  const calls = []
  const failing = () => {
    calls.push(1)
    throw new Error('spawn failed')
  }
  const runner = createRunner({ runCmd: 'C:\\test\\run.cmd' }, failing)
  runner.trigger()
  assert.equal(calls.length, 1)
  assert.equal(runner.running, false)

  const fs = fakeSpawn()
  const r2 = createRunner({ runCmd: 'C:\\test\\run.cmd' }, fs.spawn)
  r2.trigger()
  fs.children[0].emit('exit', 2, null)
  assert.equal(r2.running, false)
  r2.trigger()
  assert.equal(fs.calls.length, 2)
})

test('agentId/metadata config flows into the indexer environment', () => {
  const plain = readConfig({})
  assert.equal(plain.agentId, undefined)
  assert.equal(plain.metadata, undefined)
  const cfg = readConfig({
    agentId: ' alpha ',
    metadata: { env: 'prod', n: 5 },
  })
  assert.equal(cfg.agentId, 'alpha')
  assert.equal(cfg.metadata, '{"env":"prod","n":5}')
  assert.equal(readConfig({ metadata: '{"x":"y"}' }).metadata, '{"x":"y"}')
  const fs = fakeSpawn()
  const runner = createRunner(cfg, fs.spawn)
  runner.trigger()
  assert.equal(fs.calls[0].options.env.ANAMNESIS_DSH_AGENT_ID, 'alpha')
  assert.equal(fs.calls[0].options.env.ANAMNESIS_DSH_METADATA,
               '{"env":"prod","n":5}')
  fs.children[0].emit('exit', 0, null)
})

test('a child error event settles the runner and a queued turn still runs', () => {
  const fs = fakeSpawn()
  const runner = createRunner({ runCmd: 'C:\\test\\run.cmd' }, fs.spawn)
  runner.trigger()
  runner.trigger()
  fs.children[0].emit('error', new Error('ENOENT'))
  assert.equal(fs.calls.length, 2)
  fs.children[1].emit('exit', 0, null)
  assert.equal(runner.running, false)
})
