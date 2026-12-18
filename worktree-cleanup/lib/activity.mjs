import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import readline from 'node:readline';
import { command, git, isWithin, normalizePath } from './discover.mjs';
import { canonicalPath, commandKey, processList, processCwds, realPath } from './platform.mjs';

// memoryLinks: under ~/.claude/projects, each <project>/memory may be the
// dotfiles installer's link into the shared checkout; memory holds no
// transcripts, so that one link is skipped. Every other link still fails.
function* sourceFiles(dir, memoryLinks = false, depth = 0) {
  const stat = fs.lstatSync(dir);
  if (!stat.isDirectory() || stat.isSymbolicLink()) throw new Error(`Invalid evidence directory: ${dir}`);
  for (const name of fs.readdirSync(dir)) {
    const file = path.join(dir, name), child = fs.lstatSync(file);
    if (child.isSymbolicLink()) {
      if (memoryLinks && depth === 1 && name === 'memory') continue;
      throw new Error(`Linked evidence: ${file}`);
    }
    if (child.isDirectory()) yield* sourceFiles(file, memoryLinks, depth + 1);
    else if (child.isFile()) yield { file, stat: child };
    else throw new Error(`Unsupported evidence: ${file}`);
  }
}

const supplied = async (value, fallback) => value === undefined ? fallback() : typeof value === 'function' ? await value() : value;

// Cheap evidence that must be fresh before each row's first action.
export async function readLiveActivity(config, options = {}) {
  const now = options.now ?? Date.now();
  const evidence = { now, failures: [], paths: [], processes: [], processCwds: [], transcriptCounts: {} };
  const pathsByKey = new Map();
  function addPath(cwd, reason) { pathsByKey.set(`${normalizePath(cwd)}\0${reason}`, { path: cwd, reason }); }
  try {
    evidence.processes = await supplied(options.processes, () => processList(command));
    if (!Array.isArray(evidence.processes) || evidence.processes.some(row => !Number.isInteger(row.pid) || row.pid < 0 || typeof row.command !== 'string')) throw new Error('Invalid process list');
    evidence.processCwds = await supplied(options.processCwds, () => processCwds(command));
    if (!Array.isArray(evidence.processCwds) || evidence.processCwds.some(cwd => typeof cwd !== 'string' || !path.isAbsolute(cwd))) throw new Error('Invalid process cwd');
  } catch (error) { evidence.failures.push(`process evidence: ${error.message}`); }

  try {
    const root = options.jobsRoot ?? path.join(os.homedir(), '.claude', 'codex-jobs');
    const rootStat = fs.lstatSync(root);
    if (!rootStat.isDirectory() || rootStat.isSymbolicLink()) throw new Error('Invalid jobs root');
    const pids = new Set(evidence.processes.map(row => row.pid));
    for (const name of fs.readdirSync(root)) {
      const dir = path.join(root, name), stat = fs.lstatSync(dir);
      if (stat.isSymbolicLink()) throw new Error('Linked job entry');
      if (!stat.isDirectory()) continue; // ledger.jsonl is not a lease.
      const manifestPath = path.join(dir, 'manifest.json'), manifestStat = fs.lstatSync(manifestPath);
      if (!manifestStat.isFile() || manifestStat.isSymbolicLink()) throw new Error('Invalid job manifest file');
      const manifest = JSON.parse(fs.readFileSync(manifestPath, 'utf8'));
      if (!manifest || typeof manifest.cwd !== 'string' || !path.isAbsolute(manifest.cwd) ||
          !(manifest.pid === null || (Number.isInteger(manifest.pid) && manifest.pid > 0)) || !Number.isFinite(Date.parse(manifest.started_at))) throw new Error('Invalid job manifest');
      const terminal = fs.lstatSync(path.join(dir, 'terminal.json'), { throwIfNoEntry: false });
      let recent = false;
      for (const name of ['stdout.log', 'stderr.log']) {
        const log = fs.lstatSync(path.join(dir, name), { throwIfNoEntry: false });
        if (!log) continue;
        if (!log.isFile() || log.isSymbolicLink()) throw new Error('Invalid job log');
        if (log.mtimeMs >= now - config.jobLogMinutes * 60000) recent = true;
      }
      if ((!terminal && pids.has(manifest.pid)) || recent) addPath(manifest.cwd, 'codex job');
    }
  } catch (error) { evidence.failures.push(`codex jobs: ${error.message}`); }
  evidence.paths = [...pathsByKey.values()];
  return evidence;
}

// Read transcripts only for the machine-wide snapshot; reuse the same live parsers.
export async function readActivity(config, options = {}) {
  const evidence = await readLiveActivity(config, options);
  const cutoff = evidence.now - config.transcriptHours * 3600000;
  const pathsByKey = new Map();
  const roots = options.transcriptRoots ?? { codex: path.join(os.homedir(), '.codex', 'sessions'), claude: path.join(os.homedir(), '.claude', 'projects') };
  for (const kind of ['codex', 'claude']) {
    let count = 0;
    try {
      for (const { file, stat } of sourceFiles(roots[kind], kind === 'claude')) {
        if (!file.endsWith('.jsonl') || stat.mtimeMs < cutoff) continue;
        const input = fs.createReadStream(file, { encoding: 'utf8' });
        const lines = readline.createInterface({ input, crlfDelay: Infinity });
        try {
          for await (const line of lines) {
            if (!line.trim()) continue;
            let record;
            try { record = JSON.parse(line); }
            catch (error) {
              // Tolerate a truncated or partial JSON line in either transcript stream;
              // KTD10 still fails closed if no usable records exist in the window.
              if (!(error instanceof SyntaxError)) throw error;
              continue;
            }
            if (!record || typeof record !== 'object' || Array.isArray(record)) throw new Error('Invalid transcript record');
            const paths = [record.cwd, record.payload?.cwd, record.worktreePath, record.payload?.worktreePath, record.worktreeSession?.worktreePath].filter(value => value !== undefined);
            if (kind === 'claude' && (paths.length === 0 || record.timestamp == null || paths.some(cwd => typeof cwd !== 'string' || !path.isAbsolute(cwd)))) continue;
            const time = Date.parse(record.timestamp);
            if (paths.some(cwd => typeof cwd !== 'string' || !path.isAbsolute(cwd)) || (paths.length && !Number.isFinite(time))) throw new Error('Invalid transcript cwd/timestamp');
            // KTD10 counts usable activity records, so a changed path schema
            // cannot look like a successfully read but inactive source.
            if (!Number.isFinite(time) || time < cutoff || paths.length === 0) continue;
            count++;
            for (const cwd of paths) {
              const key = `${normalizePath(cwd)}\0transcript activity`;
              const prev = pathsByKey.get(key);
              pathsByKey.set(key, { path: cwd, reason: 'transcript activity', latestMs: Math.max(prev?.latestMs ?? -Infinity, time) });
            }
          }
        } finally { lines.close(); input.destroy(); }
      }
      if (count === 0) throw new Error('zero records in window');
    } catch (error) { evidence.failures.push(`${kind} transcripts: ${error.message}`); }
    evidence.transcriptCounts[kind] = count;
  }
  evidence.paths = [...pathsByKey.values(), ...evidence.paths];
  return evidence;
}

export function activityReason(tree, evidence, { transcriptCutoffMs = null } = {}) {
  const realTree = canonicalPath(tree);
  function matches(cwd) {
    if (isWithin(tree, cwd) || isWithin(realTree, cwd)) return true;
    try { return isWithin(realTree, realPath(cwd)); }
    // A cwd that no longer exists is only the pathname compared above; transcripts name many
    // deleted worktrees. Any other unknown identity cannot prove inactivity.
    catch (error) { return !['ENOENT', 'ENOTDIR'].includes(error.code); }
  }
  const entry = evidence.paths.find(entry => {
    if (entry.reason === 'transcript activity' && transcriptCutoffMs !== null
        && Number.isFinite(entry.latestMs) && entry.latestMs < transcriptCutoffMs) return false;
    return matches(entry.path);
  });
  if (entry) return entry.reason;
  const needle = normalizePath(tree);
  if (evidence.processes.some(row => commandKey(row.command).includes(needle))) return 'process activity';
  if (evidence.processCwds.some(matches)) return 'process cwd';
  return null;
}

// No links are followed. The walk also supplies R3's nested-repository evidence
// and cheap, advisory foreign-link information for U2's later deletion-site check.
export function inspectFiles(root) {
  const result = { newestFileMs: null, nestedRepositories: [], foreignLinks: [] };
  function walk(dir, excluded = false) {
    const names = fs.readdirSync(dir);
    if (dir !== root && ['HEAD', 'objects', 'refs'].every(name => names.includes(name))) {
      if (git(dir, 'rev-parse', '--is-bare-repository').trim() === 'true') result.nestedRepositories.push(dir);
    }
    for (const name of names) {
      const file = path.join(dir, name);
      if (name === '.git') {
        if (dir !== root) result.nestedRepositories.push(dir);
        continue;
      }
      const stat = fs.lstatSync(file), ignoredActivity = excluded || name === 'node_modules' || name === '.next';
      if (stat.isSymbolicLink()) {
        const target = path.resolve(path.dirname(file), fs.readlinkSync(file));
        if (!isWithin(root, target)) result.foreignLinks.push({ path: file, target });
      } else if (stat.isDirectory()) walk(file, ignoredActivity);
      else if (stat.isFile()) {
        if (!ignoredActivity) result.newestFileMs = Math.max(result.newestFileMs ?? -Infinity, stat.mtimeMs);
      } else throw new Error(`Unsupported file: ${file}`);
    }
  }
  walk(root);
  return result;
}
