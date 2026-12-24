import { Injectable, computed, signal } from '@angular/core';
import type { CheckCounts, StatusReport } from './types';

/** A day of price checks in one place, hour by hour. */
export type CheckDay = {
  id: string;
  name: string;
  checks: number;
  succeeded: number;
  hours: (CheckCounts & { start: number; runs: number })[];
};

const sum = (hours: CheckCounts[], name: 'collected' | 'failed') =>
  hours.reduce((total, hour) => total + hour[name], 0);

/**
 * The day's checks at each source that had any. When none had, and from a server that does
 * not tell them apart, all price checks together.
 */
export function checkDays(report: StatusReport): CheckDay[] {
  const checks = report.components.find((item) => item.id === 'price_checks');
  const days = (checks?.sources ?? [])
    .filter((source) => source.checks)
    .map(({ id, name, checks, succeeded }) => ({
      id,
      name,
      checks,
      succeeded,
      hours: report.hours.map((hour) => ({
        start: hour.start,
        runs: hour.runs,
        ...(hour.sources?.[id] ?? { collected: 0, failed: 0, status: 'none' as const }),
      })),
    }));
  if (days.length) return days;
  const succeeded = sum(report.hours, 'collected');
  return [
    {
      id: 'all',
      name: 'Price checks',
      checks: succeeded + sum(report.hours, 'failed'),
      succeeded,
      hours: report.hours,
    },
  ];
}

/** Why an hour with worker runs has no checks: it is trouble only when they were held back. */
export const noChecks = (hour: CheckCounts) =>
  hour.status === 'degraded' ? 'checks had to wait' : 'no checks were due';

/** The public system status, shared by the status page and the workspace header. */
@Injectable({ providedIn: 'root' })
export class StatusService {
  readonly report = signal<StatusReport | null>(null);
  readonly failed = signal(false);
  readonly loading = signal(false);
  readonly checks = computed(() =>
    this.report()?.components.find((item) => item.id === 'price_checks'),
  );
  /** The one source whose checks fail or have to wait, when it is only one. */
  readonly failingSource = computed(() => {
    const checks = this.checks();
    if (checks?.reason !== 'failing') return null;
    const failing = (checks.sources ?? []).filter((source) =>
      ['degraded', 'major'].includes(source.status),
    );
    return failing.length === 1 ? failing[0].name : null;
  });
  /** A short answer for places with room for a few words. */
  readonly summary = computed(() => {
    const checks = `${this.failingSource() ?? 'Price'} checks`;
    switch (this.report()?.status) {
      case 'operational':
        return 'All systems working';
      case 'degraded':
        return `${checks} are having trouble`;
      case 'major':
        return `${checks} are ${this.checks()?.reason === 'stalled' ? 'not running' : 'failing'}`;
      default:
        return 'System status';
    }
  });

  async load(): Promise<void> {
    this.loading.set(true);
    try {
      const response = await fetch('/v1/status', { headers: { Accept: 'application/json' } });
      if (!response.ok) throw new Error('status');
      const report = (await response.json()) as StatusReport;
      if (!Array.isArray(report.components) || !Array.isArray(report.hours))
        throw new Error('status');
      this.report.set(report);
      this.failed.set(false);
    } catch {
      // A report already loaded stays; it says when it was last updated.
      this.failed.set(true);
    } finally {
      this.loading.set(false);
    }
  }
}
