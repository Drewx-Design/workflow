import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import { fixture, git } from './fixtures.mjs';
import { OWNER_FILE, adminDir, readOwner, writeOwner, markDone } from '../lib/owner.mjs';

const record = tree => ({ createdAt: '2026-11-10T00:00:00.000Z', head: git(tree, 'rev-parse', 'HEAD'), branch: 'topic',
  creator: { kind: 'claude-session', sessionId: 's-1', transcriptPath: null, cwd: tree, command: 'git worktree add' }, purpose: 'fix the thing' });

test('an owner record round-trips through the admin directory and stays out of git status', t => {
  const f = fixture(t);
  writeOwner(f.tree, record(f.tree));
  const read = readOwner(f.tree);
  assert.equal(read.purpose, 'fix the thing');
  assert.equal(read.creator.sessionId, 's-1');
  assert.equal(read.version, 1);
  assert.equal(path.resolve(read.path), path.resolve(f.tree));
  assert.ok(fs.existsSync(path.join(adminDir(f.tree), OWNER_FILE)));
  assert.equal(git(f.tree, 'status', '--porcelain', '--ignored'), '');
});

test('a record bound to another path, malformed JSON, or an unknown version reads as no owner', t => {
  const f = fixture(t);
  const file = path.join(adminDir(f.tree), OWNER_FILE);
  writeOwner(f.tree, record(f.tree));
  const stored = JSON.parse(fs.readFileSync(file, 'utf8'));
  fs.writeFileSync(file, JSON.stringify({ ...stored, path: path.join(f.dir, 'elsewhere') }));
  assert.equal(readOwner(f.tree), null);
  fs.writeFileSync(file, '{not json');
  assert.equal(readOwner(f.tree), null);
  fs.writeFileSync(file, JSON.stringify({ ...stored, version: 2 }));
  assert.equal(readOwner(f.tree), null);
  fs.rmSync(file);
  assert.equal(readOwner(f.tree), null);
});

test('the primary checkout cannot carry an owner record', t => {
  const f = fixture(t);
  assert.throws(() => writeOwner(f.primary, record(f.primary)), /primary checkout/);
  assert.throws(() => markDone(f.primary), /primary checkout/);
  assert.equal(fs.existsSync(path.join(f.primary, '.git', OWNER_FILE)), false);
});

test('removing the worktree removes its record, and a new worktree at the same path starts ownerless', t => {
  const f = fixture(t);
  writeOwner(f.tree, record(f.tree));
  const dir = adminDir(f.tree);
  git(f.primary, 'worktree', 'remove', f.tree);
  assert.equal(fs.existsSync(dir), false);
  git(f.primary, 'worktree', 'add', '-b', 'again', f.tree);
  assert.equal(readOwner(f.tree), null);
});

test('markDone binds the mark to the current HEAD and a re-mark replaces it', t => {
  const f = fixture(t);
  writeOwner(f.tree, record(f.tree));
  const first = markDone(f.tree, { by: 's-2', note: 'shipped', now: Date.parse('2026-11-10T01:00:00Z') });
  assert.deepEqual(first.done, { at: '2026-11-10T01:00:00.000Z', head: git(f.tree, 'rev-parse', 'HEAD'), by: 's-2', note: 'shipped' });
  assert.equal(readOwner(f.tree).purpose, 'fix the thing');
  const head = f.commit();
  markDone(f.tree, { now: Date.parse('2026-11-10T02:00:00Z') });
  assert.deepEqual(readOwner(f.tree).done, { at: '2026-11-10T02:00:00.000Z', head, by: 'manual', note: null });
});

test('markDone on an unrecorded worktree creates a minimal record with an unknown creator', t => {
  const f = fixture(t);
  markDone(f.tree, { now: Date.parse('2026-11-10T01:00:00Z') });
  const read = readOwner(f.tree);
  assert.equal(read.creator.kind, 'unknown');
  assert.equal(read.branch, 'topic');
  assert.equal(read.done.head, git(f.tree, 'rev-parse', 'HEAD'));
});
