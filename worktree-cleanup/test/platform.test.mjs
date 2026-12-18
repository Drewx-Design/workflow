import assert from 'node:assert/strict';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import test from 'node:test';
import { canonicalPath, commandKey, expandPath, hookSegments, isWithin, normalizePath, processList, processCwds } from '../lib/platform.mjs';
import { command } from '../lib/discover.mjs';
import { fixture, junction } from './fixtures.mjs';

test('Windows drive, UNC, and long-path spellings preserve containment boundaries', () => {
  assert.equal(normalizePath('C:\\Repo\\', 'win32'), 'c:/repo');
  assert.ok(isWithin('C:/Repo', 'c:\\repo\\child', 'win32'));
  assert.ok(!isWithin('C:/Repo', 'c:/repo-other', 'win32'));
  assert.ok(isWithin('C:/', 'c:/repo', 'win32'));
  assert.equal(normalizePath('\\\\?\\C:\\Repo', 'win32'), normalizePath('C:/Repo', 'win32'));
  assert.equal(normalizePath('\\\\?\\UNC\\Server\\Share\\Repo', 'win32'), normalizePath('\\\\server\\share\\repo', 'win32'));
  assert.equal(commandKey('node "C:\\Repo\\child"', 'win32'), 'node "c:/repo/child"');
});

test('Darwin folds case while POSIX backslashes remain literal', () => {
  assert.equal(normalizePath(path.resolve('Example'), 'darwin'), normalizePath(path.resolve('EXAMPLE'), 'darwin'));
  assert.equal(commandKey('node /Repo\\child', 'darwin'), 'node /repo\\child');
});

test('Mac /var and /private/var spellings identify the same directory', { skip: process.platform !== 'darwin' }, t => {
  const alias = fs.mkdtempSync('/var/tmp/worktree-sweep-test-'), real = fs.realpathSync(alias);
  t.after(() => fs.rmdirSync(alias));
  assert.notEqual(alias, real);
  assert.equal(canonicalPath(alias), real);
  assert.equal(normalizePath(canonicalPath(alias)), normalizePath(real));
  assert.ok(isWithin(canonicalPath(alias), path.join(real, 'child')));
});

test('Darwin comparisons retain an intermediate link location for protection', t => {
  const f = fixture(t), store = path.join(f.dir, 'store'), link = path.join(f.tree, 'node_modules');
  fs.mkdirSync(store); junction(link, store);
  assert.ok(isWithin(f.tree, link, 'darwin'));
  assert.ok(!isWithin(f.tree, canonicalPath(link), 'darwin'));
});

test('Windows config expands tilde and environment variables; missing variables fail', () => {
  assert.equal(expandPath('~/CodeProjects', {}, 'win32'), path.join(os.homedir(), 'CodeProjects'));
  if (process.platform === 'win32') assert.equal(expandPath('~\\CodeProjects', {}, 'win32'), path.join(os.homedir(), 'CodeProjects'));
  assert.equal(expandPath('%SWEEP_ROOT%/trees', { SWEEP_ROOT: os.tmpdir() }, 'win32'), path.join(os.tmpdir(), 'trees'));
  assert.throws(() => expandPath('%SWEEP_MISSING%', {}, 'win32'), /environment variable missing/);
  assert.equal(expandPath('%SWEEP_ROOT%', {}, 'darwin'), path.resolve('%SWEEP_ROOT%'));
});

for (const tool of ['PowerShell', 'Bash']) {
  test(`${tool} hook splitter preserves quoted separators and splits chains`, () => {
    assert.deepEqual(hookSegments(`git worktree add "a;b|c&d"; next && last\nend`, tool), ['git worktree add "a;b|c&d"', ' next ', '', ' last', 'end']);
    assert.deepEqual(hookSegments("git worktree add 'a;b|c&d' | next", tool), ["git worktree add 'a;b|c&d' ", ' next']);
    const escape = tool === 'PowerShell' ? '`' : '\\';
    assert.deepEqual(hookSegments(`git worktree add ${escape}\n "a;b"`, tool), ['git worktree add   "a;b"']);
    const quoted = `echo "a${escape}";b"; next`;
    assert.deepEqual(hookSegments(quoted, tool), [quoted.slice(0, -6), ' next']);
  });
}

test('PowerShell continuation is joined; POSIX backticks retain their meaning', () => {
  assert.deepEqual(hookSegments('git worktree add `\r\n "a;b"', 'PowerShell'), ['git worktree add   "a;b"']);
  assert.deepEqual(hookSegments('echo `\nnext', 'Bash'), ['echo `', 'next']);
});

test('process listing selects CIM on Windows and ps on macOS', () => {
  assert.deepEqual(processList((executable, args) => {
    assert.equal(executable, 'powershell.exe');
    assert.match(args.at(-1), /Get-CimInstance Win32_Process/);
    return '\uFEFF[{"ProcessId":123,"CommandLine":"node C:\\\\Repo"},{"ProcessId":4,"CommandLine":null}]';
  }, 'win32'), [{ pid: 123, command: 'node C:\\Repo' }, { pid: 4, command: '' }]);
  assert.deepEqual(processList((executable, args) => {
    assert.equal(executable, 'ps');
    assert.deepEqual(args, ['-axo', 'pid=,command=']);
    return ' 123 node /Repo\n';
  }, 'darwin'), [{ pid: 123, command: 'node /Repo' }]);
  assert.throws(() => processList(() => '{}', 'win32'), /Invalid CIM/);
  assert.throws(() => processList(() => 'bad output', 'darwin'), /Invalid ps/);
});

test('cwd listing uses lsof only on macOS and rejects unknown output', () => {
  assert.deepEqual(processCwds(() => { throw new Error('must not run'); }, 'win32'), []);
  assert.deepEqual(processCwds((executable, args) => {
    assert.equal(executable, 'lsof');
    assert.deepEqual(args, ['-a', '-d', 'cwd', '-Fn']);
    return 'p123\nfcwd\nn/Repo\n';
  }, 'darwin'), ['/Repo']);
  assert.throws(() => processCwds(() => 'unknown', 'darwin'), /Invalid lsof/);
  assert.throws(() => processCwds(() => 'p123\nfcwd\n', 'darwin'), /Empty lsof/);
});

test('native process listing finds this live Node process', () => {
  assert.ok(processList(command).some(row => row.pid === process.pid && /node/i.test(row.command)));
});
