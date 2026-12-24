import type { Observation } from '../core/types';
import { fareLabel, flightNumbers } from './shared/presentation';

export type HistoryRange = 'all' | '7' | '30';
export type HistoryPoint = { x: number; y: number; observation: Observation };

/**
 * The observations that compare with the latest, oldest first: those for its kind of fare.
 * One that may be Basic costs less than one that is not, and that is no price drop.
 */
export function comparable(observations: readonly Observation[]): Observation[] {
  const items = [...observations].sort((a, b) => a.observed_at - b.observed_at);
  const note = items.at(-1)?.fare_note ?? null;
  return items.filter((item) => (item.fare_note ?? null) === note);
}

/** Derives comparisons and chart geometry from recorded totals, without interpolation. */
export function priceHistory(
  observations: readonly Observation[],
  range: HistoryRange,
  now: number,
  interval: number,
) {
  const cutoff = range === 'all' ? -Infinity : now - Number(range) * 86400;
  const items = observations
    .filter((item) => item.observed_at >= cutoff)
    .sort((a, b) => a.observed_at - b.observed_at);
  if (!items.length) return null;
  const compared = comparable(items);
  const first = compared[0];
  const latest = compared[compared.length - 1];
  const low = Math.min(...compared.map((item) => item.amount_minor));
  const high = Math.max(...compared.map((item) => item.amount_minor));
  const duration = latest.observed_at - first.observed_at;
  const points = compared.map((observation) => ({
    x: duration ? 8 + ((observation.observed_at - first.observed_at) / duration) * 624 : 320,
    y: high === low ? 90 : 164 - ((observation.amount_minor - low) / (high - low)) * 148,
    observation,
  }));
  const segments: HistoryPoint[][] = [];
  for (const point of points) {
    const segment = segments.at(-1);
    const previous = segment?.at(-1);
    if (
      !previous ||
      point.observation.observed_at - previous.observation.observed_at > interval * 2
    ) {
      segments.push([point]);
    } else {
      segment!.push(point);
    }
  }
  const change = latest.amount_minor - first.amount_minor;
  return {
    items,
    compared,
    first,
    latest,
    low,
    high,
    change,
    percent: (Math.abs(change) / first.amount_minor) * 100,
    paths: segments.map((segment) => segment.map((point) => `${point.x},${point.y}`).join(' ')),
    endpoints: segments.flatMap((segment) =>
      segment.length === 1 ? segment : [segment[0], segment[segment.length - 1]],
    ),
    hasGaps: segments.length > 1,
  };
}

function csvCell(value: string | number): string {
  let text = String(value);
  // Quoting CSV syntax alone does not prevent spreadsheet formula execution.
  if (/^[\s\u0000-\u001f]*[=+@-]/u.test(text.normalize('NFKC')) || /^[\t\r\n]/.test(text)) {
    text = "'" + text;
  }
  return '"' + text.replaceAll('"', '""') + '"';
}

const utc = (seconds: number) => new Date(seconds * 1000).toISOString();

/** Locale-independent export of exactly the observations visible in the table. */
export function historyCsv(items: readonly Observation[]): string {
  const rows: (string | number)[][] = [
    [
      'observed_at_utc',
      'amount_minor',
      'currency',
      'price_basis',
      'fare',
      'matching_flights',
      'source',
      'priced_at_utc',
    ],
    ...items.map((item) => [
      utc(item.observed_at),
      item.amount_minor,
      item.currency,
      item.price_basis,
      fareLabel(item),
      item.observed_offer ? flightNumbers(item.observed_offer.segments) : '',
      item.source,
      // Empty when the source does not say when it read the price.
      item.priced_at ? utc(item.priced_at) : '',
    ]),
  ];
  return '\uFEFF' + rows.map((row) => row.map(csvCell).join(',')).join('\r\n') + '\r\n';
}
