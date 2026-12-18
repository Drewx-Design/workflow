import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { discover, git, registrations, isWithin, normalizePath } from './discover.mjs';
import { scanLinks } from './links.mjs';
import { readActivity, readLiveActivity, activityReason, inspectFiles } from './activity.mjs';
import { status, retainedWorkReason, hasValidDoneMark } from './classify.mjs';
import { readOwner } from './owner.mjs';
import { salvage } from './salvage.mjs';
import { realPath, samePath } from './platform.mjs';

const lstat = file => fs.lstatSync(file, { throwIfNoEntry: false });

function ordinaryAncestors(tree) {
  for (let dir = path.resolve(tree);; dir = path.dirname(dir)) {
    const stat = fs.lstatSync(dir);
    if (stat.isSymbolicLink()) throw new Error(`linked ancestor: ${dir}`);
    if (!stat.isDirectory()) throw new Error(`not a directory: ${dir}`);
    if (dir === path.dirname(dir)) return;
  }
}

// KTD8: use the original pathname, never its realpath, for deletion.
function deleteCache(file) {
  const stat = fs.lstatSync(file);
  if (stat.isSymbolicLink()) fs.unlinkSync(file);
  else if (stat.isDirectory()) fs.rmSync(file, { recursive: true, maxRetries: 3 });
  else throw new Error(`not a cache directory: ${file}`);
}

// KTD15: resolve link TARGETS for comparison, but never enumerate a link.
function foreignLink(tree) {
  function walk(dir) {
    for (const name of fs.readdirSync(dir)) {
      const file = path.join(dir, name), stat = fs.lstatSync(file);
      if (stat.isSymbolicLink()) {
        const target = realPath(path.resolve(path.dirname(file), fs.readlinkSync(file)));
        if (!isWithin(tree, target)) return { path: file, target };
      } else if (stat.isDirectory()) {
        const found = walk(file);
        if (found) return found;
      }
    }
    return null;
  }
  return walk(tree);
}

// KTD9: only query registration from the primary, never status in the candidate.
function removalOutcome(row, failure) {
  const raw = git(row.repo, 'worktree', 'list', '--porcelain', '-z');
  if (!raw.endsWith('\0\0')) throw new Error('invalid post-removal registration');
  const paths = raw.slice(0, -2).split('\0\0').map(block => {
    const first = block.split('\0')[0];
    if (!first.startsWith('worktree ')) throw new Error('invalid post-removal worktree path');
    return first.slice(9);
  });
  const registered = paths.some(file => samePath(file, row.path));
  const directory = lstat(row.path);
  if (!registered && !directory) return { action: 'removed', reason: 'worktree removed; branch retained' };
  const suffix = failure ? `: ${failure.message}` : '';
  if (!registered) return { action: 'pending', reason: `deregistered, directory remains; no retry${suffix}` };
  // A replaced directory or marker is unknown, not evidence of an intact refusal.
  if (directory && (!directory.isDirectory() || directory.isSymbolicLink())) throw new Error('post-removal directory identity unknown');
  const marker = directory && lstat(path.join(row.path, '.git'));
  if (!marker) return { action: 'half-removed', reason: `registration remains, .git missing; no retry${suffix}` };
  if (!marker.isFile() || marker.isSymbolicLink()) throw new Error('post-removal .git identity unknown');
  return { action: 'intact', reason: `worktree remains registered with .git intact${suffix}` };
}

/** Apply U1 decisions, returning plain U3 outcome objects. No branch deletion. */
export async function applyDispositions(rows, config, options = {}, initialLinks = { links: [], failures: [] }) {
  const outcomes = new Array(rows.length), trackedLinks = new Map(), removedTrees = [], linkFailures = [...initialLinks.failures];
  let snapshot = options.snapshot;
  function rememberWarnings(warnings = []) {
    initialLinks.warnings ??= [];
    for (const warning of warnings) if (!initialLinks.warnings.includes(warning)) initialLinks.warnings.push(warning);
  }
  function rememberLinks(scan) {
    rememberWarnings(scan.warnings);
    for (const link of scan.links) {
      const key = `${normalizePath(link.path)}\0${normalizePath(link.target)}`;
      trackedLinks.set(key, { path: link.path, target: link.target });
    }
  }
  rememberLinks(initialLinks);
  // U1's file walk also observed foreign links. Preserve those known targets
  // under R2 before processing ANY row, irrespective of registration order.
  // This consumes existing evidence; it adds no wider incoming-link walk.
  for (const row of rows) for (const link of row.details?.foreignLinks ?? []) {
    try { rememberLinks({ links: [{ path: link.path, target: realPath(link.target) }] }); }
    catch (error) {
      if (['EPERM', 'EACCES', 'ENOENT'].includes(error.code)) rememberWarnings([`link scan: ${link.path}: ${error.code}: ${error.message}`]);
      else linkFailures.push(`link target unknown: ${link.path}: ${error.message}`);
    }
  }

  async function machineSnapshot() {
    if (!snapshot || (options.clock ?? Date.now)() - snapshot.capturedAt > 15 * 60000) {
      const capturedAt = (options.clock ?? Date.now)();
      const inventory = discover(config), links = scanLinks(config, inventory);
      const activity = await readActivity(config, options);
      snapshot = { inventory, links, activity, capturedAt };
      rememberLinks(links); linkFailures.push(...links.failures);
    }
    rememberWarnings(snapshot.inventory.warnings);
    return snapshot;
  }

  async function recheck(row) {
    ordinaryAncestors(row.path);
    const { inventory, activity: recordedActivity } = await machineSnapshot();
    const live = await readLiveActivity(config, options);
    const activity = { ...live, failures: [...recordedActivity.failures, ...live.failures],
      paths: [...recordedActivity.paths.filter(entry => entry.reason === 'transcript activity'), ...live.paths] };
    // All filesystem/git evidence follows the asynchronous activity read.
    ordinaryAncestors(row.path);
    ordinaryAncestors(row.repo);
    const marker = lstat(path.join(row.path, '.git'));
    if (!marker) throw new Error('half-removed: .git missing');
    if (!marker.isFile() || marker.isSymbolicLink()) throw new Error('worktree identity unknown');
    if (inventory.failures.length) throw new Error(`discovery failed: ${inventory.failures.join('; ')}`);
    const repo = inventory.repositories.find(repo => samePath(repo.primary, row.repo));
    let worktrees;
    try { worktrees = registrations(git(row.repo, 'worktree', 'list', '--porcelain', '-z')); }
    catch (error) { throw new Error(`discovery failed: ${error.message}`); }
    const tree = worktrees.find(tree => samePath(tree.path, row.path));
    if (!repo || !tree) throw new Error('worktree registration missing');
    if (samePath(row.path, repo.primary)) throw new Error('primary checkout');
    if (config.protected.some(file => isWithin(file, row.path) || isWithin(row.path, file))) throw new Error('configured protected path');
    if (activity.failures.length) throw new Error(`activity unknown: ${activity.failures.join('; ')}`);
    // Salvage needs no merge proof (KTD7); merged removal still does.
    if (repo.defaultError && row.disposition !== 'salvage') throw new Error(repo.defaultError);
    if (tree.locked) throw new Error('locked');
    if (tree.prunable) throw new Error('prunable registration');
    const head = git(row.path, 'rev-parse', 'HEAD').trim();
    const common = git(row.path, 'rev-parse', '--path-format=absolute', '--git-common-dir').trimEnd();
    if (head !== row.details.head || tree.head !== head || tree.branch !== row.details.branch ||
        !samePath(realPath(common), repo.commonDir)) throw new Error('worktree identity or HEAD changed');
    const gitDir = git(row.path, 'rev-parse', '--absolute-git-dir').trimEnd();
    if (lstat(path.join(gitDir, 'index.lock'))) throw new Error('index.lock');
    const retained = retainedWorkReason(row.path, gitDir);
    // Salvage keeps reflog-only commits as parents of the salvage commit.
    if (retained && !(row.disposition === 'salvage' && retained === 'unreachable reflog commits')) throw new Error(retained);
    const liveActive = activityReason(row.path, activity, { transcriptCutoffMs: Infinity });
    if (liveActive) throw new Error(liveActive);
    const files = inspectFiles(row.path);
    const registered = [...worktrees, ...inventory.repositories.filter(other => !samePath(other.primary, row.repo)).flatMap(other => other.worktrees)];
    const nested = [...files.nestedRepositories, ...registered
      .filter(tree => !samePath(tree.path, row.path) && isWithin(row.path, tree.path)).map(tree => tree.path)];
    const owner = readOwner(row.path);
    const validDone = hasValidDoneMark(owner, head, files.newestFileMs);
    const quietMs = (validDone ? (config.doneQuietHours ?? 2) : config.transcriptHours) * 3600000;
    const transcriptActive = activityReason(row.path, activity, { transcriptCutoffMs: activity.now - quietMs });
    if (transcriptActive) throw new Error(transcriptActive);
    if (files.newestFileMs !== null && files.newestFileMs >= activity.now - quietMs) throw new Error('recent files');
    if (row.disposition === 'clear' && (files.newestFileMs === null || files.newestFileMs > activity.now - config.idleDays * 86400000)) throw new Error('not idle');
    const currentStatus = status(row.path);
    if (row.disposition === 'salvage') {
      if (nested.length) throw new Error('nested repository');
      // Re-validate the reason against live HEAD and files (R8, R10).
      const cutoff = activity.now - (config.abandonDays ?? 14) * 86400000;
      const headMs = Number(git(row.path, 'log', '-1', '--format=%ct', 'HEAD').trim()) * 1000;
      const idle = files.newestFileMs !== null && files.newestFileMs <= cutoff && Number.isFinite(headMs) && headMs <= cutoff;
      if (row.reason === 'marked done' ? !validDone : !idle) throw new Error(`${row.reason} no longer holds`);
    }
    if (row.disposition === 'remove') {
      if (!row.mergeProof || row.mergeProof.head !== head) throw new Error('merge proof does not match HEAD');
      // An ancestry proof is re-read against the live base ref; a local default
      // branch can move between classification and removal.
      if (row.mergeProof.type === 'ancestry' &&
          git(row.path, 'rev-list', '--count', 'HEAD', '--not', row.mergeProof.ref, '--').trim() !== '0') throw new Error('merge proof no longer holds');
      if (nested.length) throw new Error('nested repository');
      if (currentStatus.ignored.length) throw new Error('ignored files');
      if (currentStatus.dirty.length) throw new Error('dirty');
    }
    // Incoming links can appear after the snapshot; this shallow scan is cheap,
    // so link-target membership is always read fresh before acting (R2).
    const current = { ...inventory, repositories: inventory.repositories.map(repo =>
      ({ ...repo, worktrees: samePath(repo.primary, row.repo) ? worktrees : repo.worktrees })) };
    const fresh = scanLinks(config, current);
    rememberLinks(fresh); linkFailures.push(...fresh.failures.filter(failure => !linkFailures.includes(failure)));
    if (linkFailures.length) throw new Error(`link scan failed: ${linkFailures.join('; ')}`);
    // A directory skipped as missing that exists again was never scanned.
    const reappeared = fresh.missing.filter(file => lstat(file));
    if (reappeared.length) throw new Error(`link scan failed: worktree directory reappeared: ${reappeared.join('; ')}`);
    // R2 protects targets found at ANY point in this run, except links whose
    // owning worktree was already completely removed earlier in this run.
    const activeTarget = [...trackedLinks.values()].some(link =>
      !removedTrees.some(removed => isWithin(removed, link.path)) && isWithin(row.path, link.target));
    if (activeTarget) throw new Error('link target');
    return nested;
  }

  // Topological order: process linking worktrees before the targets they point at
  // so dead child->parent node_modules symlink chains collapse in one run.
  const order = [];
  const visited = new Set(), visiting = new Set();
  function visit(index) {
    if (visited.has(index) || visiting.has(index)) return;
    visiting.add(index);
    const deps = rows[index].details?.removableIncomingLinks ?? [];
    for (const link of deps) {
      for (let other = 0; other < rows.length; other++) {
        if (other !== index && isWithin(rows[other].path, link.path)) visit(other);
      }
    }
    visiting.delete(index);
    visited.add(index);
    order.push(index);
  }
  for (let i = 0; i < rows.length; i++) visit(i);

  for (const index of order) {
    const row = rows[index];
    const result = { path: row.path, action: 'held', reason: row.reason,
      ...(row.mergeProof ? { mergeProof: row.mergeProof } : {}), ...(row.details?.owner ? { owner: row.details.owner } : {}) };
    outcomes[index] = result;
    if (!['clear', 'remove', 'salvage'].includes(row.disposition)) continue;
    const notes = []; let cleared = false;
    try {
      const nested = await recheck(row);
      for (const name of ['node_modules', '.next']) {
        const file = path.join(row.path, name);
        if (!lstat(file)) continue;
        // KTD7: check ignore and tracked contents separately; an ignored directory
        // can still contain a force-added tracked file. --no-index tests the
        // ignore rule even for tracked paths; ls-files below protects their data.
        try { git(row.path, 'check-ignore', '--no-index', '--quiet', '--', name); }
        catch (error) {
          if (error.status !== 1) throw error;
          notes.push(`${name}: not ignored; skipped`); continue;
        }
        if (git(row.path, 'ls-files', '-z', '--', name)) { notes.push(`${name}: tracked files; skipped`); continue; }
        if (nested.some(child => isWithin(file, child))) { notes.push(`${name}: nested repository; skipped`); continue; }
        deleteCache(file);
        cleared = true; notes.push(`${name}: cleared`);
      }
      if (row.disposition === 'clear') {
        result.action = cleared ? 'cleared' : 'held';
        result.reason = notes.join('; ') || 'no root caches to clear';
        continue;
      }
      // Clearing can take minutes; re-read per-row evidence before removing.
      if (cleared) await recheck(row);
      const foreign = foreignLink(row.path);
      if (foreign) {
        rememberLinks({ links: [foreign] });
        throw new Error(`foreign link: ${foreign.path}`);
      }
      if (row.disposition === 'salvage') {
        // KTD5: salvage and removal in the same row; no recheck after our own reset.
        result.salvage = salvage(row.path, { head: row.details.head, branch: row.details.branch, purpose: row.details.owner?.purpose ?? null,
          stateDir: options.stateDir ?? path.join(os.homedir(), '.claude', 'worktree-sweep'), now: options.now ?? Date.now() });
        result.salvage.repo = row.repo;
        notes.unshift(`salvaged to ${result.salvage.branch}`);
        // KTD5 / Astra F6: the link check runs again right before removal.
        const late = foreignLink(row.path);
        if (late) { rememberLinks({ links: [late] }); throw new Error(`foreign link after salvage: ${late.path}; salvaged to ${result.salvage.branch}`); }
      }
      let failure;
      try { await (options.removeWorktree ?? git)(row.repo, 'worktree', 'remove', row.path); }
      catch (error) { failure = error; }
      Object.assign(result, removalOutcome(row, failure));
      if (result.action === 'removed') removedTrees.push(row.path);
      if (notes.length) result.reason += `; ${notes.join('; ')}`;
    } catch (error) {
      result.reason = [error.message, ...notes].join('; ');
    }
  }
  if (options.prune) {
    const pruneRepos = new Set(rows.filter(r => r.reason === 'directory missing' || r.reason === 'prunable registration').map(r => r.repo));
    for (const repo of pruneRepos) {
      try { git(repo, 'worktree', 'prune'); }
      catch {}
    }
  }
  return outcomes;
}
