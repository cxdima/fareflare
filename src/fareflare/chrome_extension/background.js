// Asks Fareflare which flight needs a price, opens its page in a tab of its own, sends what
// the page shows and closes the tab. Fareflare decides what a page means and when a flight is
// due; this only keeps the appointments, one page at a time and at most one a minute.
const ASK = 'ask';
const GIVE_UP = 'give up';
const MINUTE = 60_000;
// Enough for a slow page, and well within the two minutes a flight is kept for this Chrome.
const PATIENCE = 45_000;
// How the address of every chosen flight begins. Whatever it is told, this Chrome opens
// nothing else.
const FLIGHT = 'https://www.google.com/travel/flights/booking?';
const VERSION = chrome.runtime.getManifest().version;

// Scripts on web pages, this extension's own included, cannot read the key.
chrome.storage.local.setAccessLevel({ accessLevel: 'TRUSTED_CONTEXTS' });
chrome.action.setBadgeBackgroundColor({ color: '#b58cff' });

// `connection`: the address and key. `status`: what the popup tells. `running`: the check
// whose tab is open. Reloading the extension leaves that tab open, so it is remembered too.
async function state() {
  return { status: {}, ...(await chrome.storage.local.get()) };
}

/** The badge is only for what a person has to do something about. */
function mark({ problem, outdated, last }) {
  const attention = problem === 'disconnected' || outdated || last?.refused;
  return chrome.action.setBadgeText({ text: attention ? '!' : '' });
}

async function note(changes) {
  const status = { ...(await state()).status, ...changes };
  await chrome.storage.local.set({ status });
  await mark(status);
}

let queue = Promise.resolve();
/** One thing at a time: an alarm, a page and a click can arrive together. */
function inTurn(job) {
  const result = queue.then(job);
  queue = result.catch((error) => console.error(error));
  return result;
}

const PROBLEMS = { 401: 'disconnected', 409: 'over' };

/** Fareflare's answer, or the `problem` that kept it away. */
async function send({ address, key }, path, body) {
  try {
    const response = await fetch(`${address}/v1/chrome/${path}`, {
      method: 'POST',
      headers: { Authorization: `Bearer ${key}`, 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
      credentials: 'omit',
      redirect: 'error',
      signal: AbortSignal.timeout(20_000),
    });
    if (response.ok) return await response.json();
    return { problem: PROBLEMS[response.status] ?? 'unreachable' };
  } catch {
    return { problem: 'unreachable' };
  }
}

/** What to write down after `problem`. A key that no longer works is not tried again. */
async function trouble(problem) {
  if (problem === 'disconnected') {
    const { connection } = await state();
    await chrome.storage.local.set({ connection: { address: connection.address } });
  }
  return { problem, askAt: Date.now() + 5 * MINUTE };
}

async function ask({ now = false } = {}) {
  const { connection, status, running } = await state();
  if (!connection?.key) return;
  if (running) {
    if (Date.now() >= running.until) await giveUp();
    return;
  }
  // Reloading reads the extension's folder again, which may not have been updated yet. A
  // person who asks for a check gets one first.
  if (status.outdated && !now && Date.now() >= (status.reloadAt ?? 0)) {
    await note({ reloadAt: Date.now() + 60 * MINUTE, askAt: 0 });
    return chrome.runtime.reload();
  }
  if (now || Date.now() >= (status.askAt ?? 0))
    await follow(await send(connection, 'checks', { now }));
}

async function follow(answer) {
  if (answer.problem) return note(await trouble(answer.problem));
  await note({
    problem: null,
    paused: answer.paused,
    askAt: Date.now() + answer.wait_seconds * 1000,
    nextCheckAt: answer.next_check_at && answer.next_check_at * 1000,
    outdated: answer.version.localeCompare(VERSION, 'en', { numeric: true }) > 0,
  });
  if (answer.check) await open(answer.check);
}

async function open(check) {
  if (!check.url.startsWith(FLIGHT)) return note(await trouble('unreachable'));
  const running = { ...check, tab: null, page: null, until: Date.now() + PATIENCE };
  await chrome.storage.local.set({ running });
  await chrome.alarms.create(GIVE_UP, { when: running.until });
  try {
    running.tab = await openTab(check.url);
    await chrome.storage.local.set({ running });
  } catch (error) {
    console.error(error);
    await giveUp();
  }
}

/** A tab behind the others, or a minimized window when Chrome has none open. */
async function openTab(url) {
  const [open] = await chrome.windows.getAll({ windowTypes: ['normal'] });
  if (open) return (await chrome.tabs.create({ url, windowId: open.id, active: false })).id;
  return (await chrome.windows.create({ url, state: 'minimized' })).tabs[0].id;
}

/** Whether a page's tab should go on reading. `page` is null when it only asks that. */
async function pageShown(tab, page) {
  const { connection, running } = await state();
  if (running?.tab !== tab) return false;
  if (!page) return true;
  running.page = page;
  await chrome.storage.local.set({ running });
  const answer = await send(connection, `checks/${running.id}`, { page, last: false });
  // An answer lost on the way is asked for once more at the end.
  if (answer.state === 'reading' || answer.problem === 'unreachable') return true;
  await settle(running, answer);
  return false;
}

/** The last word on a check whose price did not appear in time, or whose tab was closed. */
async function giveUp() {
  const { connection, running } = await state();
  if (!running) return;
  const tab = running.tab && (await chrome.tabs.get(running.tab).catch(() => null));
  // A tab that loaded without this extension's script in it went where the extension has no
  // access, so not even the address is known.
  const page = running.page ?? (tab?.status === 'complete' ? { url: '' } : null);
  const answer = await send(connection, `checks/${running.id}`, { page, last: true });
  if (running.tab && !tab && answer.state === 'failed') answer.reason = 'its tab was closed';
  await settle(running, answer);
}

async function settle(running, answer) {
  await chrome.alarms.clear(GIVE_UP);
  if (running.tab) await chrome.tabs.remove(running.tab).catch(() => {});
  await chrome.storage.local.remove('running');
  if (answer.state)
    await note({ last: { ...answer, url: running.url, at: Date.now() }, askAt: 0, problem: null });
  else await note(answer.problem === 'over' ? { askAt: 0 } : await trouble(answer.problem));
}

const commands = {
  async connect({ address, key }) {
    await giveUp();
    const connection = { address, key };
    const answer = await send(connection, 'checks', { now: true });
    if (answer.problem) return answer.problem;
    await chrome.storage.local.set({ connection, status: {} });
    await follow(answer);
    return null;
  },
  async disconnect() {
    await giveUp();
    await chrome.storage.local.clear();
    await note({});
  },
  checkNow: () => ask({ now: true }),
};

chrome.runtime.onMessage.addListener((message, sender, answer) => {
  // A script on a web page speaks for its own tab and for nothing else.
  const job =
    sender.origin === location.origin
      ? () => commands[message.command](message)
      : () => pageShown(sender.tab.id, message.page);
  inTurn(job).then(answer, () => answer(false));
  return true;
});

chrome.tabs.onRemoved.addListener((tab) =>
  inTurn(async () => {
    if ((await state()).running?.tab === tab) await giveUp();
  }),
);

// Whatever wakes this script looks at what is due, so it does not matter which comes first when
// Chrome starts. An alarm that arrives late leaves the next check alone, and a check that Chrome
// was closed on is given up like any other: Chrome never gives a tab's number out again.
const look = () => inTurn(() => ask());
chrome.alarms.onAlarm.addListener(look);
chrome.runtime.onStartup.addListener(look);
// When it starts, Chrome forgets the badge and may drop alarms. Both are put back here.
state().then(({ status }) => mark(status));
chrome.alarms
  .get(ASK)
  .then((alarm) => alarm ?? chrome.alarms.create(ASK, { delayInMinutes: 1, periodInMinutes: 1 }));

chrome.runtime.onInstalled.addListener(({ reason }) => {
  if (reason === 'install') chrome.runtime.openOptionsPage();
});
