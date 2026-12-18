import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { canonicalPath, git, normalizePath, registrations } from './lib/discover.mjs';
import { readOwner, readOwnerAt, writeOwner } from './lib/owner.mjs';
import { absolutePaths, hookSegments, samePath } from './lib/platform.mjs';

// KTD2: a Claude Code PostToolUse/PostToolUseFailure hook that writes an owner
// record for each worktree a session just created. It never blocks or fails the
// session (R2): every path exits 0 and failures go to a log line.
const CREATES = /worktree\s+add\b|codex-job(?:\.mjs)?["']?\s+prepare\b|worktree\s+create\b/;
const WINDOW_MS = 15 * 60000;
const LOG = path.join(os.homedir(), '.claude', 'worktree-sweep', 'record-hook.log');

function log(message) {
  try { fs.mkdirSync(path.dirname(LOG), { recursive: true }); fs.appendFileSync(LOG, `${new Date().toISOString()} ${message}\n`); } catch {}
}

function purposeFrom(transcriptPath) {
  if (!transcriptPath) return null;
  let title = null, first = null;
  for (const line of fs.readFileSync(transcriptPath, 'utf8').split('\n')) {
    let record; try { record = JSON.parse(line); } catch { continue; }
    if (typeof record?.customTitle === 'string' && record.customTitle.trim()) title = record.customTitle.trim();
    // Injected skill text and tool results are not the person's prompt.
    if (first === null && record?.type === 'user' && !record.isMeta && !record.toolUseResult) {
      const content = record.message?.content;
      const text = typeof content === 'string' ? content : Array.isArray(content) ? content.find(part => part?.type === 'text')?.text : null;
      if (text && !text.trimStart().startsWith('<')) first = text.trim();
    }
  }
  const value = (title ?? first)?.replace(/\s+/g, ' ');
  return value ? value.slice(0, 160) : null;
}

function repositoryOf(dir) {
  try {
    if (!dir || !fs.statSync(dir).isDirectory()) return null;
    return registrations(git(dir, 'worktree', 'list', '--porcelain', '-z'));
  } catch { return null; }
}

function isDirectory(file) {
  try { return fs.statSync(file).isDirectory(); } catch { return false; }
}

const unquote = token => token.replace(/^["']|["']$/g, '');

// Paths that help find the repository: -C and other path flags, and any absolute path.
function discoveryPaths(text, cwd) {
  const found = [];
  for (const match of text.matchAll(/(?:^|\s)(?:-C|--repository|--repo|--path)\s+(?:"([^"]+)"|'([^']+)'|(\S+))/g)) found.push(match[1] ?? match[2] ?? match[3]);
  found.push(...absolutePaths(text));
  return found.map(value => path.resolve(cwd, value));
}

// Decode structured stdout before scanning paths: JSON escapes are not part of
// Windows pathnames, and quoted JSON paths may contain spaces.
function responsePaths(value) {
  if (typeof value === 'string') {
    try { return responsePaths(JSON.parse(value)); } catch {}
    return value.trim().split(/\r?\n/).flatMap(line => {
      const text = line.trim();
      // A line may be a path containing spaces, or one followed by prose: it names the longest
      // prefix, ending at a space, that is a directory. Lines past 1000 characters are not paths.
      if (path.isAbsolute(text) && text.length <= 1000) {
        const words = text.split(/(?=\s)/), prefixes = words.map((_, i) => words.slice(0, i + 1).join('')).reverse();
        const named = prefixes.find(isDirectory);
        if (named) return [named];
      }
      return absolutePaths(text);
    });
  }
  return value && typeof value === 'object' ? Object.values(value).flatMap(responsePaths) : [];
}

// Paths the command says it created: the <path> operand of each `worktree add`, resolved
// against that invocation's own -C, and the value of a --path flag. Branch names, option
// values, and the trailing commit-ish are not paths.
function commandTargets(command, cwd, tool) {
  const found = [];
  for (const segment of hookSegments(command, tool)) {
    const base = segment.match(/(?:^|\s)-C\s+(?:"([^"]+)"|'([^']+)'|(\S+))/);
    const from = base ? path.resolve(cwd, base[1] ?? base[2] ?? base[3]) : cwd;
    const add = segment.match(/worktree\s+add\s+(.*)$/);
    if (add) {
      const tokens = add[1].match(/"[^"]+"|'[^']+'|\S+/g) ?? [];
      for (let i = 0; i < tokens.length; i++) {
        if (['-b', '-B', '--reason'].includes(tokens[i])) { i++; continue; }
        if (tokens[i].startsWith('-')) continue;
        found.push(path.resolve(from, unquote(tokens[i]))); break;
      }
    }
    for (const match of segment.matchAll(/(?:^|\s)--path\s+(?:"([^"]+)"|'([^']+)'|(\S+))/g)) found.push(path.resolve(from, match[1] ?? match[2] ?? match[3]));
  }
  return found;
}

export function record(trees, creator, purpose, now = Date.now()) {
  const written = [];
  for (const tree of trees) {
    if (readOwner(tree.path)) continue;
    writeOwner(tree.path, { createdAt: new Date(now).toISOString(), head: tree.head, branch: tree.branch, creator, purpose });
    written.push(tree.path);
  }
  return written;
}

/** Registrations created in the last 15 minutes, by admin-dir birth time (never mtime). */
// Astra F5: no git subprocess per tree. Read the .git file's gitdir line and stat it;
// only a tree born inside the window is checked for an existing record, read from
// that same admin dir (Astra delta P2).
export function freshTrees(listed, now = Date.now()) {
  return listed.slice(1).filter(tree => {
    try {
      const pointer = fs.readFileSync(path.join(tree.path, '.git'), 'utf8').match(/^gitdir: (.+?)\s*$/m);
      if (!pointer) return false;
      const dir = path.resolve(tree.path, pointer[1]);
      if (now - fs.statSync(dir).birthtimeMs >= WINDOW_MS) return false;
      return !readOwnerAt(dir, tree.path);
    } catch { return false; }
  });
}

export function handle(input, now = Date.now()) {
  const tool = input.tool_name, cwd = input.cwd ?? process.cwd();
  const command = String(input.tool_input?.command ?? '');
  if (tool !== 'EnterWorktree' && !CREATES.test(command)) return [];
  // Targets are what the command or its output names as created; cwd and other paths only
  // locate repositories. Bounded: at most 20 of each, so noisy output cannot slow the session.
  const targets = [...new Set([...commandTargets(command, cwd, tool), ...responsePaths(input.tool_response).map(value => path.resolve(cwd, value))])].slice(0, 20).map(canonicalPath);
  const dirs = [...new Set([cwd, ...targets, ...discoveryPaths(command, cwd)])].slice(0, 20);
  const seen = new Set(), repos = [], named = [];
  for (const dir of dirs) {
    const listed = repositoryOf(dir);
    if (!listed || seen.has(normalizePath(listed[0].path))) continue;
    seen.add(normalizePath(listed[0].path)); repos.push(listed);
    named.push(...listed.slice(1).filter(tree => targets.some(target => samePath(target, tree.path))));
  }
  // Prefer worktrees the command or its output names. Only when it names none does the
  // fresh-registration window apply, so another session's new tree is not adopted.
  const trees = named.length ? named.filter(tree => !readOwner(tree.path)) : repos.flatMap(listed => freshTrees(listed, now));
  const creator = { kind: 'claude-session', sessionId: input.session_id ?? null, transcriptPath: input.transcript_path ?? null, cwd, command: command.slice(0, 300) || tool };
  if (!trees.length) return [];
  let purpose = null;
  try { purpose = purposeFrom(input.transcript_path); } catch (error) { log(`purpose: ${error.message}`); }
  return record(trees, creator, purpose, now);
}

function direct(args) {
  const value = flag => { const i = args.indexOf(flag); return i >= 0 ? args[i + 1] : undefined; };
  const target = canonicalPath(value('--path'));
  const listed = repositoryOf(target) ?? [];
  const tree = listed.slice(1).find(entry => samePath(entry.path, target));
  if (!tree) throw new Error(`not a registered linked worktree: ${target}`);
  return record([tree], { kind: value('--creator') ?? 'unknown', sessionId: value('--session') ?? null, transcriptPath: null, cwd: process.cwd(), command: null }, value('--purpose') ?? null);
}

if (process.argv[1] && samePath(process.argv[1], fileURLToPath(import.meta.url))) {
  const args = process.argv.slice(2);
  if (args.includes('--path')) {
    // Direct invocation (herdr's own creation path): errors are reported, not swallowed.
    try { console.log(JSON.stringify({ recorded: direct(args) })); }
    catch (error) { console.error(error.message); process.exitCode = 1; }
  } else {
    let raw = '';
    process.stdin.setEncoding('utf8');
    process.stdin.on('data', chunk => { raw += chunk; });
    process.stdin.on('end', () => {
      try { const written = handle(JSON.parse(raw)); if (written.length) log(`recorded ${written.join(', ')}`); }
      catch (error) { log(`error: ${error.message}`); }
      process.exitCode = 0;
    });
  }
}
