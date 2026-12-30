# Account preferences

Open **Account settings** to configure display formats, Telegram messages and muting. Settings belong to the signed-in account and apply on subsequent visits and devices. They do not change collection intervals or other accounts' monitors.

Choose a section to focus on one task:

- **Display:** time zone, regional format and clock style; this section opens by default.
- **Notifications:** Telegram message style with a live preview, silent delivery and muting.
- **Connections:** connect or disconnect Telegram and manage approved MCP applications.
- **Security:** account recovery guidance and password-confirmed deletion.

Section buttons work with the keyboard and indicate the current section. Switching sections keeps unsaved display, message and muting drafts while Account settings stays open. Use the relevant **Save** button to persist each group. Leaving Account settings or reloading discards unsaved drafts; saving one group does not save the others.

## Available settings

| Field | Default | Behavior |
| --- | --- | --- |
| `time_zone` | `null` | An IANA name such as `America/Chicago`; adjusts for daylight saving. |
| `locale` | `en-US` | Date/number formatting: `en-US`, `en-GB`, `de-DE`, `fr-FR`, `es-ES`, `uk-UA`. |
| `hour_cycle` | `auto` | Regional default, `h12` (12 hour), or `h23` (00–23). |
| `telegram_style` | `compact` | `compact`, `detailed` or `custom`. |
| `telegram_templates` | `{}` | Your own wording, used by the `custom` style. See [below](#message-styles-and-templates). |
| `telegram_show_flight_numbers` | `true` | Include flight numbers in alerts. |
| `telegram_show_times` | `true` | Include departure and arrival times in alerts when they are known. |
| `telegram_show_observed_time` | `true` | Detailed alerts: include when the fare was checked. |
| `telegram_show_fare` | `true` | Detailed alerts: include the fare name when available. |
| `telegram_show_buttons` | `true` | Show link buttons beneath Telegram alerts. |
| `telegram_list_order` | `departure` | In the Telegram flight list, what comes first among flights on the same route and day: the earliest `departure`, or the lowest `price`. |
| `telegram_silent` | `false` | Send Telegram alerts without notification sound; webhooks are unaffected. |
| `quiet_hours` | `null` | A daily window such as `22:00-07:00` during which Telegram messages make no sound. See [below](#quiet-hours). |
| `muted` | `false` | Stop outgoing notifications, including webhooks, while collection/history continue. |
| `muted_routes` | `[]` | Mute up to 100 airport pairs, such as `DEN-DFW`. |
| `diagnostics` | `false` | Show failure codes and send notices about failing price checks. See [below](#technical-details-are-opt-in). |

With no saved time zone, the website uses the device's zone and Telegram uses UTC. **Use device time zone** selects the current device's named zone; **Save display settings** persists it for Telegram and other devices. API clients can restore the fallback with `time_zone: null`. Raw fixed offsets and host-specific names such as `localtime` are rejected.

Observation timestamps are instants; departure dates remain the airport's calendar date. CSV timestamps stay ISO 8601 UTC. Regional formatting preserves the quoted currency and amount: it does not convert USD to EUR or change collection currency. Interface and Telegram prose remain English.

Price and route remain in Telegram alerts. Validated flight/dashboard links appear as native buttons, without raw booking URLs or internal IDs in the visible body. The **Preview** beside the settings renders sample data with the options as they stand and the saved display settings, and follows every change without a button to press. Its example buttons are labels only. It neither saves preferences nor sends a Telegram message. Structured webhook payloads remain unchanged. These changes are deployed; the [Telegram verification record](TELEGRAM_VERIFICATION.md) distinguishes completed checks from unverified human receipt.

After connecting once through the website, the [Telegram bot](TELEGRAM.md) offers the built-in message styles, sound and global muting through `/settings`. Time zone, regional format, individual detail fields and route muting remain in Account settings.

## Message styles and templates

**Account settings → Notifications → Message style** chooses how Telegram alerts and the `/flights` list are worded. Every style writes prices with their symbol (`$246`, never `USD 246.00`) and leaves out empty cents.

| Style | A new low | The flight list |
| --- | --- | --- |
| Compact (default) | `🔥 New low · $191 (was $204, low was $199)` / `DEN → DFW · Mar 14 · UA 414` / `3:50 PM → 6:54 PM` | One line per flight under a shared route heading |
| Detailed | The same, plus `(low was $199, −$8 · −4%)`, the flight length, `United · Economy · Total for 1 adult` and `Price from 11/22/2026 8:13 PM UTC` | Three lines per flight |
| Custom | Whatever your templates say | Whatever your templates say |

The five alerts open the same way, so they can be told apart at a glance: `✈️ Now tracking`, `🔥 New low`, `📉 Price dropped`, `🎯 Target reached` and `📈 Price rose`. When the price was higher than the old low just before, a new low says both: `(was $264, low was $199)`.

**Include in alerts** lists only the details the selected style shows: flight numbers and times for Compact, and also the fare name and the time of the price for Detailed. These switches change alerts. The flight list always shows flight numbers and times, because they are what tell two flights on one route apart. A custom message says what its wording says, plus the two notes below when they apply, so it offers no switches.

Two things change what a price means, so every alert says them when they apply, whatever the switches say:

- **An older price.** An alert that arrives ten minutes or more after its price was read says when that was (`Price from 11/06/2026 8:00 AM UTC`). It can be late, or the price source can have answered the check with a price it read earlier.
- **Another kind of fare.** A price that may be for a Basic fare when your link leaves those out says so (`$191 · may be Basic`). It is shown in lists and never sends an alert.

Custom wording can place both itself, with `{late_note}` and `{fare_note}`. Wording without them gets them as a last line. A price for more than one traveller says so beside the amount in the built-in styles (`$382 for 2 adults`).

Departure and arrival times are the airport's own clock times, shown in your 12- or 24-hour style (**Display → Clock**). They are read from the same page as the price, so a flight shows them after its first successful check; an arrival on a later day is marked `+1`. If the times cannot be read with certainty they are left out, and the price is still recorded. Dates are written short (`Mar 14`, or `Mar 14 – Mar 21` for a return trip); the year is added only when the day is too far ahead for the month and day to name it.

The compact list groups flights on the same route and day under one heading, in departure order:

```text
🛫 DEN → DFW · Mar 14
• UA 1565 7:05→10:02 AM · $214 (low $199)
• UA 414 3:50→6:54 PM · $191 🔥 at the low
• UA 1832 7:40→10:41 PM · $269 (low $219) · Paused
```

A flight at its lowest recorded price is marked `🔥 at the low`; otherwise the row shows that low. "Low" always means the lowest price this monitor has recorded since it began tracking, not a market-wide low, and prices that may be Basic have a low of their own. Those carry a `*` that the last line of the list explains (`* may be Basic`), unless your own wording shows `{fare_note}`. A return trip adds a second line, `↩ 5:09→8:02 PM`.

**Flight list order** decides what comes first under a heading. **By departure** (the default) starts with the earliest flight; **By price** starts with the cheapest, and two flights at the same price keep their departure order. A flight with no recorded price, or no recorded times, comes last. Days and routes always stay in calendar order, so the cheapest flight of another day does not jump ahead. The bot offers the same choice under `/flights`.

### The preview

The preview beside the settings is rendered by the service with the settings as they stand, saved or not, and nothing is sent. **Message** chooses one of the five alerts or the flight list. **Sample** chooses the situation the sample data is in, because a message has to read well in all of them:

| Sample | What it shows |
| --- | --- |
| One-way trip | One flight with its times. |
| Round trip for two | A return flight and a price for two adults: the `↩` line and `for 2 adults`. |
| Times not known yet | A flight before its first successful check: no times anywhere. |
| Price that may be Basic | A price that may be for a Basic fare: a `*` in the flight list. Such a price no longer sends an alert; the alert sample shows how one sent earlier looked. |
| Older price | A price read 25 minutes before the alert, which adds the `Price from …` line. |

The sample trip leaves sixteen weeks after the preview is made, so its dates are always ahead. With your own wording, the preview also remarks when a message does not show the price, or does not show which flight it is about. A remark is a note, not an error: the wording can be saved as it is.

### Writing your own

Choose **Custom**. The editor starts from the style you had selected and lists every available detail under a heading (Price, Alert, Trip, Flight, Times, More) with an example of what it shows; choosing one adds it where the cursor is. **Reset this message to** Compact or Detailed replaces the message being edited with that style's wording and leaves the other messages alone. The preview follows the wording as you type and says what is wrong with a template before you save it. There are seven templates: `tracking_started`, `new_low`, `price_drop`, `below_price`, `rebound`, `flight_group` (an optional list heading) and `flight_row`. A message without its own template uses the compact wording.

| You write | It means |
| --- | --- |
| `{price_short}` | A detail from the list below. An unknown name is rejected when you save. |
| `[ (was {previous_low_short})]` | Optional: shown only when every detail inside has a value. |
| `**bold**`, `__italic__`, `` `monospace` `` | Emphasis. It must close on the same line. |
| `\[` or `\{` | The character itself, not template syntax. |

A separator such as `·` left beside a detail that has no value is dropped, a line with nothing left to show is removed, and repeated blank lines collapse. Words are never dropped; put them in `[square brackets]` with the detail they describe. The compact new-low alert, for example, is this template:

```text
{emoji} **{headline}** · **{price_short}**[ {party_note}][ · {fare_note}][ __({was})__]
{route} · {dates_short} · {flights}
{times}
[↩ {return_times}]
[__{late_note}__]
```

Templates are text, not programs. There are no conditions, loops, calculations or formatting options, so a template cannot read anything beyond the listed details. Each template may hold up to 800 characters, 20 lines and 40 placeholders. If a template would produce an empty message for a particular alert, the compact wording is sent instead, so an alert is never lost. The same holds for the list: if a row template leaves a flight with nothing to show, or with more than Telegram can carry, the whole list uses the compact wording.

**Alert details**

- Price: `price_short`, `fare_note`, `was`, `previous_low_short`, `previous_price_short`, `change`, `change_percent`, `change_summary`, `price`, `previous_low`, `previous_price`
- Alert: `emoji`, `headline`, `reason`
- Trip: `route`, `dates_short`, `date_short`, `return_date_short`, `weekday`, `return_weekday`, `days_until`, `date`, `return_date`, `dates`, `origin`, `destination`
- Flight: `flights`, `airline`, `stops`, `return_stops`, `cabin`, `passengers`
- Times: `times`, `times_short`, `depart_time`, `arrive_time`, `duration`, `return_times`, `return_times_short`, `return_depart_time`, `return_arrive_time`, `return_duration`
- More: `fare`, `total`, `party_note`, `details`, `observed_short`, `observed`, `late_note`, `itinerary`, `link`

**List row details:** the Trip, Flight and Times details above, plus `price_short`, `fare_note`, `low_note`, `low_short`, `low_status`, `price`, `low`, `status_note` (only when a flight needs attention), `status` and `checked`. A list heading may use the Trip details. Consecutive flights with the same heading share it.

`price_short` uses the currency's symbol and drops empty cents (`$246`); `price` keeps the currency code (`USD 246.00`) for wording that needs it. `times` is written out (`3:50 PM → 6:54 PM`) and `times_short` is the tight form the list uses (`3:50→6:54 PM`). `weekday` is the day of the week in English (`Sat`). `days_until` counts in your time zone from the day the price was checked, or from today in the flight list (`in 12 days`, `tomorrow`, `today`), and is empty once the departure day has passed. `stops` is `Nonstop`, `1 stop` or `2 stops`, and is empty while the flights of that direction are not known. A new low and a rebound are compared with the previous low; a reached target is compared with the previous price. Using `{link}` in a template replaces the **View flight** button. `GET /v1/preferences/telegram-templates` returns the authoritative list with descriptions, examples and groups, the styles with the switches each one uses, the name of every switch, the built-in templates, the limits, and what the preview can show (`previews` and `samples`).

## Technical details are opt-in

When a price check cannot finish, Fareflare keeps trying and shows a short, plain note on the flight. It never sends an error message on its own. Turning on **Technical details** (`diagnostics`) is for developers and integrators:

- flights in the dashboard and the Telegram bot also show the failure code and the number of consecutive failed checks;
- Telegram sends a warning after five failed checks in a row. The reason and code describe the latest check. The notice also shows when the last price was recorded, if there is one.
- Every verified price enters history and can trigger an alert immediately. After a warning, Telegram waits for two successful checks in a row to announce recovery. A single price between two stretches of failures keeps the same warning open.
- If a flight stops, Telegram sends a notice right away. After you restart checks, the first verified price confirms recovery.

Fareflare drops a pending notice if its status has changed, the flight is paused or muted, or you turn off the setting. You can turn it off from the bot's `/settings`. The API always reports `last_error` and `collection_failures` on a monitor, whatever this preference says.

## API and MCP contract

`GET /v1/preferences` returns the complete preferences object. `PUT /v1/preferences` merges only supplied fields; omitted fields keep their saved values. Both require authentication. For example:

```json
{"time_zone":"America/Chicago","hour_cycle":"h23","telegram_silent":true}
```

`POST /v1/preferences/telegram-preview` accepts the same partial preference fields and returns `text`, `lines` (the same message as styled runs), `buttons` (label/URL pairs), `hints` (remarks on wording that leaves out the price or the flight; empty for the built-in styles), `silent` and the effective `time_zone`. Add `?message=` with `tracking_started`, `new_low` (the default), `price_drop`, `below_price`, `rebound` or `flight_list` to choose what is rendered, and `?sample=` with `one_way` (the default), `round_trip`, `untimed` or `late` to choose the situation of the sample data. `telegram_templates` is replaced as a whole when supplied, so send every template you want to keep. The website displays button labels without opening the sample links. Browser mutations require the session's CSRF token. API keys use bearer authentication.

MCP exposes `get_preferences` and `set_preferences`. Pass the partial object through `settings`; the existing `muted` and `muted_routes` arguments remain supported.

## Implementation boundaries

`PreferencesFacade` owns dashboard-scoped state, deduplicates reads and cancels requests at teardown. `RegionalFormat` caches reactive browser `Intl` formatters; pure factories live in `regional-formatting.ts`. The Python `Preferences` model validates API, MCP and delivery input. `MonitoringService` merges changes with optimistic concurrency. `telegram_messages` renders escaped HTML and a plain counterpart from the same preferences; `telegram_text` retains the plain-text interface.

Presentation changes preserve queued alerts and use current preferences at delivery. Muting changes advance the notification revision so stale queued alerts cannot reappear after unmuting. Deployments need IANA tzdata in both API and delivery images.

Tests cover partial updates, tenant isolation, validation, delivery and preview behavior, DST transitions, fractional-hour zones, airport dates, currency preservation and UI persistence. Native behavior follows [JavaScript Intl](https://developer.mozilla.org/en-US/docs/Web/JavaScript/Reference/Global_Objects/Intl/DateTimeFormat) and Python's [ZoneInfo](https://docs.python.org/3/library/zoneinfo.html).

## Quiet hours

`quiet_hours` is two 24-hour times joined by a hyphen, `HH:MM-HH:MM`, read in the
account's `time_zone` (UTC when none is saved). The window starts at the first time
and ends just before the second, and may run past midnight: `22:00-07:00` covers
22:00 through 06:59. The two times must differ; `null` turns quiet hours off.

Inside the window a Telegram alert or diagnostic notice is delivered at once, as
usual, but without a notification sound. Nothing is held back, delayed or dropped: a
fare can be gone by morning, so the message is waiting when you look. Webhooks are
not affected, and `telegram_silent` still silences every message when it is on.

The window follows the local clock through daylight-saving changes. Set it in
**Account settings → Notifications**, or switch a 22:00–07:00 window on and off
from the bot's `/settings`.

## Possible next additions

- **Holding alerts overnight:** quiet hours silence a message but still deliver it. Deferring instead needs decisions on queue expiry, deduplication and what to do with a fare that has since changed.
- **Language packs:** separate prose from regional formatting and review translations before enabling them. Locale selection currently changes formatting only.
- **New-monitor defaults:** let accounts preselect alert thresholds and delivery channels while preserving monitor quotas and minimum collection intervals. Existing monitors should change only through an explicit action.
