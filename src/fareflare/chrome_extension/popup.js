// Says how the checks in this Chrome are going. background.js does the work.
const element = (id) => document.getElementById(id);

/** 14:05 today, Dec 22, 14:05 on another day, as this Chrome writes them. */
function when(milliseconds) {
  const moment = new Date(milliseconds);
  const today = moment.toDateString() === new Date().toDateString();
  const day = today ? {} : { month: 'short', day: 'numeric' };
  return moment.toLocaleString(undefined, { ...day, hour: 'numeric', minute: '2-digit' });
}

function flightName({ route, date, numbers }) {
  const day = new Date(`${date}T12:00`).toLocaleDateString(undefined, {
    weekday: 'short',
    month: 'short',
    day: 'numeric',
  });
  return [route, day, ...numbers].join(' · ');
}

function happening({ connection, status, running }) {
  if (!connection?.key)
    return status.problem === 'disconnected'
      ? 'Fareflare no longer accepts this Chrome. Connect it again.'
      : 'This Chrome is not connected yet.';
  if (running) return `Checking ${running.flight.route}…`;
  if (status.problem) return `Fareflare did not answer. Trying again at ${when(status.askAt)}.`;
  if (status.outdated)
    return 'A new version of this extension is out. Update its folder, and Chrome loads it within an hour.';
  if (status.paused) return 'Price checks are paused in the admin panel.';
  if (!(status.askAt > Date.now())) return 'Looking for the next flight…';
  if (status.nextCheckAt) return `Next check at ${when(status.nextCheckAt)}.`;
  return 'Nothing to check right now.';
}

function outcome(last) {
  if (last.price) return `Checked at ${when(last.at)}.`;
  const failed = `The check at ${when(last.at)} failed because ${last.reason}.`;
  return last.refused
    ? `${failed} Open the page to see what Google wants, then choose Check now.`
    : `${failed} Fareflare will try again.`;
}

async function show() {
  const { connection, status = {}, running } = await chrome.storage.local.get();
  const { last } = status;
  element('now').textContent = happening({ connection, status, running });
  element('check').hidden = !connection?.key;
  element('check').disabled = !!running;
  element('connection').textContent = connection?.key ? 'Connection' : 'Connect';
  element('connection').classList.toggle('primary', !connection?.key);
  element('last').hidden = !last;
  if (!last) return;
  element('flight').textContent = flightName(last.flight);
  element('price').hidden = !last.price;
  element('price').textContent = last.price ?? '';
  element('outcome').textContent = outcome(last);
  element('see').hidden = !!last.price;
  element('see').onclick = () => chrome.tabs.create({ url: last.url });
}

element('check').onclick = () => chrome.runtime.sendMessage({ command: 'checkNow' });
element('connection').onclick = () => chrome.runtime.openOptionsPage();
chrome.storage.onChanged.addListener(show);
show();
