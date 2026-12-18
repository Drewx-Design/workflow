import assert from 'node:assert/strict';
import test from 'node:test';
import { formatMarkdown } from '../lib/report.mjs';

const base = overrides => ({ apply: true, failures: [], removalDisabled: [], results: [], uncovered: [],
  links: { durationMs: 1 }, metrics: { freeBefore: 1, freeAfter: 1 }, ...overrides });
const owner = (kind, purpose) => ({ createdAt: '2026-11-10T03:00:00.000Z', purpose, creator: { kind, sessionId: 'abcdef1234567' } });

test('held, removed, and salvaged rows show the owner purpose and short session id', () => {
  const markdown = formatMarkdown(base({ results: [
    { path: '/t/held', action: 'held', reason: 'not merged', owner: owner('claude-session', 'Fix export') },
    { path: '/t/gone', action: 'removed', reason: 'worktree removed; branch retained', owner: owner('herdr', 'issue #7') },
    { path: '/t/saved', action: 'removed', reason: 'salvaged to salvage/2026-11-10/saved-abcd; worktree removed; branch retained',
      owner: owner('claude-session', 'Old idea'), salvage: { branch: 'salvage/2026-11-10/saved-abcd', repo: '/r/one', filesDir: '/state/files/saved-abcd' } },
  ] }));
  assert.match(markdown, /- ` \/t\/held `; owner: ` Fix export ` \(` abcdef12 `, created ` 2026-11-10 `\)/);
  assert.match(markdown, /` \/t\/gone `.*owner: ` issue #7 `/);
  const salvaged = markdown.split('## Salvaged\n')[1].split('## Removed')[0];
  assert.match(salvaged, /` \/t\/saved `: branch ` salvage\/2026-11-10\/saved-abcd ` in ` \/r\/one `; files ` \/state\/files\/saved-abcd `/);
  assert.match(markdown, /- Salvaged: 1 worktrees/);
});

test('a record made by mark-done (unknown creator) shows no owner line', () => {
  const markdown = formatMarkdown(base({ results: [{ path: '/t/x', action: 'held', reason: 'not merged', owner: owner('unknown', null) }] }));
  assert.doesNotMatch(markdown, /owner:/);
});

test('a dry run lists would-salvage rows with their reason', () => {
  const markdown = formatMarkdown(base({ apply: false, results: [
    { path: '/t/old', disposition: 'salvage', reason: 'abandoned', details: { owner: null } },
  ] }));
  assert.match(markdown, /- Would salvage: ` \/t\/old `: ` abandoned `/);
  assert.match(markdown, /- Would salvage: 1 worktrees/);
  assert.doesNotMatch(markdown.split('## Held')[1], /\/t\/old/);
});

test('purpose text with backticks and newlines stays on one line', () => {
  const markdown = formatMarkdown(base({ results: [{ path: '/t/x', action: 'held', reason: 'dirty', owner: owner('claude-session', 'use `x`\nnow') }] }));
  const line = markdown.split('\n').find(text => text.includes('/t/x'));
  assert.ok(line.includes('owner:'));
  assert.match(line, /now/);
});
