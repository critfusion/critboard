import { el, fmtAbsTime } from '../utils.js';

// All clock-derived values stay in the browser: unchanged files send no patch.
export function backupAgeH(row, nowMs = Date.now()) {
  return row.newest_epoch > 0 ? Math.max(0, (nowMs / 1000 - row.newest_epoch) / 3600) : null;
}
export function backupTone(row, redAfterH = 36, nowMs = Date.now()) {
  if (row.parked) return 'idle';
  const age = backupAgeH(row, nowMs);
  return age === null || age >= redAfterH ? 'crit' : 'ok';
}
export function sectionStale(checkedEpoch, staleAfterH = 26, nowMs = Date.now()) {
  return !checkedEpoch || nowMs / 1000 - checkedEpoch > staleAfterH * 3600;
}
export function deployTone(row) {
  if (row.state === 'ERROR') return 'crit';
  if (row.main_behind) return 'warn';
  return ({ OK: 'ok', DRIFT: 'crit', NO_SHA: 'warn' })[row.state] || 'warn';
}
const badge = (text, tone) => el('span', { class: `pill pill-${tone}` }, text);
const checkTime = epoch => epoch > 0 ? fmtAbsTime(new Date(epoch * 1000).toISOString()) : '--';

function sectionShell(title, data, staleAfterH, nowMs, summary) {
  const section = el('section', { class: 'fleet-health-section', 'aria-label': title });
  const heading = el('div', { class: 'fleet-health-heading' }, [el('h3', {}, title)]);
  if (data?.available && summary) heading.appendChild(el('span', { class: 'mono' }, summary));
  section.appendChild(heading);
  if (!data?.available) {
    section.appendChild(el('p', { class: 'fleet-unavailable' }, `Unavailable: ${data?.error || 'waiting for collector'}`));
    return { section, ready: false };
  }
  section.appendChild(el('div', { class: 'fleet-check' }, [
    el('span', {}, `Checked ${checkTime(data.checked_epoch)}`),
    sectionStale(data.checked_epoch, staleAfterH, nowMs) ? badge('Check stale', 'warn') : null,
  ]));
  return { section, ready: true };
}

function render(container, { data, nowMs = Date.now() }) {
  const health = data?.fleet_health || {};
  const redAfterH = health.red_after_h ?? 36;
  const staleAfterH = health.stale_after_h ?? 26;
  const rows = [...(health.backups?.rows || [])];
  const tone = row => backupTone(row, redAfterH, nowMs);
  rows.sort((a, b) => Number(tone(b) === 'crit') - Number(tone(a) === 'crit') ||
    Number(a.parked) - Number(b.parked) || a.chain.localeCompare(b.chain));
  const red = rows.filter(row => tone(row) === 'crit').length;
  const backup = sectionShell('Backup freshness', health.backups, staleAfterH, nowMs, `${red} red / ${rows.length}`);
  if (backup.ready) {
    backup.section.appendChild(el('p', { class: 'fleet-caption' }, `Newest off-host copy · red at ${redAfterH}h`));
    if (!rows.length) backup.section.appendChild(el('p', { class: 'faint' }, 'No chains.'));
    for (const row of rows) {
      const age = backupAgeH(row, nowMs);
      backup.section.appendChild(el('div', { class: `fleet-health-row fleet-${tone(row)}`, 'data-chain': row.chain }, [
        el('span', { class: 'fleet-name' }, row.chain),
        el('div', { class: 'fleet-row-values' }, [
          el('span', { class: 'mono' }, age === null ? 'missing' : `${Math.floor(age)}h ${Math.floor(age % 1 * 60)}m`),
          row.status !== 'OK' ? badge(row.status, row.parked ? 'idle' : 'warn') : null,
          row.parked ? badge('parked', 'idle') : null,
        ]),
      ]));
    }
  }
  const deploy = sectionShell('Deploy drift', health.deploys, staleAfterH, nowMs);
  if (deploy.ready) {
    if (!health.deploys.rows.length) deploy.section.appendChild(el('p', { class: 'faint' }, 'No services.'));
    for (const row of health.deploys.rows) {
      const comparison = row.comparison === 'main' ? 'vs main' : 'vs last deploy';
      deploy.section.appendChild(el('div', { class: `fleet-health-row fleet-${deployTone(row)}`, 'data-service': row.service }, [
        el('span', { class: 'fleet-name' }, row.service),
        el('div', { class: 'fleet-row-values' }, [
          badge(row.main_behind && row.state !== 'ERROR' ? 'merged, not deployed' : row.state, deployTone(row)),
          el('code', {}, (row.live_sha || '-').slice(0, 12)),
          el('span', { class: 'fleet-comparison' }, comparison),
        ]),
        el('div', { class: 'fleet-row-check' }, `Checked ${checkTime(row.checked_epoch)}`),
      ]));
    }
  }
  const scrollTop = container.scrollTop;
  container.innerHTML = '';
  container.appendChild(el('div', { class: 'fleet-health' }, [backup.section, deploy.section]));
  container.scrollTop = scrollTop;
}
export default { title: 'Fleet health', minW: 4, minH: 4, render, tick: render };
