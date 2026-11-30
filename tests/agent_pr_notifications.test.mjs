import assert from 'node:assert/strict'
import childProcess from 'node:child_process'
import {syncBuiltinESMExports} from 'node:module'
import test from 'node:test'
import extension from '../.pi/extensions/agent-pr-notifications.ts'

function fixture(t) {
  const writes = []
  const restore = t.mock.method(childProcess, 'execFile', (_command, args, _options, callback) => {
    writes.push(args)
    callback(null)
  })
  syncBuiltinESMExports()
  const handlers = new Map()
  extension({on: (name, handler) => handlers.set(name, handler)})
  const ctx = {mode: 'json', hasUI: false, sessionManager: {getSessionFile: () => '/private/session.jsonl'}}
  const emit = (event, context = ctx) => handlers.get(event)({}, context)
  t.after(async () => {
    await emit('session_shutdown')
    restore.mock.restore()
    syncBuiltinESMExports()
  })
  return {writes, handlers, ctx, emit}
}

test('lifecycle records active work then clears ownership only at final settlement', async t => {
  const f = fixture(t)
  assert.equal(f.writes.length, 0)
  await f.emit('session_start')
  await f.emit('agent_start')
  assert.deepEqual(f.writes.map(args => args.at(-1)), ['idle', 'active'])
  assert.equal(f.handlers.has('agent_end'), false)
  await f.emit('agent_settled')
  assert.equal(f.writes.at(-1).at(-1), 'idle')
  assert.ok(f.writes.every(args => args.includes(String(process.pid)) && args.includes('/private/session.jsonl')))
})

test('prompts require explicit task ownership rather than mining old PR links', async t => {
  const f = fixture(t)
  await f.emit('session_start')
  const result = await f.emit('before_agent_start')
  assert.match(result.message.content, /never incidental PR links/)
  assert.match(result.message.content, /Release each PR before waiting for human input/)
  assert.match(result.message.content, /ACTUAL_PR_URL/)
  assert.equal(result.message.display, false)
})

test('session switches release the old owner before initializing the new owner', async t => {
  const f = fixture(t)
  await f.emit('session_start')
  await f.emit('agent_start')
  await f.emit('session_switch', {...f.ctx, sessionManager: {getSessionFile: () => '/private/next.jsonl'}})
  assert.deepEqual(f.writes.slice(-2).map(args => [args[2], args.at(-1)]), [
    ['/private/session.jsonl', 'idle'], ['/private/next.jsonl', 'idle'],
  ])
})
