import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { createHash } from 'node:crypto';
import { execFileSync } from 'node:child_process';
import { allowedIgnored } from './classify.mjs';
import { gitPlatformArgs } from './platform.mjs';

// KTD6: the 2026-11-09 one-time salvage (270 trees, 0 lost), ported unchanged in
// substance. Everything destructive happens only after the tree's full content is
// on a verified salvage commit, and only to content that commit holds.
const FLAGS = ['--no-optional-locks', '-c', 'core.fsmonitor=false', '-c', 'gc.auto=0', '-c', 'gc.reflogExpire=never',
  '-c', 'gc.reflogExpireUnreachable=never', '-c', 'core.quotepath=false',
  // Repository hooks never run during salvage (Astra F6: a post-checkout hook made a link).
  '-c', `core.hooksPath=${path.join(os.tmpdir(), 'worktree-salvage-no-hooks')}`];

function run(tree, args, { index, input } = {}) {
  const env = Object.fromEntries(Object.entries(process.env).filter(([key]) => !key.toUpperCase().startsWith('GIT_')));
  Object.assign(env, { GIT_OPTIONAL_LOCKS: '0', GIT_TERMINAL_PROMPT: '0' }, index ? { GIT_INDEX_FILE: index } : {});
  return execFileSync('git', [...FLAGS, ...gitPlatformArgs, '-C', tree, ...args], {
    encoding: 'utf8', timeout: 600000, maxBuffer: 256 * 1024 * 1024, windowsHide: true, env,
    input, stdio: [input === undefined ? 'ignore' : 'pipe', 'pipe', 'pipe'],
  });
}

const entries = text => text.split('\0').filter(Boolean);

/** Ignored items that are not rebuildable caches; they are moved, never deleted. */
export function leftovers(tree) {
  return entries(run(tree, ['status', '--porcelain', '-z', '--no-renames', '--ignored=matching', '--untracked-files=normal']))
    .filter(entry => entry.startsWith('!! ')).map(entry => entry.slice(3)).filter(item => !allowedIgnored(item));
}

export function reflogOnly(tree) {
  let reflog;
  // A failed read is unknown evidence and must hold, never read as empty (Astra F4).
  reflog = run(tree, ['reflog', '--format=%H', 'HEAD']).trim();
  if (!reflog) return [];
  const lost = new Set(run(tree, ['rev-list', '--stdin', '--not', '--branches', '--tags', '--remotes'], { input: reflog + '\n' }).split(/\s+/).filter(Boolean));
  return [...new Set(reflog.split(/\s+/).filter(sha => lost.has(sha)))];
}

// Against the temporary index: a Y-column change or an untracked entry is content
// the capture does not hold. The X column (temp index vs HEAD) is the capture itself.
function gaps(tree, index) {
  return entries(run(tree, ['status', '--porcelain', '-z', '--no-renames', '--untracked-files=all'], { index }))
    .filter(entry => entry.length > 3 && (entry[1] !== ' ' || entry.startsWith('??')));
}

function localDate(now) {
  const d = new Date(now);
  return [d.getFullYear(), String(d.getMonth() + 1).padStart(2, '0'), String(d.getDate()).padStart(2, '0')].join('-');
}

/**
 * Salvage one worktree to refs/heads/salvage/<date>/<slug>, move its ignored
 * leftovers to <stateDir>/salvage/<date>/files/<slug>/, and leave it clean at its
 * own HEAD so a non-force `git worktree remove` can follow. Throws before any
 * change when the capture would be incomplete.
 */
export function salvage(tree, { head, branch = null, purpose = null, stateDir, now = Date.now(), beforeReset = null, beforeClean = null }) {
  const date = localDate(now), base = `${path.basename(tree)}-${createHash('sha1').update(path.resolve(tree).toLowerCase()).digest('hex').slice(0, 4)}`;
  if (run(tree, ['rev-parse', 'HEAD']).trim() !== head) throw new Error('worktree identity or HEAD changed');
  // Sparse trees hide skip-worktree files from add -A; the 11-09 salvage held them too.
  // Check the index itself: skip-worktree (sparse checkout or update-index) shows as
  // S, assume-unchanged as a lowercase tag under -v. add -A cannot see either's changes.
  if (entries(run(tree, ['ls-files', '-v', '-z'])).some(entry => /^(?:S|[a-z]) /.test(entry))) throw new Error('hidden index entries (skip-worktree or assume-unchanged)');
  const lost = reflogOnly(tree), left = leftovers(tree);
  const temp = fs.mkdtempSync(path.join(os.tmpdir(), 'worktree-salvage-')), index = path.join(temp, 'index');
  try {
    // Astra F1: start from a copy of the real index, so force-added and staged
    // files are captured, and keep the staged version itself as a parent commit.
    const realIndex = path.join(run(tree, ['rev-parse', '--absolute-git-dir']).trim(), 'index');
    let staged = null;
    if (fs.existsSync(realIndex)) {
      const copy = path.join(temp, 'index-staged');
      fs.copyFileSync(realIndex, copy); fs.copyFileSync(realIndex, index);
      const stagedTree = run(tree, ['write-tree'], { index: copy }).trim();
      if (stagedTree !== run(tree, ['rev-parse', `${head}^{tree}`]).trim()) {
        staged = run(tree, ['commit-tree', stagedTree, '-p', head], { input: `salvage ${date}: staged index of ${tree}\n` }).trim();
      }
    } else run(tree, ['read-tree', head], { index });
    run(tree, ['add', '-A'], { index });
    const snapshot = run(tree, ['write-tree'], { index }).trim();
    const missing = gaps(tree, index);
    if (missing.length) throw new Error(`capture incomplete: ${JSON.stringify(missing.slice(0, 3))}`);
    if (run(tree, ['diff-tree', '-r', head, snapshot]).split('\n').some(line => line.split(' ')[1] === '160000')) {
      throw new Error('nested repository/submodule content would not be captured');
    }
    let slug = base, name = `salvage/${date}/${slug}`;
    for (let n = 2; refExists(tree, name); n++) { slug = `${base}-${n}`; name = `salvage/${date}/${slug}`; }
    const message = [`salvage ${date}: ${tree}`, '', `branch: ${branch ?? '(detached)'}`, `head: ${head}`,
      `purpose: ${purpose ?? '(unknown)'}`, `reflog-only commits: ${lost.length}`, `staged index commit: ${staged ?? 'none (index matched HEAD)'}`, `leftovers moved: ${left.length ? left.join(', ') : 'none'}`, ''].join('\n');
    const parents = [head, ...lost.filter(sha => sha !== head), ...(staged ? [staged] : [])].flatMap(sha => ['-p', sha]);
    const commit = run(tree, ['commit-tree', snapshot, ...parents], { input: message }).trim();
    run(tree, ['update-ref', `refs/heads/${name}`, commit, '0'.repeat(40)]);
    if (run(tree, ['rev-parse', `refs/heads/${name}`]).trim() !== commit) throw new Error('salvage branch did not record the commit');

    // Astra F2: the files folder is allocated exclusively, never shared with another salvage.
    const filesRoot = path.join(stateDir, 'salvage', date, 'files');
    fs.mkdirSync(filesRoot, { recursive: true });
    let filesDir = path.join(filesRoot, slug);
    for (let n = 2; ; n++) {
      try { fs.mkdirSync(filesDir); break; }
      catch (error) { if (error.code !== 'EEXIST') throw error; filesDir = path.join(filesRoot, `${slug}-${n}`); }
    }
    const moved = [];
    const move = (item, prefix = '') => {
      const rel = item.replace(/\/$/, ''), source = path.join(tree, rel), target = path.join(filesDir, prefix, rel);
      fs.mkdirSync(path.dirname(target), { recursive: true });
      // A rename onto an existing path replaces it; refuse instead of losing saved files.
      if (fs.lstatSync(target, { throwIfNoEntry: false })) throw new Error(`moving files stopped at ${item}: ${target} already exists; already moved to ${filesDir}: ${JSON.stringify(moved)}; salvage branch ${name}`);
      try { fs.renameSync(source, target); }
      catch (error) { throw new Error(`moving files stopped at ${item}: ${error.message}; already moved to ${filesDir}: ${JSON.stringify(moved)}; salvage branch ${name}`); }
      moved.push(prefix ? `${prefix}/${rel}` : rel);
    };
    // Each kind of moved file has its own subtree, so names never collide (Astra delta P1).
    for (const item of left) move(item, 'ignored');

    // Second gate (GLM F1): nothing changed since the capture, then reset only to
    // the tree's own HEAD, and delete only untracked files the salvage tree holds.
    beforeReset?.(); // test seam: simulate a write landing after the capture
    const late = gaps(tree, index);
    if (late.length) throw new Error(`capture incomplete: changed after capture: ${JSON.stringify(late.slice(0, 3))}`);
    run(tree, ['checkout', '--detach', '--force', 'HEAD']);
    const saved = new Set(entries(run(tree, ['ls-tree', '-r', '-z', '--name-only', snapshot])));
    const untracked = entries(run(tree, ['status', '--porcelain', '-z', '--no-renames', '--untracked-files=all']))
      .filter(entry => entry.startsWith('?? ')).map(entry => entry.slice(3));
    const unsaved = untracked.filter(file => !saved.has(file));
    if (unsaved.length) throw new Error(`capture incomplete: not in salvage tree: ${JSON.stringify(unsaved.slice(0, 3))}`);
    // Move, never delete, the verified untracked files (Astra F3): a late edit to one
    // is kept with its new content; a file written after the listing stays, and git
    // then refuses the non-force removal.
    beforeClean?.(); // test seam: simulate a write landing after the listing
    for (const file of untracked) move(file, 'untracked');
    pruneEmpty(tree, untracked);
    // Files the real index tracked but HEAD ignores are ignored after the reset; they
    // are in the salvage tree, and move out too.
    for (const item of leftovers(tree)) move(item, 'after-reset');
    const rest = run(tree, ['status', '--porcelain', '--untracked-files=normal']).trim(), stray = leftovers(tree);
    if (rest || stray.length) throw new Error(`not clean after salvage: ${rest.slice(0, 200)} ${JSON.stringify(stray.slice(0, 5))}`);
    if (!moved.length) fs.rmdirSync(filesDir);
    return { branch: name, commit, moved, filesDir: moved.length ? filesDir : null };
  } finally { fs.rmSync(temp, { recursive: true, force: true }); }
}

// Remove directories left empty by the deletions above, deepest first, never the root.
function pruneEmpty(tree, files) {
  const dirs = new Set();
  for (const file of files) for (let dir = path.dirname(file); dir && dir !== '.'; dir = path.dirname(dir)) dirs.add(dir);
  for (const dir of [...dirs].sort((a, b) => b.length - a.length)) {
    const full = path.join(tree, dir);
    try { if (!fs.readdirSync(full).length) fs.rmdirSync(full); } catch {}
  }
}

function refExists(tree, name) {
  try { run(tree, ['rev-parse', '--verify', '--quiet', `refs/heads/${name}`]); return true; }
  catch (error) { if (error.status === 1) return false; throw error; }
}
