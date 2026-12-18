import assert from 'node:assert/strict';
import { spawnSync } from 'node:child_process';
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import test from 'node:test';
import { fixture, git, write } from './fixtures.mjs';
import { readOwner, writeOwner } from '../lib/owner.mjs';
import { freshTrees, handle } from '../record-hook.mjs';
import { registrations } from '../lib/discover.mjs';

const script = path.join(path.dirname(fileURLToPath(import.meta.url)), '..', 'record-hook.mjs');
function transcript(f, lines) {
  const file = path.join(f.dir, 'session.jsonl');
  fs.writeFileSync(file, lines.map(line => JSON.stringify(line)).join('\n') + '\n');
  return file;
}
const payload = (f, command, extra = {}) => ({ session_id: 'sess-1', transcript_path: null, cwd: f.primary, hook_event_name: 'PostToolUse',
  tool_name: 'Bash', tool_input: { command }, tool_response: { stdout: '', stderr: '' }, ...extra });

test('a git worktree add records the new tree with the session and its first prompt as purpose', t => {
  const f = fixture(t), tree = path.join(f.dir, 'trees', 'fresh');
  git(f.primary, 'worktree', 'add', '-b', 'fresh', tree);
  const file = transcript(f, [{ type: 'system' }, { type: 'user', message: { content: '<command-name>/x</command-name>' } },
    { type: 'user', message: { content: [{ type: 'text', text: 'Fix the export\nbutton please' }] } }]);
  const written = handle(payload(f, `git worktree add -b fresh ${tree}`, { transcript_path: file }));
  assert.deepEqual(written.map(p => path.resolve(p)), [path.resolve(tree)]);
  const owner = readOwner(tree);
  assert.equal(owner.creator.sessionId, 'sess-1');
  assert.equal(owner.purpose, 'Fix the export button please');
  assert.equal(owner.head, git(tree, 'rev-parse', 'HEAD'));
});

test('a custom session title wins over the first prompt', t => {
  const f = fixture(t), tree = path.join(f.dir, 'trees', 'fresh');
  git(f.primary, 'worktree', 'add', '-b', 'fresh', tree);
  const file = transcript(f, [{ type: 'user', message: { content: 'first prompt' } }, { type: 'custom-title', customTitle: 'Export work' }]);
  handle(payload(f, `git -C ${f.primary} worktree add ${tree}`, { cwd: f.dir, transcript_path: file }));
  assert.equal(readOwner(tree).purpose, 'Export work');
});

test('codex-job prepare output names the tree it created', t => {
  const f = fixture(t), tree = path.join(f.dir, 'trees', 'job');
  git(f.primary, 'worktree', 'add', '--detach', tree);
  handle(payload(f, `node codex-job.mjs prepare --repository ${f.primary} --path ${tree} --target main`,
    { cwd: f.dir, tool_response: { stdout: JSON.stringify({ status: 'settled', path: tree }) } }));
  assert.equal(readOwner(tree).creator.kind, 'claude-session');
});

test('an unrelated command writes nothing', t => {
  const f = fixture(t), tree = path.join(f.dir, 'trees', 'fresh');
  git(f.primary, 'worktree', 'add', '-b', 'fresh', tree);
  assert.deepEqual(handle(payload(f, 'ls -la')), []);
  assert.equal(readOwner(tree), null);
});

test('an old unrecorded tree with a fresh commit is not adopted by an unrelated worktree add', t => {
  const f = fixture(t), tree = path.join(f.dir, 'trees', 'fresh');
  // The fixture's topic tree was created moments ago; backdate its admin dir birth
  // is impossible, so judge by the window: simulate "now" 20 minutes later.
  f.commit();
  git(f.primary, 'worktree', 'add', '-b', 'fresh', tree);
  const later = Date.now() + 20 * 60000;
  assert.deepEqual(handle(payload(f, 'git worktree add somewhere-else'), later), []);
  assert.equal(readOwner(f.tree), null);
});

test('an already-recorded tree is not overwritten', t => {
  const f = fixture(t);
  writeOwner(f.tree, { createdAt: 'x', head: null, branch: 'topic', creator: { kind: 'herdr' }, purpose: 'issue #7' });
  handle(payload(f, `git worktree add ${f.tree}`));
  assert.equal(readOwner(f.tree).purpose, 'issue #7');
});

test('direct invocation records a herdr-made tree', t => {
  const f = fixture(t);
  const result = spawnSync(process.execPath, [script, '--path', f.tree, '--purpose', 'issue #7', '--creator', 'herdr', '--session', 'w-1'], { encoding: 'utf8' });
  assert.equal(result.status, 0, result.stderr);
  assert.deepEqual([readOwner(f.tree).creator.kind, readOwner(f.tree).purpose, readOwner(f.tree).creator.sessionId], ['herdr', 'issue #7', 'w-1']);
});

test('malformed input, a missing transcript, and a non-repository cwd all exit 0', t => {
  const f = fixture(t), env = { ...process.env, USERPROFILE: f.dir, HOME: f.dir };
  const plain = path.join(f.dir, 'plain'); fs.mkdirSync(plain);
  for (const input of ['{not json', JSON.stringify(payload(f, 'git worktree add x', { transcript_path: path.join(f.dir, 'missing.jsonl') })),
    JSON.stringify(payload(f, 'git worktree add x', { cwd: plain }))]) {
    const result = spawnSync(process.execPath, [script], { input, encoding: 'utf8', env });
    assert.equal(result.status, 0, result.stderr);
  }
  assert.match(fs.readFileSync(path.join(f.dir, '.claude', 'worktree-sweep', 'record-hook.log'), 'utf8'), /error/);
});

test('the window scan runs no git per existing worktree and stays fast (Astra F5)', t => {
  const f = fixture(t);
  for (let i = 0; i < 30; i++) git(f.primary, 'worktree', 'add', '--detach', path.join(f.dir, 'many', `t${i}`));
  const started = Date.now();
  assert.deepEqual(handle(payload(f, 'git worktree add elsewhere'), Date.now() + 20 * 60000), []);
  assert.ok(Date.now() - started < 3000, `took ${Date.now() - started} ms`);
});

test('fresh already-recorded trees are skipped without running git (Astra delta P2)', t => {
  const f = fixture(t), recorded = path.join(f.dir, 'many', 'rec'), fresh = path.join(f.dir, 'many', 'new');
  git(f.primary, 'worktree', 'add', '--detach', recorded);
  git(f.primary, 'worktree', 'add', '--detach', fresh);
  writeOwner(recorded, { createdAt: 'x', head: null, branch: null, creator: { kind: 'herdr' }, purpose: 'issue #7' });
  const listed = registrations(git(f.primary, 'worktree', 'list', '--porcelain', '-z'));
  const saved = process.env.PATH;
  process.env.PATH = '';
  let found;
  try { found = freshTrees(listed).map(tree => path.resolve(tree.path)); } finally { process.env.PATH = saved; }
  assert.ok(found.includes(path.resolve(fresh)));
  assert.ok(!found.includes(path.resolve(recorded)));
});

test('a tree named in another repository is recorded alone; a fresh tree in the cwd repository is not adopted', t => {
  // Live case 11-12: cwd in example-repo, command made a scripts-repo tree, and the
  // window adopted another session's fresh example-repo tree.
  const f = fixture(t), g = fixture(t), mine = path.join(g.dir, 'trees', 'mine');
  git(g.primary, 'worktree', 'add', '--detach', mine);
  const written = handle(payload(f, `git -C ${g.primary} worktree add --detach ${mine}`));
  assert.deepEqual(written.map(p => path.resolve(p)), [path.resolve(mine)]);
  assert.equal(readOwner(f.tree), null);
});

test('a relative worktree add path counts as named', t => {
  const f = fixture(t), mine = path.join(f.dir, 'trees', 'rel'), other = path.join(f.dir, 'trees', 'other');
  git(f.primary, 'worktree', 'add', '--detach', other);
  git(f.primary, 'worktree', 'add', '--detach', mine);
  const written = handle(payload(f, 'git worktree add --detach ../../trees/rel'));
  assert.deepEqual(written.map(p => path.resolve(p)), [path.resolve(mine)]);
  assert.equal(readOwner(other), null);
});

test('injected skill text and tool results are not taken as the purpose', t => {
  const f = fixture(t), tree = path.join(f.dir, 'trees', 'fresh');
  git(f.primary, 'worktree', 'add', '-b', 'fresh', tree);
  const file = transcript(f, [{ type: 'user', message: { content: '<command-message>x</command-message>' } },
    { type: 'user', isMeta: true, message: { content: 'Base directory for this skill: /x' } },
    { type: 'user', toolUseResult: {}, message: { content: [{ type: 'text', text: 'tool output' }] } },
    { type: 'user', message: { content: 'Clean up the export' } }]);
  handle(payload(f, `git worktree add -b fresh ${tree}`, { transcript_path: file }));
  assert.equal(readOwner(tree).purpose, 'Clean up the export');
});

test('a pathless create run from inside a recorded worktree still uses the window (Sol 1)', t => {
  const f = fixture(t), fresh = path.join(f.dir, 'trees', 'made');
  writeOwner(f.tree, { createdAt: 'x', head: null, branch: 'topic', creator: { kind: 'herdr' }, purpose: 'issue #7' });
  git(f.primary, 'worktree', 'add', '--detach', fresh);
  const written = handle(payload(f, 'some-tool worktree create', { cwd: f.tree }));
  assert.ok(written.map(p => path.resolve(p)).includes(path.resolve(fresh)));
});

test('a branch name that matches an existing tree path is not recorded (Sol 2)', t => {
  const f = fixture(t), mine = path.join(f.dir, 'trees', 'mine');
  git(f.primary, 'worktree', 'add', '--detach', mine);
  const written = handle(payload(f, 'git worktree add -b topic mine', { cwd: path.join(f.dir, 'trees') }), Date.now() + 20 * 60000);
  assert.deepEqual(written.map(p => path.resolve(p)), [path.resolve(mine)]);
  assert.equal(readOwner(f.tree), null);
});

test('chained adds resolve each operand against its own -C (Sol 3)', t => {
  const f = fixture(t), g = fixture(t), a = path.join(f.primary, 'mine'), b = path.join(g.primary, 'mine');
  git(f.primary, 'worktree', 'add', '--detach', a);
  git(g.primary, 'worktree', 'add', '--detach', b);
  const written = handle(payload(f, `git -C ${f.primary} worktree add --detach mine; git -C ${g.primary} worktree add --detach mine`, { cwd: f.dir }));
  assert.deepEqual(written.map(p => path.resolve(p)).sort(), [path.resolve(a), path.resolve(b)].sort());
});

// Attribution decision table (closes the hook-attribution contract after two review
// rounds): each command form must record exactly the named tree in repository g, never
// the fresh unrelated tree f.tree in the cwd repository, inside or outside the window.
for (const [label, form] of [
  ['quoted path holding a semicolon', (repo, tree) => `git -C ${repo} worktree add --detach "${tree}"`],
  ['bash line continuation', (repo, tree) => `git -C ${repo} worktree add \\\n  --detach "${tree}"`],
  ['powershell line continuation', (repo, tree) => `git -C ${repo} worktree add ` + '`' + `\r\n  --detach "${tree}"`],
  ['chained after cd', (repo, tree) => `cd ${repo} && git worktree add --detach "${tree}" && echo done`],
]) {
  for (const later of [0, 20 * 60000]) {
    test(`attribution: ${label}${later ? ' outside the window' : ''}`, { skip: label.startsWith('powershell') && process.platform !== 'win32' }, t => {
      const f = fixture(t), g = fixture(t), mine = path.join(g.dir, 'trees', 'mine;part');
      git(g.primary, 'worktree', 'add', '--detach', mine);
      const written = handle(payload(f, form(g.primary, mine), label.startsWith('powershell') ? { tool_name: 'PowerShell' } : {}), Date.now() + later);
      assert.deepEqual(written.map(p => path.resolve(p)), [path.resolve(mine)]);
      assert.equal(readOwner(f.tree), null);
    });
  }
}

// On macOS /tmp and /var are symlinks into /private, and git registers the real path.
// A command that spells the tree through a symlink still names that tree.
test('a tree named through a symlinked parent is recorded, outside the window too', t => {
  const f = fixture(t), g = fixture(t), alias = path.join(f.dir, 'alias');
  fs.symlinkSync(g.dir, alias, 'junction');
  const spelled = path.join(alias, 'trees', 'mine'), real = path.join(g.dir, 'trees', 'mine');
  git(g.primary, 'worktree', 'add', '--detach', spelled);
  const written = handle(payload(f, `git -C ${g.primary} worktree add --detach ${spelled}`), Date.now() + 20 * 60000);
  assert.deepEqual(written, [real]);
  assert.equal(readOwner(spelled).creator.sessionId, 'sess-1');
});

test('direct invocation accepts a tree spelled through a symlinked parent', t => {
  const f = fixture(t), alias = path.join(f.dir, 'alias');
  fs.symlinkSync(f.dir, alias, 'junction');
  const result = spawnSync(process.execPath, [script, '--path', path.join(alias, 'trees', 'topic'), '--creator', 'herdr'], { encoding: 'utf8' });
  assert.equal(result.status, 0, result.stderr);
  assert.equal(readOwner(f.tree).creator.kind, 'herdr');
});

test('a tree named only in JSON printed on stdout is recorded outside the window', t => {
  const f = fixture(t), tree = path.join(f.dir, 'trees', 'job');
  git(f.primary, 'worktree', 'add', '--detach', tree);
  const written = handle(payload(f, `node codex-job.mjs prepare --repository ${f.primary} --target main`,
    { tool_response: { stdout: JSON.stringify({ status: 'settled', path: tree }) + '\n' } }), Date.now() + 20 * 60000);
  assert.deepEqual(written, [tree]);
});

test('JSON stdout preserves spaces and native path separators in the named tree', t => {
  const f = fixture(t), tree = path.join(f.dir, 'trees', 'job with spaces');
  git(f.primary, 'worktree', 'add', '--detach', tree);
  const written = handle(payload(f, `node codex-job.mjs prepare --repository "${f.primary}" --target main`,
    { tool_response: { stdout: JSON.stringify({ status: 'settled', path: tree }) + '\n' } }), Date.now() + 20 * 60000);
  assert.deepEqual(written, [tree]);
  assert.equal(readOwner(f.tree), null);
});
