import assert from 'node:assert/strict';
import { execFileSync, spawnSync } from 'node:child_process';
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import test from 'node:test';
import { fixture, git, junction, write, contents } from './fixtures.mjs';
import { canonicalPath, commandKey, expandPath, hookSegments, normalizePath } from '../lib/platform.mjs';
import { scanLinks } from '../lib/links.mjs';
import { activityReason } from '../lib/activity.mjs';
import { readOwner, writeOwner } from '../lib/owner.mjs';
import { handle } from '../record-hook.mjs';
import { runSweep } from '../sweep.mjs';

function shortPath(t, file) {
  const short = execFileSync('cmd.exe', ['/d', '/c', `for %I in ("${file}") do @echo %~sI`], { encoding: 'utf8', windowsHide: true, windowsVerbatimArguments: true }).trim();
  if (normalizePath(short) === normalizePath(file)) { t.skip('8.3 names are unavailable on the fixture volume'); return null; }
  return short;
}

test('config expansion retains a link location', t => {
  const f = fixture(t), link = path.join(f.tree, 'node_modules'), store = path.join(f.dir, 'store');
  fs.mkdirSync(store); junction(link, store);
  assert.equal(expandPath(link), link);
  assert.equal(canonicalPath(link), store);
});

test('a configured root retains the incoming chain through a worktree during apply', async t => {
  const f = fixture(t), store = path.join(f.dir, 'store'), consumer = path.join(f.dir, 'consumer');
  write(path.join(store, 'sentinel'));
  junction(path.join(f.tree, 'node_modules'), store);
  junction(consumer, path.join(f.tree, 'node_modules'));
  f.config.roots.push(consumer);
  const report = await runSweep(f.config, { ...f.options, apply: true });
  assert.deepEqual(report.failures, []);
  assert.equal(report.results.find(row => row.path === f.tree).reason, 'link target');
  assert.ok(fs.existsSync(path.join(f.tree, '.git')));
  assert.equal(fs.readFileSync(path.join(store, 'sentinel'), 'utf8'), 'fixture\n');
});

test('a protected link location protects its containing worktree during apply', async t => {
  const f = fixture(t), store = path.join(f.dir, 'store'), link = path.join(f.tree, 'node_modules');
  fs.mkdirSync(store); junction(link, store);
  f.config.protected = [link];
  const report = await runSweep(f.config, { ...f.options, apply: true });
  assert.deepEqual(report.failures, []);
  assert.equal(report.results.find(row => row.path === f.tree).reason, 'configured protected path');
  assert.ok(fs.lstatSync(link).isSymbolicLink());
  assert.ok(fs.existsSync(path.join(f.tree, '.git')));
});

test('Windows physical identity expands 8.3 names for owner and config matching', { skip: process.platform !== 'win32' }, async t => {
  const f = fixture(t), short = shortPath(t, f.dir);
  if (!short) return;
  assert.equal(canonicalPath(short), fs.realpathSync.native(f.dir));
  const tree = path.join(short, 'trees', 'topic');
  writeOwner(tree, { creator: { kind: 'test' }, purpose: 'short path' });
  assert.equal(readOwner(f.tree)?.purpose, 'short path');
  git(f.primary, 'remote', 'remove', 'origin');
  f.config.roots = [path.join(short, 'repositories', 'primary')];
  f.config.localDefaultBranches = { [f.config.roots[0]]: 'main' };
  const report = await runSweep(f.config, f.options);
  assert.deepEqual(report.failures, []);
  assert.deepEqual(report.removalDisabled, []);
  assert.deepEqual(report.uncovered, [f.tree]);
  assert.equal(report.results.find(row => row.path === f.tree).disposition, 'remove');
});

for (const intermediate of [false, true]) {
  test(`8.3 incoming targets retain ${intermediate ? 'intermediate link locations' : 'written and physical paths'}`, { skip: process.platform !== 'win32' }, async t => {
    const f = fixture(t), short = shortPath(t, f.dir);
    if (!short) return;
    const root = path.join(f.dir, 'consumers'), consumer = path.join(root, 'consumer');
    const target = path.join(short, 'trees', 'topic', ...(intermediate ? ['node_modules', 'pkg'] : ['src']));
    if (intermediate) {
      const store = path.join(f.dir, 'store'); write(path.join(store, 'pkg', 'sentinel'));
      junction(path.join(f.tree, 'node_modules'), store);
    }
    junction(consumer, target);
    const scan = scanLinks({ roots: [root] }, { repositories: [] });
    assert.deepEqual(scan.failures, []);
    assert.ok(scan.links.some(link => normalizePath(link.target) === normalizePath(target)), 'written target retained');
    const physical = intermediate ? path.join(f.tree, 'node_modules') : fs.realpathSync.native(target);
    assert.ok(scan.links.some(link => normalizePath(link.target) === normalizePath(physical)), 'physical target or intermediate location retained');
    f.config.roots.push(root);
    const report = await runSweep(f.config, { ...f.options, apply: true });
    assert.equal(report.results.find(row => row.path === f.tree).reason, 'link target');
    assert.ok(fs.existsSync(path.join(f.tree, '.git')));
  });
}

for (const entry of ['sweep.mjs', 'record-hook.mjs', 'mark-done.mjs']) {
  test(`${entry} executes through an installed directory link`, t => {
    const f = fixture(t), scripts = path.join(f.home, '.claude', 'scripts');
    junction(scripts, fileURLToPath(new URL('..', import.meta.url)));
    const config = path.join(f.home, '.claude', 'worktree-sweep', 'config.json');
    write(config, JSON.stringify(f.config));
    const before = contents(f.tree), registrations = git(f.primary, 'worktree', 'list', '--porcelain');
    const args = entry === 'sweep.mjs' ? ['--config', config] : entry === 'record-hook.mjs' ? [] : [f.tree];
    const result = spawnSync(process.execPath, [path.join(scripts, entry), ...args], {
      encoding: 'utf8', cwd: f.dir, env: { ...process.env, HOME: f.home, USERPROFILE: f.home },
      input: entry === 'record-hook.mjs' ? JSON.stringify({ tool_name: 'Bash', cwd: f.primary, session_id: 'linked-hook', tool_input: { command: `git worktree add "${f.tree}"` } }) : undefined,
    });
    assert.equal(result.status, 0, result.stdout + result.stderr);
    if (entry === 'sweep.mjs') {
      assert.match(result.stdout, /remove\t.*\tmerged and clean/);
      assert.ok(fs.existsSync(path.join(path.dirname(config), 'reports', 'latest.md')));
    } else if (entry === 'record-hook.mjs') assert.equal(readOwner(f.tree)?.creator.sessionId, 'linked-hook');
    else { assert.equal(JSON.parse(result.stdout).status, 'marked'); assert.ok(readOwner(f.tree)?.done); }
    assert.deepEqual(contents(f.tree), before);
    assert.equal(git(f.primary, 'worktree', 'list', '--porcelain'), registrations);
  });
}

test('Windows command matching strips drive and UNC namespaces from either operand', () => {
  assert.equal(commandKey('editor "\\\\?\\C:\\Repo"', 'win32'), commandKey('editor "C:\\Repo"', 'win32'));
  assert.equal(commandKey('editor "\\\\?\\UNC\\server\\share\\repo"', 'win32'), commandKey('editor "\\\\server\\share\\repo"', 'win32'));
});

test('Windows activity matches namespaced tree and command spellings in both directions', { skip: process.platform !== 'win32' }, () => {
  const evidence = command => ({ paths: [], processCwds: [], processes: [{ pid: 1, command }] });
  for (const [plain, namespaced] of [['C:\\Repo', '\\\\?\\C:\\Repo'], ['\\\\server\\share\\repo', '\\\\?\\UNC\\server\\share\\repo']]) {
    assert.equal(activityReason(plain, evidence(`editor "${namespaced}"`)), 'process activity');
    assert.equal(activityReason(namespaced, evidence(`editor "${plain}"`)), 'process activity');
  }
});

for (const source of ['process cwd', 'codex', 'claude']) {
  test(`${source} activity matches physical cwd through a directory alias`, async t => {
    const f = fixture(t), alias = path.join(f.dir, 'alias'); junction(alias, f.dir);
    const cwd = path.join(alias, 'trees', 'topic', 'src');
    if (source === 'process cwd') f.options.processCwds = [cwd];
    else f.transcript(source, 1, cwd);
    const report = await runSweep(f.config, f.options);
    assert.deepEqual(report.failures, []);
    assert.equal(report.results.find(row => row.path === f.tree).reason, source === 'process cwd' ? source : 'transcript activity');
  });
}

test('a vanished cwd counts by its pathname only; other unresolvable cwds count as activity', t => {
  const f = fixture(t), evidence = cwd => ({ paths: [{ path: cwd, reason: 'transcript activity' }], processes: [], processCwds: [] });
  const gone = path.join(f.dir, 'deleted-worktree');
  // Transcripts name many deleted worktrees; they must not hold every other tree.
  assert.equal(activityReason(f.tree, evidence(gone)), null);
  assert.equal(activityReason(f.tree, { paths: [], processes: [], processCwds: [gone] }), null);
  assert.equal(activityReason(f.tree, evidence(path.join(f.tree, 'deleted-folder'))), 'transcript activity');
  assert.equal(activityReason(f.tree, evidence(f.dir + path.sep + 'bad\0name')), 'transcript activity');
});

test('Bash backticks do not escape a quote and hide a second worktree add', t => {
  const f = fixture(t), a = path.join(f.dir, 'trees', 'a'), b = path.join(f.dir, 'trees', 'b');
  for (const tree of [a, b]) git(f.primary, 'worktree', 'add', '--detach', tree);
  const command = 'echo "\\`"; ' + `git worktree add --detach "${a}"; git worktree add --detach "${b}"`;
  const written = handle({ tool_name: 'Bash', cwd: f.primary, tool_input: { command } }, Date.now() + 20 * 60000);
  assert.deepEqual(written.sort(), [a, b].sort());
  assert.equal(readOwner(f.tree), null);
});

test('hook splitting selects shell quoting independently of the host', () => {
  assert.deepEqual(hookSegments('echo "tick `"; next', 'Bash'), ['echo "tick `"', ' next']);
  assert.deepEqual(hookSegments('echo "escaped `";still quoted"; next', 'PowerShell'), ['echo "escaped `";still quoted"', ' next']);
});

for (const suffix of [' created', ' with spaces']) {
  test(`plain hook output distinguishes a path${suffix === ' created' ? ' followed by prose' : ' containing spaces'}`, t => {
    const f = fixture(t), tree = path.join(f.dir, 'trees', suffix === ' created' ? 'job' : 'job with spaces');
    git(f.primary, 'worktree', 'add', '--detach', tree);
    const written = handle({ tool_name: 'Bash', cwd: f.primary,
      tool_input: { command: 'some-tool worktree create' }, tool_response: `${tree}${suffix === ' created' ? suffix : ''}` }, Date.now() + 20 * 60000);
    assert.deepEqual(written, [tree]);
    assert.equal(readOwner(f.tree), null);
  });
}

test('a junction configured as a root still finds and protects what is behind it', async t => {
  const f = fixture(t), store = path.join(f.dir, 'consumers'), alias = path.join(f.dir, 'consumers-alias');
  fs.mkdirSync(store);
  junction(alias, store);
  junction(path.join(store, 'uses-tree'), f.tree);
  f.config.roots.push(alias);
  const report = await runSweep(f.config, { ...f.options, apply: true });
  assert.equal(report.results.find(row => row.path === f.tree).reason, 'link target');
  assert.ok(fs.existsSync(path.join(store, 'uses-tree', '.git')));
});

test('a protected link reached through an aliased parent protects its worktree', async t => {
  const f = fixture(t), store = path.join(f.dir, 'store'), alias = path.join(f.dir, 'tree-alias');
  write(path.join(store, 'sentinel'));
  junction(path.join(f.tree, 'node_modules'), store);
  junction(alias, f.tree);
  f.config.protected.push(path.join(alias, 'node_modules'));
  const report = await runSweep(f.config, { ...f.options, apply: true });
  assert.equal(report.results.find(row => row.path === f.tree).reason, 'configured protected path');
  assert.ok(fs.existsSync(path.join(f.tree, 'node_modules', 'sentinel')));
});

test('both slash spellings of the Windows namespace name the same tree', () => {
  for (const text of ['//?/UNC/server/share/tree', String.raw`\\?\UNC\server\share\tree`]) assert.equal(commandKey(`run ${text}`, 'win32'), 'run //server/share/tree');
  assert.equal(commandKey('run //?/C:/tree', 'win32'), 'run c:/tree');
});

test('hook output names the longest registered path before prose', t => {
  const f = fixture(t), short = path.join(f.dir, 'trees', 'job'), long = path.join(f.dir, 'trees', 'job with spaces');
  for (const tree of [short, long]) git(f.primary, 'worktree', 'add', '--detach', tree);
  // Also when neither the cwd nor the command names the repository.
  const written = handle({ tool_name: 'Bash', cwd: f.dir, tool_input: { command: 'some-tool worktree create' }, tool_response: `${long} created` }, Date.now() + 20 * 60000);
  assert.deepEqual(written, [long]);
  assert.equal(readOwner(short), null);
});
