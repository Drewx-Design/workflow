import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import { fixture, git, write, age, contents } from './fixtures.mjs';

// Dynamic imports keep every behavior visible in the pre-implementation receipt.
async function run(f) { return (await import('../sweep.mjs')).runSweep(f.config, f.options); }
function candidate(run, f) { return run.results.find(row => row.path === f.tree); }

test('unreachable HEAD reflog commits hold a detached tree and survive apply', async t => {
  const f = fixture(t);
  git(f.tree, 'checkout', '--detach', 'origin/main');
  const unique = f.commit();
  git(f.tree, 'checkout', '--detach', 'origin/main'); age(f.tree, 20, f.now);
  write(path.join(f.tree, 'node_modules', 'keep'));
  const row = candidate(await (await import('../sweep.mjs')).runSweep(f.config, { ...f.options, apply: true }), f);
  assert.equal(row.action, 'held'); assert.equal(row.reason, 'unreachable reflog commits');
  assert.ok(fs.existsSync(path.join(f.tree, 'node_modules', 'keep')));
  assert.ok(git(f.tree, 'reflog', '--format=%H', 'HEAD').includes(unique));
  assert.equal(git(f.tree, 'cat-file', '-t', unique), 'commit');
});

test('classification holds every unfinished Git operation, including bisect refs alone', async t => {
  const f = fixture(t), gitDir = git(f.tree, 'rev-parse', '--absolute-git-dir');
  write(path.join(f.tree, 'node_modules', 'keep')); age(f.tree, 20, f.now);
  for (const name of ['rebase-merge', 'rebase-apply', 'MERGE_HEAD', 'CHERRY_PICK_HEAD', 'REVERT_HEAD', 'BISECT_LOG', 'refs/bisect']) {
    const file = path.join(gitDir, name);
    if (name === 'refs/bisect') git(f.tree, 'update-ref', 'refs/bisect/good', 'HEAD');
    else if (name.startsWith('rebase-')) fs.mkdirSync(file);
    else write(file, git(f.tree, 'rev-parse', 'HEAD') + '\n');
    try {
      const row = candidate(await run(f), f);
      assert.equal(row.disposition, 'hold', name); assert.equal(row.reason, 'operation in progress', name);
    } finally {
      if (name === 'refs/bisect') git(f.tree, 'update-ref', '-d', 'refs/bisect/good');
      else fs.rmSync(file, { recursive: true });
    }
  }
});

test('exact squash PR head removes; extra commit holds, then idle dependencies clear', async t => {
  const f = fixture(t, { github: true });
  const head = f.commit();
  f.options.ghOutput = () => JSON.stringify([f.pr()]);
  const row = candidate(await run(f), f);
  assert.equal(row.disposition, 'remove');
  assert.deepEqual(row.mergeProof, { type: 'pr', number: 1, head });
  const pr = f.pr();
  f.commit();
  f.options.ghOutput = () => JSON.stringify([pr]);
  assert.equal(candidate(await run(f), f).reason, 'not merged');
  write(path.join(f.tree, 'node_modules', 'dependency.txt'));
  age(f.tree, 20, f.now);
  assert.equal(candidate(await run(f), f).disposition, 'clear');
});

test('wrong PR base supplies no squash proof', async t => {
  const f = fixture(t, { github: true }); f.commit();
  f.options.ghOutput = () => JSON.stringify([f.pr({ baseRefName: 'other' })]);
  assert.equal(candidate(await run(f), f).reason, 'not merged');
});

test('PR merged into a bundle branch with a merged or open bundle PR counts as merge proof', async t => {
  const f = fixture(t, { github: true });
  const head = f.commit();
  const bundle = 'c26/bundle-2026-12-17';
  f.options.ghOutput = () => JSON.stringify([
    f.pr({ number: 10, baseRefName: bundle }),
    f.pr({ number: 11, headRefName: bundle, baseRefName: 'main', state: 'MERGED', headRefOid: 'b'.repeat(40) }),
  ]);
  const row = candidate(await run(f), f);
  assert.equal(row.disposition, 'remove');
  assert.deepEqual(row.mergeProof, { type: 'pr', number: 10, head, base: bundle });
});

test('open PR on any base prevents removal by branch OR exact SHA, but idle trees clear', async t => {
  const f = fixture(t, { github: true });
  write(path.join(f.tree, 'node_modules', 'x'));
  for (const overrides of [{ headRefOid: 'a'.repeat(40) }, { headRefName: 'another' }]) {
    f.options.ghOutput = () => JSON.stringify([f.pr({ state: 'OPEN', baseRefName: 'other', ...overrides })]);
    age(f.tree, 20, f.now);
    const idle = candidate(await run(f), f);
    assert.equal(idle.disposition, 'clear'); assert.equal(idle.reason, 'idle dependencies');
    age(f.tree, 5, f.now);
    const row = candidate(await run(f), f);
    assert.equal(row.disposition, 'hold'); assert.equal(row.reason, 'open PR');
  }
});

test('master default and non-GitHub repository use fetched ancestry', async t => {
  const f = fixture(t, { branch: 'master' });
  f.options.ghOutput = () => { throw new Error('must not query gh'); };
  const row = candidate(await run(f), f);
  assert.equal(row.disposition, 'remove');
  assert.deepEqual(row.mergeProof, { type: 'ancestry', count: 0, ref: 'origin/master', head: git(f.tree, 'rev-parse', 'HEAD') });
});

test('a repository with more than 1000 PRs still gets a complete snapshot', async t => {
  const f = fixture(t, { github: true });
  const pr = f.pr();
  f.options.ghOutput = () => JSON.stringify([pr, ...Array.from({ length: 2000 }, (_, i) => ({ ...pr, number: pr.number + i + 1, headRefOid: 'a'.repeat(40) }))]);
  const row = candidate(await run(f), f);
  assert.notEqual(row.reason, 'PR state unknown');
});

test('failed, saturated, or malformed PR snapshot holds all unprotected trees', async t => {
  const f = fixture(t, { github: true });
  write(path.join(f.tree, 'node_modules', 'x')); age(f.tree, 20, f.now);
  const pr = f.pr();
  for (const output of [() => { throw new Error('gh failed'); }, () => JSON.stringify(Array.from({ length: 10000 }, (_, i) => ({ ...pr, number: i + 1 }))), () => '{', () => '[{}]']) {
    f.options.ghOutput = output;
    const report = await run(f), row = candidate(report, f);
    assert.equal(row.disposition, 'hold'); assert.equal(row.reason, 'PR state unknown');
    assert.equal(row.details.ancestry.count, 0);
    assert.equal(report.results.find(r => r.path === f.primary).disposition, 'protected');
  }
});

test('dirty, rebuildable ignored paths, and unexpected ignored files', async t => {
  const f = fixture(t);
  write(path.join(f.tree, 'untracked.txt')); age(f.tree, 5, f.now);
  assert.equal(candidate(await run(f), f).reason, 'dirty');
  fs.unlinkSync(path.join(f.tree, 'untracked.txt'));
  for (const file of ['node_modules/x', '.next/x', 'packages/app/node_modules/x', 'packages/app/coverage/x', 'packages/app/build.tsbuildinfo', 'packages/app/next-env.d.ts', '.eslintcache']) write(path.join(f.tree, file));
  age(f.tree, 5, f.now);
  assert.equal(candidate(await run(f), f).disposition, 'remove');
  for (const file of ['.env.local', 'notes.local']) {
    write(path.join(f.tree, file)); age(f.tree, 5, f.now);
    assert.equal(candidate(await run(f), f).reason, 'ignored files');
    fs.unlinkSync(path.join(f.tree, file));
  }
});

test('Python and tool caches do not hold a merged clean tree; other ignored files still do', async t => {
  const f = fixture(t);
  const common = git(f.primary, 'rev-parse', '--path-format=absolute', '--git-common-dir');
  write(path.join(common, 'info', 'exclude'), '__pycache__/\n.pytest_cache/\n.mypy_cache/\n.ruff_cache/\n*.pyc\n.basic-memory/\n');
  for (const file of ['scripts/__pycache__/a.cpython-312.pyc', 'tests/support/__pycache__/b.pyc', '.pytest_cache/v/cache/nodeids', '.mypy_cache/x', '.ruff_cache/x']) write(path.join(f.tree, file));
  age(f.tree, 5, f.now);
  assert.equal(candidate(await run(f), f).disposition, 'remove');
  write(path.join(f.tree, '.basic-memory', 'notes.db')); age(f.tree, 5, f.now);
  assert.equal(candidate(await run(f), f).reason, 'ignored files');
  fs.rmSync(path.join(f.tree, '.basic-memory'), { recursive: true });
  const applied = candidate(await (await import('../sweep.mjs')).runSweep(f.config, { ...f.options, apply: true }), f);
  assert.equal(applied.action, 'removed', applied.reason);
  assert.equal(fs.existsSync(f.tree), false);
});
test('a remote-less repository uses its configured local default branch for merge proof', async t => {
  const f = fixture(t);
  git(f.primary, 'remote', 'remove', 'origin');
  let report = await run(f);
  assert.match(candidate(report, f).reason, /default branch/);
  f.config.localDefaultBranches = { [f.primary]: 'main' };
  report = await run(f);
  assert.equal(candidate(report, f).disposition, 'remove');
  assert.equal(candidate(report, f).mergeProof.ref, 'refs/heads/main');
  assert.equal(report.removalDisabled.length, 0);
  f.commit();
  assert.equal(candidate(await run(f), f).reason, 'not merged');
  f.config.localDefaultBranches = { [f.primary]: 'no-such-branch' };
  assert.match(candidate(await run(f), f).reason, /configured local default branch unusable/);
});

test('a configured local default branch is refused while the repository has a remote', async t => {
  const f = fixture(t);
  git(f.primary, 'symbolic-ref', '--delete', 'refs/remotes/origin/HEAD');
  f.config.localDefaultBranches = { [f.primary]: 'main' };
  const row = candidate(await run(f), f);
  assert.equal(row.disposition, 'hold');
  assert.match(row.reason, /configured local default branch unusable/);
});

test('unknown merge state never clears an idle worktree', async t => {
  const f = fixture(t);
  write(path.join(f.tree, 'node_modules', 'x')); age(f.tree, 20, f.now);
  git(f.primary, 'remote', 'set-url', 'origin', path.join(f.dir, 'missing-remote'));
  const row = candidate(await run(f), f);
  assert.equal(row.disposition, 'hold'); assert.equal(row.reason, 'merge state unknown');
});

test('nested bare repositories prevent removal even in rebuildable ignored folders', async t => {
  const f = fixture(t), nested = path.join(f.tree, 'node_modules', 'nested.git');
  fs.mkdirSync(nested, { recursive: true }); git(nested, 'init', '--bare'); age(f.tree, 5, f.now);
  const result = candidate(await run(f), f);
  assert.equal(result.disposition, 'hold'); assert.equal(result.reason, 'nested repository');
  age(f.tree, 20, f.now);
  assert.equal(candidate(await run(f), f).disposition, 'hold');
});

test('a half-removed nested registration prevents deleting or clearing its containing tree', async t => {
  const f = fixture(t), child = path.join(f.tree, 'node_modules', 'nested');
  git(f.primary, 'worktree', 'add', '-b', 'nested', child);
  fs.unlinkSync(path.join(child, '.git'));
  age(f.tree, 20, f.now);
  const report = await run(f);
  assert.equal(candidate(report, f).disposition, 'hold');
  assert.equal(candidate(report, f).reason, 'nested repository');
  assert.equal(report.results.find(row => row.path === child).reason, 'half-removed');
});

test('missing origin/HEAD disables removal and is listed', async t => {
  const f = fixture(t); git(f.primary, 'symbolic-ref', '--delete', 'refs/remotes/origin/HEAD');
  write(path.join(f.tree, 'node_modules', 'x')); age(f.tree, 20, f.now);
  const report = await run(f);
  assert.equal(candidate(report, f).disposition, 'hold');
  assert.match(candidate(report, f).reason, /default branch/);
  assert.equal(report.removalDisabled.length, 1);
});

test('half-removed registration never inherits parent repository status', async t => {
  const f = fixture(t);
  // A nested linked tree would otherwise make git status accidentally inspect primary.
  const nested = path.join(f.primary, 'nested-tree');
  git(f.primary, 'worktree', 'move', f.tree, nested); f.tree = nested;
  fs.unlinkSync(path.join(nested, '.git'));
  const row = candidate(await run(f), f);
  assert.equal(row.disposition, 'hold'); assert.equal(row.reason, 'half-removed');
  assert.equal(row.details.statusChecked, false);
});

test('nested repository prevents removal; primary and configured paths remain protected', async t => {
  const f = fixture(t);
  const nested = path.join(f.tree, 'nested'); fs.mkdirSync(nested); git(nested, 'init'); age(f.tree, 5, f.now);
  assert.equal(candidate(await run(f), f).reason, 'nested repository');
  f.config.protected = [f.tree];
  f.options.processes = () => { throw new Error('unreadable processes'); };
  const report = await run(f);
  assert.equal(candidate(report, f).disposition, 'protected');
  assert.equal(report.results.find(r => r.path === f.primary).disposition, 'protected');
});

test('a protected path or root spelled through a symlinked parent still applies', async t => {
  const f = fixture(t), alias = path.join(f.dir, 'alias');
  fs.symlinkSync(f.dir, alias, 'junction');
  f.config.roots = [path.join(alias, 'repositories', 'primary')];
  f.config.protected = [path.join(alias, 'trees')];
  const report = await run(f);
  assert.equal(candidate(report, f).disposition, 'protected');
  assert.deepEqual(report.uncovered, [f.tree]);
});

test('dry run preserves every tree content and registration while emitting plain data', async t => {
  const f = fixture(t);
  write(path.join(f.tree, 'node_modules', 'x')); age(f.tree, 5, f.now);
  const before = contents(f.tree), primaryBefore = contents(f.primary), registrations = git(f.primary, 'worktree', 'list', '--porcelain');
  const report = await run(f);
  assert.equal(candidate(report, f).disposition, 'remove');
  assert.deepEqual(contents(f.tree), before);
  assert.deepEqual(contents(f.primary), primaryBefore);
  assert.equal(git(f.primary, 'worktree', 'list', '--porcelain'), registrations);
  assert.deepEqual(JSON.parse(JSON.stringify(report.results)), report.results);
  for (const row of report.results) for (const key of ['path', 'repo', 'disposition', 'reason', 'details']) assert.ok(Object.hasOwn(row, key));
});
