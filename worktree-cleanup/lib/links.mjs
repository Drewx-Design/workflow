import fs from 'node:fs';
import path from 'node:path';
import { normalizePath, isWithin } from './discover.mjs';
import { realPath } from './platform.mjs';

// KTD5: bounded incoming-link scan. Never enumerate a linked directory.
export function scanLinks(config, inventory) {
  const start = performance.now(), links = [], failures = [], checked = new Set(), added = new Set();
  // The scan is retained in the run report, including discovery's warnings.
  const warnings = [...(inventory.warnings ?? [])];
  function warn(file, error) { warnings.push(`link scan: ${file}: ${error.code}: ${error.message}`); }
  function inspect(file, optional = false, listedEntry = false) {
    let stat;
    try {
      stat = fs.lstatSync(file, { throwIfNoEntry: !optional });
      if (stat?.isSymbolicLink() && !checked.has(normalizePath(file))) {
        checked.add(normalizePath(file));
        // Resolve the target one path component at a time, recording the written
        // target, every link location the resolution passes through, and the
        // final real path. Clearing or removing any worktree on that chain (say,
        // a node_modules junction pointing at another worktree's) breaks this link.
        const add = target => {
          const key = `${normalizePath(file)}\0${normalizePath(target)}`;
          if (!added.has(key)) { added.add(key); links.push({ path: file, target }); }
        };
        try {
          const written = path.resolve(realPath(path.dirname(file)), fs.readlinkSync(file));
          add(written);
          let current = path.parse(written).root, rest = path.relative(current, written).split(path.sep).filter(Boolean);
          for (let count = 0; rest.length;) {
            const next = path.join(current, rest.shift());
            if (!fs.lstatSync(next).isSymbolicLink()) { current = realPath(next); continue; }
            if (++count > 40) throw Object.assign(new Error(`too many links: ${file}`), { code: 'ELOOP' });
            add(next);
            const text = path.resolve(current, fs.readlinkSync(next));
            current = path.parse(text).root;
            rest = [...path.relative(current, text).split(path.sep).filter(Boolean), ...rest];
          }
          add(current);
        } catch (error) {
          if (error.code !== 'ENOENT') throw error;
          warn(file, error);
        }
      }
    } catch (error) {
      const vanishedChild = error.code === 'ENOENT' && listedEntry && !roots.has(normalizePath(file));
      if (!['EPERM', 'EACCES'].includes(error.code) && !vanishedChild) throw error;
      warn(file, error);
    }
    return stat;
  }
  function entries(dir, scoped = false, optional = false, listedEntry = false) {
    const stat = inspect(dir, optional, listedEntry);
    if (!stat || stat.isSymbolicLink()) return;
    if (!stat.isDirectory()) throw new Error(`Not a directory: ${dir}`);
    let names;
    try { names = fs.readdirSync(dir); }
    catch (error) {
      if (!['EPERM', 'EACCES'].includes(error.code)) throw error;
      warn(dir, error); return;
    }
    for (const name of names) {
      const file = path.join(dir, name), child = inspect(file, false, true);
      if (scoped && name.startsWith('@') && child?.isDirectory() && !child.isSymbolicLink()) entries(file, false, false, true);
    }
  }
  const roots = new Map(config.roots.map(root => [normalizePath(root), path.resolve(root)]));
  // Every registered spelling is scanned: on a case-sensitive volume a stale
  // registration must not displace a live tree whose path differs only in case.
  const trees = inventory.repositories.flatMap(repo => repo.worktrees.map(tree => tree.path));
  const treeKeys = new Set(trees.map(tree => normalizePath(tree))), missing = [];
  // Absent only on a clean ENOENT; a permission error falls through to inspect(), which warns.
  const absent = file => { try { return !fs.lstatSync(file, { throwIfNoEntry: false }); } catch { return false; } };
  for (const dir of new Set([...roots.values(), ...trees])) {
    try {
      // A registered worktree whose directory is gone (a deleted temp scratchpad)
      // holds no links on disk, so it is skipped with a warning. Its existing
      // ancestors are still inspected, since one may now be a link into another
      // worktree. A missing ROOT still fails.
      if (!roots.has(normalizePath(dir)) && absent(dir)) {
        for (let ancestor = path.dirname(dir); ancestor !== path.dirname(ancestor); ancestor = path.dirname(ancestor)) inspect(ancestor, true);
        missing.push(dir);
        warnings.push(`link scan: ${dir}: registered worktree directory missing (prunable registration); skipped`);
        continue;
      }
      entries(dir);
      if (treeKeys.has(normalizePath(dir))) {
        entries(path.join(dir, 'node_modules'), true, true);
        inspect(path.join(dir, '.next'), true);
      }
    } catch (error) { failures.push(`link scan: ${dir}: ${error.message}`); }
  }
  return { links, failures, warnings, missing, durationMs: performance.now() - start };
}

export function incomingLinks(tree, scan) {
  return scan.links.filter(link => isWithin(tree, link.target));
}
