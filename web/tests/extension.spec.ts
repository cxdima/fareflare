import { type BrowserContext, type Page, chromium, expect, test } from '@playwright/test';
import { execFileSync } from 'node:child_process';
import { cpSync, existsSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import { createServer as createPlainServer } from 'node:http';
import { type Server, createServer } from 'node:https';
import type { AddressInfo } from 'node:net';
import { tmpdir } from 'node:os';
import { join, resolve } from 'node:path';

/** The extension as Chrome runs it, against the real portal of serve_connected_chrome.py and a
 * stand-in for Google on this computer. Every other address is unreachable. */
test.describe.configure({ mode: 'serial', timeout: 90_000 });
const PORTAL = 'http://127.0.0.1:8008';
const EXTENSION = resolve('../src/fareflare/chrome_extension');
type Extension = Record<string, any>;
declare const chrome: Extension;

const keys = () => JSON.parse(readFileSync('artifacts/connected-chrome.json', 'utf8'));

/** A booking page as Google words it: the price comes late, and the flight number only once
 * the details are opened. Its booking button must never be pressed. */
const BOOKING = `<!doctype html><meta charset="utf-8"><title>Flights</title><body>
<p id="loading">Getting prices</p>
<main id="trip" hidden>
<div>One way Economy (exclude Basic)</div><div>1 passenger</div>
<div role="text"><span aria-label="309 US dollars">$309</span><div>Lowest total price</div></div>
<div jsname="QKujQ">
<h2>Selected flights</h2><div data-outbound-date="2027-03-14">Departing flight</div><div>Sun, Mar 14</div>
<button aria-label="Flight details. Expand" aria-expanded="false">Show details</button>
<div id="details" hidden>
<div>3:50 PM Denver International Airport (DEN)</div><div>Travel time: 2 hr 4 min</div>
<div>6:54 PM Dallas Fort Worth International Airport (DFW)</div>
<div>United Economy</div><div jsname="lVbzR"><span>UA 414</span></div></div></div>
<h2>Booking options</h2>
<section>Economy $309<div>Cheapest option matching your search</div>
<button aria-label="Continue to book with United, Economy for 309 US dollars"
  onclick="document.body.textContent = 'This was never to be pressed'">Continue</button></section>
<div>Prices include required taxes + fees for 1 adult.</div><div>CurrencyUSD</div>
</main>
<script>
  const button = document.querySelector('[aria-expanded]');
  button.onclick = () => {
    const open = button.getAttribute('aria-expanded') === 'false';
    button.setAttribute('aria-expanded', String(open));
    document.getElementById('details').hidden = !open;
  };
  setTimeout(() => {
    document.getElementById('loading').remove();
    document.getElementById('trip').hidden = false;
  }, 700);
</script></body>`;
const SORRY =
  '<!doctype html><h1>About this page</h1><p>Our systems have detected unusual traffic.</p>';
const CONSENT = '<!doctype html><h1>Before you continue to Google</h1>';
const SIGN_IN = '<!doctype html><h1>Sign in</h1><p>visitor@example.com</p>';
const LOADING = '<!doctype html><p>Loading results</p>';

const work = mkdtempSync(join(tmpdir(), 'fareflare-extension-'));
let google: Server;
let answers: 'booking' | 'refuse' | 'ask consent' | 'go elsewhere' | 'load forever' | 'take long' =
  'booking';
const opened: string[] = [];

test.beforeAll(async () => {
  test.skip(
    !process.env['CI'] && !existsSync(chromium.executablePath()),
    'Google Chrome cannot load an extension for a test: npx playwright install chromium',
  );
  const [key, cert] = [join(work, 'key.pem'), join(work, 'cert.pem')];
  execFileSync(
    'openssl',
    [
      'req',
      '-x509',
      '-newkey',
      'rsa:2048',
      '-nodes',
      '-days',
      '2',
      '-subj',
      '/CN=www.google.com',
    ].concat(['-keyout', key, '-out', cert]),
    { stdio: 'ignore' },
  );
  google = createServer({ key: readFileSync(key), cert: readFileSync(cert) }, (request, reply) => {
    const { pathname, href } = new URL(request.url ?? '/', 'https://www.google.com');
    reply.setHeader('Content-Type', 'text/html');
    if (pathname === '/sorry/index') return reply.end(SORRY);
    if (request.headers.host === 'consent.google.com') return reply.end(CONSENT);
    if (request.headers.host === 'accounts.google.com') return reply.end(SIGN_IN);
    if (!pathname.startsWith('/travel/flights')) return reply.writeHead(404).end();
    opened.push(href);
    const instead = {
      refuse: '/sorry/index?continue=flights&q=visitor',
      'ask consent': 'https://consent.google.com/m?continue=flights',
      'go elsewhere': 'https://accounts.google.com/signin?continue=flights',
    }[answers as string];
    if (instead) return reply.writeHead(302, { Location: instead }).end();
    if (answers === 'take long') return reply.end(BOOKING.replace('}, 700)', '}, 4000)'));
    return reply.end(answers === 'booking' ? BOOKING : LOADING);
  });
  await new Promise<void>((ready) => google.listen(0, '127.0.0.1', ready));
});

test.afterAll(() => {
  google?.close();
  rmSync(work, { recursive: true, force: true });
});

const port = (server: Pick<Server, 'address'>) => (server.address() as AddressInfo).port;

/** A Chrome with the extension loaded from a folder, as a person loads it. */
async function install(name: string, change: Extension = {}): Promise<BrowserContext> {
  const folder = join(work, name);
  cpSync(EXTENSION, folder, { recursive: true });
  const manifest = JSON.parse(readFileSync(join(folder, 'manifest.json'), 'utf8'));
  // Chrome asks the person about any address but the extension's own; nobody can answer here.
  manifest.host_permissions.push('http://127.0.0.1/*');
  writeFileSync(join(folder, 'manifest.json'), JSON.stringify({ ...manifest, ...change }));
  const context = await chromium.launchPersistentContext(join(work, name + '-profile'), {
    channel: 'chromium',
    args: [
      `--disable-extensions-except=${folder}`,
      `--load-extension=${folder}`,
      '--ignore-certificate-errors',
      `--host-resolver-rules=${['www', 'consent', 'accounts']
        .map((name) => `MAP ${name}.google.com:443 127.0.0.1:${port(google)}, `)
        .join('')}MAP * ~NOTFOUND, EXCLUDE 127.0.0.1`,
    ],
  });
  // The extension opens this page itself. Chrome puts it in the current tab when that is
  // blank, so a test that opened one any earlier could lose it.
  await expect.poll(() => !!connectPage(context), { timeout: 15_000 }).toBe(true);
  return context;
}

const connectPage = (context: BrowserContext) =>
  context.pages().find((page) => page.url().includes('connect'));

const background = async (context: BrowserContext) =>
  context.serviceWorkers()[0] ?? (await context.waitForEvent('serviceworker'));

async function connect(context: BrowserContext, key: string, address = PORTAL): Promise<Page> {
  const page = connectPage(context)!;
  await page.getByLabel('Fareflare address').fill(address + '/dashboard');
  await page.getByLabel('Key').fill(key);
  await page.getByRole('button', { name: 'Connect', exact: true }).click();
  return page;
}

async function popup(context: BrowserContext): Promise<Page> {
  const page = await context.newPage();
  const { host } = new URL((await background(context)).url());
  await page.setViewportSize({ width: 320, height: 420 });
  await page.goto(`chrome-extension://${host}/popup.html`);
  return page;
}

const flightTabs = (context: BrowserContext) =>
  context.pages().filter((page) => new URL(page.url()).hostname.endsWith('google.com'));

/** What the extension remembers of the check that is running, if one is. */
const running = async (context: BrowserContext): Promise<Extension | null> =>
  (await background(context)).evaluate(
    async () => (await chrome['storage'].local.get('running')).running ?? null,
  );

/** The tab of the check that is running, once the extension has noted which one it is. */
async function checkTab(context: BrowserContext): Promise<Page> {
  await expect.poll(async () => (await running(context))?.['tab']).toBeTruthy();
  await expect.poll(() => flightTabs(context).length).toBe(1);
  return flightTabs(context)[0];
}

/** Waits until no check is running and no tab of one is left. */
async function checkOver(context: BrowserContext): Promise<void> {
  await expect.poll(() => running(context)).toBeNull();
  await expect.poll(() => flightTabs(context).length).toBe(0);
}

/** As if Chrome's own alarm had gone off. */
const ring = async (context: BrowserContext, name: string) =>
  (await background(context)).evaluate(
    (alarm) => chrome['alarms'].create(alarm, { when: Date.now(), periodInMinutes: 1 }),
    name,
  );

/** Waits until the page has told what it shows, and the extension has nothing left to do. */
async function heard(context: BrowserContext): Promise<void> {
  await expect.poll(async () => (await running(context))?.['page']).toBeTruthy();
  await new Promise((resolve) => setTimeout(resolve, 1000));
}

/** Changes what the extension remembers about the check that is running. */
const alter = async (context: BrowserContext, changes: Extension) =>
  (await background(context)).evaluate(async (changes) => {
    const { running } = await chrome['storage'].local.get('running');
    await chrome['storage'].local.set({ running: { ...running, ...changes } });
  }, changes);

/** As if the check that is running had used up its time. */
const outOfTime = async (context: BrowserContext) => {
  await alter(context, { until: 0 });
  await ring(context, 'give up');
};

/** Stops the extension's background script. The next event starts it again. */
async function stopper(page: Page): Promise<() => Promise<unknown>> {
  const devtools = await page.context().newCDPSession(page);
  await devtools.send('ServiceWorker.enable');
  return () => devtools.send('ServiceWorker.stopAllWorkers');
}

/** As if Chrome had just started. */
const startUp = async (context: BrowserContext) =>
  (await background(context)).evaluate(() => chrome['runtime'].onStartup.dispatch());

const badge = async (context: BrowserContext) =>
  (await background(context)).evaluate(() => chrome['action'].getBadgeText({}));

test('a connected Chrome prices the flights Google refuses the worker', async ({ request }) => {
  const { chrome: key, traveller, monitor, flight } = keys();
  const context = await install('extension');
  const latest = async () => {
    const headers = { Authorization: `Bearer ${traveller}` };
    const reply = await request.get(`${PORTAL}/v1/monitors/${monitor}`, { headers });
    return (await reply.json()).latest;
  };

  await test.step('a wrong key is refused and nothing is opened', async () => {
    const page = await connect(context, 'x'.repeat(43));
    await expect(page.getByRole('status')).toContainText('did not accept this key');
    await expect(page.getByRole('button', { name: 'Disconnect' })).toBeHidden();
    const view = await popup(context);
    await expect(view.getByRole('status')).toHaveText('This Chrome is not connected yet.');
    await expect(view.getByRole('button', { name: 'Check now' })).toBeHidden();
    await view.close();
    expect(opened).toEqual([]);
  });

  await test.step('connecting checks the flight in a tab that closes by itself', async () => {
    const page = await connect(context, key);
    await expect(page.getByRole('status')).toContainText('This Chrome is connected');
    await expect(page.getByLabel('Key')).toHaveValue('');
    await expect.poll(latest).toMatchObject({
      amount_minor: 30900,
      currency: 'USD',
      fare_name: 'Economy',
      source: 'google-flights-connected-chrome',
    });
    await checkOver(context);
    expect(opened).toEqual([flight]);
  });

  const view = await popup(context);
  const status = view.getByRole('status');
  const last = view.getByRole('region', { name: 'Last check' });
  const check = view.getByRole('button', { name: 'Check now' });
  /** Presses Check now in a later second than the last check's: that is how the service counts. */
  const checkNow = async () => {
    await view.waitForTimeout(1000);
    await check.click();
  };
  await test.step('the popup tells the price and when the next check is', async () => {
    await expect(last).toContainText('DEN → DFW · Sun, Mar 14 · UA 414');
    await expect(last).toContainText('$309');
    await expect(last.getByRole('button')).toBeHidden();
    await ring(context, 'ask');
    await expect(status).toContainText('Next check at');
    await expect.poll(() => badge(context)).toBe('');
  });

  await test.step('a page the person opened is left alone', async () => {
    const own = await context.newPage();
    await own.goto(flight);
    await expect(own.getByText('Lowest total price')).toBeVisible();
    await own.waitForTimeout(1200);
    await expect(own.getByRole('button', { name: /Flight details/ })).toHaveAttribute(
      'aria-expanded',
      'false',
    );
    await expect(status).toContainText('Next check at');
    // The extension's script is in this page too, but the key is kept from it.
    const worlds: Extension[] = [];
    const devtools = await context.newCDPSession(own);
    devtools.on('Runtime.executionContextCreated', (event) => worlds.push(event.context));
    await devtools.send('Runtime.enable');
    const { result } = await devtools.send('Runtime.evaluate', {
      contextId: worlds.find(({ name }) => name === 'Fareflare')!['id'],
      expression: 'chrome.storage.local.get().then(JSON.stringify, (error) => error.message)',
      awaitPromise: true,
    });
    expect(result.value).toContain('not allowed');
    await own.close();
  });

  await test.step('a human check is left to the person, who then asks again', async () => {
    answers = 'refuse';
    await checkNow();
    await expect(last).toContainText(
      'failed because Google asked for a human check. Open the page',
    );
    await checkOver(context);
    await expect.poll(() => badge(context)).toBe('!');
    await ring(context, 'ask');
    await expect(status).toContainText('Next check at');

    answers = 'ask consent';
    await checkNow();
    await expect(last).toContainText('failed because Google asked for a consent choice.');
    await expect.poll(() => badge(context)).toBe('!');

    answers = 'booking';
    const page = context.waitForEvent('page');
    await last.getByRole('button', { name: 'Open the page' }).click();
    await expect((await page).getByText('Lowest total price')).toBeVisible();
    await (await page).close();
    await checkNow();
    await expect(last).toContainText('$309');
    await expect.poll(() => badge(context)).toBe('');
  });

  await test.step('a page without a price is given up, and a closed tab ends its check', async () => {
    answers = 'load forever';
    await checkNow();
    await expect(status).toHaveText('Checking DEN → DFW…');
    await expect(check).toBeDisabled();
    await checkTab(context);
    // An alarm that was meant for the check before leaves this one alone.
    await ring(context, 'give up');
    await heard(context);
    expect(flightTabs(context)).toHaveLength(1);
    await outOfTime(context);
    await expect(last).toContainText(
      'failed because the page took too long to load. Fareflare will try again.',
    );
    await checkOver(context);

    await checkNow();
    await (await checkTab(context)).close();
    await expect(last).toContainText('failed because its tab was closed');
    await expect.poll(() => badge(context)).toBe('');

    // Somewhere this extension has no access to, such as a sign-in page.
    answers = 'go elsewhere';
    await checkNow();
    await checkTab(context);
    const loaded = async () =>
      (await background(context)).evaluate(async () => {
        const { running } = await chrome['storage'].local.get('running');
        return (await chrome['tabs'].get(running.tab)).status;
      });
    await expect.poll(loaded).toBe('complete');
    await outOfTime(context);
    await expect(last).toContainText(
      'failed because Google opened something other than the flight. Fareflare will try again.',
    );
    await checkOver(context);
    answers = 'booking';
  });

  await test.step('Chrome starts again, before or after an alarm that was overdue', async () => {
    // The alarm came first and has opened this page.
    answers = 'take long';
    await checkNow();
    await checkTab(context);
    await startUp(context);
    await expect(last).toContainText('$309', { timeout: 15_000 });
    await checkOver(context);

    // The tab of this check went when Chrome was closed.
    answers = 'load forever';
    await checkNow();
    const tab = await checkTab(context);
    await heard(context);
    await alter(context, { tab: 1, until: 0 });
    await startUp(context);
    await expect(last).toContainText('failed because its tab was closed');
    await tab.close();
    await checkOver(context);
  });

  await test.step('a check goes on after Chrome has stopped the background script', async () => {
    answers = 'take long';
    await checkNow();
    await expect(status).toHaveText('Checking DEN → DFW…');
    await checkTab(context);
    // Chrome does so whenever the script has been quiet for half a minute.
    const stop = await stopper(view);
    await stop();
    await expect(last).toContainText('$309', { timeout: 15_000 });
    await checkOver(context);
    answers = 'booking';
  });

  await test.step('disconnecting forgets the key and stops the checks', async () => {
    const before = opened.length;
    const page = context.pages().find((candidate) => candidate.url().includes('connect'))!;
    await page.getByRole('button', { name: 'Disconnect' }).click();
    await expect(page.getByRole('status')).toContainText('This Chrome is disconnected');
    await expect(status).toHaveText('This Chrome is not connected yet.');
    const kept = await (await background(context)).evaluate(() => chrome['storage'].local.get());
    expect(JSON.stringify(kept)).not.toContain(key);
    await ring(context, 'ask');
    await view.waitForTimeout(500);
    expect(opened.length).toBe(before);
  });
  await context.close();
});

test('only the page of a flight is opened, and a refusal is told by its address alone', async () => {
  const flight = { route: 'DEN → DFW', date: '2027-03-14', numbers: ['UA 414'] };
  const { version } = JSON.parse(readFileSync(join(EXTENSION, 'manifest.json'), 'utf8'));
  const told: Extension[] = [];
  let url = '';
  let crash: (() => Promise<unknown>) | null = null;
  // A Fareflare that has been taken over, or an address that never was one.
  const service = createPlainServer(async (request, reply) => {
    let text = '';
    for await (const part of request) text += part;
    const asking = request.url === '/v1/chrome/checks';
    if (!asking) told.push(JSON.parse(text)['page']);
    if (!asking && crash) {
      const stop = crash;
      crash = null;
      await stop();
      reply.destroy();
      return;
    }
    reply.setHeader('Content-Type', 'application/json');
    reply.end(
      JSON.stringify(
        asking
          ? { check: { id: 'a.b', url, flight }, wait_seconds: 300, next_check_at: null, version }
          : { state: 'failed', flight, reason: 'Google asked for a human check', refused: true },
      ),
    );
  });
  await new Promise<void>((ready) => service.listen(0, '127.0.0.1', ready));
  const context = await install('misled');
  const before = opened.length;
  url = 'https://www.google.com/travel/flights/saves';
  await connect(context, 'x'.repeat(43), `http://127.0.0.1:${port(service)}`);
  const view = await popup(context);
  const pages = context.pages().length;
  for (url of [
    'https://www.google.com/travel/flights/saves',
    'https://www.google.com/travel/flights/booking/../../../accounts/Logout?continue=x',
    'https://www.google.com.example.com/travel/flights/booking?tfs=x',
    'http://www.google.com/travel/flights/booking?tfs=x',
    'javascript:alert(1)',
  ]) {
    await view.getByRole('button', { name: 'Check now' }).click();
    await expect(view.getByRole('status')).toContainText('Fareflare did not answer.');
    await view.waitForTimeout(200);
    await expect(view.getByRole('region', { name: 'Last check' })).toBeHidden();
    expect(context.pages().length).toBe(pages);
  }
  expect([opened.length - before, told]).toEqual([0, []]);

  answers = 'refuse';
  url = keys().flight;
  await view.getByRole('button', { name: 'Check now' }).click();
  await expect(view.getByText('Google asked for a human check')).toBeVisible();
  expect(told).toHaveLength(1);
  expect(told[0]).toEqual({ url: 'https://www.google.com/sorry/index' });
  await checkOver(context);

  // The background script crashes while the page waits for its answer, so the page asks again.
  crash = await stopper(view);
  await view.getByRole('button', { name: 'Check now' }).click();
  await expect.poll(() => told.length).toBe(3);
  expect(told[2]).toEqual(told[1]);
  await checkOver(context);
  answers = 'booking';
  await context.close();
  service.close();
});

test('an extension older than the service reads its folder again, then says so', async () => {
  const context = await install('older', { version: '0.9.0' });
  // Loading a folder by hand needs developer mode, and so does reading it again.
  const settings = await context.newPage();
  await settings.goto('chrome://extensions');
  await settings.evaluate(() =>
    chrome['developerPrivate'].updateProfileConfiguration({ inDeveloperMode: true }),
  );
  await settings.close();
  const page = await connect(context, keys().chrome);
  await expect(page.getByRole('status')).toContainText('This Chrome is connected');
  await checkOver(context);

  /** Waits until the extension's folder has been read again. */
  const reloaded = async (start: () => Promise<unknown>) => {
    const again = context.waitForEvent('serviceworker', { timeout: 10_000 });
    await start();
    await again;
  };
  await reloaded(() => ring(context, 'ask'));
  // The folder still holds the older version, so once an hour is enough.
  await ring(context, 'ask');
  let view = await popup(context);
  await expect(view.getByRole('status')).toContainText('A new version of this extension is out.');
  await expect.poll(() => badge(context)).toBe('!');

  // Reloading it by hand during a check leaves the tab, which is then closed all the same.
  answers = 'load forever';
  await view.waitForTimeout(1000);
  await view.getByRole('button', { name: 'Check now' }).click();
  await checkTab(context);
  await heard(context);
  await reloaded(async () =>
    (await background(context)).evaluate(() => chrome['runtime'].reload()).catch(() => {}),
  );
  expect(flightTabs(context)).toHaveLength(1);
  await outOfTime(context);
  await checkOver(context);
  answers = 'booking';

  // Its folder is brought up to date, and an hour passes.
  const manifest = join(work, 'older', 'manifest.json');
  const { version } = JSON.parse(readFileSync(join(EXTENSION, 'manifest.json'), 'utf8'));
  writeFileSync(
    manifest,
    JSON.stringify({ ...JSON.parse(readFileSync(manifest, 'utf8')), version }),
  );
  await (
    await background(context)
  ).evaluate(async () => {
    const { status } = await chrome['storage'].local.get('status');
    await chrome['storage'].local.set({ status: { ...status, reloadAt: 0 } });
  });
  await reloaded(() => ring(context, 'ask'));
  await ring(context, 'ask');
  view = await popup(context);
  await expect(view.getByRole('status')).toContainText('Next check at');
  await expect.poll(() => badge(context)).toBe('');
  await context.close();
});
