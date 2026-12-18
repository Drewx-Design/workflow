import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import { fixture, git, write, age } from './fixtures.mjs';
import { markDone, writeOwner } from '../lib/owner.mjs';

async function run(f) { return (await import('../sweep.mjs')).runSweep(f.config, f.options); }
function candidate(report, f) { return report.results.find(row => row.path === f.tree); }
const DAY = 86400000;

// A commit whose author and committer dates are `days` old, then file mtimes aged to match.
function oldCommit(f, days) {
  const stamp = new Date(f.now - days * DAY).toISOString();
  process.env.GIT_AUTHOR_DATE = stamp; process.env.GIT_COMMITTER_DATE = stamp;
  try { write(path.join(f.tree, 'old.txt'), stamp); git(f.tree, 'add', '.'); git(f.tree, 'commit', '-m', 'old'); }
  finally { delete process.env.GIT_AUTHOR_DATE; delete process.env.GIT_COMMITTER_DATE; }
  age(f.tree, days, f.now);
}
function record(f) {
  writeOwner(f.tree, { createdAt: new Date(f.now - 30 * DAY).toISOString(), head: git(f.tree, 'rev-parse', 'HEAD'), branch: 'topic',
    creator: { kind: 'claude-session', sessionId: 's-1', transcriptPath: null, cwd: f.tree, command: 'git worktree add' }, purpose: 'try a thing' });
}

test('recorded and unrecorded unmerged trees idle 20 days are both abandoned for salvage', async t => {
  for (const recorded of [true, false]) {
    const f = fixture(t);
    oldCommit(f, 20);
    if (recorded) record(f);
    const row = candidate(await run(f), f);
    assert.deepEqual([row.disposition, row.reason], ['salvage', 'abandoned'], `recorded=${recorded}`);
    assert.equal(Boolean(row.details.owner), recorded);
  }
});

test('old files on a recent HEAD commit are not abandoned', async t => {
  const f = fixture(t);
  f.commit(); age(f.tree, 20, f.now);
  assert.equal(candidate(await run(f), f).reason, 'not merged');
});

test('a valid done mark salvages an unmerged tree; a moved HEAD makes it stale', async t => {
  const f = fixture(t);
  f.commit();
  markDone(f.tree, { now: f.now });
  assert.deepEqual([candidate(await run(f), f).disposition, candidate(await run(f), f).reason], ['salvage', 'marked done']);
  f.commit();
  const row = candidate(await run(f), f);
  assert.deepEqual([row.disposition, row.reason], ['hold', 'done mark stale']);
});

test('a done mark never overrides recent files, an open PR, a nested repository, a lock, or activity', async t => {
  const f = fixture(t, { github: true });
  f.commit(); markDone(f.tree, { now: f.now });
  write(path.join(f.tree, 'fresh.txt'));
  assert.equal(candidate(await run(f), f).reason, 'recent files');
  age(f.tree, 5, f.now);
  f.options.ghOutput = () => JSON.stringify([f.pr({ state: 'OPEN' })]);
  assert.equal(candidate(await run(f), f).reason, 'open PR');
  f.options.ghOutput = () => '[]';
  const nested = path.join(f.tree, 'inner'); fs.mkdirSync(nested); git(nested, 'init'); age(f.tree, 5, f.now);
  assert.equal(candidate(await run(f), f).reason, 'nested repository');
  fs.rmSync(nested, { recursive: true, force: true });
  git(f.primary, 'worktree', 'lock', f.tree);
  assert.equal(candidate(await run(f), f).reason, 'locked');
  git(f.primary, 'worktree', 'unlock', f.tree);
  f.transcript('claude', 1);
  assert.equal(candidate(await run(f), f).reason, 'transcript activity');
});

test('unreachable reflog commits do not stop a done-marked tree from salvage', async t => {
  const f = fixture(t);
  git(f.tree, 'checkout', '--detach', 'origin/main');
  f.commit();
  git(f.tree, 'checkout', '--detach', 'origin/main'); age(f.tree, 5, f.now);
  assert.equal(candidate(await run(f), f).reason, 'unreachable reflog commits');
  markDone(f.tree, { now: f.now });
  assert.equal(candidate(await run(f), f).disposition, 'salvage');
});

test('a stale done mark on a tree idle 20 days is abandoned', async t => {
  const f = fixture(t);
  markDone(f.tree, { now: f.now - 40 * DAY });
  oldCommit(f, 20);
  assert.deepEqual([candidate(await run(f), f).disposition, candidate(await run(f), f).reason], ['salvage', 'abandoned']);
});

test('a missing default branch blocks merged removal but not salvage of a done mark', async t => {
  const f = fixture(t);
  git(f.primary, 'symbolic-ref', '--delete', 'refs/remotes/origin/HEAD');
  f.commit();
  assert.match(candidate(await run(f), f).reason, /default branch/);
  markDone(f.tree, { now: f.now });
  assert.deepEqual([candidate(await run(f), f).disposition, candidate(await run(f), f).reason], ['salvage', 'marked done']);
});

test('a tree with no files is never abandoned', async t => {
  const f = fixture(t);
  oldCommit(f, 20);
  for (const name of fs.readdirSync(f.tree)) if (name !== '.git') fs.rmSync(path.join(f.tree, name), { recursive: true, force: true });
  const row = candidate(await run(f), f);
  assert.equal(row.details.newestFileMs, null);
  assert.equal(row.disposition, 'hold');
});

test('a done-marked merged clean tree is removed as merged and clean', async t => {
  const f = fixture(t);
  markDone(f.tree, { now: f.now });
  assert.deepEqual([candidate(await run(f), f).disposition, candidate(await run(f), f).reason], ['remove', 'merged and clean']);
});

test('a valid done mark uses doneQuietHours instead of the 72-hour window', async t => {
  const f = fixture(t);
  f.commit();
  const threeHoursAgo = new Date(f.now - 3 * 3600000);
  write(path.join(f.tree, 'work.txt'), 'done');
  fs.utimesSync(path.join(f.tree, 'work.txt'), threeHoursAgo, threeHoursAgo);
  markDone(f.tree, { now: f.now - 3 * 3600000 });
  f.transcript('claude', 3, f.tree);
  // 3h > default doneQuietHours (2h): eligible for salvage right away.
  assert.deepEqual([candidate(await run(f), f).disposition, candidate(await run(f), f).reason], ['salvage', 'marked done']);
  // 1h < doneQuietHours (2h): still held.
  f.transcript('claude', 1, f.tree);
  assert.equal(candidate(await run(f), f).reason, 'transcript activity');
});

test('abandonDays must be a positive number', async t => {
  const f = fixture(t);
  for (const abandonDays of [0, -1, 'x']) await assert.rejects(() => run({ ...f, config: { ...f.config, abandonDays } }), /abandonDays/);
});
