import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { discover } from './lib/discover.mjs';
import { canonicalPath, expandPath, IS_WIN, linkLocations, samePath } from './lib/platform.mjs';
import { scanLinks } from './lib/links.mjs';
import { readActivity } from './lib/activity.mjs';
import { classifyWorktrees } from './lib/classify.mjs';
import { applyDispositions } from './lib/act.mjs';
import { readFreeSpace, readPagefileSize, writeReport } from './lib/report.mjs';

function configuration(input) {
  if (!input || typeof input !== 'object' || Array.isArray(input)) throw new Error('config must be an object');
  const config = { protected: [], idleDays: 14, abandonDays: 14, transcriptHours: 72, doneQuietHours: 2, jobLogMinutes: 60, ...input };
  for (const key of ['roots', 'protected']) {
    if (!Array.isArray(config[key]) || config[key].some(value => typeof value !== 'string' || !value.trim())) throw new Error(`config ${key} must be a path array`);
    config[key] = config[key].map(value => expandPath(value));
  }
  // A configured link is inspected where it is written and scanned where it points.
  config.roots = [...new Set(config.roots.flatMap(file => [file, canonicalPath(file)]))];
  // The configured path, every link location along it, and its physical target are protected.
  config.protected = [...new Set(config.protected.flatMap(linkLocations))];
  const locals = config.localDefaultBranches ?? {};
  if (typeof locals !== 'object' || Array.isArray(locals) || Object.values(locals).some(branch => typeof branch !== 'string' || !/^[\w.\/-]+$/.test(branch))) throw new Error('config localDefaultBranches must map paths to branch names');
  config.localDefaultBranches = Object.fromEntries(Object.entries(locals).map(([file, branch]) => [canonicalPath(expandPath(file)), branch]));
  for (const key of ['idleDays', 'abandonDays', 'transcriptHours', 'doneQuietHours', 'jobLogMinutes']) if (!Number.isFinite(config[key]) || config[key] <= 0) throw new Error(`config ${key} must be positive`);
  return config;
}

export async function runSweep(input, options = {}) {
  const config = configuration(input);
  const freeSpace = options.freeSpace ?? readFreeSpace, directory = options.stateDir ?? os.homedir();
  const freeBefore = freeSpace(directory);
  const capturedAt = (options.clock ?? Date.now)();
  const inventory = discover(config);
  const links = scanLinks(config, inventory);
  const activity = await readActivity(config, options);
  const dispositions = await classifyWorktrees(inventory, links, activity, config, options);
  const results = options.apply ? await applyDispositions(dispositions, config,
    { ...options, snapshot: { inventory, links, activity, capturedAt } }, links) : dispositions;
  const metrics = { freeBefore, freeAfter: freeSpace(directory), ...(IS_WIN ? { pagefileSize: readPagefileSize() } : {}) };
  // U2's recheck failures are returned as held outcome reasons, after U1's snapshots.
  const recheckFailures = results.filter(row => row.action && /^(?:link scan failed|activity unknown|discovery failed):/.test(row.reason)).map(row => row.reason);
  const failures = [...new Set([...inventory.failures, ...links.failures, ...activity.failures, ...recheckFailures])];
  return { results, failures, repositories: inventory.repositories, removalDisabled: inventory.removalDisabled, uncovered: inventory.uncovered, links, metrics, apply: Boolean(options.apply) };
}

export function formatReport(report) {
  // JSON quoting keeps each pathname/reason on one physical stdout line.
  const lines = report.failures.map(failure => `FAILURE\t${JSON.stringify(failure)}`);
  for (const row of report.removalDisabled) lines.push(`REMOVAL DISABLED\t${JSON.stringify(row.repo)}\t${row.reason}`);
  lines.push(`LINK SCAN\t${report.links.durationMs === null ? 'unknown' : report.links.durationMs.toFixed(1) + ' ms'}`);
  for (const row of report.results) lines.push(`${row.action ?? row.disposition}\t${JSON.stringify(row.path)}\t${row.reason}${row.mergeProof ? '\t' + JSON.stringify(row.mergeProof) : ''}`);
  for (const file of report.uncovered) lines.push(`UNCOVERED\t${JSON.stringify(file)}`);
  return lines.join('\n') + '\n';
}

async function main(args) {
  let configPath = path.join(os.homedir(), '.claude', 'worktree-sweep', 'config.json'), apply = false, prune = false;
  let report;
  try {
    for (let i = 0; i < args.length; i++) {
      if (args[i] === '--apply') apply = true;
      else if (args[i] === '--prune') prune = true;
      else if (args[i] === '--config' && args[i + 1] && !args[i + 1].startsWith('--')) configPath = args[++i];
      else throw new Error(`unknown or incomplete option: ${args[i]}`);
    }
    let config;
    try { config = JSON.parse(fs.readFileSync(configPath, 'utf8')); }
    catch (error) { throw new Error(`config ${configPath}: ${error.message}`); }
    report = await runSweep(config, { apply, prune, stateDir: path.dirname(path.resolve(configPath)) });
  } catch (error) {
    console.error(error.message);
    report = {
      apply, failures: [`crash before report: ${error.message}`], results: [], repositories: [],
      removalDisabled: [], uncovered: [], links: { durationMs: null },
      metrics: { freeBefore: null, freeAfter: null, ...(IS_WIN ? { pagefileSize: readPagefileSize() } : {}) },
    };
  }
  writeReport(report, path.dirname(path.resolve(configPath)));
  process.stdout.write(formatReport(report));
  return report.failures.length ? 1 : 0;
}

if (process.argv[1] && samePath(process.argv[1], fileURLToPath(import.meta.url))) {
  try { process.exitCode = await main(process.argv.slice(2)); }
  catch (error) { console.error(error.message); process.exitCode = 1; }
}
