import assert from 'node:assert/strict';
import { spawnSync } from 'node:child_process';
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath, pathToFileURL } from 'node:url';
import test from 'node:test';
import { runSweep } from '../sweep.mjs';
import { fixture, write, junction } from './fixtures.mjs';

const cli = fileURLToPath(new URL('../sweep.mjs', import.meta.url));
const reportModule = () => import('../lib/report.mjs');
const head = 'a'.repeat(40);
const report = overrides => ({
  apply: true, failures: [], removalDisabled: [], results: [], uncovered: [],
  links: { durationMs: 12.5 },
  metrics: { freeBefore: 1000, freeAfter: 1400, pagefileSize: 'unknown' },
  ...overrides,
});

function invoke(f, args = []) {
  const config = path.join(f.dir, 'state', 'config.json');
  write(config, JSON.stringify(f.config));
  return spawnSync(process.execPath, [cli, '--config', config, ...args], {
    encoding: 'utf8', env: { ...process.env, HOME: f.home, USERPROFILE: f.home },
  });
}

function latest(f) {
  return fs.readFileSync(path.join(f.dir, 'state', 'reports', 'latest.md'), 'utf8');
}

test('markdown puts failures first and includes all required sections in order', async () => {
  const { formatMarkdown } = await reportModule();
  const markdown = formatMarkdown(report({
    failures: ['link scan failed: unreadable directory'],
    removalDisabled: [{ repo: '/repos/example', reason: 'default branch unknown' }],
    uncovered: ['/outside/topic'],
  }));
  const sections = [...markdown.matchAll(/^## (.+)$/gm)].map(match => match[1]);
  assert.deepEqual(sections, [
    'Run-level failures', 'Repositories with removal disabled', 'Totals',
    'Salvaged', 'Removed', 'Cleared', 'Held', 'Uncovered',
  ]);
  assert.ok(markdown.indexOf('link scan failed') < markdown.indexOf('Repositories with removal disabled'));
  for (const value of ['/repos/example', 'default branch unknown', '/outside/topic']) assert.ok(markdown.includes(value));
  assert.match(markdown, /Bytes freed: 400 bytes/);
  assert.match(markdown, /Free space before: 1000 bytes/);
  assert.match(markdown, /Free space after: 1400 bytes/);
  if (process.platform === 'win32') assert.match(markdown, /Pagefile size: unknown/);
  assert.match(markdown, /Link-scan duration: 12\.5 ms/);
});

for (const [after, gain] of [[1750, 750], [400, -600]]) {
  test(`apply measures free space around actions and reports ${gain} bytes gained`, async t => {
    const f = fixture(t), samples = [1000, after], observed = [];
    const result = await runSweep(f.config, {
      ...f.options, apply: true, stateDir: f.dir,
      freeSpace: directory => {
        assert.equal(directory, f.dir);
        observed.push(fs.existsSync(f.tree));
        return samples.shift();
      },
    });
    assert.equal(result.metrics?.freeBefore, 1000);
    assert.equal(result.metrics.freeAfter, after);
    assert.deepEqual(observed, [true, false]);
    const { formatMarkdown } = await reportModule();
    assert.ok(formatMarkdown(result).includes(`Bytes freed: ${gain} bytes`));
  });
}

test('free bytes use available blocks times block size', async t => {
  const f = fixture(t), { readFreeSpace } = await reportModule();
  assert.equal(readFreeSpace(f.dir, () => ({ bavail: 7, bsize: 4096, bfree: 999 })), 28672);
  const measured = readFreeSpace(f.dir);
  assert.equal(typeof measured, 'number');
  assert.ok(measured > 0);
});

for (const [platform, stat, expected] of [
  ['win32', file => { assert.equal(file, 'C:/pagefile.sys'); return { size: 110000000000 }; }, 110000000000],
  ['win32', () => { throw new Error('access denied'); }, 'unknown'],
  ['linux', () => { throw new Error('must not stat'); }, 'n/a'],
  ['darwin', () => { throw new Error('must not stat'); }, 'n/a'],
]) {
  test(`pagefile size on ${platform} is ${expected}`, async () => {
    const { readPagefileSize } = await reportModule();
    assert.equal(readPagefileSize(platform, stat), expected);
  });
}

test('held worktrees are grouped by reason, including incomplete removal outcomes', async () => {
  const { formatMarkdown } = await reportModule();
  const markdown = formatMarkdown(report({ results: [
    { action: 'held', reason: 'dirty', path: '/trees/dirty-one' },
    { action: 'held', reason: 'locked', path: '/trees/locked' },
    { action: 'held', reason: 'dirty', path: '/trees/dirty-two' },
    { action: 'pending', reason: 'deregistered, directory remains; no retry', path: '/trees/pending' },
    { action: 'cleared', reason: 'node_modules: cleared', path: '/trees/cleared' },
  ] }));
  const held = markdown.split('## Held\n')[1].split('## Uncovered')[0];
  assert.equal((held.match(/^### dirty$/gm) ?? []).length, 1);
  assert.ok(held.indexOf('/trees/dirty-two') < held.indexOf('### locked'));
  for (const value of ['/trees/dirty-one', '/trees/dirty-two', '/trees/locked', '/trees/pending']) assert.ok(held.includes(value));
  assert.ok(markdown.split('## Cleared\n')[1].split('## Held')[0].includes('/trees/cleared'));
  assert.ok(markdown.includes('node_modules: cleared'));
});

test('removed trees appear only under Removed; caches cleared before a hold still appear under Cleared', async () => {
  const { formatMarkdown } = await reportModule();
  const markdown = formatMarkdown(report({ results: [
    { action: 'removed', path: '/trees/removed-with-cache', reason: 'worktree removed; branch retained; node_modules: cleared', mergeProof: { type: 'ancestry', count: 0, ref: 'origin/main', head } },
    { action: 'held', path: '/trees/held-after-clear', reason: 'foreign link: /shared; .next: cleared' },
  ] }));
  const cleared = markdown.split('## Cleared\n')[1].split('## Held')[0];
  assert.ok(!cleared.includes('/trees/removed-with-cache'));
  assert.ok(!cleared.includes('node_modules: cleared'));
  const removed = markdown.split('## Removed\n')[1].split('## Cleared')[0];
  assert.ok(removed.includes('/trees/removed-with-cache'));
  assert.ok(removed.includes('node_modules: cleared'));
  assert.match(markdown, /Removed: 1 worktrees/);
  assert.match(markdown, /Cleared: 1 worktrees/);
  assert.ok(cleared.includes('/trees/held-after-clear'));
  assert.ok(cleared.includes('.next: cleared'));
});

test('dry run is labeled and counts would-act worktrees without claiming measured gains', async () => {
  const { formatMarkdown } = await reportModule();
  const markdown = formatMarkdown(report({ apply: false, results: [
    { disposition: 'remove', path: '/trees/merged', reason: 'merged and clean', mergeProof: { type: 'pr', number: 17, head } },
    { disposition: 'clear', path: '/trees/idle', reason: 'idle dependencies' },
    { disposition: 'hold', path: '/trees/dirty', reason: 'dirty' },
    { disposition: 'protected', path: '/repos/primary', reason: 'primary checkout' },
  ] }));
  assert.match(markdown.split('\n')[0], /Dry run/i);
  assert.match(markdown, /Would remove: 1 worktrees/);
  assert.match(markdown, /Would clear: 1 worktrees/);
  assert.match(markdown, /Bytes freed: n\/a \(dry run\)/);
  assert.doesNotMatch(markdown, /Bytes freed: 400/);
  for (const value of ['/trees/merged', '/trees/idle', '/trees/dirty', '/repos/primary']) assert.ok(markdown.includes(value));
});

test('each removed entry carries its PR and head or zero ancestry proof', async () => {
  const { formatMarkdown } = await reportModule();
  const markdown = formatMarkdown(report({ results: [
    { action: 'removed', path: '/trees/pr', reason: 'worktree removed; branch retained', mergeProof: { type: 'pr', number: 17, head } },
    { action: 'removed', path: '/trees/ancestry', reason: 'worktree removed; branch retained', mergeProof: { type: 'ancestry', count: 0, ref: 'origin/main', head } },
  ] }));
  const pr = markdown.split('\n').find(line => line.includes('/trees/pr'));
  const ancestry = markdown.split('\n').find(line => line.includes('/trees/ancestry'));
  assert.match(pr, /PR #17/);
  assert.ok(pr.includes(head));
  assert.match(ancestry, /ancestry count: 0/);
  assert.ok(ancestry.includes('origin/main'));
});

test('dated report and latest are identical UTF-8 markdown and update on the same local date', async t => {
  const f = fixture(t), { writeReport } = await reportModule();
  const now = new Date(2026, 10, 5, 23, 30);
  const dated = path.join(f.dir, 'reports', '2026-11-05.md'), current = path.join(f.dir, 'reports', 'latest.md');
  writeReport(report({ failures: ['first run'] }), f.dir, now);
  writeReport(report({ failures: ['second run'] }), f.dir, now);
  assert.equal(fs.readFileSync(dated, 'utf8'), fs.readFileSync(current, 'utf8'));
  assert.ok(fs.readFileSync(current, 'utf8').includes('second run'));
  assert.ok(!fs.readFileSync(current, 'utf8').includes('first run'));
  assert.notEqual(fs.readFileSync(current)[0], 0xef);
});

test('CLI link-scan failure is first in the persisted report and exits nonzero', t => {
  const f = fixture(t);
  write(path.join(f.primary, 'node_modules'));
  const result = invoke(f);
  assert.equal(result.status, 1, result.stdout + result.stderr);
  const markdown = latest(f);
  assert.match(markdown.split('## Run-level failures\n')[1].split('## Repositories')[0], /link/i);
  assert.ok(markdown.indexOf('node_modules') < markdown.indexOf('## Totals'));
});

test('CLI recheck discovery failure is first in the report and exits nonzero', t => {
  const f = fixture(t), hook = path.join(f.dir, 'fail-registration.mjs');
  const config = path.join(f.dir, 'state', 'config.json');
  write(config, JSON.stringify(f.config));
  // Two successful registration reads build discovery. Fail only the fresh,
  // row-scoped third read, after classification has authorized removal.
  write(hook, `import childProcess from 'node:child_process';
import { syncBuiltinESMExports } from 'node:module';
const original = childProcess.execFileSync;
let reads = 0;
childProcess.execFileSync = function (executable, args, ...rest) {
  if (executable === 'git' && args.includes('worktree') && args.includes('list') && ++reads === 3) {
    throw new Error('simulated registration unavailable');
  }
  return original.call(this, executable, args, ...rest);
};
syncBuiltinESMExports();
`);
  const result = spawnSync(process.execPath, ['--import', pathToFileURL(hook).href, cli, '--config', config, '--apply'], {
    encoding: 'utf8', env: { ...process.env, HOME: f.home, USERPROFILE: f.home },
  });
  assert.equal(result.status, 1, result.stdout + result.stderr);
  assert.match(result.stdout.split('\n')[0], /^FAILURE\t.*discovery failed: simulated registration unavailable/);
  const markdown = latest(f);
  assert.match(markdown.split('## Run-level failures\n')[1].split('## Repositories')[0], /discovery failed: simulated registration unavailable/);
  assert.ok(markdown.indexOf('discovery failed') < markdown.indexOf('## Totals'));
  assert.ok(fs.existsSync(f.tree));
});

for (const args of [[], ['--apply']]) {
  test(`CLI ${args.length ? 'apply' : 'dry run'} reports a deleted junction target as a warning and exits zero`, t => {
    const f = fixture(t), target = path.join(f.dir, 'deleted-target'), dangling = path.join(f.tree, 'node_modules');
    fs.mkdirSync(target); junction(dangling, target); fs.rmdirSync(target);
    const result = invoke(f, args);
    assert.equal(result.status, 0, result.stdout + result.stderr);
    const runLevel = latest(f).split('## Run-level failures\n')[1].split('## Repositories')[0];
    assert.match(runLevel, /Warnings:/);
    assert.ok(runLevel.includes(dangling)); assert.match(runLevel, /ENOENT/);
    assert.equal(fs.existsSync(f.tree), args.length === 0);
  });
}

for (const kind of ['permission', 'dangling']) {
  test(`apply reports ${kind} warnings first encountered during snapshot refresh`, async t => {
    const f = fixture(t, { github: true }), denied = path.join(f.dir, 'denied');
    fs.mkdirSync(denied); f.config.roots.push(denied);
    let late = false, now = f.now;
    const original = fs.readdirSync;
    const mock = t.mock.method(fs, 'readdirSync', function (file, ...args) {
      if (kind === 'permission' && late && file === denied) throw Object.assign(new Error('permission denied'), { code: 'EPERM', path: denied });
      return original.call(this, file, ...args);
    });
    const dangling = path.join(f.primary, 'late-link');
    const result = await runSweep(f.config, { ...f.options, apply: true, clock: () => now, ghOutput: () => {
      late = true;
      now += 15 * 60000 + 1;
      if (kind === 'dangling') {
        const target = path.join(f.dir, 'deleted-target');
        fs.mkdirSync(target); junction(dangling, target); fs.rmdirSync(target);
      }
      return '[]';
    } });
    mock.mock.restore();
    assert.deepEqual(result.failures, []);
    assert.equal(result.results.find(row => row.path === f.tree).action, 'removed');
    const { formatMarkdown } = await reportModule();
    const runLevel = formatMarkdown(result).split('## Run-level failures\n')[1].split('## Repositories')[0];
    assert.match(runLevel, /Warnings:/);
    assert.ok(runLevel.includes(kind === 'permission' ? denied : dangling));
    assert.match(runLevel, kind === 'permission' ? /EPERM/ : /ENOENT/);
  });
}

for (const source of ['link scan', 'unreadable transcript', 'empty transcript']) {
  test(`apply surfaces ${source} failure first when it appears during snapshot refresh`, async t => {
    const f = fixture(t, { github: true });
    let now = f.now;
    const result = await runSweep(f.config, {
      ...f.options, apply: true, stateDir: f.dir, clock: () => now,
      ghOutput: () => {
        now += 15 * 60000 + 1;
        if (source === 'link scan') write(path.join(f.primary, 'node_modules'));
        else if (source === 'unreadable transcript') fs.unlinkSync(path.join(f.transcriptRoots.codex, 'records.jsonl'));
        else write(path.join(f.transcriptRoots.codex, 'records.jsonl'), '');
        return '[]';
      },
    });
    assert.ok(result.failures.length > 0, 'late run-level failure must affect the exit decision');
    const { formatMarkdown } = await reportModule();
    const failures = formatMarkdown(result).split('## Run-level failures\n')[1].split('## Repositories')[0];
    assert.match(failures, source === 'link scan' ? /link scan failed/ : /activity unknown/);
    assert.ok(fs.existsSync(f.tree));
  });
}

for (const args of [[], ['--apply']]) {
  test(`CLI ${args.length ? 'apply' : 'dry run'} persists both reports beside its config`, t => {
    const f = fixture(t), result = invoke(f, args);
    assert.equal(result.status, 0, result.stdout + result.stderr);
    const markdown = latest(f), reports = path.join(f.dir, 'state', 'reports');
    const dated = fs.readdirSync(reports).find(name => /^\d{4}-\d{2}-\d{2}\.md$/.test(name));
    assert.ok(dated);
    assert.equal(fs.readFileSync(path.join(reports, dated), 'utf8'), markdown);
    assert.equal(fs.existsSync(f.tree), args.length === 0);
    if (args.length) assert.match(markdown, /ancestry count: 0/);
    else assert.match(markdown, /^# .*Dry run/);
  });
}

test('CLI writes a failure report even when config loading crashes', t => {
  const f = fixture(t), config = path.join(f.dir, 'state', 'config.json');
  write(config, '{invalid json');
  const result = spawnSync(process.execPath, [cli, '--config', config], { encoding: 'utf8' });
  assert.equal(result.status, 1);
  assert.match(latest(f), /crash before report:.*config/i);
});

test('CLI default config writes reports under the default state directory', t => {
  const f = fixture(t), state = path.join(f.home, '.claude', 'worktree-sweep');
  write(path.join(state, 'config.json'), JSON.stringify(f.config));
  const result = spawnSync(process.execPath, [cli], {
    encoding: 'utf8', env: { ...process.env, HOME: f.home, USERPROFILE: f.home },
  });
  assert.equal(result.status, 0, result.stdout + result.stderr);
  assert.match(fs.readFileSync(path.join(state, 'reports', 'latest.md'), 'utf8'), /^# .*Dry run/);
});
