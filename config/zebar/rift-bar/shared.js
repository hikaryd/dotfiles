import * as zebar from './zebar.js';

export const $ = id => document.getElementById(id);
export const el = (tag, props = {}, ...children) => {
  const node = Object.assign(document.createElement(tag), props);
  node.append(...children);
  return node;
};

export async function exec(program, args, options) {
  const res = await zebar.shellExec(program, args, options);
  if (res.code !== 0) throw new Error(`${program} ${args.join(' ')}: ${res.stderr}`);
  return res.stdout;
}

export const packDir = zebar.currentWidget().htmlPath.replace(/\/[^/]+$/, '');

const VPN = '/opt/cisco/secureclient/bin/vpn';
// The CLI prints states in the system language; the last line is current.
export async function ciscoUp() {
  const out = await exec(VPN, ['-s', 'state']).catch(() => '');
  const state = out.match(/state: .*/g)?.at(-1) ?? '';
  return /Подключено|(?<!Dis)Connected/.test(state);
}

export const incyUp = async () =>
  /^Connected/.test(await exec('/usr/sbin/scutil', ['--nc', 'status', 'incy']).catch(() => ''));

const SAS = '/opt/homebrew/bin/SwitchAudioSource';
// SwitchAudioSource prints JSON-looking lines without escaping, so a quote in a device name
// breaks JSON.parse; pick the fields out by position instead.
const lines = out =>
  [...out.matchAll(/^\{"name": "(.*)", "type": "[a-z]*", "id": "(\d+)", "uid": /gm)].map(([, name, id]) => ({ name, id }));
const query = async (flag, type) => lines(await exec(SAS, [flag, '-t', type, '-f', 'json']));
export const devices = type => query('-a', type);
export const currentDevice = async type => (await query('-c', type))[0];
export const currentOutput = () => currentDevice('output');
export const setDevice = (type, id) => exec(SAS, ['-t', type, '-i', String(id)]);

// Inline so the privilege regex in zpack.json pins its exact text.
const WIFI_JXA =
  "ObjC.import('CoreWLAN');const i=$.CWWiFiClient.sharedWiFiClient.interface,c=i.wlanChannel;JSON.stringify({on:i.powerOn,rssi:i.rssiValue,rate:i.transmitRate,ch:c.isNil()?0:c.channelNumber,band:c.isNil()?0:c.channelBand})";
// macOS redacts the SSID for apps without Location access; ipconfig shows it only after
// `sudo ipconfig setverbose 1`.
export async function wifi() {
  const [info, summary] = await Promise.all([
    exec('/usr/bin/osascript', ['-l', 'JavaScript', '-e', WIFI_JXA]).then(JSON.parse),
    exec('/usr/sbin/ipconfig', ['getsummary', 'en0']).catch(() => ''),
  ]);
  const ssid = summary.match(/^\s+SSID : (.+)$/m)?.[1];
  const rssi = Number(info.rssi);
  return {
    on: info.on,
    ssid: ssid && ssid !== '<redacted>' ? ssid : null,
    // 0 when powered on but not associated.
    rssi: rssi || null,
    bars: !rssi ? 0 : rssi >= -60 ? 3 : rssi >= -70 ? 2 : 1,
    rate: info.rate,
    ch: Number(info.ch),
    band: ['', '2.4 GHz', '5 GHz', '6 GHz'][info.band] ?? '',
  };
}

// macOS aborts blueutil when the app responsible for it lacks a Bluetooth usage description,
// and Zebar has none. Spawned with responsibility disclaimed, blueutil holds its own grant.
// Inline so the privilege regex pins the code; env -i keeps DYLD_* away from the unhardened
// CLT python, and /usr/bin/python3 is avoided because the xcrun shim obeys DEVELOPER_DIR.
const PY = '/Library/Developer/CommandLineTools/usr/bin/python3';
const BT_SPAWN =
  "import ctypes as c,os,sys;l=c.CDLL(None);a=c.c_void_p();l.posix_spawnattr_init(c.byref(a));l.responsibility_spawnattrs_setdisclaim(c.byref(a),1);b=b'/opt/homebrew/bin/blueutil';v=[b,*map(os.fsencode,sys.argv[1:])];p=c.c_int();r=l.posix_spawn(c.byref(p),b,None,c.byref(a),(c.c_char_p*(len(v)+1))(*v,None),None);sys.exit(r and 'posix_spawn failed' or os.waitstatus_to_exitcode(os.waitpid(p.value,0)[1]))";
export const bt = (...args) => exec('/usr/bin/env', ['-i', PY, '-I', '-c', BT_SPAWN, ...args]);
export const btPower = async () => (await bt('-p')).trim() === '1';
export const btDevices = async flag => JSON.parse(await bt(flag, '--format', 'json'));
