import {
  ChangeDetectionStrategy,
  Component,
  OnDestroy,
  OnInit,
  computed,
  inject,
} from '@angular/core';
import { StatusService, checkDays, noChecks, type CheckDay } from '../core/status.service';
import type { StatusComponentReport, StatusLevel, StatusSource } from '../core/types';

const labels: Record<StatusLevel | 'none', string> = {
  operational: 'Working',
  degraded: 'Having trouble',
  major: 'Not working',
  unknown: 'No record yet',
  none: 'No checks',
};
const names: Record<string, string> = {
  website: 'Website and API',
  price_checks: 'Price checks',
  alerts: 'Alerts',
};
type Service = { id: string; name: string; status: StatusLevel | 'none'; detail: string };
type Counts = { checks?: number; succeeded?: number; status: StatusLevel | 'none' };

/** Whether the systems behind Fareflare are working, for anyone, signed in or not. */
@Component({
  selector: 'ff-status',
  templateUrl: './status.component.html',
  styleUrl: './status.component.scss',
  changeDetection: ChangeDetectionStrategy.OnPush,
})
export class StatusComponent implements OnInit, OnDestroy {
  private readonly status = inject(StatusService);
  readonly report = this.status.report;
  readonly failed = this.status.failed;
  readonly loading = this.status.loading;
  readonly checks = this.status.checks;
  /** Each part of the service, with a line of its own for each place prices come from. */
  readonly services = computed(() =>
    (this.report()?.components ?? []).flatMap((item): Service[] =>
      item.sources?.length && item.reason !== 'stalled' && item.status !== 'unknown'
        ? item.sources.map((source) => this.source(source))
        : [
            {
              id: item.id,
              name: names[item.id] ?? item.id,
              status: item.status,
              detail: this.detail(item),
            },
          ],
    ),
  );
  readonly days = computed(() => {
    const report = this.report();
    return report ? checkDays(report) : [];
  });
  /** One sentence that answers the question the visitor came with. */
  readonly headline = computed(() => {
    const report = this.report();
    const checks = this.checks();
    if (!report) return '';
    if (report.status === 'operational') return 'Everything is working';
    if (report.status === 'unknown') return 'No price checks have been recorded yet';
    if (checks?.reason === 'stalled') return 'Price checks are not running';
    const source = this.status.failingSource();
    if (source)
      return `Price checks on ${source} are ${report.status === 'major' ? 'failing' : 'having trouble'}`;
    return `Price checks are ${report.status === 'major' ? 'failing' : 'having trouble'}`;
  });
  private readonly clock = new Intl.DateTimeFormat(undefined, {
    hour: 'numeric',
    minute: '2-digit',
  });
  private readonly hourOnly = new Intl.DateTimeFormat(undefined, { hour: 'numeric' });
  private readonly moment = new Intl.DateTimeFormat(undefined, {
    month: 'short',
    day: 'numeric',
    hour: 'numeric',
    minute: '2-digit',
  });
  private timer: ReturnType<typeof setInterval> | undefined;

  ngOnInit(): void {
    void this.load();
    this.timer = setInterval(() => {
      if (document.visibilityState === 'visible') void this.load();
    }, 60000);
  }
  ngOnDestroy(): void {
    clearInterval(this.timer);
  }
  load(): Promise<void> {
    return this.status.load();
  }
  label(status: StatusLevel | 'none'): string {
    return labels[status];
  }
  time(seconds: number): string {
    return this.clock.format(seconds * 1000);
  }
  hour(start: number): string {
    return this.hourOnly.format(start * 1000);
  }
  private source(source: StatusSource): Service {
    const flights = source.flights.charAt(0).toUpperCase() + source.flights.slice(1);
    return {
      id: source.id,
      name: `Prices from ${source.name}`,
      status: source.status,
      detail: `${flights}. ${this.outcome(source)}`,
    };
  }
  private outcome(item: Counts): string {
    if (!item.checks) return 'No checks were due in the last 24 hours.';
    const share = `${item.succeeded ?? 0} of ${item.checks} checks recorded a price in the last 24 hours.`;
    // The state is that of the latest checks; the numbers are the whole day's.
    if (item.status === 'major') return `Almost every recent check failed. ${share}`;
    if (item.status === 'degraded')
      return `Many recent checks failed or had to wait, so prices may arrive late. ${share}`;
    return share;
  }
  private detail(item: StatusComponentReport): string {
    if (item.id === 'website') return 'The website and API are answering.';
    if (item.status === 'unknown') return 'Nothing has been recorded yet.';
    if (item.id === 'alerts') {
      if (item.reason === 'stalled')
        return 'Alerts are sent when a price check records a change, so they are paused too.';
      const sent = item.sent ?? 0;
      return sent
        ? `${sent} ${sent === 1 ? 'alert' : 'alerts'} sent in the last 24 hours.`
        : 'No alerts were due in the last 24 hours.';
    }
    const last = item.last_run_at ? this.moment.format(item.last_run_at * 1000) : '';
    if (item.reason === 'stalled')
      return `No price check has run since ${last}. Prices and alerts are paused until checks resume.`;
    return this.outcome(item);
  }
  /** The same fact a sighted visitor reads from the bar, in words. */
  hourSummary(item: CheckDay['hours'][number]): string {
    const from = this.hour(item.start);
    if (!item.runs) return `${from}: no checks ran`;
    const total = item.collected + item.failed;
    if (total) return `${from}: ${item.collected} of ${total} checks recorded a price`;
    return `${from}: ${noChecks(item)}`;
  }
  /** An hour of one place's checks, in a cell of the table. */
  hourShare(day: CheckDay, index: number): string {
    const item = day.hours[index];
    if (!item.runs) return '–';
    const total = item.collected + item.failed;
    return total ? `${item.collected} of ${total}` : 'None';
  }
}
