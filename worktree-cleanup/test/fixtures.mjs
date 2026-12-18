import { execFileSync } from 'node:child_process';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { createHash } from 'node:crypto';

export function git(cwd, ...args) {
  return execFileSync('git', [...(process.platform === 'win32' ? ['-c', 'core.longpaths=true'] : []), '-C', cwd, ...args], { encoding: 'utf8', windowsHide: true, stdio: ['ignore', 'pipe', 'pipe'] }).trim();
}

export function write(file, contents = 'fixture\n') {
  fs.mkdirSync(path.dirname(file), { recursive: true });
  fs.writeFileSync(file, contents);
}

export function age(root, days, now = Date.now()) {
  const stamp = new Date(now - days * 86400000);
  for (const name of fs.readdirSync(root)) {
    if (name === '.git') continue;
    const file = path.join(root, name), stat = fs.lstatSync(file);
    if (stat.isSymbolicLink()) continue;
    if (stat.isDirectory()) age(file, days, now);
    fs.utimesSync(file, stamp, stamp);
  }
}

export function junction(link, target) {
  fs.mkdirSync(path.dirname(link), { recursive: true });
  fs.symlinkSync(target, link, 'junction');
}

export function contents(root) {
  const entries = [];
  function walk(dir) {
    for (const name of fs.readdirSync(dir).sort()) {
      if (name === '.git') continue;
      const file = path.join(dir, name), stat = fs.lstatSync(file);
      entries.push([path.relative(root, file), stat.isSymbolicLink() ? fs.readlinkSync(file) : stat.isFile() ? createHash('sha256').update(fs.readFileSync(file)).digest('hex') : 'directory']);
      if (stat.isDirectory() && !stat.isSymbolicLink()) walk(file);
    }
  }
  walk(root);
  return entries;
}

export function fixture(t, { branch = 'main', github = false } = {}) {
  // Match Git's physical fixture paths, including macOS /var and Windows 8.3 TEMP.
  const temp = fs.mkdtempSync(path.join(os.tmpdir(), 'worktree-sweep-test-'));
  const dir = process.platform === 'win32' ? fs.realpathSync.native(temp) : fs.realpathSync(temp);
  // All removals are confined to this fixture's freshly allocated temp directory.
  t.after(() => fs.rmSync(dir, { recursive: true, force: true, maxRetries: 3 }));
  const seed = path.join(dir, 'seed'), remote = path.join(dir, 'remote.git');
  const primary = path.join(dir, 'repositories', 'primary'), tree = path.join(dir, 'trees', 'topic');
  fs.mkdirSync(seed);
  git(seed, 'init', '-b', branch);
  git(seed, 'config', 'user.name', 'Sweep test');
  git(seed, 'config', 'user.email', 'sweep@example.invalid');
  write(path.join(seed, 'src', 'file.txt'));
  // No trailing slash on node_modules: on macOS a linked node_modules is a symlink, and git matches
  // `dir/` patterns only against real directories.
  write(path.join(seed, '.gitignore'), 'node_modules\n.next/\n.env.local\nnotes.local\ncoverage/\n.turbo/\ntest-results/\nplaywright-report/\nnext-env.d.ts\n.eslintcache\n*.tsbuildinfo\n');
  git(seed, 'add', '.');
  git(seed, 'commit', '-m', 'initial');
  git(dir, 'clone', '--bare', seed, remote);
  git(dir, 'clone', remote, primary);
  git(primary, 'config', 'user.name', 'Sweep test');
  git(primary, 'config', 'user.email', 'sweep@example.invalid');
  if (github) git(primary, 'remote', 'add', 'github', 'https://github.com/example/sweep-fixture.git');
  git(primary, 'worktree', 'add', '-b', 'topic', tree);
  const now = Date.now();
  age(tree, 5, now);
  const home = path.join(dir, 'home');
  const transcriptRoots = { codex: path.join(home, '.codex', 'sessions'), claude: path.join(home, '.claude', 'projects') };
  for (const [kind, root] of Object.entries(transcriptRoots)) {
    write(path.join(root, 'records.jsonl'), JSON.stringify({ timestamp: new Date(now).toISOString(), ...(kind === 'codex' ? { type: 'session_meta', payload: { cwd: seed } } : { cwd: seed }) }) + '\n');
  }
  const jobsRoot = path.join(home, '.claude', 'codex-jobs');
  fs.mkdirSync(jobsRoot, { recursive: true });
  const config = { roots: [primary], protected: [], idleDays: 14, transcriptHours: 72, jobLogMinutes: 60 };
  const options = { now, transcriptRoots, jobsRoot, processes: [], processCwds: [], ghOutput: () => '[]' };
  let commitNumber = 0;
  function commit() {
    write(path.join(tree, 'extra.txt'), String(++commitNumber));
    git(tree, 'add', '.');
    git(tree, 'commit', '-m', 'extra');
    age(tree, 5, now);
    return git(tree, 'rev-parse', 'HEAD');
  }
  function pr(overrides = {}) {
    return { number: 1, headRefName: 'topic', headRefOid: git(tree, 'rev-parse', 'HEAD'), state: 'MERGED', baseRefName: branch, ...overrides };
  }
  function transcript(kind, hours, cwd = tree) {
    write(path.join(transcriptRoots[kind], 'records.jsonl'), [
      { timestamp: new Date(now).toISOString(), cwd: seed },
      { timestamp: new Date(now - hours * 3600000).toISOString(), ...(kind === 'codex' ? { type: 'turn_context', payload: { cwd } } : { cwd }) },
    ].map(JSON.stringify).join('\n') + '\n');
  }
  return { dir, primary, tree, remote, seed, home, now, config, options, transcriptRoots, jobsRoot, commit, pr, transcript };
}
