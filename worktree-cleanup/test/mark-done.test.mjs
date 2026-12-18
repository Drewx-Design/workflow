import assert from 'node:assert/strict';
import { spawnSync } from 'node:child_process';
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import test from 'node:test';
import { fixture, git } from './fixtures.mjs';
import { readOwner } from '../lib/owner.mjs';

const script = path.join(path.dirname(fileURLToPath(import.meta.url)), '..', 'mark-done.mjs');
const run = (args, env = {}) => spawnSync(process.execPath, [script, ...args], { encoding: 'utf8', env: { ...process.env, CLAUDE_CODE_SESSION_ID: '', CLAUDE_SESSION_ID: '', ...env } });

test('mark-done marks a worktree and prints one JSON line', t => {
  const f = fixture(t);
  const result = run([f.tree, '--note', 'merged elsewhere'], { CLAUDE_CODE_SESSION_ID: 'abc' });
  assert.equal(result.status, 0, result.stderr);
  const line = JSON.parse(result.stdout);
  assert.equal(line.status, 'marked');
  assert.equal(line.head, git(f.tree, 'rev-parse', 'HEAD'));
  assert.deepEqual({ by: readOwner(f.tree).done.by, note: readOwner(f.tree).done.note }, { by: 'abc', note: 'merged elsewhere' });
});

test('mark-done refuses the primary checkout and a non-worktree path, writing nothing', t => {
  const f = fixture(t);
  const primary = run([f.primary]);
  assert.equal(primary.status, 1);
  assert.match(primary.stderr, /primary checkout/);
  assert.equal(fs.existsSync(path.join(f.primary, '.git', 'sweep-owner.json')), false);
  const plain = path.join(f.dir, 'plain');
  fs.mkdirSync(plain);
  assert.equal(run([plain]).status, 1);
  assert.equal(run([]).status, 1);
});

test('mark-done without a session id records a manual mark', t => {
  const f = fixture(t);
  assert.equal(run([f.tree]).status, 0);
  assert.equal(readOwner(f.tree).done.by, 'manual');
});

test('mark-done accepts a tree spelled through a symlinked parent, as macOS /tmp is', t => {
  const f = fixture(t), alias = path.join(f.dir, 'alias');
  fs.symlinkSync(f.dir, alias, 'junction');
  const result = run([path.join(alias, 'trees', 'topic')]);
  assert.equal(result.status, 0, result.stderr);
  assert.equal(readOwner(f.tree).done.by, 'manual');
});
