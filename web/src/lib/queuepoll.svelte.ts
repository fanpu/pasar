/** CPU leases and companion Modal accounts update independently. Keep each last successful read
 * visible during an outage and cancel outstanding work when the dashboard closes. */
export class QueuePoll<T> {
  snapshot = $state.raw<T | null>(null);
  updated = $state<Date | null>(null);
  failed = $state(false);
  refreshing = $state(false);
  #request: AbortController | null = null;
  #timer?: ReturnType<typeof setTimeout>;

  constructor(private read: (signal: AbortSignal) => Promise<T>, private repeat = true, private everyMs = 5000) {}

  async refresh(): Promise<void> {
    if (this.#request) return;
    clearTimeout(this.#timer);
    const request = this.#request = new AbortController();
    this.refreshing = true;
    const timeout = setTimeout(() => request.abort(), 10_000);
    try {
      const next = await this.read(request.signal);
      if (this.#request === request) {
        this.snapshot = next;
        this.updated = new Date();
        this.failed = false;
      }
    } catch {
      if (this.#request === request) this.failed = true;
    } finally {
      clearTimeout(timeout);
      if (this.#request === request) {
        this.#request = null;
        this.refreshing = false;
        if (this.repeat || this.failed) this.#timer = setTimeout(() => this.refresh(), this.everyMs);
      }
    }
  }

  stop(): void {
    clearTimeout(this.#timer);
    this.#request?.abort();
    this.#request = null;
  }
}
