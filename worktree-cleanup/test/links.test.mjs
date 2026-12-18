import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import { fixture, write, junction, age, git } from './fixtures.mjs';

test('link scan warns when a listed child vanishes, but a missing configured root fails', async t => {
  const f = fixture(t), root = path.join(f.dir, 'consumers'), vanished = path.join(root, 'a-vanished');
  fs.mkdirSync(vanished, { recursive: true });
  const valid = path.join(root, 'z-valid'); junction(valid, f.tree);
  const readdir = fs.readdirSync;
  const mock = t.mock.method(fs, 'readdirSync', function (file, ...args) {
    const entries = readdir.call(this, file, ...args);
    if (file === root) fs.rmdirSync(vanished);
    return entries;
  });
  const { scanLinks } = await import('../lib/links.mjs');
  const scan = scanLinks({ roots: [root] }, { repositories: [] });
  mock.mock.restore();
  assert.deepEqual(scan.failures, []);
  assert.ok(scan.warnings.some(warning => warning.includes(vanished) && warning.includes('ENOENT')));
  assert.deepEqual(scan.links, [{ path: valid, target: fs.realpathSync(f.tree) }]);
  assert.ok(scanLinks({ roots: [vanished] }, { repositories: [] }).failures.some(failure => failure.includes('ENOENT')));
});

test('root, scoped dependency, and .next junction targets protect their containing worktrees', async t => {
  const f = fixture(t), { runSweep } = await import('../sweep.mjs');
  const target = path.join(f.tree, 'node_modules', 'target'); write(path.join(target, 'sentinel'));
  for (const relative of ['root-link', 'node_modules/linked', 'node_modules/@scope/linked', '.next']) {
    const link = path.join(f.primary, relative); junction(link, target);
    const report = await runSweep(f.config, f.options);
    const row = report.results.find(r => r.path === f.tree);
    assert.equal(row.disposition, 'protected'); assert.equal(row.reason, 'link target');
    assert.ok(report.links.durationMs >= 0);
    fs.unlinkSync(link);
  }
  assert.equal(fs.readFileSync(path.join(target, 'sentinel'), 'utf8'), 'fixture\n');
});

test('root immediate-child junction is scanned even outside a repository', async t => {
  const f = fixture(t), { runSweep } = await import('../sweep.mjs');
  const other = path.join(f.dir, 'other'); fs.mkdirSync(other);
  junction(path.join(other, 'consumer'), f.tree); f.config.roots.push(other);
  const report = await runSweep(f.config, f.options);
  assert.equal(report.results.find(r => r.path === f.tree).disposition, 'protected');
});

test('one unreadable scan root disables removal and clearing throughout the run', async t => {
  const f = fixture(t), { runSweep } = await import('../sweep.mjs');
  const bad = path.join(f.dir, 'not-a-directory'); write(bad);
  const other = path.join(f.dir, 'other'); fs.mkdirSync(other);
  junction(path.join(other, 'target'), path.join(f.tree, 'src'));
  f.config.roots.push(bad, other);
  const report = await runSweep(f.config, f.options);
  assert.ok(report.failures.some(failure => /link scan/.test(failure)));
  assert.ok(report.results.every(r => !['remove', 'clear'].includes(r.disposition)));
  fs.unlinkSync(path.join(other, 'target'));
  f.commit(); write(path.join(f.tree, 'node_modules', 'x')); age(f.tree, 20, f.now);
  assert.equal((await runSweep(f.config, f.options)).results.find(r => r.path === f.tree).disposition, 'hold');
});

for (const operation of ['readdirSync', 'lstatSync']) for (const code of ['EPERM', 'EACCES']) {
  test(`link scan warns on ${operation} ${code} and still protects readable sibling links`, async t => {
    const f = fixture(t), root = path.join(f.dir, 'consumers'), denied = path.join(root, 'denied');
    fs.mkdirSync(denied, { recursive: true });
    const link = path.join(root, 'valid-link'); junction(link, f.tree);
    const original = fs[operation];
    const mock = t.mock.method(fs, operation, function (file, ...args) {
      if (file === denied || (operation === 'readdirSync' && file === root)) {
        const deniedPath = operation === 'readdirSync' ? root : denied;
        throw Object.assign(new Error('permission denied'), { code, path: deniedPath });
      }
      return original.call(this, file, ...args);
    });
    const { scanLinks } = await import('../lib/links.mjs');
    // A denied directory must not prevent scanning another root; a denied child
    // must not prevent scanning later siblings in the same root.
    const scan = scanLinks({ roots: operation === 'readdirSync' ? [root, link] : [root] }, { repositories: [] });
    mock.mock.restore();
    assert.deepEqual(scan.failures, []);
    assert.ok(scan.warnings.some(warning => warning.includes(operation === 'readdirSync' ? root : denied) && warning.includes(code)));
    assert.ok(scan.links.some(entry => entry.path === link && entry.target === fs.realpathSync(f.tree)));
  });
}

test('dangling junctions are warnings and do not hide valid sibling targets', async t => {
  const f = fixture(t), root = path.join(f.dir, 'consumers'), target = path.join(f.dir, 'deleted-target');
  fs.mkdirSync(target);
  const dangling = path.join(root, 'dangling'), valid = path.join(root, 'valid');
  junction(dangling, target); junction(valid, f.tree);
  fs.rmdirSync(target);
  assert.equal(fs.lstatSync(dangling).isSymbolicLink(), true);
  const { scanLinks } = await import('../lib/links.mjs');
  const scan = scanLinks({ roots: [root] }, { repositories: [] });
  assert.deepEqual(scan.failures, []);
  assert.ok(scan.warnings.some(warning => warning.includes(dangling) && warning.includes('ENOENT')));
  assert.ok(scan.links.some(link => link.path === valid && link.target === fs.realpathSync(f.tree)));
  assert.ok(scan.links.every(link => link.path === valid ? path.relative(fs.realpathSync(f.tree), fs.realpathSync(link.target)) === "" : link.path === dangling && link.target === target));
});

test('scoped dependency permission warnings do not hide sibling link targets', async t => {
  const f = fixture(t), denied = path.join(f.primary, 'node_modules', '@types', 'denied');
  fs.mkdirSync(denied, { recursive: true });
  const link = path.join(path.dirname(denied), 'valid'); junction(link, f.tree);
  const original = fs.lstatSync;
  const mock = t.mock.method(fs, 'lstatSync', function (file, ...args) {
    if (file === denied) throw Object.assign(new Error('permission denied'), { code: 'EACCES', path: denied });
    return original.call(this, file, ...args);
  });
  const { runSweep } = await import('../sweep.mjs');
  const report = await runSweep(f.config, f.options);
  mock.mock.restore();
  assert.deepEqual(report.failures, []);
  assert.ok(report.links.warnings.some(warning => warning.includes(denied) && warning.includes('EACCES')));
  assert.equal(report.results.find(row => row.path === f.tree).reason, 'link target');
});

for (const disposition of ['remove', 'clear']) for (const apply of [false, true]) {
  test(`permission warnings allow ${apply ? 'apply' : 'dry-run'} ${disposition}`, async t => {
    const f = fixture(t), denied = path.join(f.dir, 'denied'), unreadable = path.join(f.dir, 'consumers', 'unreadable');
    fs.mkdirSync(denied); write(unreadable);
    f.config.roots.push(denied, path.dirname(unreadable));
    write(path.join(f.tree, 'node_modules', 'cache'));
    if (disposition === 'clear') { f.commit(); age(f.tree, 20, f.now); }
    const readdir = fs.readdirSync, lstat = fs.lstatSync;
    const directoryMock = t.mock.method(fs, 'readdirSync', function (file, ...args) {
      if (file === denied) throw Object.assign(new Error('permission denied'), { code: 'EPERM', path: denied });
      return readdir.call(this, file, ...args);
    });
    const entryMock = t.mock.method(fs, 'lstatSync', function (file, ...args) {
      if (file === unreadable) throw Object.assign(new Error('permission denied'), { code: 'EACCES', path: unreadable });
      return lstat.call(this, file, ...args);
    });
    const { runSweep } = await import('../sweep.mjs');
    const report = await runSweep(f.config, { ...f.options, apply });
    directoryMock.mock.restore(); entryMock.mock.restore();
    assert.deepEqual(report.failures, []);
    const row = report.results.find(row => row.path === f.tree);
    assert.equal(apply ? row.action : row.disposition, apply ? disposition === 'remove' ? 'removed' : 'cleared' : disposition);
    assert.equal(fs.existsSync(path.join(f.tree, 'node_modules', 'cache')), !apply);
    const { formatMarkdown } = await import('../lib/report.mjs');
    const runLevel = formatMarkdown(report).split('## Run-level failures\n')[1].split('## Repositories')[0];
    assert.match(runLevel, /Warnings:/);
    for (const value of [denied, unreadable, 'EPERM', 'EACCES', 'discovery:', 'link scan:']) assert.ok(runLevel.includes(value), value);
  });
}

test('a link chain protects the worktree holding the intermediate link', async t => {
  const f = fixture(t), { runSweep } = await import('../sweep.mjs');
  const store = path.join(f.dir, 'store'); write(path.join(store, 'sentinel'));
  junction(path.join(f.tree, 'node_modules'), store);
  const other = path.join(f.dir, 'other'); fs.mkdirSync(other);
  junction(path.join(other, 'consumer'), path.join(f.tree, 'node_modules')); f.config.roots.push(other);
  const report = await runSweep(f.config, f.options);
  const row = report.results.find(r => r.path === f.tree);
  assert.equal(row.disposition, 'protected'); assert.equal(row.reason, 'link target');
  assert.equal(fs.readFileSync(path.join(store, 'sentinel'), 'utf8'), 'fixture\n');
});

test('a link into a path below another link protects the worktree it passes through', async t => {
  const f = fixture(t), { runSweep } = await import('../sweep.mjs');
  const store = path.join(f.dir, 'store'); write(path.join(store, 'pkg', 'sentinel'));
  junction(path.join(f.tree, 'node_modules'), store);
  const other = path.join(f.dir, 'other'); fs.mkdirSync(other);
  junction(path.join(other, 'consumer'), path.join(f.tree, 'node_modules', 'pkg')); f.config.roots.push(other);
  const row = (await runSweep(f.config, f.options)).results.find(r => r.path === f.tree);
  assert.equal(row.disposition, 'protected'); assert.equal(row.reason, 'link target');
});

test('a link cycle through a parent alias ends instead of looping', async t => {
  const f = fixture(t), root = path.join(f.dir, 'loop'); fs.mkdirSync(root);
  junction(path.join(root, 'p'), root);
  junction(path.join(root, 'a'), path.join(root, 'p', 'a'));
  const { scanLinks } = await import('../lib/links.mjs');
  const scan = scanLinks({ roots: [root] }, { repositories: [] });
  assert.ok(scan.failures.length + scan.warnings.length > 0);
});

test('a chain through stacked linked parents protects every worktree it passes through', async t => {
  const f = fixture(t), { runSweep } = await import('../sweep.mjs');
  const store = path.join(f.dir, 'store'); write(path.join(store, 'pkg', 'sentinel'));
  const middle = path.join(f.dir, 'middle'); fs.mkdirSync(middle);
  junction(path.join(middle, 'node_modules'), store);
  junction(path.join(f.tree, 'node_modules'), path.join(middle, 'node_modules'));
  const other = path.join(f.dir, 'other'); fs.mkdirSync(other);
  junction(path.join(other, 'consumer'), path.join(f.tree, 'node_modules', 'pkg')); f.config.roots.push(other);
  const { scanLinks } = await import('../lib/links.mjs');
  const scan = scanLinks({ roots: [other] }, { repositories: [] });
  const real = file => path.join(fs.realpathSync(path.dirname(file)), path.basename(file)).toLowerCase();
  const targets = scan.links.map(link => link.target.toLowerCase());
  for (const hop of [path.join(f.tree, 'node_modules'), path.join(middle, 'node_modules'), path.join(store, 'pkg')])
    assert.ok(targets.some(target => target === hop.toLowerCase() || target === real(hop)), hop);
  const row = (await runSweep(f.config, f.options)).results.find(r => r.path === f.tree);
  assert.equal(row.disposition, 'protected'); assert.equal(row.reason, 'link target');
});

test('a registered worktree whose directory was deleted does not hold the rest; a real scan failure still does', async t => {
  const f = fixture(t), { runSweep } = await import('../sweep.mjs'), { markDone } = await import('../lib/owner.mjs');
  // Production shape (2026-12-04): a temp scratchpad worktree deleted without `git worktree remove`.
  const gone = path.join(f.dir, 'scratchpad', 'gone');
  git(f.primary, 'worktree', 'add', '-b', 'gone', gone);
  fs.rmSync(path.join(f.dir, 'scratchpad'), { recursive: true, force: true });
  markDone(f.tree, { now: f.now });
  const report = await runSweep(f.config, f.options);
  assert.deepEqual(report.failures, []);
  assert.ok(report.links.warnings.some(warning => warning.includes(gone) && /directory missing/.test(warning)));
  assert.deepEqual([report.results.find(r => r.path === gone).disposition, report.results.find(r => r.path === gone).reason], ['hold', 'directory missing']);
  assert.deepEqual(report.results.find(r => r.path === f.tree).disposition, 'remove');

  // An existing ancestor of the missing registration that is now a link into a
  // worktree still protects that worktree.
  const scratchpad = path.join(f.dir, 'scratchpad');
  junction(scratchpad, f.tree);
  const linked = await runSweep(f.config, f.options);
  assert.deepEqual(linked.failures, []);
  assert.deepEqual([linked.results.find(r => r.path === f.tree).disposition, linked.results.find(r => r.path === f.tree).reason], ['protected', 'link target']);
  fs.unlinkSync(scratchpad);

  // A genuine failure reading another existing worktree still holds every tree.
  const other = path.join(f.dir, 'trees', 'other');
  git(f.primary, 'worktree', 'add', '-b', 'other', other);
  const readdir = fs.readdirSync;
  const mock = t.mock.method(fs, 'readdirSync', function (file, ...args) {
    if (file === other) throw Object.assign(new Error('i/o error'), { code: 'EIO' });
    return readdir.call(this, file, ...args);
  });
  const failed = await runSweep(f.config, f.options);
  mock.mock.restore();
  assert.ok(failed.failures.some(failure => failure.includes(other) && failure.includes('i/o error')));
  assert.deepEqual(failed.results.find(r => r.path === f.tree).reason, 'link scan failed');
  git(f.primary, 'worktree', 'remove', other);

  // A missing directory that exists again by the apply-time scan was never scanned: hold.
  let armed = false;
  const lstat = fs.lstatSync;
  const reappear = t.mock.method(fs, 'lstatSync', function (file, ...args) {
    if (armed && file === scratchpad) { armed = false; fs.mkdirSync(gone, { recursive: true }); }
    return lstat.call(this, file, ...args);
  });
  const raced = await runSweep(f.config, { ...f.options, apply: true, processes: () => { armed = true; return []; } });
  reappear.mock.restore();
  assert.match(raced.results.find(r => r.path === f.tree).reason, /worktree directory reappeared/);
  assert.equal(fs.existsSync(f.tree), true);
  fs.rmSync(scratchpad, { recursive: true });

  const applied = await runSweep(f.config, { ...f.options, apply: true });
  assert.equal(applied.results.find(r => r.path === f.tree).action, 'removed');
  assert.equal(fs.existsSync(f.tree), false);
});
