// Runs on Google Flights pages, and on the pages Google can show before them. In a tab the
// extension opened it shows the flight's details and sends what the page says, until the
// extension has heard enough. On a page the person opened it stops after one question and
// reads nothing.
(async () => {
  const flights = /^\/travel\/flights(\/booking|\/search)?$/;
  const pause = () => new Promise((resolve) => setTimeout(resolve, 500));
  /** Whether to go on. The answer is lost when the background script stops before it gives one,
   * so it is asked for again. An extension that was reloaded or removed has no id here. */
  async function wanted(page) {
    while (chrome.runtime?.id) {
      try {
        return await chrome.runtime.sendMessage({ page });
      } catch {
        await pause();
      }
    }
    return false;
  }
  if (!(await wanted(null))) return;
  let sent = '';
  for (;;) {
    for (const details of document.querySelectorAll(
      'button[aria-label^="Flight details."][aria-expanded="false"]',
    ))
      if (details.getClientRects().length) details.click();
    // Of any other page the address says enough, so no more of it is sent.
    const page = flights.test(location.pathname)
      ? bookingSnapshot()
      : { url: location.origin + location.pathname };
    const text = JSON.stringify(page);
    if (text !== sent) {
      sent = text;
      if (!(await wanted(page))) return;
    }
    await pause();
  }
})();
