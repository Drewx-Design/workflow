import fs from 'node:fs';
import path from 'node:path';
import { canonicalPath, git, registrations } from './discover.mjs';
import { samePath } from './platform.mjs';

// KTD1: the owner record lives in the worktree's git admin directory, so git
// deletes it with the worktree and it never shows in the working tree.
export const OWNER_FILE = 'sweep-owner.json';
const VERSION = 1;

function linkedTree(worktree, registered = true) {
  const marker = fs.lstatSync(path.join(worktree, '.git'), { throwIfNoEntry: false });
  if (marker?.isDirectory() && !marker.isSymbolicLink()) throw new Error(`primary checkout: ${worktree}`);
  if (!marker || !marker.isFile() || marker.isSymbolicLink()) throw new Error(`not a linked worktree: ${worktree}`);
  const gitDir = git(worktree, 'rev-parse', '--absolute-git-dir').trimEnd();
  const common = git(worktree, 'rev-parse', '--path-format=absolute', '--git-common-dir').trimEnd();
  if (samePath(gitDir, common)) throw new Error(`primary checkout: ${worktree}`);
  if (!registered) return { gitDir, listed: [] };
  // Writers confirm registration; a reader binds by path (R3) and stays cheap.
  const listed = registrations(git(worktree, 'worktree', 'list', '--porcelain', '-z'));
  if (!listed.some(tree => samePath(tree.path, worktree))) throw new Error(`worktree not registered: ${worktree}`);
  return { gitDir, listed };
}

export function adminDir(worktree) {
  return linkedTree(canonicalPath(worktree)).gitDir;
}

/** R3: missing, unreadable, wrong-version, or path-mismatched records read as null. */
export function readOwner(worktree) {
  try { const tree = canonicalPath(worktree); return readOwnerAt(linkedTree(tree, false).gitDir, tree); } catch { return null; }
}

/** The same read from an admin dir the caller already resolved: no git subprocess. */
export function readOwnerAt(gitDir, worktree) {
  try {
    const record = JSON.parse(fs.readFileSync(path.join(gitDir, OWNER_FILE), 'utf8'));
    if (!record || typeof record !== 'object' || Array.isArray(record) || record.version !== VERSION) return null;
    if (typeof record.path !== 'string' || !samePath(record.path, worktree)) return null;
    return record;
  } catch { return null; }
}

export function writeOwner(worktree, record) {
  const dir = adminDir(worktree), file = path.join(dir, OWNER_FILE);
  const temp = path.join(dir, `${OWNER_FILE}.${process.pid}.tmp`);
  fs.writeFileSync(temp, JSON.stringify({ ...record, version: VERSION, path: canonicalPath(worktree) }, null, 1) + '\n', 'utf8');
  fs.renameSync(temp, file);
}

/** KTD4: a done mark binds to the HEAD and time it was made. Re-marking replaces it. */
export function markDone(worktree, { by = 'manual', note = null, now = Date.now() } = {}) {
  const tree = canonicalPath(worktree), { listed } = linkedTree(tree);
  const head = git(tree, 'rev-parse', 'HEAD').trim();
  const at = new Date(now).toISOString();
  const record = readOwner(tree) ?? {
    createdAt: at, head, branch: listed.find(entry => samePath(entry.path, tree))?.branch ?? null,
    creator: { kind: 'unknown', sessionId: null, transcriptPath: null, cwd: null, command: null }, purpose: null,
  };
  record.done = { at, head, by, note };
  writeOwner(tree, record);
  return record;
}
