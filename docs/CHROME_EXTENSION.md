# Check prices in Chrome

Google sometimes refuses Fareflare's own browser for days
([what is known about it](OPERATIONS.md#monitoring-and-incidents)). The Fareflare
extension lets an admin's Chrome open the flights instead. It is free, runs on your
computer and needs no other service.

## What to expect

- **It works only while Chrome is running** and the computer is awake.
- **It steps in only when needed.** Chrome opens a flight that has no price yet, or whose
  price is 30 minutes old. A flight set to be checked less often waits that long instead.
  While the worker gets prices, Chrome has next to nothing to open.
- **It checks every chosen flight watched on your Fareflare**, not only your own: people who
  watch the same flight share its price. Chrome is told the flight, never who watches it.
- **Each check is a tab** behind the others that closes by itself, usually within seconds.
  When Chrome has no window open, it is a minimized window. Chrome opens at most one a minute.
- **Google sees the visits as yours.** They come from your browser, your connection and the
  Google account signed in there, and they show in that browser's history. Google's
  [robots.txt](https://www.google.com/robots.txt) asks automated clients not to open these
  pages, so it may object, and to you. A Chrome profile that is not signed in to Google
  keeps your account out of it.
- **Human checks stay with you.** The extension never answers one. It closes the tab, shows
  **!** on its icon and leaves Google alone for 15 minutes, or until you choose **Check now**.
- Route searches are not checked this way.

Prices go through the same rules as the worker's: the right flight, date, passengers and
fare, or no price. They join the same history and trigger the same alerts.

## Set it up

You need to be an admin of the installation, with a copy of this repository on the
computer, and Chrome 140 or later.

1. Open `chrome://extensions` and turn on **Developer mode**.
2. Choose **Load unpacked** and pick the folder `src/fareflare/chrome_extension`. A page
   titled **Connect this Chrome** opens.
3. In Fareflare, open **Admin**, then **Controls**. Under **Check prices in Chrome**, name
   this Chrome and create a key.
4. Paste the key into the page from step 2 and choose **Connect**. For an installation of
   your own, enter its address too; Chrome asks for permission to reach it.

The first check starts at once. Click the extension's icon to see the last price, when the
next check is due and what went wrong, if anything.

## When a check fails

| The extension says | What to do |
| --- | --- |
| Google asked for a human check or a consent choice, or opened something other than the flight | Choose **Open the page**, answer Google yourself if it asks, then **Check now**. |
| The page took too long, or its price could not be verified | Nothing. The flight is tried again after 15 minutes. |
| Fareflare did not answer | Nothing, if you were offline. It is tried again after five minutes. |
| Fareflare no longer accepts this Chrome | Its key was disconnected or is a year old. Create a new one. |
| A new version of this extension is out | Update your copy of the repository. |

Chrome does not update an extension loaded from a folder. When Fareflare expects a newer
version, the extension reads its folder again once an hour, so updating the repository is
enough. **Reload** at `chrome://extensions` does the same at once.

## What it can see

Chrome words its permission as reading and changing data on `www.google.com`,
`consent.google.com` and `fareflare.dev`. The extension opens nothing but the pages of chosen
flights, whatever Fareflare asks for, and reads only the tabs it opened. On a Flights page you
opened yourself it does nothing. What it sends to your Fareflare is the address and text of
the Google Flights page it gets, and the labels of its prices and booking options. Of any
other page, such as a human check or a consent page, it sends the address alone. Fareflare
keeps the price, the fare and the flight's times, not the page. The extension never presses a
booking button.

The key opens only these checks: it cannot read an account, a monitor or the admin panel. But
whoever has it can see every flight watched here, keep the worker from checking them, and send
false prices. Those would raise alerts, stay in the history and hide later lows. Treat it like
a password. It lasts a year. It stops working when you disconnect it, sign out everywhere or
stop being an admin, but not when you only change your password.

To stop, choose **Disconnect** under **Check prices in Chrome** and remove the extension.

## How it works

`background.js` asks `POST /v1/chrome/checks` what to open. Fareflare answers with a flight,
leased for two minutes so that the worker leaves it alone, or with how long to wait.
`page.js` opens the flight's details and sends what `snapshot.js` reads each time the page
changes, and `POST /v1/chrome/checks/{check}` answers whether that settles the check. After 45
seconds Chrome stops waiting. The worker runs the same `snapshot.js`, and
`google_pages.py` judges the pages of both. The schedule is in `connected_chrome.py`.
Fareflare keeps a Chrome's key only as a hash, in a record of its own (`chrome:…`), so that it
can never pass for an API key.

A failed check here does not count as the worker's: its retries, notices and
[outage pause](OPERATIONS.md#monitoring-and-incidents) go on as before, and it takes over again
as soon as Google lets it.

After changing the extension, raise `version` in `manifest.json` so that connected Chromes
read it again. `web/tests/extension.spec.ts` runs it in Chromium against a real portal and a
local stand-in for Google.
