// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 evoila Group
//
// Refresh of the cards that show live state: the recent operations of the
// Overview page and of a target (#3758), and the counts of the Overview.
//
// Each card is rendered on the server and carries
// ``data-recent-ops-refresh`` plus ``data-refresh-url``. Every POLL_MS
// while the page is visible, this script asks htmx to fetch the card's
// URL and swap the response in place of the card (``outerHTML``). A card
// with ``data-refresh-seconds`` waits that long between two refreshes, and
// an approval decision (``meho:approval-bump``) refreshes it at once. The
// fresh card brings its own "Updated" time. When the tab becomes visible
// again, the cards refresh at once. A hidden tab sends no requests, and a
// card never has two refreshes in flight.
//
// If a refresh fails, the card keeps its rows and its status line says
// the refresh failed; the next tick tries again.
//
// Why a plain timer and not ``hx-trigger="every 5s [filter]"``: htmx
// evaluates trigger filters with ``eval``, which the console's CSP does
// not allow. Loaded with ``defer`` from the page's ``scripts`` block.

(() => {
  const POLL_MS = 5000;
  const inFlight = new Set();
  // When each card with a slower pace was last fetched, by its URL.
  const fetchedAt = new Map();
  const openedAt = Date.now();

  function markFailed(card) {
    const status = card.querySelector("[data-refresh-status]");
    if (status) {
      status.textContent = "Refresh failed. Showing older data; retrying.";
    }
  }

  function refreshCard(card) {
    const url = card.dataset.refreshUrl;
    if (!url || inFlight.has(url)) {
      return;
    }
    inFlight.add(url);
    fetchedAt.set(url, Date.now());
    htmx
      .ajax("GET", url, { source: card, target: card, swap: "outerHTML" })
      .catch(() => markFailed(card))
      .finally(() => inFlight.delete(url));
  }

  function refreshAll() {
    if (document.visibilityState !== "visible") {
      return;
    }
    document.querySelectorAll("[data-recent-ops-refresh]").forEach(refreshCard);
  }

  function isDue(card) {
    const pause = (Number(card.dataset.refreshSeconds) || 0) * 1000;
    // Half a tick of slack: a timer can fire a little early.
    const waited = Date.now() - (fetchedAt.get(card.dataset.refreshUrl) ?? openedAt);
    return waited + POLL_MS / 2 >= pause;
  }

  function refreshDue() {
    if (document.visibilityState === "visible") {
      [...document.querySelectorAll("[data-recent-ops-refresh]")].filter(isDue).forEach(refreshCard);
    }
  }

  // htmx does not swap an error response (or a failed send); say so on
  // the card instead.
  function onRefreshError(event) {
    const card = event.detail && event.detail.target;
    if (card && card.hasAttribute && card.hasAttribute("data-recent-ops-refresh")) {
      markFailed(card);
    }
  }
  document.body.addEventListener("htmx:responseError", onRefreshError);
  document.body.addEventListener("htmx:sendError", onRefreshError);

  window.setInterval(refreshDue, POLL_MS);
  document.body.addEventListener("meho:approval-bump", refreshAll);
  document.addEventListener("visibilitychange", refreshAll);
})();
