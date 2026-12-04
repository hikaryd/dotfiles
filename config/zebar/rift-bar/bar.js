import * as zebar from './zebar.js';
import { icons } from './icons.js';
import { $, el, exec, ciscoUp, incyUp, currentOutput, wifi, btPower, btDevices } from './shared.js';

// Zebar is a GUI app with a minimal PATH, so binaries must be absolute.
const RIFT = '/opt/homebrew/bin/rift-cli';
// Scripts go inline so the privilege regex in zpack.json pins their exact text.
const SCREENS_JXA =
  "ObjC.import('AppKit');const s=$.NSScreen.screens,o=[];for(let i=0;i<s.count;i++){const x=s.objectAtIndex(i);o.push({x:x.frame.origin.x,w:x.frame.size.width,notchTop:x.safeAreaInsets.top,notchLeft:x.auxiliaryTopLeftArea.size.width,notchRight:x.auxiliaryTopRightArea.size.width})}JSON.stringify(o)";
const VORSSAINT_PANEL =
  'tell application "System Events" to tell process "Vorssaint" to click menu bar item 1 of menu bar 2';

// The clock menu extra opens Notification Center; its identifier does not depend on the locale.
const NOTIFICATIONS =
  'Application("System Events").processes["ControlCenter"].menuBars[0].menuBarItems().find(i=>i.attributes["AXIdentifier"].value()==="com.apple.menuextra.clock").click()';

const win = zebar.currentWidget().tauriWindow;
// top_most in zpack.json crashes Zebar 3.3.1 whenever monitors change (window level set
// off the main thread); this command runs on the main thread.
await zebar.currentWidget().setZOrder('top_most');

const [pos, size, scale] = await Promise.all([win.outerPosition(), win.outerSize(), win.scaleFactor()]);
// The bar spans its monitor, so its logical x/width identify the screen.
const self = { x: pos.x / scale, w: size.width / scale };
const near = (a, b) => Math.abs(a - b) < 2;
// Always by geometry: right after a display change Rift may still list only the old screen.
const pick = list => list.find(d => near(d.x, self.x) && near(d.w, self.w));
const run = async (...args) => JSON.parse(await exec(...args));

const screens = await run('/usr/bin/osascript', ['-l', 'JavaScript', '-e', SCREENS_JXA]).catch(() => []);

async function layoutNotch() {
  const screen = pick(screens);
  if (!screen?.notchLeft || !screen?.notchRight) return;
  const bar = $('bar');
  bar.style.setProperty('--notch-left', `${screen.notchLeft}px`);
  bar.style.setProperty('--notch-right', `${screen.notchRight}px`);
  bar.classList.add('notch');
  // Date and time hug the notch from both sides.
  $('left').append($('date'));
  $('right').prepend($('time'), $('load'));
  // Fill the whole notch strip: macOS keeps windows out of it anyway.
  if (screen.notchTop) await win.setSize(new size.constructor(size.width, Math.round(screen.notchTop * scale)));
}

const findDisplay = async () =>
  pick(
    (await run(RIFT, ['query', 'displays']).catch(() => [])).map(d => ({
      uuid: d.uuid,
      x: d.frame.origin.x,
      w: d.frame.size.width,
    })),
  )?.uuid;
let displayUuid;

async function renderWorkspaces() {
  displayUuid ??= await findDisplay();
  const workspaces = (await run(RIFT, ['query', 'workspaces'])).filter(
    w => !displayUuid || w.display_uuid === displayUuid,
  );
  $('ws').replaceChildren(
    ...workspaces
      .filter(w => w.is_active || w.window_count > 0)
      .map(w =>
        el('button', {
          textContent: w.name,
          className: w.is_active ? 'on' : '',
          onclick: () => exec(RIFT, ['execute', 'workspace', 'switch', String(w.index)]).catch(console.error),
        }),
      ),
  );
  const active = workspaces.find(w => w.is_active);
  $('mode').textContent = active && active.layout_mode !== 'traditional' ? active.layout_mode : '';
  const focused = active?.windows.find(w => w.is_focused);
  const title = focused?.title && focused.title !== focused.app_name ? ` ${focused.title}` : '';
  $('title').replaceChildren(...(focused ? [el('b', { textContent: focused.app_name.toLowerCase() }), title] : []));
}

// One render at a time, plus one more if events arrived meanwhile.
let rendering = null;
let dirty = false;
function refresh() {
  if (rendering) return void (dirty = true);
  rendering = renderWorkspaces()
    .catch(console.error)
    .finally(() => {
      rendering = null;
      if (dirty) (dirty = false), refresh();
    });
}

// Raw Tauri calls instead of zebar.shellSpawn: its kill() sends the wrong argument name,
// and every spawn leaves an event listener behind once the process is killed.
const tauri = window.__TAURI_INTERNALS__;
const kill = pid => tauri.invoke('shell_kill', { pid }).catch(console.error);
const subKey = `subscriber:${self.x}:${self.w}`;
// A widget relaunch (monitor change) may not get to kill its subscriber on the way out.
let subPid = Number(localStorage[subKey]) || 0;
// Subscribers of bars on screens that are gone have no owner left. shell_kill only reaches
// Zebar's own children, so a stale pid is harmless.
if (screens.length)
  for (const key of Object.keys(localStorage))
    if (key.startsWith('subscriber:') && !screens.some(s => key === `subscriber:${s.x}:${s.w}`)) {
      kill(Number(localStorage[key]));
      localStorage.removeItem(key);
    }
await tauri.invoke('plugin:event|listen', {
  event: 'shell-emit',
  target: { kind: 'Any' },
  handler: tauri.transformCallback(e => e.payload.pid === subPid && e.payload.event.type === 'stdout' && refresh()),
});

async function subscribe() {
  // Rift may not be up yet at login, or not yet know a screen that just appeared.
  displayUuid = (await findDisplay()) ?? displayUuid;
  const old = subPid;
  subPid = await tauri.invoke('shell_spawn', { program: RIFT, args: ['subscribe', 'mach', '*'], options: {} });
  localStorage[subKey] = subPid;
  if (old) kill(old);
  refresh();
}
addEventListener('pagehide', () => subPid && kill(subPid));

// Colour marks a departure from the usual state: 'on' for an active VPN or charging, 'warn'
// for trouble, 'dim' for a radio that is off. Everything routine stays grey.
const seg = (id, icon, text, cls = '') => {
  $(id).className = `seg ${cls}`;
  $(id).innerHTML = icon;
  if (text) $(id).append(el('span', { textContent: text }));
};

const paintVpn = (cisco, incy) => seg('vpn', icons.shield, cisco ? 'cisco' : incy ? 'incy' : '', cisco || incy ? 'on' : '');

async function renderStatus() {
  const [cisco, incy, out, w, bt] = await Promise.all([
    ciscoUp(),
    incyUp(),
    currentOutput().catch(() => null),
    wifi().catch(() => null),
    Promise.all([btPower(), btDevices('--connected')]).catch(() => null),
  ]);
  localStorage.vpnState = JSON.stringify([cisco, incy]);
  paintVpn(cisco, incy);
  seg('sound', icons.speaker, '');
  $('sound').title = out?.name ?? 'Звук';
  $('wifi').hidden = !w;
  if (w) seg('wifi', icons.wifi(w.on ? w.bars : 0), w.on ? (w.ssid ?? '') : '', w.on ? '' : 'dim');
  // Hidden while blueutil is missing.
  $('bluetooth').hidden = !bt;
  if (bt) {
    const [on, connected] = bt;
    seg('bluetooth', icons.bluetooth, on ? String(connected.length || '') : '', on ? '' : 'dim');
  }
}
// The panel changes these states: mirror what it reads at once, and recheck when it closes.
addEventListener('storage', e => {
  if (e.key === 'vpnState') paintVpn(...JSON.parse(e.newValue));
  if (e.key === 'panelClosedAt') renderStatus().catch(console.error);
});
// Rift's focus-follows-mouse skips Zebar (it is unmanaged), and macOS swallows the first click
// on an inactive window. show() makes the bar key on hover so that click lands.
document.documentElement.addEventListener('mouseenter', () => win.show().catch(console.error));

let panelStarting = 0;
function togglePanel(view, target) {
  localStorage.panelRequest = JSON.stringify({
    view,
    t: Date.now(),
    anchor: {
      right: pos.x + Math.round(target.getBoundingClientRect().right * scale),
      top: pos.y + Math.round(document.documentElement.clientHeight * scale),
      scale,
    },
  });
  // A live panel reacts to the request itself; otherwise start one (it reads the request on load).
  const alive = Date.now() - Math.max(Number(localStorage.panelAlive ?? 0), panelStarting) < 10_000;
  if (alive) return;
  panelStarting = Date.now();
  zebar.startWidgetPreset('panel', 'default').catch(console.error);
}
for (const view of ['wifi', 'bluetooth', 'vpn', 'sound', 'battery']) $(view).onclick = e => togglePanel(view, e.currentTarget);
// macOS keeps the clicked bar as the key window, so the panel gets its keys from here.
// Removed right away: only the storage event is needed, keystrokes must not persist.
addEventListener('keydown', e => {
  if (e.metaKey || e.ctrlKey || e.altKey) return;
  localStorage.panelKey = JSON.stringify({ key: e.key, code: e.code, repeat: e.repeat, t: Date.now() });
  localStorage.removeItem('panelKey');
});
for (const id of ['date', 'time']) $(id).onclick = e => togglePanel('calendar', e.currentTarget);

seg('notify', icons.bell, '');
$('notify').onclick = () => exec('/usr/bin/osascript', ['-l', 'JavaScript', '-e', NOTIFICATIONS]).catch(console.error);
seg('vorssaint', icons.moon, '');
$('vorssaint').onclick = () => exec('/usr/bin/osascript', ['-e', VORSSAINT_PANEL]).catch(console.error);

const providers = zebar.createProviderGroup({
  date: { type: 'date', formatting: 'ccc d LLL|HH:mm', locale: 'ru' },
  cpu: { type: 'cpu', refreshInterval: 3000 },
  memory: { type: 'memory' },
  battery: { type: 'battery' },
  network: { type: 'network' },
});

const heat = v => (v >= 90 ? 'hot' : v >= 70 ? 'warm' : '');
const cpuHistory = [];
let lastCpu;
let busy = false;

// Quiet by default: the load meter beside the clock appears only under sustained load, with a
// short history so a spike reads differently from a plateau.
function renderLoad(cpu) {
  if (!cpu || cpu === lastCpu) return;
  lastCpu = cpu;
  cpuHistory.push(cpu.usage);
  if (cpuHistory.length > 12) cpuHistory.shift();
  // Three samples in a row (~9 s) so an app launch does not count; hysteresis on the way down
  // so a load hovering at the threshold does not make the meter blink.
  busy = busy ? cpu.usage >= 55 : cpuHistory.length >= 3 && cpuHistory.slice(-3).every(v => v >= 70);
  $('load').hidden = !busy;
  if (!busy) return;
  $('load').replaceChildren(
    el('span', { className: 'spark' }, ...cpuHistory.map(v => el('i', { className: heat(v), style: `height:${Math.max(10, v)}%` }))),
    el('span', { className: heat(cpu.usage), textContent: `${Math.round(cpu.usage)}%` }),
  );
}

function renderStats() {
  const { date, cpu, memory, battery, network } = providers.outputMap;
  const [day, time] = (date?.formatted ?? '|').split('|');
  $('date').textContent = day.replaceAll('.', '');
  $('time').textContent = time;
  renderLoad(cpu);
  const warn = [];
  if (network && !network.defaultInterface) warn.push('offline');
  if (memory?.usage >= 85) warn.push(`mem ${Math.round(memory.usage)}%`);
  $('stats').replaceChildren(...warn.map(text => el('span', { className: 'seg warn', textContent: text })));
  $('battery').hidden = !battery;
  if (battery) {
    const pct = Math.round(battery.chargePercent);
    const low = pct <= 20 && !battery.isCharging;
    seg('battery', icons.battery(pct), `${pct}%`, low ? 'warn' : battery.isCharging ? 'on' : '');
  }
}

providers.onOutput(renderStats);
// rift-cli keeps waiting silently after Rift restarts.
setInterval(() => subscribe().catch(console.error), 30_000);
setInterval(() => renderStatus().catch(console.error), 10_000);
// Safety net for a missed event.
setInterval(refresh, 5_000);
await Promise.all([layoutNotch(), subscribe(), renderStatus()].map(p => p.catch(console.error)));
