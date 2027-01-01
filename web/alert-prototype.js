/* Demo-only event selection. No delivery or storage is performed. */
(function (root) {
  function eligibleEvents(events, preferences, seen) {
    if (!preferences.following || preferences.paused) return [];
    const emitted = [];
    for (const event of events) {
      if (!event.id || seen.has(event.id) || !event.material || event.failed ||
          event.borough !== preferences.borough || !preferences.types.includes(event.type) ||
          !event.sourceUrl || !event.date) continue;
      seen.add(event.id);
      emitted.push(event);
    }
    return emitted;
  }
  if (typeof module !== 'undefined') module.exports = { eligibleEvents };
  if (root) root.alertPrototype = { eligibleEvents };
})(typeof window === 'undefined' ? null : window);
