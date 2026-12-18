import fs from 'node:fs';
import path from 'node:path';
import { execFileSync } from 'node:child_process';
import { canonicalPath, normalizePath, isWithin, gitPlatformArgs, realPath, samePath } from './platform.mjs';
export { normalizePath, canonicalPath, isWithin } from './platform.mjs';

// KTD3 requires a bounded search. Roots are depth zero; repositories at depth
// three are included. Filesystem roots search only immediate children. Registering
// a repo discovers ALL its worktrees regardless of depth or root coverage.
// Dependency/build directories are not search roots.
export const DISCOVERY_DEPTH = 3;
const skip = new Set(['.git', 'node_modules', '.next', 'coverage', '.turbo', 'test-results', 'playwright-report']);

export function command(executable, args, cwd, input) {
  return execFileSync(executable, args, {
    cwd, encoding: 'utf8', timeout: 30000, maxBuffer: 32 * 1024 * 1024,
    windowsHide: true, input, stdio: [input === undefined ? 'ignore' : 'pipe', 'pipe', 'pipe'],
    env: { ...Object.fromEntries(Object.entries(process.env).filter(([key]) => !key.toUpperCase().startsWith('GIT_'))), GIT_OPTIONAL_LOCKS: '0', GIT_TERMINAL_PROMPT: '0' },
  });
}

export function git(cwd, ...args) {
  return command('git', ['--no-optional-locks', '-c', 'core.fsmonitor=false', ...gitPlatformArgs, '-C', cwd, ...args]);
}

const scalar = text => text.replace(/\r?\n$/, '');

export function registrations(text) {
  if (!text.endsWith('\0\0')) throw new Error('Invalid worktree list');
  return text.slice(0, -2).split('\0\0').map(block => {
    const fields = block.split('\0');
    if (!fields[0].startsWith('worktree ')) throw new Error('Invalid worktree path');
    const tree = { path: path.resolve(fields[0].slice(9)), head: null, branch: null, locked: false, prunable: false, bare: false };
    for (const field of fields.slice(1)) {
      if (field.startsWith('HEAD ')) tree.head = field.slice(5);
      else if (field.startsWith('branch refs/heads/')) tree.branch = field.slice(18);
      else if (field === 'detached') tree.branch = null;
      else if (field === 'bare') tree.bare = true;
      else if (/^locked(?: |$)/.test(field)) tree.locked = true;
      else if (/^prunable(?: |$)/.test(field)) tree.prunable = true;
      else throw new Error('Unknown worktree field');
    }
    if (!tree.bare && !/^[a-f0-9]{40}(?:[a-f0-9]{24})?$/.test(tree.head ?? '')) throw new Error('Invalid worktree HEAD');
    return tree;
  });
}

// Report-only: names the missing target of a .git file so a failed run says how to fix
// it. Discovery still fails closed; this never changes what the sweep acts on.
function missingGitdir(file) {
  try {
    const match = /^gitdir: (.+?)\r?\n?$/.exec(fs.readFileSync(file, 'utf8'));
    const target = match && path.resolve(path.dirname(file), match[1]);
    return target && !fs.lstatSync(target, { throwIfNoEntry: false }) ? target : null;
  } catch { return null; }
}

export function discover(config) {
  const repositories = [], failures = [], warnings = [], found = new Set(), visited = new Map();
  function recordError(dir, error, listedEntry = false) {
    const vanishedChild = error.code === 'ENOENT' && listedEntry && !config.roots.some(root => normalizePath(root) === normalizePath(dir));
    if (['EPERM', 'EACCES'].includes(error.code) || vanishedChild) warnings.push(`discovery: ${error.path ?? dir}: ${error.code}: ${error.message}`);
    else failures.push(`discovery: ${dir}: ${error.message}`);
  }
  function inspect(dir, remainingDepth, listedEntry = false) {
    const key = normalizePath(dir);
    if ((visited.get(key) ?? -1) >= remainingDepth) return;
    visited.set(key, remainingDepth);
    try {
      const stat = fs.lstatSync(dir);
      if (stat.isSymbolicLink()) return;
      if (!stat.isDirectory()) throw new Error('Not a directory');
      const entries = fs.readdirSync(dir, { withFileTypes: true });
      const names = new Set(entries.map(entry => entry.name));
      if (names.has('.git') || (names.has('HEAD') && names.has('objects') && names.has('refs'))) {
        try {
          const commonDir = realPath(scalar(git(dir, 'rev-parse', '--path-format=absolute', '--git-common-dir')));
          if (!found.has(normalizePath(commonDir))) {
            const initial = registrations(git(dir, 'worktree', 'list', '--porcelain', '-z'));
            const primary = initial[0].path;
            // Read from the primary checkout, including when discovery entered a linked tree.
            const worktrees = registrations(git(primary, 'worktree', 'list', '--porcelain', '-z'));
            const repo = { primary, commonDir, worktrees, defaultBranch: null, defaultError: null };
            try {
              const ref = scalar(git(primary, 'symbolic-ref', '--quiet', 'refs/remotes/origin/HEAD'));
              if (!ref.startsWith('refs/remotes/origin/') || ref === 'refs/remotes/origin/HEAD') throw new Error('Invalid origin/HEAD');
              repo.defaultBranch = ref.slice('refs/remotes/origin/'.length);
              repo.defaultRef = `origin/${repo.defaultBranch}`;
            } catch (error) {
              repo.defaultError = error.status === 1 ? 'default branch missing (origin/HEAD)' : 'default branch unknown';
            }
            // A repository with no remote at all may name a local default branch in
            // config; merge proof is then ancestry against that local branch.
            const local = Object.entries(config.localDefaultBranches ?? {}).find(([file]) => samePath(file, primary));
            if (repo.defaultError && local) {
              try {
                if (git(primary, 'remote').trim()) throw new Error('has a remote');
                git(primary, 'rev-parse', '--verify', '--quiet', `refs/heads/${local[1]}`);
                Object.assign(repo, { defaultBranch: local[1], defaultRef: `refs/heads/${local[1]}`, localDefault: true, defaultError: null });
              } catch { repo.defaultError = `configured local default branch unusable: ${local[1]}`; }
            }
            found.add(normalizePath(commonDir)); repositories.push(repo);
          }
        } catch (error) {
          const hint = missingGitdir(path.join(dir, '.git'));
          if (hint) error.message += `\nIts .git file points to ${hint}, which no longer exists: probably a copy of a removed worktree. Rename its .git file (for example to .git.orphan) to unblock the sweep; no files are lost.`;
          // Isolate broken/corrupt .git directories in discovered children as warnings so one
          // stray temp repo or orphaned copy cannot hold every sibling repository hostage.
          if (config.roots.some(root => normalizePath(root) === normalizePath(dir))) recordError(dir, error);
          else warnings.push(`discovery: ${dir}: ${error.message}`);
        }
      }
      if (remainingDepth > 0) for (const entry of entries) {
        if (entry.isDirectory() && !entry.isSymbolicLink() && !skip.has(entry.name)) inspect(path.join(dir, entry.name), remainingDepth - 1, true);
      }
    } catch (error) { recordError(dir, error, listedEntry); }
  }
  for (const root of config.roots) {
    const absolute = path.resolve(root);
    inspect(absolute, absolute === path.parse(absolute).root ? 1 : DISCOVERY_DEPTH);
  }
  const uncovered = repositories.flatMap(repo => repo.worktrees.map(tree => tree.path)).filter(tree => !config.roots.some(root => isWithin(canonicalPath(root), canonicalPath(tree))));
  return { repositories, failures, warnings, uncovered, removalDisabled: repositories.filter(repo => repo.defaultError).map(repo => ({ repo: repo.primary, reason: repo.defaultError })) };
}
