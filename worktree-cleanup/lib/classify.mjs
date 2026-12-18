import fs from 'node:fs';
import path from 'node:path';
import { git, command, normalizePath, isWithin } from './discover.mjs';
import { incomingLinks } from './links.mjs';
import { activityReason, inspectFiles } from './activity.mjs';
import { readOwner } from './owner.mjs';
import { realPath, samePath } from './platform.mjs';

const oid = /^[a-f0-9]{40}(?:[a-f0-9]{24})?$/;
const rebuildable = new Set(['node_modules', '.next', 'coverage', '.turbo', 'test-results', 'playwright-report',
  '__pycache__', '.pytest_cache', '.mypy_cache', '.ruff_cache']);

export function allowedIgnored(file) {
  const parts = file.replaceAll('\\', '/').split('/').filter(Boolean), name = parts.at(-1);
  return parts.some(part => rebuildable.has(part)) || ['next-env.d.ts', '.eslintcache'].includes(name) || name?.endsWith('.tsbuildinfo');
}

export function status(tree) {
  const raw = git(tree, 'status', '--porcelain=v1', '-z', '--ignored=matching', '--untracked-files=all');
  if (raw && !raw.endsWith('\0')) throw new Error('Invalid status termination');
  const fields = raw ? raw.slice(0, -1).split('\0') : [], dirty = [], ignored = [];
  for (let i = 0; i < fields.length; i++) {
    const entry = fields[i];
    if (!/^(?:[ MADRCUT?!]{2}) .+$/s.test(entry)) throw new Error('Invalid git status');
    const code = entry.slice(0, 2), file = entry.slice(3);
    if (code === '!!') { if (!allowedIgnored(file)) ignored.push(file); }
    else dirty.push(file);
    if (/[RC]/.test(code) && !fields[++i]) throw new Error('Missing rename source');
  }
  return { dirty, ignored };
}

export function retainedWorkReason(tree, gitDir) {
  const operations = ['rebase-merge', 'rebase-apply', 'MERGE_HEAD', 'CHERRY_PICK_HEAD', 'REVERT_HEAD', 'BISECT_LOG'];
  if (operations.some(name => fs.lstatSync(path.join(gitDir, name), { throwIfNoEntry: false })) ||
      git(tree, 'for-each-ref', 'refs/bisect').trim()) return 'operation in progress';
  const reflog = git(tree, 'reflog', '--format=%H', 'HEAD');
  const count = command('git', ['--no-optional-locks', '-c', 'core.fsmonitor=false', '-C', tree,
    'rev-list', '--count', '--stdin', '--not', '--branches', '--tags', '--remotes'], undefined, reflog).trim();
  if (!/^\d+$/.test(count) || !Number.isSafeInteger(Number(count))) throw new Error('Invalid reflog ancestry count');
  return Number(count) > 0 ? 'unreachable reflog commits' : null;
}

async function repositoryEvidence(repo, options) {
  const evidence = { prs: [], prError: null, fetchError: null };
  try {
    const remotes = git(repo.primary, 'remote', '-v');
    const github = remotes.split('\n').some(line => /(?:[/:@])github\.com[/:]/i.test(line));
    if (github) {
      const raw = options.ghOutput === undefined
        ? command('gh', ['pr', 'list', '--state', 'all', '--limit', '10000', '--json', 'number,headRefName,headRefOid,state,baseRefName'], repo.primary)
        : typeof options.ghOutput === 'function' ? await options.ghOutput(repo) : options.ghOutput;
      const rows = JSON.parse(raw), numbers = new Set();
      if (!Array.isArray(rows) || rows.length >= 10000) throw new Error('Incomplete PR snapshot');
      for (const row of rows) {
        if (!row || !Number.isSafeInteger(row.number) || row.number <= 0 || numbers.has(row.number) ||
            typeof row.headRefName !== 'string' || !row.headRefName || !oid.test(row.headRefOid ?? '') ||
            !['OPEN', 'CLOSED', 'MERGED'].includes(row.state) || typeof row.baseRefName !== 'string' || !row.baseRefName) throw new Error('Invalid PR snapshot');
        numbers.add(row.number);
      }
      evidence.prs = rows;
    }
  } catch (error) { evidence.prError = error.message; }
  if (repo.defaultBranch && !repo.localDefault) {
    try { git(repo.primary, '-c', 'gc.auto=0', 'fetch', '--no-auto-maintenance', 'origin', repo.defaultBranch); }
    catch (error) { evidence.fetchError = error.message; }
  }
  return evidence;
}

function clearable(tree) {
  const folders = [];
  for (const name of ['node_modules', '.next']) {
    const file = path.join(tree, name), stat = fs.lstatSync(file, { throwIfNoEntry: false });
    if (!stat || (!stat.isDirectory() && !stat.isSymbolicLink())) continue;
    try { git(tree, 'check-ignore', '--quiet', '--', name); folders.push(file); }
    catch (error) { if (error.status !== 1) throw error; }
  }
  return folders;
}

export function hasValidDoneMark(owner, head, newestFileMs) {
  const done = owner?.done;
  return Boolean(done && done.head === head && (newestFileMs === null || newestFileMs <= Date.parse(done.at)));
}

function mergedPrProof(tree, repo, evidence) {
  const matching = evidence.prs.filter(pr => pr.state === 'MERGED' && pr.headRefOid === tree.head);
  const direct = matching.find(pr => pr.baseRefName === repo.defaultBranch);
  if (direct) return { type: 'pr', number: direct.number, head: tree.head };
  for (const pr of matching) {
    const base = pr.baseRefName;
    const basePr = evidence.prs.some(other =>
      other.headRefName === base && other.baseRefName === repo.defaultBranch
      && (other.state === 'MERGED' || other.state === 'OPEN'));
    let baseOnOrigin = false;
    if (!basePr) {
      try { git(repo.primary, 'rev-parse', '--verify', '--quiet', `refs/remotes/origin/${base}`); baseOnOrigin = true; }
      catch {}
    }
    if (basePr || baseOnOrigin) return { type: 'pr', number: pr.number, head: tree.head, base };
  }
  return null;
}

/**
 * U2/U3 contract: plain objects { path, repo, disposition, reason, mergeProof?, details }.
 * These are dry-run facts, not permission to omit U2's rechecks. PR unknown and
 * activity/link failures never flow into the R6 clearing branch (R5/KTD4-KTD6).
 */
export async function classifyWorktrees(inventory, links, activity, config, options = {}) {
  const results = [];
  const entries = [];
  const registeredPaths = inventory.repositories.flatMap(repo => repo.worktrees.map(tree => tree.path));
  for (const repo of inventory.repositories) {
    const evidence = await repositoryEvidence(repo, options);
    for (const tree of repo.worktrees) entries.push({ repo, evidence, tree });
  }
  function classifyEntry({ repo, evidence, tree }, removablePaths = new Set()) {
    const details = { head: tree.head, branch: tree.branch, statusChecked: false, uncovered: inventory.uncovered.includes(tree.path) };
    const result = { path: tree.path, repo: repo.primary, disposition: 'hold', reason: 'unknown', details };
    function decide(disposition, reason) { result.disposition = disposition; result.reason = reason; return result; }
    function classify() {
      if (samePath(tree.path, repo.primary)) return decide('protected', 'primary checkout');
      if (config.protected.some(protectedPath => isWithin(protectedPath, tree.path) || isWithin(tree.path, protectedPath))) return decide('protected', 'configured protected path');
      const allIncoming = incomingLinks(tree.path, links);
      details.incomingLinks = allIncoming.filter(link => ![...removablePaths].some(src => isWithin(src, link.path)));
      if (details.incomingLinks.length) return decide('protected', 'link target');
      if (allIncoming.length) details.removableIncomingLinks = allIncoming;
      // A registration whose directory is gone has nothing to remove or salvage.
      if (!fs.lstatSync(tree.path, { throwIfNoEntry: false })) return decide('hold', 'directory missing');
      // Check the .git marker BEFORE any command with this worktree as cwd.
      const marker = fs.lstatSync(path.join(tree.path, '.git'), { throwIfNoEntry: false });
      if (!marker) return decide('hold', 'half-removed');
      if (!marker.isFile() || marker.isSymbolicLink()) return decide('hold', 'worktree identity unknown');
      if (links.failures.length) return decide('hold', 'link scan failed');
      if (inventory.failures.length) return decide('hold', 'discovery failed');
      if (activity.failures.length) return decide('hold', 'activity unknown');
      // Bind registration to the current directory to detect reincarnated trees.
      const actualCommon = git(tree.path, 'rev-parse', '--path-format=absolute', '--git-common-dir').trimEnd();
      const actualHead = git(tree.path, 'rev-parse', 'HEAD').trim();
      if (!samePath(realPath(actualCommon), repo.commonDir) || actualHead !== tree.head) return decide('hold', 'worktree identity changed');
      details.owner = readOwner(tree.path);
      details.ancestry = { count: null, ref: repo.defaultRef ?? null };
      if (repo.defaultRef && !evidence.fetchError) {
        try {
          const count = git(tree.path, 'rev-list', '--count', 'HEAD', '--not', repo.defaultRef, '--').trim();
          if (!/^\d+$/.test(count) || !Number.isSafeInteger(Number(count))) throw new Error('Invalid ancestry count');
          details.ancestry.count = Number(count);
        } catch (error) { details.ancestry.error = error.message; }
      }
      if (evidence.prError) { details.error = evidence.prError; return decide('hold', 'PR state unknown'); }
      // Merge evidence only matters for merged removal; salvage needs none (KTD7),
      // so these holds are deferred, keeping today's reason when salvage does not apply.
      let deferred = null;
      if (repo.defaultError) deferred = repo.defaultError;
      else if (evidence.fetchError || details.ancestry.error) { details.error = evidence.fetchError ?? details.ancestry.error; deferred = 'merge state unknown'; }
      const hold = reason => decide('hold', deferred ?? reason);
      if (tree.locked) return hold('locked');
      if (tree.prunable) return hold('prunable registration');
      const gitDir = git(tree.path, 'rev-parse', '--absolute-git-dir').trimEnd();
      if (fs.lstatSync(path.join(gitDir, 'index.lock'), { throwIfNoEntry: false })) return hold('index.lock');
      const retained = retainedWorkReason(tree.path, gitDir);
      // Salvage keeps reflog-only commits as parents, so that hold is deferred too.
      if (retained === 'unreachable reflog commits') deferred ??= retained;
      else if (retained) return hold(retained);
      // Live processes and Codex jobs always hold regardless of done mark.
      const liveActive = activityReason(tree.path, activity, { transcriptCutoffMs: Infinity });
      if (liveActive) return hold(liveActive);
      Object.assign(details, inspectFiles(tree.path));
      // A nested registration remains relevant even after its .git marker is
      // lost; the containing tree must not erase a half-removed child's files.
      details.nestedRepositories = [...new Set([...details.nestedRepositories,
        ...registeredPaths.filter(child => normalizePath(child) !== normalizePath(tree.path) && isWithin(tree.path, child))])];
      const validDone = hasValidDoneMark(details.owner, tree.head, details.newestFileMs);
      const quietMs = (validDone ? (config.doneQuietHours ?? 2) : config.transcriptHours) * 3600000;
      const transcriptActive = activityReason(tree.path, activity, { transcriptCutoffMs: activity.now - quietMs });
      if (transcriptActive) return hold(transcriptActive);
      if (details.newestFileMs !== null && details.newestFileMs >= activity.now - quietMs) return hold('recent files');
      const openPr = evidence.prs.some(pr => pr.state === 'OPEN' && (pr.headRefName === tree.branch || pr.headRefOid === tree.head));
      const prProof = mergedPrProof(tree, repo, evidence);
      if (prProof) result.mergeProof = prProof;
      else if (details.ancestry.count === 0) result.mergeProof = { type: 'ancestry', count: 0, ref: repo.defaultRef, head: tree.head };
      details.statusChecked = true;
      details.status = status(tree.path);
      const content = openPr ? 'open PR' : details.nestedRepositories.length ? 'nested repository' : details.status.ignored.length ? 'ignored files' : details.status.dirty.length ? 'dirty' : !result.mergeProof ? 'not merged' : null;
      if (!content && !deferred) return decide('remove', 'merged and clean');
      // KTD7 precedence: open PR and nested repositories always hold; then a valid
      // done mark, then abandonment, then a stale mark.
      if (!['open PR', 'nested repository'].includes(content)) {
        const done = details.owner?.done;
        if (validDone) return decide('salvage', 'marked done');
        const cutoff = activity.now - (config.abandonDays ?? 14) * 86400000;
        const headMs = Number(git(tree.path, 'log', '-1', '--format=%ct', 'HEAD').trim()) * 1000;
        if (details.newestFileMs !== null && details.newestFileMs <= cutoff && Number.isFinite(headMs) && headMs <= cutoff) return decide('salvage', 'abandoned');
        if (done) return decide('hold', 'done mark stale');
      }
      // A deferred hold returned before cache clearing before this change; keep that.
      if (deferred) return decide('hold', deferred);
      const reason = content;
      details.clearable = clearable(tree.path).filter(folder => !details.nestedRepositories.some(nested => isWithin(folder, nested)));
      if (details.newestFileMs !== null && details.newestFileMs <= activity.now - config.idleDays * 86400000 && details.clearable.length) return decide('clear', 'idle dependencies');
      return decide('hold', reason);
    }
    try { return classify(); }
    catch (error) { details.error = error.message; return decide('hold', 'check failed'); }
  }
  for (const entry of entries) results.push(classifyEntry(entry));
  // Unblock dead-chain link targets: if a worktree is only held as `link target`
  // by links inside other worktrees already slated for removal/salvage, re-classify it.
  const removable = new Set(results.filter(r => ['remove', 'salvage'].includes(r.disposition)).map(r => r.path));
  let changed = true;
  while (changed) {
    changed = false;
    for (let i = 0; i < results.length; i++) {
      const row = results[i];
      if (row.disposition !== 'protected' || row.reason !== 'link target') continue;
      if (!row.details.incomingLinks?.length) continue;
      if (!row.details.incomingLinks.every(link => [...removable].some(src => isWithin(src, link.path)))) continue;
      const updated = classifyEntry(entries[i], removable);
      results[i] = updated;
      if (['remove', 'salvage'].includes(updated.disposition)) {
        removable.add(updated.path);
        changed = true;
      }
    }
  }
  return results;
}
