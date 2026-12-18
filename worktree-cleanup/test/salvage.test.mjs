import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import { fixture, git, write, age } from './fixtures.mjs';
import { markDone } from '../lib/owner.mjs';
import { salvage, reflogOnly } from '../lib/salvage.mjs';

async function apply(f) { return (await import('../sweep.mjs')).runSweep(f.config, { ...f.options, apply: true }); }
const row = (report, f) => report.results.find(r => r.path === f.tree);
const show = (f, ref) => git(f.primary, 'show', ref);
function prepare(f) { f.options.stateDir = path.join(f.dir, "state"); fs.mkdirSync(f.options.stateDir); return f; }

test('a done-marked dirty unmerged tree is salvaged with all its work, then removed with its branch kept', async t => {
  const f = prepare(fixture(t));
  const unmerged = f.commit();
  write(path.join(f.tree, 'src', 'file.txt'), 'edited\n');
  write(path.join(f.tree, 'new dir', 'café.txt'), 'untracked\n');
  write(path.join(f.tree, 'notes.local'), 'ignored notes\n');
  write(path.join(f.tree, 'node_modules', 'dep.js'), 'cache\n');
  age(f.tree, 5, f.now); markDone(f.tree, { now: f.now });
  const result = row(await apply(f), f);
  assert.equal(result.action, 'removed', result.reason);
  const { branch, commit, filesDir } = result.salvage;
  assert.match(branch, /^salvage\/\d{4}-\d{2}-\d{2}\/topic-[0-9a-f]{4}$/);
  assert.equal(git(f.primary, 'rev-parse', `refs/heads/${branch}`), commit);
  assert.equal(show(f, `${commit}:src/file.txt`).trim(), 'edited');
  assert.equal(show(f, `${commit}:new dir/café.txt`).trim(), 'untracked');
  assert.equal(fs.readFileSync(path.join(filesDir, 'ignored', 'notes.local'), 'utf8'), 'ignored notes\n');
  assert.equal(git(f.primary, 'merge-base', '--is-ancestor', unmerged, commit), '');
  assert.equal(fs.existsSync(f.tree), false);
  assert.equal(git(f.primary, 'rev-parse', 'refs/heads/topic'), unmerged);
});

test('reflog-only commits become parents of the salvage commit', async t => {
  const f = prepare(fixture(t));
  git(f.tree, 'checkout', '--detach', 'origin/main');
  const orphan = f.commit();
  git(f.tree, 'checkout', '--detach', 'origin/main');
  write(path.join(f.tree, 'node_modules', 'dep.js'));
  age(f.tree, 5, f.now); markDone(f.tree, { now: f.now });
  const result = row(await apply(f), f);
  assert.equal(result.action, 'removed', result.reason);
  assert.equal(git(f.primary, 'merge-base', '--is-ancestor', orphan, result.salvage.commit), '');
});

test('long paths survive salvage, cache clearing, and non-force worktree removal', async t => {
  const f = prepare(fixture(t)), nested = Array(6).fill('directory-name-long-enough-for-windows-paths').join('/');
  const relative = `${nested}/saved.txt`, file = path.join(f.tree, relative);
  assert.ok(file.length > 260);
  write(file, 'long-path work\n');
  write(path.join(f.tree, 'node_modules', nested, 'cache.txt'));
  // The sweep must supply its own Git-for-Windows option, even if this repo disables it.
  if (process.platform === 'win32') git(f.primary, 'config', 'core.longpaths', 'false');
  age(f.tree, 5, f.now); markDone(f.tree, { now: f.now });
  const result = row(await apply(f), f);
  assert.equal(result.action, 'removed', result.reason);
  assert.equal(show(f, `${result.salvage.commit}:${relative}`), 'long-path work');
  assert.equal(fs.existsSync(f.tree), false);
});

test('salvage runs in a repository with no default branch', async t => {
  const f = prepare(fixture(t));
  git(f.primary, 'symbolic-ref', '--delete', 'refs/remotes/origin/HEAD');
  f.commit(); markDone(f.tree, { now: f.now });
  const result = row(await apply(f), f);
  assert.equal(result.action, 'removed', result.reason);
  assert.ok(result.salvage.branch);
});

test('a file touched between classification and recheck holds the tree untouched', async t => {
  const f = prepare(fixture(t));
  f.commit(); markDone(f.tree, { now: f.now });
  let reads = 0;
  f.options.processes = () => { if (++reads > 1) write(path.join(f.tree, 'late.txt')); return []; };
  const result = row(await apply(f), f);
  assert.equal(result.action, 'held');
  assert.match(result.reason, /recent files|marked done no longer holds/);
  assert.equal(result.salvage, undefined);
  assert.ok(fs.existsSync(path.join(f.tree, 'late.txt')));
});

test('a write landing after the capture stops salvage before reset and keeps the file', t => {
  const f = prepare(fixture(t));
  f.commit();
  const head = git(f.tree, 'rev-parse', 'HEAD');
  assert.throws(() => salvage(f.tree, { head, stateDir: f.options.stateDir, now: f.now,
    beforeReset: () => write(path.join(f.tree, 'late.txt'), 'late\n') }), /capture incomplete/);
  assert.equal(fs.readFileSync(path.join(f.tree, 'late.txt'), 'utf8'), 'late\n');
});

test('a taken salvage branch name gets a numbered suffix', t => {
  const f = prepare(fixture(t));
  f.commit();
  const head = git(f.tree, 'rev-parse', 'HEAD');
  const first = salvage(f.tree, { head, stateDir: f.options.stateDir, now: f.now });
  const second = salvage(f.tree, { head, stateDir: f.options.stateDir, now: f.now });
  assert.equal(second.branch, `${first.branch}-2`);
});

test('salvage refuses a HEAD that moved since classification', t => {
  const f = prepare(fixture(t));
  const head = git(f.tree, 'rev-parse', 'HEAD');
  f.commit();
  assert.throws(() => salvage(f.tree, { head, stateDir: f.options.stateDir, now: f.now }), /HEAD changed/);
  assert.equal(git(f.primary, 'for-each-ref', 'refs/heads/salvage'), '');
});

test('git refusing removal leaves the tree registered and the salvage branch in place', async t => {
  const f = prepare(fixture(t));
  f.commit(); markDone(f.tree, { now: f.now });
  f.options.removeWorktree = () => { throw new Error('simulated refusal'); };
  const result = row(await apply(f), f);
  assert.equal(result.action, 'intact', result.reason);
  assert.match(result.reason, /simulated refusal/);
  assert.equal(git(f.primary, 'rev-parse', `refs/heads/${result.salvage.branch}`), result.salvage.commit);
});

test('a nested repository holds a done-marked tree before any change', async t => {
  const f = prepare(fixture(t));
  f.commit();
  const inner = path.join(f.tree, 'inner'); fs.mkdirSync(inner); git(inner, 'init');
  write(path.join(inner, 'f.txt')); age(f.tree, 5, f.now); markDone(f.tree, { now: f.now });
  const result = row(await apply(f), f);
  assert.equal(result.reason, 'nested repository');
  assert.equal(git(f.primary, 'for-each-ref', 'refs/heads/salvage'), '');
  assert.ok(fs.existsSync(path.join(inner, 'f.txt')));
});

test('an untracked file written after the listing survives and the tree is not reported clean', t => {
  const f = prepare(fixture(t));
  f.commit();
  write(path.join(f.tree, 'new dir', 'saved.txt'), 'saved\n');
  const head = git(f.tree, 'rev-parse', 'HEAD');
  assert.throws(() => salvage(f.tree, { head, stateDir: f.options.stateDir, now: f.now,
    beforeClean: () => write(path.join(f.tree, 'new dir', 'late.txt'), 'late\n') }), /not clean after salvage/);
  assert.equal(fs.readFileSync(path.join(f.tree, 'new dir', 'late.txt'), 'utf8'), 'late\n');
  assert.equal(fs.existsSync(path.join(f.tree, 'new dir', 'saved.txt')), false);
});

test('skip-worktree and assume-unchanged entries are refused before any change', t => {
  const f = prepare(fixture(t));
  f.commit();
  const head = git(f.tree, 'rev-parse', 'HEAD');
  for (const flag of ['--skip-worktree', '--assume-unchanged']) {
    git(f.tree, 'update-index', flag, 'src/file.txt');
    assert.throws(() => salvage(f.tree, { head, stateDir: f.options.stateDir, now: f.now }), /hidden index entries/, flag);
    git(f.tree, 'update-index', flag.replace('--', '--no-'), 'src/file.txt');
  }
  assert.equal(git(f.primary, 'for-each-ref', 'refs/heads/salvage'), '');
});

test('staged content and force-added ignored files are preserved (Astra F1)', t => {
  const f = prepare(fixture(t));
  f.commit();
  write(path.join(f.tree, 'src', 'file.txt'), 'staged version\n');
  git(f.tree, 'add', 'src/file.txt');
  write(path.join(f.tree, 'src', 'file.txt'), 'working version\n');
  write(path.join(f.tree, 'notes.local'), 'forced\n');
  git(f.tree, 'add', '-f', 'notes.local');
  const head = git(f.tree, 'rev-parse', 'HEAD');
  const result = salvage(f.tree, { head, stateDir: f.options.stateDir, now: f.now });
  assert.equal(git(f.primary, 'show', `${result.commit}:src/file.txt`).trim(), 'working version');
  assert.equal(git(f.primary, 'show', `${result.commit}:notes.local`).trim(), 'forced');
  const parents = git(f.primary, 'rev-list', '--parents', '-n', '1', result.commit).split(' ').slice(1);
  assert.ok(parents.some(p => git(f.primary, 'show', `${p}:src/file.txt`).trim() === 'staged version'), 'staged version kept as a parent');
  assert.equal(git(f.tree, 'status', '--porcelain', '--ignored', '--untracked-files=all').split('\n').filter(l => l && !l.includes('node_modules')).join(''), '');
});

test('the same path salvaged twice in one day never shares a files folder (Astra F2)', t => {
  const f = prepare(fixture(t));
  write(path.join(f.tree, 'notes.local'), 'first\n');
  const first = salvage(f.tree, { head: git(f.tree, 'rev-parse', 'HEAD'), stateDir: f.options.stateDir, now: f.now });
  write(path.join(f.tree, 'notes.local'), 'second\n');
  const second = salvage(f.tree, { head: git(f.tree, 'rev-parse', 'HEAD'), stateDir: f.options.stateDir, now: f.now });
  assert.notEqual(first.filesDir, second.filesDir);
  assert.equal(fs.readFileSync(path.join(first.filesDir, 'ignored', 'notes.local'), 'utf8'), 'first\n');
  assert.equal(fs.readFileSync(path.join(second.filesDir, 'ignored', 'notes.local'), 'utf8'), 'second\n');
});

test('a late edit to an already-listed untracked file keeps its new content (Astra F3)', t => {
  const f = prepare(fixture(t));
  write(path.join(f.tree, 'saved.txt'), 'A\n');
  const result = salvage(f.tree, { head: git(f.tree, 'rev-parse', 'HEAD'), stateDir: f.options.stateDir, now: f.now,
    beforeClean: () => write(path.join(f.tree, 'saved.txt'), 'B\n') });
  assert.equal(fs.readFileSync(path.join(result.filesDir, 'untracked', 'saved.txt'), 'utf8'), 'B\n');
  assert.equal(git(f.primary, 'show', `${result.commit}:saved.txt`).trim(), 'A');
});

test('a failed reflog read throws instead of reading as empty (Astra F4)', t => {
  const f = prepare(fixture(t));
  const plain = path.join(f.dir, 'not-a-repo'); fs.mkdirSync(plain);
  assert.throws(() => reflogOnly(plain));
});

test('repository hooks do not run during salvage (Astra F6)', t => {
  const f = prepare(fixture(t));
  const hooks = path.join(git(f.primary, 'rev-parse', '--absolute-git-dir'), 'hooks');
  fs.mkdirSync(hooks, { recursive: true });
  fs.writeFileSync(path.join(hooks, 'post-checkout'), '#!/bin/sh\necho ran > hook-ran.txt\n', { mode: 0o755 });
  write(path.join(f.tree, 'untracked.txt'));
  salvage(f.tree, { head: git(f.tree, 'rev-parse', 'HEAD'), stateDir: f.options.stateDir, now: f.now });
  assert.equal(fs.existsSync(path.join(f.tree, 'hook-ran.txt')), false);
});

test('an ignored folder named untracked never collides with moved untracked files (Astra delta P1)', async t => {
  const f = prepare(fixture(t));
  const exclude = path.join(git(f.primary, 'rev-parse', '--path-format=absolute', '--git-common-dir').trim(), 'info', 'exclude');
  fs.mkdirSync(path.dirname(exclude), { recursive: true }); fs.appendFileSync(exclude, '/untracked/\n');
  write(path.join(f.tree, 'untracked', 'saved.txt'), 'ignored copy\n');
  write(path.join(f.tree, 'saved.txt'), 'untracked copy\n');
  age(f.tree, 5, f.now); markDone(f.tree, { now: f.now });
  const result = row(await apply(f), f);
  assert.equal(result.action, 'removed', result.reason);
  const { filesDir } = result.salvage;
  assert.equal(fs.readFileSync(path.join(filesDir, 'ignored', 'untracked', 'saved.txt'), 'utf8'), 'ignored copy\n');
  assert.equal(fs.readFileSync(path.join(filesDir, 'untracked', 'saved.txt'), 'utf8'), 'untracked copy\n');
});
