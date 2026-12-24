import { expect, test, type Page } from '@playwright/test';
import AxeBuilder from '@axe-core/playwright';

test.use({ timezoneId: 'America/Chicago' });

const HOUR = 3600;
const now = Math.floor(Date.now() / 1000);
const thisHour = now - (now % HOUR);

type Level = 'operational' | 'degraded' | 'major' | 'none';
type Checks = { collected: number; failed: number; status: Level };
const none: Checks = { collected: 0, failed: 0, status: 'none' };
/** An hour in which a place let no check through. */
const waited: Checks = { collected: 0, failed: 0, status: 'degraded' };

function hours(pattern: (index: number) => Level) {
  return Array.from({ length: 24 }, (_, index) => {
    const status = pattern(index);
    const failed = { operational: 1, degraded: 6, major: 11, none: 0 }[status];
    return {
      start: thisHour - (23 - index) * HOUR,
      runs: status === 'none' ? 0 : 60,
      collected: status === 'none' ? 0 : 12 - failed,
      failed,
      alerts_sent: status === 'operational' && index % 6 === 0 ? 1 : 0,
      status,
    };
  });
}

/** The report of a server that tells its price sources apart. */
function perSource(status: Level, google: (index: number) => Checks) {
  // Nothing checked at one place is no trouble with price checks as a whole.
  const overall = status === 'none' ? 'operational' : status;
  const reason = overall === 'operational' ? null : 'failing';
  const worst = report(overall, { status: overall, reason }, {});
  const checks = worst.components.find((item) => item.id === 'price_checks')!;
  const list = worst.hours.map((hour, index) => ({
    ...hour,
    sources: {
      skiplagged: { collected: hour.collected, failed: hour.failed, status: hour.status },
      google: hour.runs ? google(index) : none,
    },
  }));
  const day = (id: 'skiplagged' | 'google') => {
    const collected = list.reduce((sum, hour) => sum + hour.sources[id].collected, 0);
    const failed = list.reduce((sum, hour) => sum + hour.sources[id].failed, 0);
    return { checks: collected + failed, succeeded: collected };
  };
  const sources = [
    {
      id: 'skiplagged',
      name: 'Skiplagged',
      flights: 'sample one-way flights',
      status: 'operational',
      ...day('skiplagged'),
    },
    {
      id: 'google',
      name: 'Google Flights',
      flights: 'sample round trips',
      status,
      ...day('google'),
    },
  ];
  Object.assign(checks, { sources });
  return { ...worst, hours: list };
}

function report(
  status: string,
  checks: Record<string, unknown>,
  alerts: Record<string, unknown>,
  pattern: (index: number) => Level = () => 'operational',
) {
  const list = hours(pattern);
  const total = list.reduce((sum, hour) => sum + hour.collected + hour.failed, 0);
  return {
    status,
    updated_at: now,
    window_hours: 24,
    components: [
      { id: 'website', status: 'operational', reason: null },
      {
        id: 'price_checks',
        status: 'operational',
        reason: null,
        last_run_at: now - 40,
        checks: total,
        succeeded: list.reduce((sum, hour) => sum + hour.collected, 0),
        ...checks,
      },
      {
        id: 'alerts',
        status: 'operational',
        reason: null,
        sent: list.reduce((sum, hour) => sum + hour.alerts_sent, 0),
        ...alerts,
      },
    ],
    hours: list,
  };
}

async function serve(page: Page, body: () => unknown, status = () => 200) {
  const reads = { count: 0 };
  await page.route('**/v1/status', (route) => {
    reads.count += 1;
    return route.fulfill({
      status: status(),
      contentType: 'application/json',
      body: JSON.stringify(body()),
    });
  });
  return reads;
}

/** What the checker finds once the page has settled: a section that is still opening has
 * less background than content. */
const scan = async (page: Page) => {
  await page.waitForFunction(() =>
    document.getAnimations().every((animation) => animation.playState !== 'running'),
  );
  return (
    await new AxeBuilder({ page }).withTags(['wcag2a', 'wcag2aa', 'wcag21aa', 'wcag22aa']).analyze()
  ).violations;
};

test('the status page says everything is working, and how that was measured', async ({ page }) => {
  await serve(page, () => report('operational', {}, {}));
  await page.goto('/status');
  await expect(page).toHaveTitle('System status — Fareflare');
  await expect(page.getByRole('heading', { level: 1, name: 'System status' })).toBeVisible();
  await expect(page.getByRole('heading', { name: 'Everything is working' })).toBeVisible();
  await expect(page.getByText(/Updated at \d{1,2}:\d{2}/)).toBeVisible();

  const services = page.getByRole('list').filter({ hasText: 'Website and API' });
  const rows = services.getByRole('listitem');
  await expect(rows).toHaveCount(3);
  await expect(rows.nth(0)).toContainText('Working');
  await expect(rows.nth(1)).toContainText('Price checks');
  await expect(rows.nth(1)).toContainText(
    '264 of 288 checks recorded a price in the last 24 hours',
  );
  await expect(rows.nth(2)).toContainText('4 alerts sent in the last 24 hours.');

  // Twenty-four hours, each one readable without seeing its colour.
  const bars = page.locator('.status-hours li');
  await expect(bars).toHaveCount(24);
  await expect(bars.last().locator('.visually-hidden')).toHaveText(
    /: 11 of 12 checks recorded a price$/,
  );
  await page.getByText('Hour by hour', { exact: true }).click();
  await expect(page.getByRole('row')).toHaveCount(25);
  await expect(page.getByRole('columnheader', { name: 'Price checks' })).toBeVisible();
  await expect(page.getByRole('row').last()).toContainText('11 of 12');
  await expect(page.locator('[style]')).toHaveCount(0);
  expect(await scan(page)).toEqual([]);

  // Both footers lead here.
  await expect(
    page.getByRole('contentinfo').getByRole('link', { name: 'System status' }),
  ).toHaveAttribute('href', '/status');
});

test('trouble is named plainly: failing checks, then checks that stopped', async ({ page }) => {
  let current = report('degraded', { status: 'degraded', reason: 'failing' }, {}, (index) =>
    index > 20 ? 'degraded' : 'operational',
  );
  await serve(page, () => current);
  await page.goto('/status');
  await expect(
    page.getByRole('heading', { name: 'Price checks are having trouble' }),
  ).toBeVisible();
  const checks = page.getByRole('listitem').filter({ hasText: 'Price checks' }).first();
  await expect(checks).toContainText('Having trouble');
  await expect(checks).toContainText('prices may arrive late');
  await expect(page.locator('.status-hours li[data-status="degraded"]')).toHaveCount(3);
  expect(await scan(page)).toEqual([]);

  current = report(
    'major',
    { status: 'major', reason: 'stalled', last_run_at: now - 2 * HOUR },
    { status: 'major', reason: 'stalled' },
    (index) => (index > 21 ? 'none' : 'operational'),
  );
  await page.getByRole('button', { name: 'Check again' }).click();
  await expect(page.getByRole('heading', { name: 'Price checks are not running' })).toBeVisible();
  await expect(checks).toContainText('Not working');
  await expect(checks).toContainText('Prices and alerts are paused until checks resume.');
  await expect(
    page.getByRole('listitem').filter({ hasText: 'so they are paused too' }),
  ).toBeVisible();
  await expect(page.locator('.status-hours li').last().locator('.visually-hidden')).toHaveText(
    /: no checks ran$/,
  );
  expect(await scan(page)).toEqual([]);

  current = report('major', { status: 'major', reason: 'failing' }, {}, () => 'major');
  await page.getByRole('button', { name: 'Check again' }).click();
  await expect(page.getByRole('heading', { name: 'Price checks are failing' })).toBeVisible();
});

test('each place prices come from is reported by its own checks', async ({ page }) => {
  let current = perSource('major', (index) => {
    if (index < 19) return none;
    return index === 19 ? waited : { collected: 0, failed: 4, status: 'major' };
  });
  await serve(page, () => current);
  await page.goto('/status');
  await expect(
    page.getByRole('heading', { name: 'Price checks on Google Flights are failing' }),
  ).toBeVisible();
  const services = page.getByRole('region', { name: 'Services' }).getByRole('listitem');
  await expect(services).toHaveCount(4);
  await expect(services.nth(1)).toContainText('Prices from Skiplagged');
  await expect(services.nth(1)).toContainText('Sample one-way flights. 264 of 288 checks');
  await expect(services.nth(1)).toContainText('Working');
  await expect(services.nth(2)).toContainText('Prices from Google Flights');
  await expect(services.nth(2)).toContainText('Almost every recent check failed. 0 of 16 checks');
  await expect(services.nth(2)).toContainText('Not working');

  // A day of its own for each, so one that answers never hides one that does not.
  const google = page.getByRole('list', { name: 'Google Flights' }).getByRole('listitem');
  await expect(google).toHaveCount(24);
  await expect(google.first()).toHaveText(/: no checks were due$/);
  await expect(google.nth(19)).toHaveText(/: checks had to wait$/);
  await expect(google.last()).toHaveText(/: 0 of 4 checks recorded a price$/);
  await expect(page.locator('.status-hours li[data-status="major"]')).toHaveCount(4);
  // Hours in which nothing was checked there are hollow, not green.
  await expect(page.locator('.status-hours li[data-status="none"]')).toHaveCount(19);
  await page.getByText('Hour by hour', { exact: true }).click();
  await expect(page.getByRole('columnheader', { name: 'Skiplagged' })).toBeVisible();
  const last = page.getByRole('row').last().getByRole('cell');
  await expect(last.nth(0)).toHaveText('11 of 12');
  await expect(last.nth(1)).toHaveText('0 of 4');
  await expect(page.getByRole('row').nth(1).getByRole('cell').nth(1)).toHaveText('None');
  await expect(page.locator('[style]')).toHaveCount(0);
  expect(await scan(page)).toEqual([]);
  await page.setViewportSize({ width: 390, height: 800 });
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(
    true,
  );

  // A place with nothing to check has no day to show.
  current = perSource('none', () => none);
  await page.getByRole('button', { name: 'Check again' }).click();
  await expect(services.nth(2)).toContainText('No checks were due in the last 24 hours.');
  await expect(services.nth(2)).toContainText('No recent checks');
  await expect(page.getByRole('list', { name: 'Google Flights' })).toHaveCount(0);
  await expect(page.locator('.status-hours li')).toHaveCount(24);

  current = perSource('degraded', () => ({ collected: 2, failed: 2, status: 'degraded' }));
  await page.getByRole('button', { name: 'Check again' }).click();
  await expect(
    page.getByRole('heading', { name: 'Price checks on Google Flights are having trouble' }),
  ).toBeVisible();
});

test('trouble at both places is not said to be one share of all checks', async ({ page }) => {
  // Three bad hours after twenty-one good ones at Google; Skiplagged fails now and then.
  const current = perSource('major', (index) =>
    index < 21
      ? { collected: 6, failed: 0, status: 'operational' }
      : { collected: 0, failed: 6, status: 'major' },
  );
  const checks = current.components.find((item) => item.id === 'price_checks') as unknown as {
    sources: { status: Level }[];
  };
  checks.sources[0].status = 'degraded';
  await serve(page, () => current);
  await page.goto('/status');
  await expect(page.getByRole('heading', { name: 'Price checks are failing' })).toBeVisible();
  const services = page.getByRole('region', { name: 'Services' }).getByRole('listitem');
  await expect(services.nth(1)).toContainText(
    'Many recent checks failed or had to wait, so prices may arrive late. 264 of 288 checks',
  );
  // The state is that of the latest checks and the count is the day's: they do not clash.
  await expect(services.nth(2)).toContainText(
    'Almost every recent check failed. 126 of 144 checks recorded a price in the last 24 hours.',
  );
});

test('the narrowest screens can reach every column of the hours', async ({ page }) => {
  await page.setViewportSize({ width: 320, height: 640 });
  await serve(page, () => perSource('operational', () => ({ ...none, collected: 6 })));
  await page.goto('/status');
  await page.getByText('Hour by hour', { exact: true }).click();
  const table = page.getByRole('region', { name: 'Price checks hour by hour' });
  await expect(table.getByRole('columnheader', { name: 'State' })).toBeAttached();
  expect(await table.evaluate((node) => node.scrollWidth > node.clientWidth)).toBe(true);
  await page.getByText('Hour by hour', { exact: true }).focus();
  await page.keyboard.press('Tab');
  await expect(table).toBeFocused();
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
  expect(await scan(page)).toEqual([]);
});

test('a new installation and a failed load each say what is known', async ({ page }) => {
  let code = 503;
  await serve(
    page,
    () =>
      report(
        'unknown',
        { status: 'unknown', last_run_at: null },
        { status: 'unknown' },
        () => 'none',
      ),
    () => code,
  );
  await page.goto('/status');
  const alert = page.getByRole('alert');
  await expect(
    alert.getByRole('heading', { name: 'The status could not be loaded' }),
  ).toBeVisible();
  expect(await scan(page)).toEqual([]);

  code = 200;
  await alert.getByRole('button', { name: 'Try again' }).click();
  await expect(
    page.getByRole('heading', { name: 'No price checks have been recorded yet' }),
  ).toBeVisible();
  await expect(
    page.getByRole('listitem').filter({ hasText: 'Price checks' }).first(),
  ).toContainText('No record yet');

  // A refresh that fails keeps the last report and says so.
  code = 503;
  await page.getByRole('button', { name: 'Check again' }).click();
  await expect(page.getByText('The latest refresh did not get through.')).toBeVisible();
  await expect(
    page.getByRole('heading', { name: 'No price checks have been recorded yet' }),
  ).toBeVisible();
});

test('the page refreshes by itself while it is open, and fits a phone', async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 800 });
  await page.clock.install();
  const reads = await serve(page, () => report('operational', {}, {}));
  await page.goto('/status');
  await expect(page.getByRole('heading', { name: 'Everything is working' })).toBeVisible();
  const before = reads.count;
  await page.clock.runFor(61000);
  await expect.poll(() => reads.count).toBe(before + 1);
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(
    true,
  );
  expect(await scan(page)).toEqual([]);
});
