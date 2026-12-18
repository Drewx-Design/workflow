import assert from 'node:assert/strict';
import { spawnSync } from 'node:child_process';
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import test from 'node:test';
import { fixture, write, contents, git } from './fixtures.mjs';

const cli = fileURLToPath(new URL('../sweep.mjs', import.meta.url));
test('CLI --apply loads config and removes only the temporary eligible worktree', t => {
  const f = fixture(t), config = path.join(f.dir, 'config.json');
  write(config, JSON.stringify(f.config));
  const result = spawnSync(process.execPath, [cli, '--apply', '--config', config], {
    encoding: 'utf8', env: { ...process.env, HOME: f.home, USERPROFILE: f.home },
  });
  assert.equal(result.status, 0, result.stdout + result.stderr);
  assert.match(result.stdout, /removed\t/);
  assert.equal(fs.existsSync(f.tree), false);
  assert.equal(git(f.primary, 'rev-parse', 'topic'), git(f.primary, 'rev-parse', 'HEAD'));
});

test('CLI reports missing config with nonzero exit', t => {
  const f = fixture(t);
  const result = spawnSync(process.execPath, [cli, '--config', path.join(f.dir, 'missing.json')], { encoding: 'utf8' });
  assert.equal(result.status, 1); assert.match(result.stderr, /config/i);
});

test('CLI dry run prints a disposition and reason per tree without mutation; default config works', t => {
  const f = fixture(t), config = path.join(f.home, '.claude', 'worktree-sweep', 'config.json');
  write(config, JSON.stringify(f.config));
  const before = contents(f.tree), registrations = git(f.primary, 'worktree', 'list', '--porcelain');
  const env = { ...process.env, HOME: f.home, USERPROFILE: f.home };
  for (const args of [['--config', config], []]) {
    const result = spawnSync(process.execPath, [cli, ...args], { encoding: 'utf8', env });
    assert.equal(result.status, 0, result.stdout + result.stderr);
    assert.match(result.stdout, /remove\t.*\tmerged and clean/);
    assert.match(result.stdout, /protected\t.*\tprimary checkout/);
  }
  assert.deepEqual(contents(f.tree), before);
  assert.equal(git(f.primary, 'worktree', 'list', '--porcelain'), registrations);
  fs.unlinkSync(path.join(f.transcriptRoots.codex, 'records.jsonl'));
  const failed = spawnSync(process.execPath, [cli], { encoding: 'utf8', env });
  assert.equal(failed.status, 1); assert.match(failed.stdout, /FAILURE.*transcript/);
});
