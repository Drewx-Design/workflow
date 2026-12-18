import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import { fixture, git, write, age, contents, junction } from './fixtures.mjs';
import { runSweep } from '../sweep.mjs';

const candidate = (report, f) => report.results.find(row => row.path === f.tree);
async function act(f, report, options = {}) {
  const { applyDispositions } = await import('../lib/act.mjs');
  return applyDispositions(report.results, f.config, { ...f.options, ...options }, report.links);
}
const outcome = (rows, f) => rows.find(row => row.path === f.tree);
function caches(f) {
  write(path.join(f.tree, 'node_modules', 'dependency.txt'));
  write(path.join(f.tree, '.next', 'cache.txt'));
}

test('pre-action recheck preserves commits added only to the detached HEAD reflog', async t => {
  const f = fixture(t); caches(f);
  git(f.tree, 'checkout', '--detach', 'origin/main');
  const report = await runSweep(f.config, f.options);
  assert.equal(candidate(report, f).disposition, 'remove');
  const unique = f.commit();
  git(f.tree, 'checkout', '--detach', 'origin/main'); age(f.tree, 5, f.now);
  const row = outcome(await act(f, report), f);
  assert.equal(row.action, 'held'); assert.equal(row.reason, 'unreachable reflog commits');
  assert.ok(fs.existsSync(path.join(f.tree, 'node_modules', 'dependency.txt')));
  assert.ok(git(f.tree, 'reflog', '--format=%H', 'HEAD').includes(unique));
  assert.equal(git(f.tree, 'cat-file', '-t', unique), 'commit');
});

test('pre-action recheck holds every newly started Git operation', async t => {
  const f = fixture(t); caches(f);
  const report = await runSweep(f.config, f.options), gitDir = git(f.tree, 'rev-parse', '--absolute-git-dir');
  for (const name of ['rebase-merge', 'rebase-apply', 'MERGE_HEAD', 'CHERRY_PICK_HEAD', 'REVERT_HEAD', 'BISECT_LOG', 'refs/bisect']) {
    const file = path.join(gitDir, name);
    if (name === 'refs/bisect') git(f.tree, 'update-ref', 'refs/bisect/good', 'HEAD');
    else if (name.startsWith('rebase-')) fs.mkdirSync(file);
    else write(file, git(f.tree, 'rev-parse', 'HEAD') + '\n');
    try {
      const row = outcome(await act(f, report), f);
      assert.equal(row.action, 'held', name); assert.equal(row.reason, 'operation in progress', name);
      assert.ok(fs.existsSync(path.join(f.tree, '.next', 'cache.txt')), name);
    } finally {
      if (name === 'refs/bisect') git(f.tree, 'update-ref', '-d', 'refs/bisect/good');
      else fs.rmSync(file, { recursive: true, force: true });
    }
  }
});

function countMachineReads(t, f) {
  const counts = { discover: 0, scanLinks: 0, readActivity: 0 };
  const readdir = fs.readdirSync, stream = fs.createReadStream;
  t.mock.method(fs, 'readdirSync', function (file, options) {
    if (typeof file === 'string' && path.resolve(file) === f.primary) counts[options?.withFileTypes ? 'discover' : 'scanLinks']++;
    return readdir.call(this, file, options);
  });
  t.mock.method(fs, 'createReadStream', function (file, ...args) {
    // Each complete activity read opens this one Codex transcript exactly once.
    if (file === path.join(f.transcriptRoots.codex, 'records.jsonl')) counts.readActivity++;
    return stream.call(this, file, ...args);
  });
  return counts;
}

for (const source of ['classification snapshot', 'standalone apply']) {
  test(`apply uses one set of machine-wide reads across several rows: ${source}`, async t => {
    const f = fixture(t), trees = [f.tree]; caches(f);
    for (const name of ['second', 'third']) {
      const tree = path.join(path.dirname(f.tree), name);
      git(f.primary, 'worktree', 'add', '-b', name, tree); age(tree, 5, f.now);
      write(path.join(tree, 'node_modules', 'dependency.txt')); write(path.join(tree, '.next', 'cache.txt'));
      trees.push(tree);
    }
    const report = source === 'standalone apply' ? await runSweep(f.config, f.options) : null;
    const counts = countMachineReads(t, f); let processes = 0;
    const options = { ...f.options, processes() { processes++; return []; } };
    const rows = report ? await act(f, report, options) : (await runSweep(f.config, { ...options, apply: true })).results;
    for (const tree of trees) {
      const row = rows.find(row => row.path === tree);
      assert.equal(row.action, 'removed', row.reason);
    }
    // Expensive machine-wide reads (discovery, transcripts) happen once per snapshot.
    // The shallow link scan is fresh per recheck: two rechecks per row that cleared caches.
    assert.deepEqual(counts, { discover: 1, scanLinks: 1 + 2 * trees.length, readActivity: 1 });
    assert.equal(processes, 1 + 2 * trees.length, 'one snapshot read plus two fresh process reads per row that cleared caches');
  });
}

test('apply refreshes machine-wide evidence only after the snapshot is older than 15 minutes', async t => {
  const f = fixture(t), trees = [f.tree]; caches(f);
  for (const name of ['second', 'third']) {
    const tree = path.join(path.dirname(f.tree), name);
    git(f.primary, 'worktree', 'add', '-b', name, tree); age(tree, 5, f.now); trees.push(tree);
  }
  const counts = countMachineReads(t, f); let now = f.now, removals = 0;
  const report = await runSweep(f.config, { ...f.options, apply: true, clock: () => now,
    removeWorktree(repo, ...args) {
      const result = git(repo, ...args);
      now = f.now + 15 * 60000 + (removals++ === 0 ? 0 : 1);
      return result;
    },
  });
  assert.equal(report.results.filter(row => row.action === 'removed').length, trees.length);
  // Two snapshots; the shallow link scan also runs per recheck (first tree has caches: 2, others: 1).
  assert.deepEqual(counts, { discover: 2, scanLinks: 2 + 4, readActivity: 2 });
});

test('a link into the worktree created after classification is freshly scanned before action', async t => {
  const f = fixture(t, { github: true }); caches(f);
  f.options.ghOutput = () => {
    // Runs after the classification link scan: the snapshot cannot know this link.
    junction(path.join(f.primary, 'consumer-node_modules'), path.join(f.tree, 'node_modules'));
    return '[]';
  };
  const row = candidate(await runSweep(f.config, { ...f.options, apply: true }), f);
  assert.equal(row.action, 'held'); assert.match(row.reason, /link target/);
  assert.ok(fs.existsSync(path.join(f.tree, 'node_modules', 'dependency.txt')));
});

test('a worktree added to the same repository after the snapshot is scanned for incoming links', async t => {
  const f = fixture(t, { github: true }); caches(f);
  const late = path.join(path.dirname(f.tree), 'late');
  f.options.ghOutput = () => {
    // Registered after the classification snapshot, with a junction into the candidate.
    git(f.primary, 'worktree', 'add', '-b', 'late', late);
    junction(path.join(late, 'node_modules'), path.join(f.tree, 'node_modules'));
    return '[]';
  };
  const row = candidate(await runSweep(f.config, { ...f.options, apply: true }), f);
  assert.equal(row.action, 'held'); assert.match(row.reason, /link target/);
  assert.ok(fs.existsSync(path.join(f.tree, 'node_modules', 'dependency.txt')));
});

test('removal re-reads per-row evidence after clearing caches', async t => {
  const f = fixture(t); caches(f);
  const report = await runSweep(f.config, f.options);
  let calls = 0;
  // Call 1: apply snapshot. Call 2: pre-clearing recheck. Call 3: post-clearing recheck.
  const row = outcome(await act(f, report, { processes() { return ++calls >= 3 ? [{ pid: 7, command: `editor ${f.tree}` }] : []; } }), f);
  assert.equal(row.action, 'held'); assert.match(row.reason, /process/);
  assert.ok(fs.existsSync(f.tree));
  assert.equal(fs.existsSync(path.join(f.tree, 'node_modules')), false, 'caches were already cleared');
});

test('a Codex job started after classification is freshly read before action', async t => {
  const f = fixture(t, { github: true }); caches(f);
  const counts = countMachineReads(t, f);
  f.options.processes = [{ pid: 123, command: 'worker' }];
  f.options.ghOutput = () => {
    write(path.join(f.jobsRoot, 'new-job', 'manifest.json'), JSON.stringify({ cwd: f.tree, pid: 123, started_at: new Date(f.now).toISOString() }));
    return '[]';
  };
  const row = candidate(await runSweep(f.config, { ...f.options, apply: true }), f);
  assert.equal(row.action, 'held'); assert.equal(row.reason, 'codex job');
  assert.ok(fs.existsSync(path.join(f.tree, 'node_modules', 'dependency.txt')));
  assert.equal(counts.readActivity, 1, 'fresh job evidence does not reread transcripts');
});

for (const disposition of ['clear', 'remove']) {
  test(`${disposition} unlinks a root junction and preserves its shared target`, async t => {
    const f = fixture(t), shared = path.join(f.dir, 'shared');
    write(path.join(shared, 'package', 'sentinel.txt'));
    junction(path.join(f.tree, 'node_modules'), shared);
    write(path.join(f.tree, '.next', 'cache.txt'));
    if (disposition === 'clear') { f.commit(); age(f.tree, 20, f.now); }
    const before = contents(shared), report = await runSweep(f.config, f.options);
    assert.equal(candidate(report, f).disposition, disposition);
    const row = outcome(await act(f, report), f);
    assert.equal(row.action, disposition === 'clear' ? 'cleared' : 'removed');
    assert.deepEqual(contents(shared), before);
    assert.equal(fs.existsSync(path.join(f.tree, 'node_modules')), false);
    assert.equal(fs.existsSync(path.join(f.tree, '.next')), false);
  });
}

test('recursive cache clearing preserves a nested junction target', async t => {
  const f = fixture(t), shared = path.join(f.primary, 'node_modules');
  write(path.join(shared, 'sentinel.txt'));
  caches(f); junction(path.join(f.tree, 'node_modules', 'nested'), shared);
  f.commit(); age(f.tree, 20, f.now);
  const before = contents(shared), report = await runSweep(f.config, f.options);
  assert.equal(outcome(await act(f, report), f).action, 'cleared');
  assert.deepEqual(contents(shared), before);
});

test('apply removes a merged tree, deregisters it, and retains branch and merge proof', async t => {
  const f = fixture(t); caches(f);
  const report = await runSweep(f.config, { ...f.options, apply: true });
  const row = candidate(report, f);
  assert.equal(row.action, 'removed');
  assert.equal(fs.existsSync(f.tree), false);
  assert.ok(!git(f.primary, 'worktree', 'list', '--porcelain').includes(f.tree.replaceAll('\\', '/')));
  assert.equal(git(f.primary, 'rev-parse', 'topic'), row.mergeProof.head);
});

for (const change of ['file', 'HEAD', 'activity', 'unknown activity', 'incoming link', 'ignored file', 'locked', 'index.lock', 'missing .git']) {
  test(`pre-action recheck holds changed ${change} without clearing`, async t => {
    const f = fixture(t); caches(f);
    const report = await runSweep(f.config, f.options);
    if (change === 'file') write(path.join(f.tree, 'late.txt'));
    if (change === 'HEAD') f.commit();
    if (change === 'activity') f.options.processes = [{ pid: 42, command: `editor ${f.tree}` }];
    if (change === 'unknown activity') f.options.processes = () => { throw new Error('unavailable'); };
    if (change === 'incoming link') junction(path.join(f.primary, 'incoming'), path.join(f.tree, 'src'));
    if (change === 'ignored file') { write(path.join(f.tree, '.env.local')); age(f.tree, 20, f.now); }
    if (change === 'locked') git(f.primary, 'worktree', 'lock', f.tree);
    if (change === 'index.lock') write(path.join(git(f.tree, 'rev-parse', '--absolute-git-dir'), 'index.lock'));
    if (change === 'missing .git') fs.unlinkSync(path.join(f.tree, '.git'));
    const before = contents(f.tree), row = outcome(await act(f, report), f);
    assert.equal(row.action, 'held');
    assert.deepEqual(contents(f.tree), before);
  });
}

test('plain git refuses a late untracked file after clearing; result is intact', async t => {
  const f = fixture(t); caches(f);
  const report = await runSweep(f.config, f.options), calls = [];
  const rows = await act(f, report, { removeWorktree(repo, ...args) {
    calls.push(args); write(path.join(f.tree, 'late.txt'), 'keep');
    return git(repo, ...args);
  } });
  assert.deepEqual(calls, [['worktree', 'remove', f.tree]]);
  assert.equal(outcome(rows, f).action, 'intact');
  assert.equal(fs.readFileSync(path.join(f.tree, 'late.txt'), 'utf8'), 'keep');
  assert.ok(git(f.primary, 'worktree', 'list', '--porcelain').includes(f.tree.replaceAll('\\', '/')));
  assert.equal(fs.existsSync(path.join(f.tree, 'node_modules')), false);
  assert.equal(fs.existsSync(path.join(f.tree, '.next')), false);
});

test('unexpected ignored environment and local data survive apply', async t => {
  const f = fixture(t);
  write(path.join(f.tree, '.env.local'));
  write(path.join(f.tree, 'local-data', 'database'));
  fs.appendFileSync(path.join(f.primary, '.git', 'info', 'exclude'), '\nlocal-data/\n');
  age(f.tree, 5, f.now);
  const before = contents(f.tree), report = await runSweep(f.config, f.options);
  assert.equal(outcome(await act(f, report), f).action, 'held');
  assert.deepEqual(contents(f.tree), before);
});

test('nested foreign junction holds removal after root caches clear', async t => {
  const f = fixture(t), other = path.join(f.dir, 'trees', 'other');
  git(f.primary, 'worktree', 'add', '-b', 'other', other);
  write(path.join(other, 'node_modules', 'sentinel'));
  caches(f); junction(path.join(f.tree, 'packages', 'app', 'node_modules'), path.join(other, 'node_modules'));
  age(f.tree, 5, f.now); age(other, 5, f.now);
  const before = contents(other), report = await runSweep(f.config, f.options);
  assert.equal(report.results.find(row => row.path === other).disposition, 'remove');
  const rows = await act(f, report), row = outcome(rows, f);
  assert.equal(row.action, 'held'); assert.match(row.reason, /foreign link/);
  assert.equal(rows.find(row => row.path === other).action, 'held');
  assert.deepEqual(contents(other), before);
  assert.equal(fs.existsSync(path.join(f.tree, 'node_modules')), false);
});

test('clearing skips an ignored cache containing tracked files and reports it', async t => {
  const f = fixture(t); caches(f);
  git(f.tree, 'add', '-f', 'node_modules/dependency.txt');
  git(f.tree, 'commit', '-m', 'tracked dependency'); age(f.tree, 20, f.now);
  const report = await runSweep(f.config, f.options), row = outcome(await act(f, report), f);
  assert.equal(row.action, 'cleared'); assert.match(row.reason, /node_modules.*tracked/);
  assert.ok(fs.existsSync(path.join(f.tree, 'node_modules', 'dependency.txt')));
  assert.equal(fs.existsSync(path.join(f.tree, '.next')), false);
});

test('clearing skips tracked nonignored .next and reports why', async t => {
  const f = fixture(t); caches(f);
  const ignore = path.join(f.tree, '.gitignore');
  fs.writeFileSync(ignore, fs.readFileSync(ignore, 'utf8').replace(/\.next\/\r?\n/, ''));
  git(f.tree, 'add', '.'); git(f.tree, 'commit', '-m', 'tracked next'); age(f.tree, 20, f.now);
  const report = await runSweep(f.config, f.options), row = outcome(await act(f, report), f);
  assert.equal(row.action, 'cleared'); assert.match(row.reason, /\.next.*not ignored/);
  assert.ok(fs.existsSync(path.join(f.tree, '.next', 'cache.txt')));
  assert.equal(fs.existsSync(path.join(f.tree, 'node_modules')), false);
});

for (const mode of ['half-removed', 'pending']) {
  test(`failed removal reports ${mode} without retry or status in the damaged tree`, async t => {
    const f = fixture(t), tree = path.join(f.primary, 'nested-topic');
    git(f.primary, 'worktree', 'move', f.tree, tree); f.tree = tree;
    caches(f);
    const report = await runSweep(f.config, f.options); let calls = 0;
    const row = outcome(await act(f, report, { removeWorktree(repo, ...args) {
      calls++;
      if (mode === 'pending') { git(repo, ...args); write(path.join(tree, 'survivor'), 'keep'); }
      else { fs.unlinkSync(path.join(tree, '.git')); write(path.join(tree, 'survivor'), 'keep'); }
      throw new Error('simulated open handle failure');
    } }), f);
    assert.equal(row.action, mode); assert.equal(calls, 1);
    assert.equal(fs.readFileSync(path.join(tree, 'survivor'), 'utf8'), 'keep');
    assert.equal(fs.existsSync(path.join(tree, '.git')), false);
  });
}

test('apply never clears primary or configured protected paths', async t => {
  const f = fixture(t); caches(f);
  write(path.join(f.primary, 'node_modules', 'keep')); age(f.primary, 20, f.now);
  f.config.protected = [f.tree];
  const before = contents(f.primary), treeBefore = contents(f.tree);
  const report = await runSweep(f.config, f.options), rows = await act(f, report);
  assert.ok(rows.every(row => row.action === 'held'));
  assert.deepEqual(contents(f.primary), before); assert.deepEqual(contents(f.tree), treeBefore);
});

for (const change of ['ignore', 'link']) {
  test(`one pre-action recheck honors changed ${change}`, async t => {
    const f = fixture(t); caches(f); f.commit(); age(f.tree, 20, f.now);
    const report = await runSweep(f.config, f.options); let reads = 0;
    if (change === 'ignore') {
      const ignore = path.join(f.tree, '.gitignore');
      fs.writeFileSync(ignore, fs.readFileSync(ignore, 'utf8').replace(/\.next\/\r?\n/, ''));
      age(f.tree, 20, f.now);
    }
    else junction(path.join(f.primary, 'incoming'), path.join(f.tree, '.next'));
    const row = outcome(await act(f, report, { processes() { reads++; return []; } }), f);
    assert.equal(reads, 2, 'one standalone snapshot plus one row recheck');
    // The incoming target is known before either cache is touched. Ignore rules
    // are still checked locally for each cache, so only .next is skipped.
    assert.equal(fs.existsSync(path.join(f.tree, 'node_modules')), change === 'link');
    assert.ok(fs.existsSync(path.join(f.tree, '.next', 'cache.txt')));
    assert.match(row.reason, change === 'ignore' ? /not ignored/ : /link target/);
  });
}

test('a linked ancestor introduced after classification holds without touching the target', async t => {
  const f = fixture(t); caches(f);
  const report = await runSweep(f.config, f.options), oldParent = path.dirname(f.tree);
  const movedParent = path.join(f.dir, 'moved-trees');
  fs.renameSync(oldParent, movedParent); junction(oldParent, movedParent);
  const before = contents(movedParent), row = outcome(await act(f, report), f);
  assert.equal(row.action, 'held'); assert.match(row.reason, /linked ancestor/);
  assert.deepEqual(contents(movedParent), before);
});

test('removal re-reads an ancestry proof against the live local default branch', async t => {
  const f = fixture(t);
  git(f.primary, 'remote', 'remove', 'origin');
  f.config.localDefaultBranches = { [f.primary]: 'main' };
  const unique = f.commit();
  git(f.primary, 'merge', '--ff-only', 'topic');
  const report = await runSweep(f.config, f.options);
  assert.equal(candidate(report, f).disposition, 'remove');
  assert.equal(candidate(report, f).mergeProof.type, 'ancestry');
  // The base moves back after classification and before removal.
  git(f.primary, 'reset', '--hard', 'HEAD~1');
  let removals = 0;
  const row = outcome(await act(f, report, { removeWorktree() { removals++; } }), f);
  assert.equal(row.action, 'held'); assert.match(row.reason, /merge proof no longer holds/);
  assert.equal(removals, 0);
  assert.equal(git(f.tree, 'rev-parse', 'HEAD'), unique);
});

test('dead child-to-parent node_modules symlink chain collapses in a single apply run', async t => {
  const f = fixture(t);
  const child = path.join(path.dirname(f.tree), 'child');
  git(f.primary, 'worktree', 'add', '-b', 'child', child);
  write(path.join(f.tree, 'node_modules', 'pkg', 'index.js'), 'ok');
  junction(path.join(child, 'node_modules'), path.join(f.tree, 'node_modules'));
  age(f.tree, 5, f.now); age(child, 5, f.now);
  const report = await runSweep(f.config, { ...f.options, apply: true });
  assert.equal(report.results.find(r => r.path === child).action, 'removed');
  assert.equal(report.results.find(r => r.path === f.tree).action, 'removed');
  assert.equal(fs.existsSync(child), false);
  assert.equal(fs.existsSync(f.tree), false);
});

test('prune option prunes missing worktree registrations on apply', async t => {
  const f = fixture(t);
  const gone = path.join(path.dirname(f.tree), 'gone');
  git(f.primary, 'worktree', 'add', '-b', 'gone', gone);
  fs.rmSync(gone, { recursive: true, force: true });
  await runSweep(f.config, { ...f.options, apply: true, prune: true });
  assert.ok(!git(f.primary, 'worktree', 'list', '--porcelain').includes(gone.replaceAll('\\', '/')));
});

test('removal rechecks ignored files before clearing either cache', async t => {
  const f = fixture(t); caches(f);
  const report = await runSweep(f.config, f.options); let reads = 0, removals = 0;
  const row = outcome(await act(f, report, {
    processes() {
      if (++reads === 2) { write(path.join(f.tree, '.env.local'), 'keep'); age(f.tree, 5, f.now); }
      return [];
    },
    removeWorktree() { removals++; },
  }), f);
  assert.equal(row.action, 'held'); assert.match(row.reason, /ignored files/);
  assert.equal(reads, 2, 'one standalone snapshot plus one row recheck');
  assert.equal(removals, 0);
  assert.equal(fs.readFileSync(path.join(f.tree, '.env.local'), 'utf8'), 'keep');
  assert.equal(fs.existsSync(path.join(f.tree, 'node_modules')), true);
  assert.equal(fs.existsSync(path.join(f.tree, '.next')), true);
});
