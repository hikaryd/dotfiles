import * as zebar from './zebar.js';
import { $, el, exec, packDir, ciscoUp, incyUp, devices, currentDevice, setDevice, wifi, bt, btPower, btDevices } from './shared.js';

// macOS suspends the webview of a hidden window and creating one per click is slow, so the
// panel is a transparent window that stays on screen and passes clicks through while closed.
const win = zebar.currentWidget().tauriWindow;
const [origin, size] = await Promise.all([win.outerPosition(), win.outerSize()]);
const me = String(Math.random());
localStorage.panelOwner = me;
localStorage.panelAlive = Date.now();
setInterval(() => (localStorage.panelAlive = Date.now()), 2000);

let view;
let visible = false;
let hiddenAt = 0;
let hotkeys = {};
let leaving;
const cache = {};

function hide() {
  visible = false;
  hiddenAt = Date.now();
  // The window stays key after closing; its hotkeys must not.
  hotkeys = {};
  document.body.classList.remove('open');
  win.setIgnoreCursorEvents(true);
  localStorage.panelClosedAt = hiddenAt;
}

async function open({ view: next, anchor }) {
  if (visible && next === view) return hide();
  // The bar click that asks for this view has just blurred and hidden it.
  if (!visible && next === view && Date.now() - hiddenAt < 400) return;
  view = next;
  if (view === 'vpn' && localStorage.vpnState) await views.vpn(null, JSON.parse(localStorage.vpnState));
  else show(cache[view] ?? []);
  await win.setPosition(new origin.constructor(anchor.right - size.width, anchor.top + 4 * anchor.scale));
  document.body.classList.add('open');
  visible = true;
  win.setIgnoreCursorEvents(false);
  views[view]().catch(console.error);
}

addEventListener('blur', () => visible && hide());
addEventListener('mousedown', e => e.target.closest('#panel') || hide());
// By physical key, so hotkeys work in any keyboard layout.
const keyOf = e => e.code.replace(/^(Key|Digit)/, '').toLowerCase();
const onKey = e => visible && !e.repeat && (e.key === 'Escape' ? hide() : hotkeys[keyOf(e)]?.());
addEventListener('keydown', onKey);
// The window is not focused until clicked, so also close once the pointer has left it.
$('panel').onmouseenter = () => clearTimeout(leaving);
$('panel').onmouseleave = () => (leaving = setTimeout(() => visible && hide(), 700));
addEventListener('storage', e => {
  if (e.key === 'panelRequest') open(JSON.parse(e.newValue)).catch(console.error);
  if (e.key === 'panelKey' && e.newValue) onKey(JSON.parse(e.newValue));
  // A newer panel took over (the bar thought this one was dead).
  if (e.key === 'panelOwner' && e.newValue !== me) zebar.currentWidget().close();
});

const row = (label, value, cls = '') =>
  el('div', { className: 'lead' }, el('span', { textContent: label }), el('span', { textContent: value, className: cls }));
// Hotkeys ride on the rows, so only the view on screen ever owns them.
const action = (key, label, value, cls, onclick) =>
  Object.assign(el('button', { className: 'lead', onclick }, el('span', {}, el('kbd', { textContent: key }), label), el('span', { textContent: value, className: cls })), { hot: [key, onclick] });
const duration = ms => {
  const min = Math.round(ms / 60000);
  return min >= 60 ? `${Math.floor(min / 60)}h${String(min % 60).padStart(2, '0')}m` : `${min}m`;
};
const watts = mw => `${(mw / 1000).toFixed(1)} W`;

let battery;
let working = false;
let failed = false;

// Radio changes run one at a time; the row shows '...' until the command returns.
let pending = null;
let broken = null;
let btArmed = 0;
async function attempt(name, key, job) {
  if (pending) return;
  pending = key;
  broken = null;
  await views[name]().catch(console.error);
  await job().catch(() => (broken = key));
  pending = null;
  await views[name]();
}
const state = (key, text, cls) => (pending === key ? ['...', ''] : broken === key ? ['failed', 'warn'] : [text, cls]);
const settings = pane => action('s', 'settings', '', '', () => {
  hide();
  exec('/usr/bin/open', [`x-apple.systempreferences:com.apple.${pane}`]).catch(console.error);
});
const NS = '/usr/sbin/networksetup';

const views = {
  async wifi() {
    const [w, known] = await Promise.all([wifi(), exec(NS, ['-listpreferredwirelessnetworks', 'en0']).catch(() => '')]);
    const rows = [
      action('p', 'power', ...state('wifi', w.on ? 'on' : 'off', w.on ? 'ok' : ''), () =>
        attempt('wifi', 'wifi', () => exec(NS, ['-setairportpower', 'en0', w.on ? 'off' : 'on'])),
      ),
    ];
    if (w.on) {
      rows.push(row('network', w.ssid ?? (w.rssi ? 'hidden by macOS' : 'none')));
      if (w.rssi)
        rows.push(
          row('signal', `${w.rssi} dBm`, w.bars > 1 ? 'ok' : 'warn'),
          row('channel', `${w.ch} · ${w.band}`),
          row('rate', `${w.rate} Mbps`),
        );
      const names = known.split('\n').filter(l => l.startsWith('\t')).map(l => l.slice(1));
      if (names.length) rows.push(el('div', { className: 'sec', textContent: 'known' }));
      // More rows would push the settings row out of the 400px window.
      names.slice(0, 6).forEach((name, n) =>
        rows.push(
          action(String(n + 1), name, ...state(`join:${name}`, name === w.ssid ? 'active' : '', 'ok'), () =>
            attempt('wifi', `join:${name}`, async () => {
              // networksetup exits 0 on a failed join and says why on stdout.
              const out = await exec(NS, ['-setairportnetwork', 'en0', name]);
              if (out.trim()) throw new Error(out);
            }),
          ),
        ),
      );
    }
    paintView('wifi', [...rows, settings('wifi-settings-extension')]);
  },

  async bluetooth() {
    const [on, paired] = await Promise.all([btPower(), btDevices('--paired')]).catch(() => []);
    if (on === undefined) return paintView('bluetooth', [row('blueutil', 'not installed', 'warn')]);
    const armed = Date.now() - btArmed < 3000;
    const rows = [
      action('p', 'power', ...state('bt', armed ? 'press p again' : on ? 'on' : 'off', armed ? 'warn' : on ? 'ok' : ''), () => {
        // The keyboard and mouse may be Bluetooth ones: switching off with devices connected
        // takes a second press.
        // Checked at press time: these rows may be a cached render from long ago.
        if (on && Date.now() - btArmed >= 3000 && paired.some(d => d.connected)) {
          btArmed = Date.now();
          setTimeout(() => view === 'bluetooth' && views.bluetooth().catch(console.error), 3100);
          return views.bluetooth();
        }
        btArmed = 0;
        return attempt('bluetooth', 'bt', () => bt('-p', on ? '0' : '1'));
      }),
    ];
    if (on) {
      rows.push(el('div', { className: 'sec', textContent: 'devices' }));
      paired
        .sort((a, b) => b.connected - a.connected)
        .slice(0, 9)
        .forEach((d, n) =>
          rows.push(
            action(String(n + 1), (d.name || d.address).toLowerCase(), ...state(d.address, d.connected ? 'connected' : '', 'ok'), () =>
              attempt('bluetooth', d.address, () => bt(d.connected ? '--disconnect' : '--connect', d.address)),
            ),
          ),
        );
    }
    paintView('bluetooth', [...rows, settings('BluetoothSettings')]);
  },

  async calendar(shift = 0) {
    const now = new Date();
    const first = new Date(now.getFullYear(), now.getMonth() + shift, 1);
    const days = new Date(first.getFullYear(), first.getMonth() + 1, 0).getDate();
    // Monday-first offset of the 1st.
    const pad = (first.getDay() + 6) % 7;
    const cells = ['пн', 'вт', 'ср', 'чт', 'пт', 'сб', 'вс'].map(d => el('i', { textContent: d }));
    for (let i = 0; i < pad; i++) cells.push(el('span'));
    for (let d = 1; d <= days; d++)
      cells.push(
        el('span', {
          textContent: d,
          className: [!shift && d === now.getDate() ? 'on' : '', (pad + d - 1) % 7 > 4 ? 'off' : ''].join(' '),
        }),
      );
    paintView('calendar', [
      row(first.toLocaleDateString('ru', { month: 'long' }), String(first.getFullYear())),
      el('div', { className: 'cal' }, ...cells),
      action('h', 'prev', '', '', () => views.calendar(shift - 1)),
      action('l', 'next', '', '', () => views.calendar(shift + 1)),
    ]);
  },

  async battery() {
    const paint = async () => {
      const b = battery.outputMap.battery;
      if (!b) return;
      // The provider only knows the battery's own draw; charger figures come from the SMC.
      const smc = await exec('/usr/sbin/ioreg', ['-rn', 'AppleSmartBattery', '-d1']).catch(() => '');
      const num = key => Number(smc.match(new RegExp(`"${key}"\\s?=\\s?(\\d+)`))?.[1]);
      // The SMC prints negative values as unsigned 64-bit; BigInt keeps them exact.
      const signed = key => Number(BigInt.asIntN(64, BigInt(smc.match(new RegExp(`"${key}" = (\\d+)`))?.[1] ?? 0)));
      const cells = el('div', { className: 'cells' });
      for (let i = 0; i < 20; i++) cells.append(el('i', { className: i * 5 < Math.round(b.chargePercent) ? '' : 'off' }));
      const rows = [cells, row('charge', `${Math.round(b.chargePercent)}%`), row('state', b.state, b.isCharging ? 'ok' : '')];
      if (b.timeTillEmpty) rows.push(row('left', duration(b.timeTillEmpty)));
      if (b.timeTillFull) rows.push(row('to full', duration(b.timeTillFull)));
      if (/"ExternalConnected" = Yes/.test(smc)) {
        rows.push(row('adapter', `${num('Watts')} W`), row('power in', watts(num('SystemPowerIn'))));
        // Amperage × voltage is the live figure; BatteryPower is a lagging average.
        const flow = (signed('Amperage') * num('Voltage')) / 1000;
        rows.push(flow < 0 ? row('from battery', watts(-flow), 'warn') : row('to battery', watts(flow), flow > 0 ? 'ok' : ''));
      } else {
        rows.push(row('draw', `${b.powerConsumption.toFixed(1)} W`));
      }
      if (num('Temperature')) rows.push(row('temp', `${(num('Temperature') / 100).toFixed(1)} °C`));
      rows.push(row('health', `${Math.round(b.healthPercent)}%`), row('cycles', String(b.cycleCount)));
      paintView('battery', rows);
    };
    if (!battery) {
      battery = zebar.createProviderGroup({ battery: { type: 'battery' } });
      battery.onOutput(() => view === 'battery' && visible && paint().catch(console.error));
    }
    await paint();
  },

  async vpn(busy, known) {
    const [cisco, incy] = known ?? (await Promise.all([ciscoUp(), incyUp()]));
    if (!known) localStorage.vpnState = JSON.stringify([cisco, incy]);
    const during = async (name, job) => {
      // One action at a time: a second connect would be a second corporate login.
      if (working) return;
      working = true;
      failed = false;
      await views.vpn(name, [cisco, incy]);
      await job().catch(() => (failed = name));
      working = false;
      await views.vpn();
      // The tunnel can settle a moment after the command returns.
      setTimeout(() => working || views.vpn().catch(console.error), 3000);
    };
    const sh = cmd => exec('/bin/sh', ['-p', 'cisco-vpn.sh', cmd], { cwd: packDir });
    const state = (name, up) => (busy === name ? '...' : failed === name ? 'failed' : up ? 'up' : 'down');
    paintView('vpn', [
      action('1', 'cisco', state('cisco', cisco), failed === 'cisco' ? 'warn' : cisco ? 'ok' : '', () =>
        during('cisco', () => sh(cisco ? 'disconnect' : 'connect')),
      ),
      // INCY would fight the corporate tunnel for routes.
      cisco
        ? row('incy', 'blocked by cisco')
        : action('2', 'incy', state('incy', incy), failed === 'incy' ? 'warn' : incy ? 'ok' : '', () =>
            during('incy', async () => {
              // The state on screen may be seconds old.
              if (!incy && (await ciscoUp())) return;
              await exec('/usr/sbin/scutil', ['--nc', incy ? 'stop' : 'start', 'incy']);
            }),
          ),
    ]);
  },

  async sound() {
    const osa = script => exec('/usr/bin/osascript', ['-e', script]);
    const types = ['output', 'input'];
    const [settings, ...found] = await Promise.all([
      osa('get volume settings').catch(() => ''),
      ...types.flatMap(t => [devices(t), currentDevice(t)]),
    ]);
    const rows = [];
    let key = 0;
    types.forEach((type, n) => {
      const [all, current] = found.slice(n * 2);
      rows.push(el('div', { className: 'sec', textContent: type }));
      for (const d of all)
        rows.push(
          action(String(++key), d.name.toLowerCase(), d.id === current?.id ? 'active' : '', 'ok', () =>
            setDevice(type, d.id).then(views.sound).catch(console.error),
          ),
        );
      // Devices without a system volume (HDMI, some DACs) report "missing value".
      const level = Number(settings.match(new RegExp(`${type} volume:(\\d+)`))?.[1]);
      const name = type === 'output' ? 'volume' : 'gain';
      if (Number.isNaN(level)) return rows.push(row(name, 'hardware only'));
      const slider = el('input', { type: 'range', min: 0, max: 100, value: level });
      // Set on release: one osascript per drag step would race and land out of order.
      slider.onchange = () => osa(`set volume ${type} volume ${Number(slider.value)}`).catch(console.error);
      const pct = el('span');
      (slider.oninput = () => {
        slider.style.setProperty('--v', `${slider.value}%`);
        pct.textContent = `${slider.value}%`.padStart(4);
      })();
      rows.push(el('div', { className: 'lead' }, el('span', { textContent: name }), el('span', { className: 'vol' }, slider, pct)));
    });
    paintView('sound', rows);
  },
};

// A slow refresh must not repaint over a view the user has already left.
function paintView(name, rows) {
  cache[name] = rows;
  if (name === view) show(rows);
}

function show(rows) {
  $('name').textContent = view;
  $('rows').replaceChildren(...rows);
  hotkeys = Object.fromEntries(rows.filter(r => r.hot).map(r => r.hot));
}

// Tauri's own call: Zebar's top_most z-order crashes when set on a running app.
await win.setAlwaysOnTop(true);
const first = JSON.parse(localStorage.panelRequest ?? 'null');
if (first && Date.now() - first.t < 5000) await open(first);
else await win.setIgnoreCursorEvents(true);
