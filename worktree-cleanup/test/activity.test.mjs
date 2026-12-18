import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import { fixture, write, age, junction, git } from './fixtures.mjs';

async function run(f) { return (await import('../sweep.mjs')).runSweep(f.config, f.options); }
function row(report, f) { return report.results.find(r => r.path === f.tree); }

test('record timestamps govern the 71/73 hour cutoff for both transcript formats', async t => {
  const f = fixture(t);
  for (const kind of ['codex', 'claude']) {
    f.transcript(kind, 71, path.join(f.tree, 'src'));
    assert.equal(row(await run(f), f).reason, 'transcript activity');
    f.transcript(kind, 73);
    assert.equal(row(await run(f), f).disposition, 'remove');
  }
});

test('unreadable, malformed, and zero-record transcript sources are run failures and hold', async t => {
  const f = fixture(t), source = f.transcriptRoots.codex;
  for (const contents of ['', '{bad json\n', JSON.stringify({ timestamp: new Date(f.now - 73 * 3600000).toISOString(), cwd: f.tree })]) {
    write(path.join(source, 'records.jsonl'), contents);
    const report = await run(f);
    assert.ok(report.failures.length); assert.equal(row(report, f).disposition, 'hold');
  }
  f.options.transcriptRoots = { ...f.transcriptRoots, codex: path.join(f.dir, 'missing-transcripts') };
  assert.ok((await run(f)).failures.some(failure => /transcript/.test(failure)));
  f.options.transcriptRoots = f.transcriptRoots;
  f.transcript('codex', 0, f.seed);
  const claudeFile = path.join(f.transcriptRoots.claude, 'records.jsonl');
  for (const contents of ['null', '[]', JSON.stringify({ cwd: f.tree, timestamp: 'invalid' })]) {
    write(claudeFile, contents);
    assert.ok((await run(f)).failures.some(failure => /claude transcripts.*Invalid transcript/.test(failure)));
  }
  f.transcript('claude', 0, f.seed);
  const original = fs.lstatSync;
  const mock = t.mock.method(fs, 'lstatSync', function (file, ...args) {
    if (file === claudeFile) throw Object.assign(new Error('permission denied'), { code: 'EACCES', path: claudeFile });
    return original.call(this, file, ...args);
  });
  const report = await run(f);
  mock.mock.restore();
  assert.ok(report.failures.some(failure => /claude transcripts.*permission denied/.test(failure)));
  assert.equal(row(report, f).disposition, 'hold');
});

test('timestamped transcripts with no recognizable cwd records fail the source', async t => {
  const f = fixture(t);
  write(path.join(f.transcriptRoots.codex, 'records.jsonl'), JSON.stringify({ timestamp: new Date(f.now).toISOString(), renamed_cwd: f.tree }) + '\n');
  const report = await run(f);
  assert.ok(report.failures.some(failure => /codex transcripts.*zero records/.test(failure)));
  assert.equal(row(report, f).disposition, 'hold');
});

test('Codex skips truncated JSON lines while retaining valid activity records in window', async t => {
  const f = fixture(t), { readActivity } = await import('../lib/activity.mjs');
  const timestamp = new Date(f.now).toISOString();
  const valid = JSON.stringify({ cwd: f.tree, timestamp });
  write(path.join(f.transcriptRoots.codex, 'records.jsonl'), ['{"unterminated": "abc', valid, '{bad json'].join('\n'));
  const evidence = await readActivity(f.config, f.options);
  assert.deepEqual(evidence.failures, []);
  assert.equal(evidence.transcriptCounts.codex, 1);
  assert.equal(row(await run(f), f).reason, 'transcript activity');
});

test('Claude skips missing fields, relative cwds and partial JSON while retaining usable activity', async t => {
  const f = fixture(t), { readActivity } = await import('../lib/activity.mjs');
  const timestamp = new Date(f.now).toISOString();
  const invalid = [
    { timestamp }, { cwd: f.tree }, { cwd: f.tree, timestamp: null },
    { cwd: 'relative/tree', timestamp }, { cwd: null, timestamp },
  ].map(JSON.stringify);
  const valid = JSON.stringify({ cwd: f.tree, timestamp });
  write(path.join(f.transcriptRoots.claude, 'records.jsonl'), [...invalid, '{bad json', valid, '{"cwd":'].join('\n'));
  const evidence = await readActivity(f.config, f.options);
  assert.deepEqual(evidence.failures, []);
  assert.equal(evidence.transcriptCounts.claude, 1);
  assert.ok(evidence.paths.some(entry => entry.path === f.tree));
  assert.equal(row(await run(f), f).reason, 'transcript activity');
});

test('Claude skipped records still fail KTD10 when no usable records remain in the window', async t => {
  const f = fixture(t), { readActivity } = await import('../lib/activity.mjs');
  const timestamp = new Date(f.now).toISOString();
  write(path.join(f.transcriptRoots.claude, 'records.jsonl'), [
    JSON.stringify({ cwd: f.tree }), JSON.stringify({ timestamp }),
    JSON.stringify({ cwd: 'relative/tree', timestamp }), '{bad json',
    JSON.stringify({ cwd: f.tree, timestamp: new Date(f.now - 73 * 3600000).toISOString() }),
  ].join('\n'));
  const evidence = await readActivity(f.config, f.options);
  assert.deepEqual(evidence.failures, ['claude transcripts: zero records in window']);
  assert.equal(evidence.transcriptCounts.claude, 0);
  assert.equal(row(await run(f), f).disposition, 'hold');
});

test('old transcript files are not read, and worktree-state records are recognized', async t => {
  const f = fixture(t), root = f.transcriptRoots.claude;
  write(path.join(root, 'old.jsonl'), 'malformed');
  const old = new Date(f.now - 74 * 3600000); fs.utimesSync(path.join(root, 'old.jsonl'), old, old);
  assert.equal(row(await run(f), f).disposition, 'remove');
  write(path.join(root, 'worktree.jsonl'), JSON.stringify({ timestamp: new Date(f.now).toISOString(), type: 'worktree-state', worktreeSession: { worktreePath: f.tree } }) + '\n');
  assert.equal(row(await run(f), f).reason, 'transcript activity');
});

test('a linked project memory folder is skipped; any other transcript link still fails', async t => {
  const f = fixture(t), { readActivity } = await import('../lib/activity.mjs');
  const root = f.transcriptRoots.claude, target = path.join(f.dir, 'shared-memory');
  write(path.join(target, 'MEMORY.md'), '# index\n');
  write(path.join(root, 'C--project', 'session.jsonl'), JSON.stringify({ timestamp: new Date(f.now).toISOString(), cwd: f.tree }) + '\n');
  junction(path.join(root, 'C--project', 'memory'), target);
  let evidence = await readActivity(f.config, f.options);
  assert.deepEqual(evidence.failures.filter(x => x.startsWith('claude')), []);
  junction(path.join(root, 'C--project', 'notes'), target);
  evidence = await readActivity(f.config, f.options);
  assert.ok(evidence.failures.some(x => x.startsWith('claude transcripts: Linked evidence:')));
});

test('recent regular files hold; dependency, .git, and linked target changes do not', async t => {
  const f = fixture(t);
  const source = path.join(f.tree, 'src', 'file.txt'), recent = new Date(f.now - 2 * 3600000);
  fs.utimesSync(source, recent, recent);
  assert.equal(row(await run(f), f).reason, 'recent files');
  age(f.tree, 5, f.now);
  write(path.join(f.tree, 'node_modules', 'fresh'));
  write(path.join(f.tree, '.next', 'fresh'));
  const target = path.join(f.dir, 'outside'); write(path.join(target, 'fresh'));
  junction(path.join(f.tree, 'node_modules', 'link'), target);
  assert.equal(row(await run(f), f).disposition, 'remove');
});

test('process commands and macOS cwd evidence hold; unreadable processes fail the run', async t => {
  const f = fixture(t);
  f.options.processes = [{ pid: 123, command: `editor "${f.tree}"` }];
  assert.equal(row(await run(f), f).reason, 'process activity');
  if (['win32', 'darwin'].includes(process.platform)) {
    f.options.processes = [{ pid: 123, command: `editor "${f.tree.toUpperCase().replaceAll('\\', '/')}"` }];
    assert.equal(row(await run(f), f).reason, 'process activity');
  }
  f.options.processes = []; f.options.processCwds = [path.join(f.tree, 'src')];
  assert.equal(row(await run(f), f).reason, 'process cwd');
  f.options.processCwds = []; f.options.processes = () => { throw new Error('unavailable'); };
  const report = await run(f); assert.ok(report.failures.length); assert.equal(row(report, f).disposition, 'hold');
});

test('nonterminal live jobs and recent logs hold; terminal old logs release', async t => {
  const f = fixture(t), job = path.join(f.jobsRoot, 'job');
  write(path.join(job, 'manifest.json'), JSON.stringify({ cwd: path.join(f.tree, 'src'), pid: 123, started_at: new Date(f.now - 86400000).toISOString() }));
  f.options.processes = [{ pid: 123, command: 'worker' }];
  assert.equal(row(await run(f), f).reason, 'codex job');
  write(path.join(job, 'terminal.json'), '{}');
  assert.equal(row(await run(f), f).disposition, 'remove');
  write(path.join(job, 'stdout.log'));
  assert.equal(row(await run(f), f).reason, 'codex job');
  age(job, 1, f.now);
  assert.equal(row(await run(f), f).disposition, 'remove');
  fs.unlinkSync(path.join(job, 'terminal.json')); f.options.processes = [];
  assert.equal(row(await run(f), f).disposition, 'remove');
  write(path.join(job, 'manifest.json'), '{}');
  assert.ok((await run(f)).failures.some(failure => /job/.test(failure)));
});

test('index lock and registered git lock hold worktrees', async t => {
  const f = fixture(t);
  const gitDir = git(f.tree, 'rev-parse', '--absolute-git-dir');
  write(path.join(gitDir, 'index.lock'));
  assert.equal(row(await run(f), f).reason, 'index.lock');
  fs.unlinkSync(path.join(gitDir, 'index.lock'));
  git(f.primary, 'worktree', 'lock', f.tree);
  assert.equal(row(await run(f), f).reason, 'locked');
});
