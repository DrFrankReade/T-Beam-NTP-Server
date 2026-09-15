// Focused portal regression checks. Run with: node scripts/test_portal_modes.cjs
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const root = path.resolve(__dirname, '..');
const html = fs.readFileSync(path.join(root, 'data', 'index.html'), 'utf8');
const defaults = JSON.parse(fs.readFileSync(path.join(root, 'data', 'settings.default.json'), 'utf8'));
const source = html.match(/<script>([\s\S]*?)<\/script>/)[1].replace(/\nload\(\);\s*$/, '\n');

function makePage() {
  const elements = new Map();
  function element(id = '') {
    return {
      id, value: '', checked: false, disabled: false, textContent: '', innerHTML: '',
      className: '', style: {}, dataset: {}, children: [],
      classList: { toggle() {} }, closest() { return null; },
      appendChild(child) { this.children.push(child); },
      insertBefore(child) { this.children.unshift(child); }
    };
  }
  for (const match of html.matchAll(/\bid="([^"]+)"/g)) elements.set(match[1], element(match[1]));
  const document = {
    getElementById: id => elements.get(id) || null,
    querySelector(selector) {
      const group = selector.includes('networkMode') ? ['networkModeAp', 'networkModeClient']
        : selector.includes('timeMode') ? ['timeModeOffset', 'timeModeIana', 'timeModePosix'] : [];
      return group.map(id => elements.get(id)).find(item => item.checked) || null;
    },
    querySelectorAll() { return []; },
    createElement() { return element(); }, addEventListener() {}, body: element()
  };
  for (const [id, value] of Object.entries({
    networkModeAp: 'standaloneAp', networkModeClient: 'clientWithApFallback',
    timeModeOffset: 'offset', timeModeIana: 'iana', timeModePosix: 'posix'
  })) elements.get(id).value = value;
  const context = vm.createContext({
    document, console, setTimeout: () => 1, clearTimeout() {}, setInterval: () => 1,
    clearInterval() {}, confirm: () => false,
    fetch: async () => { throw new Error('Unexpected request'); }
  });
  vm.runInContext(source, context, { filename: 'data/index.html' });
  context.fillSettings(JSON.parse(JSON.stringify(defaults)));
  context.wireActions();
  return { context, get: id => elements.get(id), state: () => elements.get('performanceState').textContent };
}

const profile = (active = 'standard', configured = active) => ({
  activeMode: active, configuredMode: configured, rebootRequired: active !== configured,
  cpuMhz: active === 'performance' ? 240 : 80,
  requestedCpuMhz: active === 'performance' ? 240 : 80,
  wifiPowerSave: active === 'performance' ? 'none' : 'minimum',
  loopDelayMs: active === 'performance' ? 1 : 10
});
const response = data => ({ ok: true, json: async () => data });
const deferred = () => {
  let resolve;
  const promise = new Promise(done => { resolve = done; });
  return { promise, resolve };
};

async function run() {
  assert.equal(defaults.performanceMode, false, 'New devices default to Standard');
  assert.match(html, /<label[^>]*for="performanceMode"/);
  assert.match(html, /id="performanceMode"[^>]*aria-describedby="performanceState"/);
  assert.doesNotMatch(html, /id="performanceHelp"/);

  const page = makePage();
  const { context, get, state } = page;
  context.applyTooltips();
  assert.match(get('performanceMode').title, /Unchecked: Standard runs at 80 MHz/);
  assert.match(get('performanceMode').title, /Checked: Performance runs at up to 240 MHz/);
  assert.equal(get('performanceMode').checked, false);
  assert.equal(get('performanceMode').disabled, false);
  assert.equal(context.readSettings().performanceMode, false);
  context.updatePerformanceStatus(profile());
  assert.match(state(), /Active: Standard \(80 MHz\)/);
  assert.match(state(), /saved profile is active/);

  get('performanceMode').checked = true;
  get('performanceMode').onchange();
  assert.equal(context.readSettings().performanceMode, true);
  assert.match(state(), /Unsaved selection: Performance/);
  context.updatePerformanceStatus(profile());
  assert.equal(get('performanceMode').checked, true, 'Polling preserves the unsaved choice');
  assert.match(state(), /Saved: Standard/);

  let saved;
  context.fetch = async (url, options) => {
    assert.equal(url, '/api/save');
    saved = JSON.parse(options.body);
    return response({ ok: true });
  };
  await context.saveSettings();
  assert.equal(saved.performanceMode, true, 'The selected boolean is persisted');
  assert.match(state(), /Active: Standard/);
  assert.match(state(), /Saved: Performance/);
  assert.match(state(), /Reboot required/);
  assert.doesNotMatch(state(), /Unsaved/);
  assert.equal(get('saveBtn').disabled, false);
  context.updatePerformanceStatus({ ...profile('performance'), cpuMhz: 160 });
  assert.match(state(), /Active: Performance \(160 MHz\)/, 'Show actual, not requested, CPU speed');
  assert.match(state(), /saved profile is active/);

  get('performanceMode').checked = false;
  context.fetch = async () => ({ ok: false, text: async () => 'Flash write failed' });
  await context.saveSettings();
  assert.match(state(), /Saved: Performance/);
  assert.match(state(), /Unsaved selection: Standard/);
  assert.match(get('message').textContent, /Flash write failed/);
  assert.equal(get('saveBtn').disabled, false);

  const race = makePage();
  race.context.updatePerformanceStatus(profile());
  const oldStatus = deferred();
  race.context.fetch = async url => url === '/api/status' ? oldStatus.promise : response({ ok: true });
  const poll = race.context.refreshStatus();
  race.get('performanceMode').checked = true;
  await race.context.saveSettings();
  oldStatus.resolve(response({ performance: profile(), gps: {}, clock: {}, power: {} }));
  await poll;
  assert.match(race.state(), /Saved: Performance/, 'A pre-save poll cannot undo a completed save');
  assert.match(race.state(), /Reboot required/);
  assert.equal(race.get('performanceMode').checked, true);

  const duringSave = makePage();
  duringSave.context.updatePerformanceStatus(profile());
  const saveReply = deferred();
  duringSave.context.fetch = async () => saveReply.promise;
  duringSave.get('performanceMode').checked = true;
  const save = duringSave.context.saveSettings();
  duringSave.get('performanceMode').checked = false;
  saveReply.resolve(response({ ok: true }));
  await save;
  assert.match(duringSave.state(), /Saved: Performance/);
  assert.match(duringSave.state(), /Unsaved selection: Standard/, 'Edits made during save remain unsaved');

  const legacy = makePage();
  legacy.context.fillSettings({});
  assert.equal(legacy.context.readSettings().performanceMode, false, 'Legacy settings use Standard');
  legacy.context.updatePerformanceStatus({ activeMode: '<img onerror=bad>', configuredMode: '<b>' });
  assert.match(legacy.state(), /waiting for device status/);
  assert.doesNotMatch(legacy.state(), /<img|<b>/);
  console.log('Portal mode checks passed: defaults, roundtrip, polling, reboot state, failed save, save races, legacy settings.');
}

run().catch(error => { console.error(error); process.exitCode = 1; });
