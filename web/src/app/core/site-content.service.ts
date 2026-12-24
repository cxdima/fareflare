import { Injectable, computed, inject, signal } from '@angular/core';
import { ApiService } from './api.service';
import type { PriceSource } from './types';

export interface ContentSection {
  heading: string;
  paragraphs: string[];
  bullets: string[];
  links: { label: string; href: string }[];
  code?: string;
}
export interface PublicPage {
  path: string;
  title: string;
  description: string;
  eyebrow: string;
  headline: string;
  intro: string;
  sections: ContentSection[];
  kind: 'page' | 'guide';
  published?: string;
  modified?: string;
  read_minutes?: number;
}
export interface SiteContent {
  github_url: string;
  product_name: string;
  sources?: PriceSource[];
  pages: PublicPage[];
}

@Injectable({ providedIn: 'root' })
export class SiteContentService {
  private readonly api = inject(ApiService);
  readonly content = signal<SiteContent | null>(null);
  private readonly paces = computed(() =>
    (this.content()?.sources ?? []).map((source) => ({
      name: source.name,
      minutes: source.min_interval_seconds / 60,
    })),
  );
  private readonly shortest = computed(() =>
    Math.min(...this.paces().map((source) => source.minutes)),
  );
  /** How often checks start, with this installation's number once it is known. */
  readonly schedule = computed(() =>
    this.paces().length
      ? `Checks start at ${this.shortest()}-minute intervals`
      : 'Checks start every few minutes',
  );
  /** The places where a flight is checked less often than that. */
  readonly slower = computed(() =>
    this.paces().filter((source) => source.minutes > this.shortest()),
  );
  private pending: Promise<SiteContent> | null = null;
  async load(): Promise<SiteContent> {
    this.pending ??= this.api.request<SiteContent>('/site-content.json').catch((error) => {
      this.pending = null;
      throw error;
    });
    const content = await this.pending;
    this.content.set(content);
    return content;
  }
}
