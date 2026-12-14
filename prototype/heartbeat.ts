// Throwaway Windows probe. Does the same persistent service outlive this TUI and its console?
import { writeFileSync } from 'node:fs';
import { pathToFileURL } from 'node:url';
import { join } from 'node:path';

export default function (pi) {
  pi.on('session_start', async (_, ctx) => {
    const { PROBE_SRC: src, PROBE_CASE: scenario, OMP_DAEMON_DIR: dir } = process.env;
    if (!dir || !scenario || !ctx.hasUI) return;
    const load = file => import(pathToFileURL(join(src, file)).href);
    try {
      const { Settings } = await load('config/settings.ts');
      const { startService } = await load('launch/services.ts');
      const { daemonClient } = await load('daemon/client.ts');
      const session = {
        cwd: ctx.cwd,
        settings: Settings.isolated({ launch: { persist: true } }),
        getSessionId: () => ctx.sessionManager.getSessionId(),
      };
      const { daemon: unit } = await startService(session, {
        name: 'prototype-beat', command: 'python -u probe.py beat',
        pty: true, ready: { log: 'beat ', timeout: 10 },
      });
      const state = { tui: process.pid, daemon: (await daemonClient()).welcome.daemon.pid,
        hold: unit.policy.hold, shell: unit.pids[0], state: unit.state, started: unit.startedAt };
      writeFileSync(join(dir, 'ready.json'), JSON.stringify(state));
      ctx.ui.notify(`PowerShell prototype ${scenario} | ${JSON.stringify(state)}`, 'info');
      if (scenario === 'exit') ctx.setTimeout(() => ctx.shutdown(), 4000);
    } catch (e) {
      writeFileSync(join(dir, 'error.txt'), String(e.stack ?? e));
      ctx.shutdown();
    }
  });
}
