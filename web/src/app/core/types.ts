/** A place prices come from: which flights it has, and how often it is asked at most. */
export type PriceSource = { name: string; flights: string; min_interval_seconds: number };
export type ProductConfig = {
  product_name: string;
  billing_enabled: boolean;
  registration_mode: 'open' | 'closed';
  /** Password resets and address confirmation need a mail provider on the server. */
  email_enabled?: boolean;
  limits: { monitors: number; min_interval_seconds: number };
  mcp_url?: string;
  capabilities?: { route_searches?: boolean };
  /** What a link may be, as one sentence per kind: written by the server's limits table. */
  supported?: { flights: string; route_searches: string };
  sources?: PriceSource[];
  /** From this age on, a price is shown with the time it was read. */
  old_price_seconds?: number;
};
export type Account = {
  id: string;
  username: string;
  created_at?: number;
  email?: string | null;
  email_verified?: boolean;
  /** Admins see the admin panel; the role is granted only from the command line. */
  admin?: boolean;
  /** Signed in with a temporary password: nothing else works until it is replaced. */
  must_change_password?: boolean;
};
export type AccountResponse = { account: Account; csrf_token: string };
/** A password sign-in that still needs a code from an authenticator app. */
export type TwoFactorChallenge = { two_factor_required: true; token: string; expires_at: number };
export type PasskeyOptions = { challenge_id: string; options: Record<string, unknown> };
export type Passkey = {
  id: string;
  credential_id: string;
  name: string;
  provider: string;
  synced: boolean;
  created_at: number;
  last_used_at: number | null;
};
export type Security = {
  email: string | null;
  email_verified: boolean;
  email_enabled: boolean;
  two_factor: { enabled: boolean; backup_codes_left: number; enabled_at: number | null };
  passkeys: Passkey[];
};
/** Airport-local clock times for one direction, as 24-hour HH:MM. */
export type SliceTimes = {
  departs: string;
  arrives: string;
  arrival_day_offset?: number;
  duration_minutes?: number | null;
};
export type Observation = {
  amount_minor: number;
  currency: string;
  observed_at: number;
  fare_name: string | null;
  /** What the fare may be, when the link asks for another kind. */
  fare_note?: string | null;
  /** When the source read the price, which can be well before the check. */
  priced_at?: number | null;
  price_basis: 'total' | 'unspecified';
  source: string;
  observed_offer?: {
    target_id?: string;
    segments: Segment[];
    adults: number;
    cabin: number;
    url: string;
  } | null;
  schedule?: SliceTimes[] | null;
};
export type Leg = {
  origin: string;
  destination: string;
  airline: string | null;
  number: string | null;
  date: string;
};
export type Segment = { date: string; legs: Leg[] };
export type Monitor = {
  id: string;
  status: 'pending' | 'active' | 'paused' | 'cancelled' | 'expired' | 'degraded';
  target: {
    kind?: 'selected' | 'search';
    segments: Segment[];
    adults: number;
    currency: string;
    url: string;
  };
  interval_seconds: number;
  created_at?: number;
  latest: Observation | null;
  /** The lowest total recorded since `low_since`, of the latest one's kind of fare. */
  low_minor?: number | null;
  low_since?: number | null;
  stale: boolean;
  last_error: string | null;
  collection_failures?: number;
  collection_status: string;
  next_check_at: number | null;
  webhook_id: string | null;
  policy: {
    kind: 'new_low' | 'below_price';
    min_drop_minor: number;
    threshold_minor: number | null;
    notify_rebounds: boolean;
  };
};
export type Webhook = {
  id: string;
  url: string;
  status: 'pending' | 'active' | 'disabled' | 'deleted';
  created_at: number;
  verified_at: number | null;
};
export type Alert = {
  id: string;
  monitor_id: string;
  reason: string;
  status: 'pending' | 'sent' | 'dead_letter' | 'suppressed';
  attempts: number;
  observation: Observation;
  webhook_id: string | null;
};
export type ApiKey = {
  id: string;
  name?: string;
  created_at?: number;
  expires_at: number;
  revoked: boolean;
};
export type Page<T> = { items: T[]; next_cursor?: string | null };
export type Preferences = {
  muted: boolean;
  muted_routes: string[];
  time_zone: string | null;
  locale: 'en-US' | 'en-GB' | 'de-DE' | 'fr-FR' | 'es-ES' | 'uk-UA';
  hour_cycle: 'auto' | 'h12' | 'h23';
  telegram_style: TelegramStyle;
  telegram_templates: Partial<Record<TemplateKey, string>>;
  telegram_show_flight_numbers: boolean;
  telegram_show_times: boolean;
  telegram_show_observed_time: boolean;
  telegram_show_fare: boolean;
  telegram_show_buttons: boolean;
  /** What comes first among flights that share a route and a day in the Telegram list. */
  telegram_list_order: ListOrder;
  telegram_silent: boolean;
  /** A daily window such as 22:00-07:00, in the account time zone; null when off. */
  quiet_hours: string | null;
  diagnostics: boolean;
};
export type TelegramStyle = 'compact' | 'detailed' | 'custom';
export type TelegramPreset = Exclude<TelegramStyle, 'custom'>;
export type ListOrder = 'departure' | 'price';
/** The "include in alerts" choices; each built-in style acts on some of them. */
export type TelegramSwitch =
  | 'telegram_show_flight_numbers'
  | 'telegram_show_times'
  | 'telegram_show_observed_time'
  | 'telegram_show_fare';
export type TemplateKey =
  | 'tracking_started'
  | 'new_low'
  | 'price_drop'
  | 'below_price'
  | 'rebound'
  | 'flight_group'
  | 'flight_row';
export type PreviewKind = Exclude<TemplateKey, 'flight_group' | 'flight_row'> | 'flight_list';
/** A situation the sample data can be in, so wording is seen where details come and go. */
export type PreviewSample = 'one_way' | 'round_trip' | 'untimed' | 'late';
export type TemplatePlaceholder = {
  name: string;
  description: string;
  example: string;
  group: string;
};
export type TemplateCatalog = {
  styles: {
    value: TelegramStyle;
    label: string;
    description: string;
    switches: TelegramSwitch[];
  }[];
  default_style: TelegramPreset;
  /** Every detail a built-in style can leave out, with the name to show for it. */
  switches: { name: TelegramSwitch; label: string }[];
  templates: { key: TemplateKey; label: string; optional: boolean }[];
  placeholders: Record<TemplateKey, TemplatePlaceholder[]>;
  presets: Record<TelegramPreset, Record<TemplateKey, string>>;
  limits: { characters: number; lines: number; placeholders: number };
  /** What the preview can show: the messages, and the sample situations. */
  previews: { value: PreviewKind; label: string }[];
  samples: { value: PreviewSample; label: string }[];
};
/** Text of one style inside a message line. A link is marked, never addressed. */
export type MessageRun = {
  text: string;
  bold: boolean;
  italic: boolean;
  code: boolean;
  link: boolean;
};
export type MessagePreview = {
  message: PreviewKind;
  sample: PreviewSample;
  text: string;
  lines: MessageRun[][];
  buttons: { text: string; url: string }[];
  /** Remarks on wording that leaves out something a reader needs. Never errors. */
  hints: string[];
  silent: boolean;
  time_zone: string;
};

export type StatusLevel = 'operational' | 'degraded' | 'major' | 'unknown';
/** Checks made in some time, and how they went. */
export interface CheckCounts {
  collected: number;
  failed: number;
  status: 'operational' | 'degraded' | 'major' | 'none';
}
export interface StatusSource {
  id: string;
  name: string;
  /** The flights it prices, in words. */
  flights: string;
  /** How its latest checks went, or 'none' when there were none. */
  status: StatusLevel | 'none';
  checks: number;
  succeeded: number;
}
export interface StatusComponentReport {
  id: string;
  status: StatusLevel;
  reason: 'stalled' | 'failing' | null;
  last_run_at?: number | null;
  checks?: number;
  succeeded?: number;
  sent?: number;
  /** Price checks by where the price comes from. */
  sources?: StatusSource[];
}
export interface StatusHour extends CheckCounts {
  start: number;
  runs: number;
  alerts_sent: number;
  sources?: Record<string, CheckCounts>;
}
export interface StatusReport {
  status: StatusLevel;
  updated_at: number;
  window_hours: number;
  components: StatusComponentReport[];
  hours: StatusHour[];
}

// The admin panel.
export type AdminGate = {
  ready: boolean;
  reason: 'password' | 'mfa' | 'reauth' | null;
  message: string | null;
  expires_at: number | null;
};
export type AdminSwitches = { registration_paused: boolean; collection_paused: boolean };
export type AdminUserRow = {
  id: string;
  email: string | null;
  status: 'active' | 'suspended' | 'deleted';
  admin: boolean;
  created_at: number | null;
  last_sign_in_at: number | null;
  email_verified: boolean;
  two_factor: boolean;
  passkeys: number;
  api_keys: number;
  flights: number;
  telegram: boolean;
  must_change_password: boolean;
  suspended_at: number | null;
};
export type AdminUsers = {
  items: AdminUserRow[];
  total: number;
  offset: number;
  limit: number;
  truncated: boolean;
};
export type AuditEntry = {
  at: number;
  action: string;
  admin_id: string;
  admin: string;
  target_id: string | null;
  target: string | null;
  detail: Record<string, string | boolean>;
};
export type AdminUser = {
  account: AdminUserRow & {
    sessions: number;
    suspended_reason: string | null;
    temporary_password_expires_at: number | null;
    alerts_muted: boolean;
  };
  flights: Monitor[];
  alerts: {
    id: string;
    monitor_id: string;
    reason: string;
    status: string;
    attempts: number;
    observed_at: number | null;
    amount_minor: number | null;
    currency: string | null;
    fare_note?: string | null;
  }[];
  api_keys: { name: string; created_at: number | null; expires_at: number; revoked: boolean }[];
  passkeys: { name: string; provider: string; created_at: number; last_used_at: number | null }[];
  applications: { client_name: string; created_at: number; revoked: boolean }[];
  webhooks: { host: string; status: string; created_at: number | null }[];
  audit: AuditEntry[];
};
export type Budget = { used: number; limit: number };
/** Links Fareflare would not watch: each reason with the sentence people were shown. */
export type RefusalReport = {
  days: number;
  total: number;
  reasons: { reason: string; sentence: string; count: number; checks: Record<string, number> }[];
};
export type AdminOverview = {
  generated_at: number;
  users: {
    total: number;
    active: number;
    suspended: number;
    deleted: number;
    admins: number;
    new_day: number;
    new_week: number;
    new_month: number;
    signed_in_week: number;
    signed_in_month: number;
    email_verified: number;
    two_factor: number;
    passkeys: number;
    telegram: number;
    api_keys: number;
    truncated: boolean;
  };
  signups: { day: number; count: number }[];
  flights: {
    watched: number;
    by_status: Record<string, number>;
    targets: { collecting: number; blocked: number; idle: number };
    capacity: { used: number; limit: number | null };
  };
  collection: StatusReport;
  refusals: RefusalReport;
  email: Record<'confirm' | 'reset' | 'notice', { hour: Budget; day: Budget }>;
  switches: AdminSwitches;
  config: {
    registration_mode: 'open' | 'closed';
    email_enabled: boolean;
    breach_check: boolean;
    monitor_limit: number;
    global_target_limit: number | null;
    min_interval_seconds: number;
  };
};
export type AdminFlight = {
  id: string;
  state: 'collecting' | 'blocked' | 'idle';
  /** Where its next price comes from. */
  source: 'skiplagged' | 'google';
  target: Monitor['target'];
  latest: Observation | null;
  failures: number;
  last_error: string | null;
  next_check_at: number | null;
  interval_seconds: number | null;
  watcher_count: number;
  watchers: {
    monitor_id: string;
    account_id: string;
    email: string | null;
    status: Monitor['status'];
    interval_seconds: number;
    created_at: number | null;
  }[];
};
export type AdminFlights = {
  items: AdminFlight[];
  capacity: { used: number; limit: number | null };
  expired: number;
};
