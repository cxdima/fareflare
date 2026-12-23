// Runs on Google Flights pages, and on the pages Google can show before them. In a tab the
// extension opened it shows the flight's details and sends what the page says, until the
// extension has heard enough. On a page the person opened it stops after one question and
// reads nothing.
(async () => {
  const flights = /^\/travel\/flights(\/booking|\/search)?$/;
  // No answer means that the extension was reloaded or removed.
  const wanted = (page) => chrome.runtime.sendMessage({ page }).catch(() => false);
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
    await new Promise((resolve) => setTimeout(resolve, 500));
  }
})();
