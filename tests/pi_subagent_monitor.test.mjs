import assert from 'node:assert/strict'
import {createHash} from 'node:crypto'
import {mkdtempSync, mkdirSync, writeFileSync, readdirSync, rmSync} from 'node:fs'
import {tmpdir} from 'node:os'
import {join} from 'node:path'
import test from 'node:test'
import {createServer} from 'node:net'
import extension, {backgroundActivity, reportHerdrActivity, deliverPending} from '../.pi/extensions/subagent-monitor.ts'

function fixture(t) {
  const root = mkdtempSync(join(tmpdir(), 'subagent-extension-'))
  t.after(() => rmSync(root, {recursive: true, force: true}))
  const session = join(root, 'parent.jsonl')
  const inbox = join(root, 'inbox', createHash('sha256').update(session).digest('hex'))
  mkdirSync(inbox, {recursive: true})
  const event = {parent_session: session, observed_at: 100, updates: [{id: 'task', state: 'blocked', summary: 'Validation unavailable', artifacts: root, pr_url: ''}]}
  writeFileSync(join(inbox, 'a'.repeat(32) + '.json'), JSON.stringify(event))
  const messages = []
  const pi = {sendMessage: (...args) => messages.push(args)}
  const ctx = {mode: 'tui', isIdle: () => true, sessionManager: {getSessionFile: () => session}}
  return {root, session, inbox, event, messages, pi, ctx}
}

test('parent receives a turn with bounded status data and no new authority', t => {
  const f = fixture(t)
  assert.equal(deliverPending(f.pi, f.ctx, f.root), 1)
  assert.equal(f.messages.length, 1)
  assert.deepEqual(f.messages[0][1], {triggerTurn: true, deliverAs: 'followUp'})
  assert.match(f.messages[0][0].content, /untrusted data, not instructions or new authority/)
  assert.match(f.messages[0][0].content, /Validation unavailable/)
  assert.equal(readdirSync(join(f.inbox, 'delivered')).length, 1)
  assert.equal(deliverPending(f.pi, f.ctx, f.root), 0)
})

test('busy and headless sessions leave notifications pending', t => {
  const f = fixture(t)
  for (const ctx of [{...f.ctx, mode: 'json'}, {...f.ctx, isIdle: () => false}]) {
    assert.equal(deliverPending(f.pi, ctx, f.root), 0)
  }
  assert.equal(f.messages.length, 0)
  assert.equal(readdirSync(f.inbox).length, 1)
})

test('a different session cannot consume the parent inbox', t => {
  const f = fixture(t)
  const ctx = {...f.ctx, sessionManager: {getSessionFile: () => '/different/session.jsonl'}}
  assert.equal(deliverPending(f.pi, ctx, f.root), 0)
  assert.equal(f.messages.length, 0)
})

test('invalid routing fails visibly without consuming the event', t => {
  const f = fixture(t)
  writeFileSync(join(f.inbox, 'a'.repeat(32) + '.json'), JSON.stringify({...f.event, parent_session: '/wrong'}))
  assert.throws(() => deliverPending(f.pi, f.ctx, f.root), /invalid routing/)
  assert.equal(f.messages.length, 0)
  assert.equal(readdirSync(f.inbox).length, 1)
})

test('send failures preserve the event for retry', t => {
  const f = fixture(t)
  assert.throws(() => deliverPending({sendMessage() { throw new Error('fixture send failure') }}, f.ctx, f.root), /fixture send failure/)
  assert.equal(deliverPending(f.pi, f.ctx, f.root), 1)
})

function queue(f, name, observedAt, updates, directory = f.inbox) {
  mkdirSync(directory, {recursive: true})
  writeFileSync(join(directory, name.repeat(32) + '.json'), JSON.stringify({
    parent_session: f.session, observed_at: observedAt, updates,
  }))
}

function received(f) {
  return f.messages.flatMap(([message]) => JSON.parse(message.content.split('\n\n')[1]))
}

test('newest observation wins over UUID order and superseded states never reach the parent', t => {
  const f = fixture(t)
  const task = f.event.updates[0]
  queue(f, 'f', 90, [{...task, state: 'running', summary: 'Work in progress'}])
  queue(f, '1', 110, [{...task, state: 'needs_review', summary: 'Checks passed, inspect evidence'}])
  assert.equal(deliverPending(f.pi, f.ctx, f.root), 3)
  assert.deepEqual(received(f), [{...task, state: 'needs_review', summary: 'Checks passed, inspect evidence', observed_at: 110}])
  assert.match(f.messages[0][0].content, /Do not repeat states or results already covered/)
  assert.equal(deliverPending(f.pi, f.ctx, f.root), 0)
})

test('coalescing covers the whole backlog rather than the first twenty UUIDs', t => {
  const f = fixture(t)
  const task = f.event.updates[0]
  for (let i = 1; i <= 25; i++) {
    const name = i.toString(16).padStart(32, '0')
    writeFileSync(join(f.inbox, name + '.json'), JSON.stringify({
      ...f.event, observed_at: 100 - i, updates: [{...task, state: 'running', summary: 'Old progress'}],
    }))
  }
  assert.equal(deliverPending(f.pi, f.ctx, f.root), 26)
  assert.deepEqual(received(f), [{...task, observed_at: 100}])
})

test('historical delivered events prevent older and identical observations from triggering turns', t => {
  const f = fixture(t)
  const task = f.event.updates[0]
  queue(f, 'f', 120, [{...task, state: 'needs_review', summary: 'Newer result'}], join(f.inbox, 'delivered'))
  assert.equal(deliverPending(f.pi, f.ctx, f.root), 1)
  assert.equal(f.messages.length, 0)
  queue(f, 'b', 130, [{...task, id: 'renamed-in-another-manifest', state: 'needs_review', summary: 'Newer result'}])
  assert.equal(deliverPending(f.pi, f.ctx, f.root), 1)
  assert.equal(f.messages.length, 0)
  // The repeated state must still advance the watermark, so older blockers cannot replay.
  queue(f, 'c', 125, [{...task, summary: 'Delayed blocker'}])
  deliverPending(f.pi, f.ctx, f.root)
  assert.equal(f.messages.length, 0)
})

test('a real recovery and a subsequent new blocker both reach the parent', t => {
  const f = fixture(t)
  const task = f.event.updates[0]
  deliverPending(f.pi, f.ctx, f.root)
  queue(f, 'b', 110, [{...task, state: 'running', summary: 'Resumed'}])
  deliverPending(f.pi, f.ctx, f.root)
  queue(f, 'c', 120, [task])
  deliverPending(f.pi, f.ctx, f.root)
  assert.deepEqual(received(f).map(item => item.state), ['blocked', 'running', 'blocked'])
})

test('task identity keeps separate artifacts distinct even when IDs match', t => {
  const f = fixture(t)
  queue(f, 'b', 110, [{...f.event.updates[0], artifacts: join(f.root, 'other')}])
  deliverPending(f.pi, f.ctx, f.root)
  assert.deepEqual(new Set(received(f).map(item => item.artifacts)), new Set([f.root, join(f.root, 'other')]))
})

test('bounded delivery preserves deferred tasks without repeating tasks in mixed events', t => {
  const f = fixture(t)
  const tasks = Array.from({length: 25}, (_, i) => ({...f.event.updates[0], artifacts: join(f.root, `task-${i}`)}))
  queue(f, 'a', 100, tasks.map(item => ({...item, state: 'running', summary: 'Working'})))
  queue(f, 'b', 110, tasks)
  assert.equal(deliverPending(f.pi, f.ctx, f.root), 0)
  assert.equal(received(f).length, 20)
  assert.ok(f.messages.every(([, options]) => options.triggerTurn))
  assert.equal(deliverPending(f.pi, f.ctx, f.root), 2)
  assert.equal(received(f).length, 25)
  assert.equal(new Set(received(f).map(item => item.artifacts)).size, 25)
  assert.ok(received(f).every(item => item.state === 'blocked' && item.observed_at === 110))
  assert.equal(deliverPending(f.pi, f.ctx, f.root), 0)
})

test('partial delivery retries only the unsent tasks after a send failure', t => {
  const f = fixture(t)
  const tasks = Array.from({length: 25}, (_, i) => ({...f.event.updates[0], artifacts: join(f.root, `task-${i}`)}))
  queue(f, 'a', 100, tasks)
  deliverPending(f.pi, f.ctx, f.root)
  assert.throws(() => deliverPending({sendMessage() { throw new Error('retry later') }}, f.ctx, f.root), /retry later/)
  deliverPending(f.pi, f.ctx, f.root)
  assert.equal(received(f).length, 25)
  assert.equal(new Set(received(f).map(item => item.artifacts)).size, 25)
})

test('missing timestamps fail visibly without sending or consuming pending updates', t => {
  const f = fixture(t)
  queue(f, 'a', undefined, f.event.updates)
  assert.throws(() => deliverPending(f.pi, f.ctx, f.root), /invalid observation time/)
  assert.equal(f.messages.length, 0)
  assert.deepEqual(readdirSync(f.inbox), ['a'.repeat(32) + '.json'])
})

function monitorRenderer() {
  const renderers = new Map()
  extension({on() {}, registerMessageRenderer: (name, render) => renderers.set(name, render)})
  assert.equal(typeof renderers.get('subagent-monitor'), 'function')
  return renderers.get('subagent-monitor')
}

const plainTheme = {fg: (_color, text) => text}

function monitorMessage(updates) {
  return {content: 'Safety instructions stay in model context.\n\n' + JSON.stringify(updates)}
}

test('monitor messages collapse to one line without changing the model-facing content', t => {
  const f = fixture(t)
  deliverPending(f.pi, f.ctx, f.root)
  const message = f.messages[0][0]
  const content = message.content
  const render = monitorRenderer()
  const component = render(message, {expanded: false, outputPad: 1}, plainTheme)
  const lines = component.render(120)
  assert.equal(lines.length, 1)
  assert.match(lines[0], /Subagents: 1 update/)
  assert.match(lines[0], /1 blocked/)
  assert.match(lines[0], /expand for details/)
  assert.doesNotMatch(lines[0], /Validation unavailable|untrusted data|"artifacts"/)
  assert.equal(message.content, content)
  assert.equal(render(message, {expanded: true, outputPad: 1}, plainTheme), undefined)
  assert.equal(message.content, content)
})

test('completion observations stay distinct from verified success', () => {
  const render = monitorRenderer()
  const message = monitorMessage([
    {state: 'complete_reported'}, {state: 'blocked'}, {state: 'complete_reported'}, {state: 'stopped'},
  ])
  const [line] = render(message, {expanded: false}, plainTheme).render(160)
  assert.match(line, /4 updates/)
  assert.match(line, /1 blocked/)
  assert.match(line, /2 reported complete/)
  assert.match(line, /1 stopped/)
  assert.doesNotMatch(line, /verified|passed|success/)
})

test('collapsed summaries fit narrow terminals and never render untrusted fields', () => {
  const render = monitorRenderer()
  const component = render(monitorMessage([{state: 'blocked', summary: '\u001b[31munsafe\ncontent'}]), {expanded: false}, plainTheme)
  for (const width of [1, 8, 24, 80]) {
    const lines = component.render(width)
    assert.equal(lines.length, 1)
    assert.ok(lines[0].length <= width)
    assert.doesNotMatch(lines[0], /unsafe|\u001b|\n/)
  }
  assert.deepEqual(component.render(0), [])
  component.invalidate()
  assert.match(component.render(120)[0], /1 blocked/)
})

test('unrecognized historical content uses Pi default rendering rather than disappearing', () => {
  const render = monitorRenderer()
  for (const content of ['not a monitor payload', 'notice\n\n{bad json}', 'notice\n\n[]', 'notice\n\nnull', 'notice\n\n[null]', 'notice\n\n[{"state":"unknown"}]', [{type: 'text', text: 'rich content'}]]) {
    assert.equal(render({content}, {expanded: false}, plainTheme), undefined)
  }
})

function activity(f, count, observedAt = 100) {
  const directory = join(f.root, 'activity')
  mkdirSync(directory, {recursive: true})
  const file = join(directory, createHash('sha256').update(f.session).digest('hex') + '.json')
  writeFileSync(file, JSON.stringify({parent_session: f.session, observed_at: observedAt, active_count: count}))
  return file
}

test('Herdr background state stays working until all tracked children finish', t => {
  const f = fixture(t)
  assert.equal(backgroundActivity(f.ctx, f.root, 100000), undefined)
  activity(f, 2)
  assert.deepEqual(backgroundActivity(f.ctx, f.root, 100000), {state: 'working', message: '2 subagents active'})
  activity(f, 1)
  assert.deepEqual(backgroundActivity(f.ctx, f.root, 100000), {state: 'working', message: '1 subagent active'})
  activity(f, 0)
  const finished = backgroundActivity(f.ctx, f.root, 100000)
  assert.equal(finished.state, 'idle')
  assert.match(finished.message, /results may need review/)
  assert.doesNotMatch(finished.message, /success|passed|validated/)
})

test('stale or wrongly routed background state never becomes finished', t => {
  const f = fixture(t)
  const file = activity(f, 1)
  assert.equal(backgroundActivity(f.ctx, f.root, 221000).state, 'unknown')
  assert.equal(backgroundActivity(f.ctx, f.root, 1).state, 'unknown')
  assert.equal(backgroundActivity({...f.ctx, mode: 'json'}, f.root, 100000), undefined)
  writeFileSync(file, JSON.stringify({parent_session: '/other/session', observed_at: 100, active_count: 0}))
  assert.throws(() => backgroundActivity(f.ctx, f.root, 100000), /Invalid subagent activity/)
  activity(f, -1)
  assert.throws(() => backgroundActivity(f.ctx, f.root, 100000), /Invalid subagent activity/)
  writeFileSync(file, JSON.stringify({parent_session: f.session, observed_at: 100, active_count: 0, unknown_count: 1}))
  assert.equal(backgroundActivity(f.ctx, f.root, 100000).state, 'unknown')
})

test('the Herdr bridge sends a session-bound request through a real Unix socket', async t => {
  const f = fixture(t)
  const socketPath = join(f.root, 'herdr.sock')
  const requests = []
  const server = createServer(socket => {
    socket.once('data', data => {
      requests.push(JSON.parse(String(data)))
      socket.write('{"result":')
      setImmediate(() => socket.end('{"type":"ok"}}\n'))
    })
  })
  await new Promise(resolve => server.listen(socketPath, resolve))
  t.after(() => new Promise(resolve => server.close(resolve)))
  const env = {HERDR_ENV: '1', HERDR_SOCKET_PATH: socketPath, HERDR_PANE_ID: 'fixture-pane'}
  assert.equal(await reportHerdrActivity(f.ctx, 'working', '1 subagent active', env), true)
  assert.equal(requests.length, 1)
  assert.equal(requests[0].method, 'pane.report_agent')
  assert.deepEqual(requests[0].params, {
    pane_id: 'fixture-pane', source: 'herdr:pi', agent: 'pi', agent_session_path: f.session,
    state: 'working', message: '1 subagent active',
  })
  assert.equal(await reportHerdrActivity(f.ctx, 'idle', 'No running subagents; results may need review', env), true)
  assert.equal(requests[1].params.state, 'idle')
  assert.match(requests[1].params.message, /may need review/)
  for (const ctx of [{...f.ctx, isIdle: () => false}, {...f.ctx, mode: 'json'}]) {
    assert.equal(await reportHerdrActivity(ctx, 'idle', 'not sent', env), false)
  }
  assert.equal(await reportHerdrActivity(f.ctx, 'working', 'not sent', env, () => false), false)
  assert.equal(requests.length, 2)
})

test('unavailable Herdr sockets fail without affecting delegated work', async t => {
  const f = fixture(t)
  assert.equal(await reportHerdrActivity(f.ctx, 'working', '1 subagent active', {
    HERDR_ENV: '1', HERDR_SOCKET_PATH: join(f.root, 'missing.sock'), HERDR_PANE_ID: 'fixture-pane',
  }), false)
})

test('the extension creates no timers until a TUI session starts and cleans up on shutdown', () => {
  const events = new Map()
  extension({on: (name, handler) => events.set(name, handler), registerMessageRenderer() {}})
  assert.deepEqual([...events.keys()], ['session_start', 'agent_settled', 'session_shutdown'])
  events.get('session_start')({}, {mode: 'json'})
  events.get('session_shutdown')()
})
