import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';

export const IS_WIN = process.platform === 'win32';
// Git for Windows needs this even when Node can already read a long pathname.
export const gitPlatformArgs = IS_WIN ? ['-c', 'core.longpaths=true'] : [];

export function normalizePath(value, platform = process.platform) {
  // Keep link locations distinct from their targets: incoming links protect
  // every worktree along a chain, not only the final real path.
  let normalized = (platform === 'win32' ? path.win32 : path).resolve(value);
  if (platform === 'win32' || IS_WIN) {
    normalized = normalized.replace(/^\\\\\?\\UNC\\/i, '\\\\').replace(/^\\\\\?\\/, '').replaceAll('\\', '/');
  }
  normalized = normalized.replace(/\/+$/, '') || '/';
  return ['win32', 'darwin'].includes(platform) ? normalized.toLowerCase() : normalized;
}

// Native Windows realpath also expands 8.3 names, as Git does.
export function realPath(value) {
  return IS_WIN ? fs.realpathSync.native(value) : fs.realpathSync(value);
}

// Git records real paths: macOS /tmp and /var resolve into /private.
// Use this for identity, never as a deletion pathname or configured link location.
export function canonicalPath(value) {
  try { return realPath(value); } catch { return path.resolve(value); }
}

// The path as written, then with each successive parent resolved: the last steps keep a link's
// own location visible even when an earlier component is itself a link.
export function linkLocations(file) {
  const found = [path.resolve(file)];
  for (let dir = path.dirname(found[0]); ; dir = path.dirname(dir)) {
    found.push(path.join(canonicalPath(dir), path.relative(dir, found[0])));
    if (dir === path.dirname(dir)) break;
  }
  return [...new Set([...found, canonicalPath(file)])];
}

export function samePath(a, b) {
  return normalizePath(canonicalPath(a)) === normalizePath(canonicalPath(b));
}

export function isWithin(parent, child, platform = process.platform) {
  const a = normalizePath(parent, platform), b = normalizePath(child, platform);
  return a === b || b.startsWith(a.endsWith('/') ? a : a + '/');
}

export function commandKey(text, platform = process.platform) {
  const normalized = platform === 'win32'
    ? text.replaceAll('\\', '/').replace(/\/\/\?\/UNC\//gi, '//').replace(/\/\/\?\//g, '') : text;
  return ['win32', 'darwin'].includes(platform) ? normalized.toLowerCase() : normalized;
}

export function expandPath(value, env = process.env, platform = process.platform) {
  let expanded = value.replace(platform === 'win32' ? /^~(?=$|[/\\])/ : /^~(?=$|\/)/, os.homedir());
  if (platform === 'win32') expanded = expanded.replace(/%([^%]+)%/g, (_, name) => {
    if (!env[name]) throw new Error(`config environment variable missing: ${name}`);
    return env[name];
  });
  return path.resolve(expanded);
}

export function processList(command, platform = process.platform) {
  if (platform === 'win32') {
    const text = command('powershell.exe', ['-NoProfile', '-NonInteractive', '-Command', "$ErrorActionPreference='Stop'; [Console]::OutputEncoding=[System.Text.UTF8Encoding]::new(); @(Get-CimInstance Win32_Process | Select-Object ProcessId,CommandLine) | ConvertTo-Json -Compress"]);
    const rows = JSON.parse(text.replace(/^\uFEFF/, ''));
    if (!Array.isArray(rows)) throw new Error('Invalid CIM process list');
    return rows.map(row => ({ pid: row.ProcessId, command: row.CommandLine ?? '' }));
  }
  return command('ps', ['-axo', 'pid=,command=']).trim().split('\n').map(line => {
    const match = /^\s*(\d+)\s+(.*)$/.exec(line);
    if (!match) throw new Error('Invalid ps process list');
    return { pid: Number(match[1]), command: match[2] };
  });
}

export function processCwds(command, platform = process.platform) {
  if (platform !== 'darwin') return [];
  const paths = [];
  for (const line of command('lsof', ['-a', '-d', 'cwd', '-Fn']).trim().split('\n')) {
    if (line.startsWith('n/')) paths.push(line.slice(1));
    else if (!/^p\d+$/.test(line) && line !== 'fcwd') throw new Error('Invalid lsof cwd output');
  }
  if (!paths.length) throw new Error('Empty lsof cwd output');
  return paths;
}

// The hook tool, not the host OS, selects quoting and continuation rules.
export function hookSegments(command, tool = 'Bash') {
  const powershell = tool === 'PowerShell';
  const text = command.replace(powershell ? /`\r?\n/g : /\\\r?\n/g, ' '), parts = [];
  let current = '', quote = null;
  for (let i = 0; i < text.length; i++) {
    const char = text[i];
    if (quote !== "'" && char === (powershell ? '`' : '\\') && i + 1 < text.length) {
      current += char + text[++i]; continue;
    }
    if (quote) { if (char === quote) quote = null; current += char; continue; }
    if (char === '"' || char === "'") { quote = char; current += char; continue; }
    if (';|&\n'.includes(char)) { parts.push(current); current = ''; continue; }
    current += char;
  }
  parts.push(current);
  return parts;
}

export function absolutePaths(text, platform = process.platform) {
  const pattern = platform === 'win32'
    ? /"([^"]+)"|'([^']+)'|((?:[A-Za-z]:[\\/]|\\\\|\/)[^\s"']+)/g
    : /"([^"]+)"|'([^']+)'|(\/[^\s"'\\]+)/g;
  return [...text.matchAll(pattern)].map(match => match[1] ?? match[2] ?? match[3]).filter(value => path.isAbsolute(value));
}
