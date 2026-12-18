import fs from 'node:fs';
import path from 'node:path';
import { IS_WIN } from './platform.mjs';

export function readFreeSpace(directory, statfs = fs.statfsSync) {
  const { bavail, bsize } = statfs(directory);
  return bavail * bsize;
}

export function readPagefileSize(platform = process.platform, stat = fs.statSync) {
  if (platform !== 'win32') return 'n/a';
  try { return stat('C:/pagefile.sys').size; }
  catch { return 'unknown'; }
}

const oneLine = value => String(value).replaceAll('\r', '\\r').replaceAll('\n', '\\n');
function code(value) {
  const text = oneLine(value), runs = text.match(/`+/g) ?? [];
  const fence = '`'.repeat(Math.max(0, ...runs.map(run => run.length)) + 1);
  return `${fence} ${text} ${fence}`;
}
const bytes = value => typeof value === 'number' ? `${value} bytes` : value ?? 'unknown';

function mergeProof(proof) {
  if (!proof) return '';
  if (proof.type === 'pr') return `; PR #${proof.number}, head SHA: ${code(proof.head)}`;
  return `; ancestry count: ${proof.count}, ref: ${code(proof.ref)}, head SHA: ${code(proof.head)}`;
}

// R4: owner and purpose beside each row whose record names a real creator.
function owner(row) {
  const record = row.owner ?? row.details?.owner;
  if (!record || !record.creator || record.creator.kind === 'unknown') return '';
  const session = record.creator.sessionId ? String(record.creator.sessionId).slice(0, 8) : record.creator.kind;
  return `; owner: ${code(record.purpose ?? '(no purpose)')} (${code(session)}, created ${code(String(record.createdAt ?? '').slice(0, 10))})`;
}

export function formatMarkdown(report) {
  const removed = [], cleared = [], held = new Map(), salvaged = [];
  for (const row of report.results) {
    const action = row.action ?? row.disposition;
    if (row.salvage || action === 'salvage') salvaged.push(row);
    if (action === 'salvage') continue;
    if (action === 'removed' || action === 'remove') removed.push(row);
    else if (action === 'cleared' || action === 'clear') cleared.push(row);
    else {
      if (!held.has(row.reason)) held.set(row.reason, []);
      held.get(row.reason).push(row);
    }
    // U2 can clear caches before an incomplete removal or a later hold.
    if (report.apply && action !== 'cleared' && action !== 'removed' && /(?:^|; )(?:node_modules|\.next): cleared(?:;|$)/.test(row.reason)) cleared.push(row);
  }
  const lines = [report.apply ? '# Worktree sweep' : '# Worktree sweep - Dry run', ''];
  function section(title, entries) {
    lines.push(`## ${title}`, '', ...(entries.length ? entries : ['None.']), '');
  }
  section('Run-level failures', [
    ...(report.failures.length ? report.failures.map(failure => `- ${code(failure)}`) : ['None.']),
    '', 'Warnings:',
    ...(report.links.warnings?.length ? report.links.warnings.map(warning => `- ${code(warning)}`) : ['None.']),
  ]);
  section('Repositories with removal disabled', report.removalDisabled.map(row => `- ${code(row.repo)}: ${code(row.reason)}`));
  const { freeBefore, freeAfter, pagefileSize } = report.metrics;
  const gain = typeof freeBefore === 'number' && typeof freeAfter === 'number' ? freeAfter - freeBefore : 'unknown';
  section('Totals', [
    ...(report.apply
      ? [`- Removed: ${removed.length} worktrees`, `- Cleared: ${cleared.length} worktrees`]
      : [`- Would remove: ${removed.length} worktrees`, `- Would clear: ${cleared.length} worktrees`]),
    `- ${report.apply ? 'Salvaged' : 'Would salvage'}: ${salvaged.length} worktrees`,
    `- Bytes freed: ${report.apply ? bytes(gain) : 'n/a (dry run)'}`,
    `- Free space before: ${bytes(freeBefore)}`,
    `- Free space after: ${bytes(freeAfter)}`,
    ...(IS_WIN ? [`- Pagefile size: ${bytes(pagefileSize)}`] : []),
    `- Link-scan duration: ${typeof report.links.durationMs === 'number' ? report.links.durationMs.toFixed(1) + ' ms' : 'unknown'}`,
  ]);
  // R5: where each salvaged worktree's work went.
  section('Salvaged', salvaged.map(row => row.salvage
    ? `- ${code(row.path)}: branch ${code(row.salvage.branch)} in ${code(row.repo ?? row.salvage.repo ?? '')}${row.salvage.filesDir ? `; files ${code(row.salvage.filesDir)}` : ''}${owner(row)}`
    : `- Would salvage: ${code(row.path)}: ${code(row.reason)}${owner(row)}`));
  section('Removed', removed.map(row => `- ${report.apply ? '' : 'Would remove: '}${code(row.path)}: ${code(row.reason)}${mergeProof(row.mergeProof)}${owner(row)}`));
  section('Cleared', cleared.map(row => `- ${report.apply ? '' : 'Would clear: '}${code(row.path)}: ${code(row.reason)}${owner(row)}`));
  const groups = [];
  for (const [reason, rows] of held) groups.push(`### ${oneLine(reason)}`, '', ...rows.map(row => `- ${code(row.path)}${owner(row)}`), '');
  section('Held', groups);
  section('Uncovered', report.uncovered.map(file => `- ${code(file)}`));
  return lines.join('\n');
}

export function writeReport(report, stateDir, now = new Date()) {
  const date = [now.getFullYear(), String(now.getMonth() + 1).padStart(2, '0'), String(now.getDate()).padStart(2, '0')].join('-');
  const directory = path.join(stateDir, 'reports'), markdown = formatMarkdown(report);
  fs.mkdirSync(directory, { recursive: true });
  fs.writeFileSync(path.join(directory, `${date}.md`), markdown, 'utf8');
  fs.writeFileSync(path.join(directory, 'latest.md'), markdown, 'utf8');
}
