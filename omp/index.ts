import { execFile } from 'node:child_process';

type Api = {
  registerFlag(name: string, options: { type: 'string'; description: string }): void;
  getFlag(name: string): unknown;
  on(name: 'session_start', fn: (event: { reason?: string }, ctx: {
    ui: { notify(text: string, level: 'warning'): void }
  }) => void): void;
};

export function warnings(code: number, stdout: string): string[] {
  if (code === 0 || code === 1) {
    try {
      const value = JSON.parse(stdout);
      if (code === 0 && value.format === 1 && value.program === 'mac-ci' && value.state === 'ok'
          && Array.isArray(value.messages) && !value.messages.length) return [];
      if (code === 1 && value.format === 1 && value.program === 'mac-ci' && value.state === 'attention'
          && Array.isArray(value.messages) && value.messages.length
          && value.messages.every((m: any) => typeof m?.text === 'string' && typeof m.do === 'string')) {
        return value.messages.map((m: { text: string; do: string }) => `${m.text}; ${m.do}`);
      }
    } catch { /* A broken status command must not stop startup. */ }
  }
  return ['mac-ci status did not answer'];
}

export default function notices(api: Api) {
  api.registerFlag('mac-ci-settings', { type: 'string', description: 'Path to mac-ci settings' });
  let started = false;
  api.on('session_start', (event, ctx) => {
    if (started || (event?.reason && event.reason !== 'startup')) return;
    started = true;
    const path = api.getFlag('mac-ci-settings');
    const notify = (line: string) => ctx.ui.notify(line, 'warning');
    if (typeof path !== 'string' || !path) return notify('mac-ci status did not answer');
    execFile('mac-ci', ['status', '--json', '--config', path], { timeout: 2000, killSignal: 'SIGKILL' },
      (error, output) => warnings(error ? Number(error.code ?? -1) : 0, output).forEach(notify));
  });
}
