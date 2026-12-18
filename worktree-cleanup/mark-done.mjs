import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { samePath } from './lib/platform.mjs';
import { markDone } from './lib/owner.mjs';

// R7: the one command sessions, the codex-dispatch host, and herdr run when they
// are finished with a worktree. It never removes anything; the nightly sweep does.
export function main(args, env = process.env) {
  let target = null, note = null;
  for (let i = 0; i < args.length; i++) {
    if (args[i] === '--note' && args[i + 1] !== undefined) note = args[++i];
    else if (!args[i].startsWith('--') && target === null) target = args[i];
    else throw new Error(`unknown or incomplete option: ${args[i]}`);
  }
  if (!target) throw new Error('usage: mark-done.mjs <worktree path> [--note <text>]');
  const by = env.CLAUDE_CODE_SESSION_ID || env.CLAUDE_SESSION_ID || 'manual';
  const record = markDone(path.resolve(target), { by, note });
  return { status: 'marked', path: record.path, head: record.done.head };
}

if (process.argv[1] && samePath(process.argv[1], fileURLToPath(import.meta.url))) {
  try { console.log(JSON.stringify(main(process.argv.slice(2)))); }
  catch (error) { console.error(error.message); process.exitCode = 1; }
}
