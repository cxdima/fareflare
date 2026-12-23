// What a Google Flights booking page shows, by the page's own labels. The worker's browser
// and the Chrome extension both run this one function; google_pages.py and public_quotes.py
// decide what it means. Prices come only from the summary and from the booking options' own
// buttons, which say what they sell. Never take another amount from the page, and never
// click a booking button.
function bookingSnapshot() {
  const norm = (s) => s.replace(/\s+/g, ' ').trim();
  const leaves = [...document.querySelectorAll('body *')].filter((e) => !e.children.length);
  const visible = (e) => !!e.getClientRects().length && getComputedStyle(e).visibility !== 'hidden';
  const totals = leaves.filter((e) => norm(e.textContent) === 'Lowest total price' && visible(e));
  const prices = totals.flatMap((e) =>
    [...(e.closest('[role="text"]')?.querySelectorAll('[aria-label]') || [])]
      .filter(visible)
      .map((n) => n.getAttribute('aria-label')),
  );
  const offers = [
    ...document.querySelectorAll('button[aria-label^="Continue to book with "]'),
  ].filter(visible);
  const markers = leaves.filter(
    (e) => norm(e.textContent) === 'Cheapest option matching your search' && visible(e),
  );
  const matching = markers.flatMap((marker) => {
    for (
      let node = marker.parentElement;
      node && node !== document.body;
      node = node.parentElement
    ) {
      const buttons = offers.filter((e) => node.contains(e));
      if (buttons.length > 1) return [];
      if (buttons.length === 1) return [buttons[0].getAttribute('aria-label')];
    }
    return [];
  });
  const headings = [...document.querySelectorAll('h2')].filter(
    (e) => norm(e.textContent) === 'Selected flights',
  );
  // Observed selected-itinerary container; missing/changed structure fails closed.
  const section = headings.length === 1 ? headings[0].closest('[jsname="QKujQ"]') : null;
  return {
    url: location.href,
    body: document.body.innerText,
    summary_prices: prices,
    matching_options: matching,
    selected_text: (section?.innerText || '').split('\nBooking options\n')[0],
    flight_numbers: section
      ? [...section.querySelectorAll('[jsname="lVbzR"] span')]
          .filter((e) => visible(e) && /^[A-Z0-9]{2,3} \d{1,5}[A-Z]?$/.test(norm(e.textContent)))
          .map((e) => norm(e.textContent))
      : [],
    departure_dates: section
      ? [...section.querySelectorAll('[data-outbound-date]')].map((e) =>
          e.getAttribute('data-outbound-date'),
        )
      : [],
    offers: offers.map((e) => ({
      label: e.getAttribute('aria-label'),
      button: norm(e.textContent),
    })),
  };
}
