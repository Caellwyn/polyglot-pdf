/** Shown wherever an operator picks `mock` for a firm (bd polyglot-pdf-7wxkb).
 * backend/services/live_provider.py lets a mock firm's voice sessions run on
 * AI Studio's free tier, whose terms let Google train on them. */
export function MockFirmWarning() {
  return (
    <p className="text-red-800 mt-2" data-testid="mock-firm-warning">
      Never choose mock for a firm with real clients. A mock firm&apos;s voice
      sessions may run on a free Google service that can use what is said to
      train its models.
    </p>
  );
}
