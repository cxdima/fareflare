import { ChangeDetectionStrategy, Component, OnInit, inject, signal } from '@angular/core';
import { FormField, form, maxLength, required, submit } from '@angular/forms/signals';
import { ApiService } from '../../core/api.service';
import { RegionalFormat } from '../../core/regional-format';
import type { ConnectedChrome } from '../../core/types';
import { ActionState } from '../shared/action-state';
import { DialogComponent } from '../shared/dialog.component';
import { SecretComponent } from '../shared/secret.component';

/** Chromes that open the watched flights while Google refuses the service's own browser. */
@Component({
  selector: 'ff-admin-chromes',
  standalone: true,
  imports: [FormField, DialogComponent, SecretComponent],
  templateUrl: './admin-chromes.component.html',
  styleUrl: './admin-chromes.component.scss',
  changeDetection: ChangeDetectionStrategy.OnPush,
})
export class AdminChromesComponent implements OnInit {
  private readonly api = inject(ApiService);
  readonly format = inject(RegionalFormat);
  readonly action = new ActionState();
  readonly chromes = signal<ConnectedChrome[] | null>(null);
  readonly key = signal('');
  readonly leaving = signal<ConnectedChrome | null>(null);
  readonly model = signal({ name: '' });
  readonly nameForm = form(this.model, (path) => {
    required(path.name);
    maxLength(path.name, 80);
  });

  ngOnInit(): void {
    void this.action.run(() => this.load());
  }

  private async load(): Promise<void> {
    const list = await this.api.request<{ items: ConnectedChrome[] }>('/v1/admin/chromes');
    this.chromes.set(list.items);
  }

  async connect(event: Event): Promise<void> {
    event.preventDefault();
    if (this.key()) return;
    await submit(this.nameForm, async () => {
      await this.action.run(async () => {
        const made = await this.api.request<{ key: string }>('/v1/admin/chromes', {
          method: 'POST',
          body: this.model(),
        });
        this.key.set(made.key);
        this.model.set({ name: '' });
        await this.load();
      });
    });
  }

  /** By now the key is in the extension, so the list can say how its first check went. */
  async pasted(): Promise<void> {
    this.key.set('');
    await this.action.run(() => this.load());
  }

  async disconnect(chrome: ConnectedChrome): Promise<void> {
    await this.action.run(async () => {
      await this.api.request(`/v1/admin/chromes/${chrome.id}`, { method: 'DELETE' });
      this.leaving.set(null);
      await this.load();
    });
  }
}
