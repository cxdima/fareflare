// Connects this Chrome to one Fareflare, or disconnects it.
const element = (id) => document.getElementById(id);

const REFUSALS = {
  disconnected: 'Fareflare did not accept this key. Create a new one in the admin panel.',
  unreachable: 'Fareflare did not answer at this address. Check it and try again.',
};

const say = (text) => (element('note').textContent = text);

async function show() {
  const { connection } = await chrome.storage.local.get('connection');
  if (connection) element('address').value = connection.address;
  element('disconnect').hidden = !connection?.key;
  return connection;
}

element('form').onsubmit = async (event) => {
  event.preventDefault();
  const { protocol, hostname, origin } = new URL(element('address').value);
  const local = ['localhost', '127.0.0.1'].includes(hostname);
  if (protocol !== 'https:' && !local)
    return say('Use an address that starts with https://. The key is only sent encrypted.');
  // Chrome asks here for any address other than the one the extension came with.
  if (!(await chrome.permissions.request({ origins: [`${protocol}//${hostname}/*`] })))
    return say('Chrome needs your permission to reach this address.');
  say('Connecting…');
  const problem = await chrome.runtime.sendMessage({
    command: 'connect',
    address: origin,
    key: element('key').value.trim(),
  });
  if (problem !== null) return say(REFUSALS[problem] ?? REFUSALS.unreachable);
  element('key').value = '';
  await show();
  say('This Chrome is connected. It checks the flights now; you can close this page.');
};

element('disconnect').onclick = async () => {
  await chrome.runtime.sendMessage({ command: 'disconnect' });
  await show();
  say('This Chrome is disconnected. Disconnect it in the admin panel too, to end its key.');
};

const connection = await show();
if (connection?.key) say(`Connected to ${new URL(connection.address).host}.`);
