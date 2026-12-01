import assert from 'node:assert/strict';
import test from 'node:test';
import widget, { backupAgeH, backupTone, deployTone, sectionStale } from './widgets/fleet_health.js';

const now = Date.parse('2026-01-03T12:00:00Z');
const epoch = now / 1000;
const row = { chain: 'example-chain', newest_epoch: epoch - 36 * 3600, status: 'OK', parked: false };

// Minimal DOM verifies text nodes and class names without parsing HTML.
class Node {
  constructor(tag, text = '') { this.tag = tag; this.text = text; this.children = []; this.attrs = {}; }
  setAttribute(k, v) { this.attrs[k] = v; }
  appendChild(child) { this.children.push(child); return child; }
  set innerHTML(value) { assert.equal(value, ''); this.children = []; }
  get textContent() { return this.text + this.children.map(n => n.textContent).join(' '); }
}
globalThis.document = {
  createElement: tag => new Node(tag),
  createTextNode: text => new Node('#text', String(text)),
};
const all = n => [n, ...n.children.flatMap(all)];
function render(health) {
  const root = new Node('div');
  widget.render(root, { data: { fleet_health: health }, nowMs: now });
  return root;
}
const section = rows => ({ available: true, checked_epoch: epoch, rows });

test('backup age advances from epoch and clamps future clocks', () => {
  assert.equal(backupAgeH(row, now), 36);
  assert.equal(backupAgeH(row, now + 3600000), 37);
  assert.equal(backupAgeH({ newest_epoch: epoch + 100 }, now), 0);
  assert.equal(backupAgeH({ newest_epoch: 0 }, now), null);
});
test('red at threshold, missing red, parked grey even when missing', () => {
  assert.equal(backupTone(row, 36, now), 'crit');
  assert.equal(backupTone(row, 37, now), 'ok');
  assert.equal(backupTone({ ...row, newest_epoch: 0 }, 36, now), 'crit');
  assert.equal(backupTone({ ...row, newest_epoch: 0, parked: true }, 36, now), 'idle');
});
test('section stale only after threshold, missing check is stale', () => {
  assert.equal(sectionStale(epoch - 26 * 3600, 26, now), false);
  assert.equal(sectionStale(epoch - 26 * 3600 - 1, 26, now), true);
  assert.equal(sectionStale(0, 26, now), true);
});
test('drift states and merged-not-deployed warning', () => {
  for (const [state, tone] of [['OK', 'ok'], ['NO_SHA', 'warn'], ['NO_RECORD', 'warn'], ['FUTURE_STATE', 'warn'], ['DRIFT', 'crit'], ['ERROR', 'crit']]) {
    assert.equal(deployTone({ state }), tone);
  }
  assert.equal(deployTone({ state: 'DRIFT', main_behind: true }), 'crit');
  assert.equal(deployTone({ state: 'ERROR', main_behind: true }), 'crit');
});
test('backup rendering sorts red first, excludes parked from summary, shows badges', () => {
  const root = render({ backups: section([
    { ...row, chain: 'example-parked', parked: true, status: 'SMALL' },
    { ...row, chain: 'example-fresh', newest_epoch: epoch, status: 'STALE' },
    { ...row, chain: 'example-missing', newest_epoch: 0, status: 'MISSING' },
    row,
  ]), deploys: section([]) });
  const rows = all(root).filter(n => n.attrs['data-chain']);
  assert.deepEqual(rows.map(n => n.attrs['data-chain']), ['example-chain', 'example-missing', 'example-fresh', 'example-parked']);
  assert.match(root.textContent, /2 red \/ 4/);
  assert.match(rows.at(-1).className, /fleet-idle/);
  assert.match(root.textContent, /SMALL/);
  assert.match(root.textContent, /STALE/);
  assert.match(root.textContent, /missing/);
});
test('drift rendering shortens image digests, labels comparison, suppresses detail/source', () => {
  const root = render({ backups: section([]), deploys: section([
    { service: '<example-service>', state: 'DRIFT', live_sha: 'a'.repeat(64), main_behind: true,
      comparison: 'main', checked_epoch: epoch, detail: 'private-detail', source: 'private-source' },
    { service: 'example-image', state: 'OK', live_sha: '-', comparison: 'last_deploy', checked_epoch: epoch },
  ]) });
  assert.match(root.textContent, /aaaaaaaaaaaa/);
  assert.doesNotMatch(root.textContent, /a{13}|private-detail|private-source/);
  assert.match(root.textContent, /vs main/);
  assert.match(root.textContent, /vs last deploy/);
  assert.match(root.textContent, /merged, not deployed/);
  assert.match(root.textContent, /2026-01-03 12:00:00Z/);
  assert.ok(all(root).some(n => n.tag === '#text' && n.text === '<example-service>'));
});
test('unavailable and stale sections remain independent', () => {
  const root = render({ backups: { available: false, error: 'file missing', rows: [] },
    deploys: { ...section([]), checked_epoch: epoch - 27 * 3600 } });
  assert.match(root.textContent, /Unavailable: file missing/);
  assert.match(root.textContent, /Check stale/);
  assert.match(root.textContent, /No services/);
});
test('clock tick changes ages, summary and stale state without new data', () => {
  const root = new Node('div');
  const data = { fleet_health: { backups: { ...section([row]), checked_epoch: epoch - 26 * 3600 }, deploys: section([]) } };
  widget.render(root, { data, nowMs: now - 3600000 });
  assert.match(root.textContent, /0 red \/ 1/);
  widget.tick(root, { data, nowMs: now + 3600000 });
  assert.match(root.textContent, /1 red \/ 1/);
  assert.match(root.textContent, /37h/);
  assert.match(root.textContent, /Check stale/);
});

test('unknown state stays verbatim and amber even when main is behind', () => {
  const root = render({ deploys: section([
    { service: 'example-new', state: 'FUTURE_STATE', main_behind: true, checked_epoch: epoch },
  ]) });
  assert.match(root.textContent, /FUTURE_STATE/);
  const badge = all(root).find(n => n.textContent === 'FUTURE_STATE' && n.tag === 'span');
  assert.match(badge.className, /pill-warn/);
});
