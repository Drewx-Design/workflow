import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import { fixture, git } from './fixtures.mjs';

test('discovery deduplicates common git directories and includes uncovered registered trees', async t => {
  const f = fixture(t);
  f.config.roots = [f.primary, path.dirname(f.primary), f.tree];
  const { discover } = await import('../lib/discover.mjs');
  const inventory = discover(f.config);
  assert.equal(inventory.repositories.length, 1);
  assert.equal(inventory.repositories[0].worktrees.length, 2);
  assert.equal(inventory.repositories[0].defaultBranch, 'main');
  f.config.roots = [f.primary];
  assert.deepEqual(discover(f.config).uncovered, [f.tree]);
});

test('discovery finds nested repos within bounded depth without following directory links', async t => {
  const f = fixture(t);
  const root = path.join(f.dir, 'search'), nested = path.join(root, 'one', 'two', 'repo');
  fs.mkdirSync(path.dirname(nested), { recursive: true });
  git(f.dir, 'clone', f.remote, nested);
  fs.symlinkSync(f.primary, path.join(root, 'linked'), 'junction');
  const { discover } = await import('../lib/discover.mjs');
  const inventory = discover({ ...f.config, roots: [root] });
  assert.equal(inventory.repositories.length, 1);
  assert.equal(inventory.repositories[0].primary, nested);
});

test('case normalization is insensitive on Windows/default macOS and preserves path boundaries', async () => {
  const { normalizePath, isWithin } = await import('../lib/discover.mjs');
  const root = path.resolve('Example');
  for (const platform of ['win32', 'darwin']) {
    assert.equal(normalizePath(root.toUpperCase(), platform), normalizePath(root.toLowerCase(), platform));
    assert.equal(isWithin(root, path.join(root, 'child').toUpperCase(), platform), true);
    assert.equal(isWithin(root, root + '-other', platform), false);
  }
});

for (const operation of ['readdirSync', 'lstatSync']) for (const code of ['EPERM', 'EACCES']) {
  test(`discovery warns on ${operation} ${code} and continues to sibling repositories`, async t => {
    const f = fixture(t), root = path.dirname(f.primary), denied = path.join(root, 'denied');
    fs.mkdirSync(denied);
    const original = fs[operation];
    const mock = t.mock.method(fs, operation, function (file, ...args) {
      if (file === denied) throw Object.assign(new Error('permission denied'), { code, path: denied });
      return original.call(this, file, ...args);
    });
    const { discover } = await import('../lib/discover.mjs');
    const inventory = discover({ ...f.config, roots: [root] });
    mock.mock.restore();
    assert.deepEqual(inventory.failures, []);
    assert.equal(inventory.repositories.length, 1);
    assert.ok(inventory.warnings.some(warning => warning.includes(denied) && warning.includes(code)));
  });
}

test('discovery warns when a listed child vanishes, but a missing configured root fails', async t => {
  const f = fixture(t), root = path.dirname(f.primary), vanished = path.join(root, 'vanished');
  fs.mkdirSync(vanished);
  const readdir = fs.readdirSync;
  const mock = t.mock.method(fs, 'readdirSync', function (file, ...args) {
    const entries = readdir.call(this, file, ...args);
    if (file === root) fs.rmdirSync(vanished);
    return entries;
  });
  const { discover } = await import('../lib/discover.mjs');
  const inventory = discover({ ...f.config, roots: [root] });
  mock.mock.restore();
  assert.deepEqual(inventory.failures, []);
  assert.ok(inventory.warnings.some(warning => warning.includes(vanished) && warning.includes('ENOENT')));
  assert.equal(inventory.repositories.length, 1);
  assert.ok(discover({ ...f.config, roots: [vanished] }).failures.some(failure => failure.includes('ENOENT')));
});

test('a copy of a removed worktree warns with a fix hint without holding sibling repositories', async t => {
  const f = fixture(t), root = path.join(f.dir, 'search'), copy = path.join(root, 'copy');
  fs.mkdirSync(root);
  fs.cpSync(f.tree, copy, { recursive: true });
  git(f.primary, 'worktree', 'remove', f.tree);
  const { discover } = await import('../lib/discover.mjs');
  const inventory = discover({ ...f.config, roots: [root, f.primary] });
  assert.deepEqual(inventory.failures, []);
  const [warning, ...rest] = inventory.warnings;
  assert.equal(rest.length, 0);
  assert.ok(warning.includes(copy) && warning.includes('no longer exists') && warning.includes('.git.orphan'));
  const target = path.resolve(copy, fs.readFileSync(path.join(copy, '.git'), 'utf8').trim().slice('gitdir: '.length));
  assert.ok(warning.endsWith(`Its .git file points to ${target}, which no longer exists: probably a copy of a removed worktree. Rename its .git file (for example to .git.orphan) to unblock the sweep; no files are lost.`));
  fs.renameSync(path.join(copy, '.git'), path.join(copy, '.git.orphan'));
  assert.deepEqual(discover({ ...f.config, roots: [root, f.primary] }).warnings, []);
});
