// Managed by agent-pr-notifications.
import type {ExtensionAPI, ExtensionContext} from '@earendil-works/pi-coding-agent'
import {execFile} from 'node:child_process'
import {homedir} from 'node:os'
import {join} from 'node:path'

export default function(pi: ExtensionAPI) {
  const command = join(homedir(), '.local/bin/agent-pr-notifications')
  let session: string | undefined
  let active = false
  let timer: ReturnType<typeof setInterval> | undefined
  let queue = Promise.resolve()
  let lastError = ''
  const heartbeat = (ctx: ExtensionContext, state: 'active' | 'idle') => {
    const path = session
    if (!path) return queue
    // Serialize heartbeats so an older active write cannot follow a settled write.
    queue = queue.then(() => new Promise<void>(resolve => {
      execFile(command, ['heartbeat', '--session', path, '--pid', String(process.pid), '--state', state],
        {timeout: 5000}, error => {
          if (error && String(error) !== lastError && ctx.hasUI) ctx.ui.notify(`PR ownership tracking failed: ${error.message}`, 'error')
          lastError = error ? String(error) : ''
          resolve()
        })
    }))
    return queue
  }
  const stop = () => {
    if (timer) clearInterval(timer)
    timer = undefined
  }
  const start = async (_event: unknown, ctx: ExtensionContext) => {
    stop()
    if (session) await heartbeat(ctx, 'idle')
    session = ctx.sessionManager.getSessionFile()
    active = false
    await heartbeat(ctx, 'idle')
    timer = setInterval(() => { if (active) void heartbeat(ctx, 'active') }, 60000)
    timer.unref()
  }
  pi.on('session_start', start)
  pi.on('session_switch', start)
  pi.on('agent_start', async (_event, ctx) => {
    active = true
    await heartbeat(ctx, 'active')
  })
  pi.on('before_agent_start', (_event, ctx) => {
    if (!session) return
    return {message: {
      customType: 'agent-pr-notifications',
      content: 'Before actively working on an assigned PR, explicitly claim it with the command below. '
        + 'Use only actual task ownership, never incidental PR links. Claims expire when this turn settles. '
        + 'Release each PR before waiting for human input or reporting a blocker. '
        + `Command arguments (use an argument array, or quote every shell argument): ${JSON.stringify([command, 'claim', '--session', session, '--pid', String(process.pid), '--pr-url', 'ACTUAL_PR_URL'])}. `
        + 'Use release instead of claim with the same arguments to pause ownership. '
        + `This session is ${ctx.mode}.`,
      display: false,
    }}
  })
  pi.on('agent_settled', async (_event, ctx) => {
    active = false
    await heartbeat(ctx, 'idle')
  })
  pi.on('session_shutdown', async (_event, ctx) => {
    stop()
    active = false
    await heartbeat(ctx, 'idle')
  })
}
