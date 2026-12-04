/* Revisioned live text, with coalesced previews and immediate terminal events. */
(function (root) {
  class LiveTranscript {
    constructor(element, delay = 100) {
      this.element = element;
      this.delay = delay;
      this.sessions = new Map();
      this.timer = null;
      this.pending = null;
      this.activeSession = null;
    }
    preview(event) {
      const id = event.session_id || 'legacy';
      const previous = this.sessions.get(id);
      if (event.session_id && previous?.final) return;
      const revision = Number.isInteger(event.revision) ? event.revision : null;
      if (previous && previous.revision !== null &&
          (revision === null || revision <= previous.revision)) return;
      this.activeSession = id;
      this.sessions.set(id, {revision, final: false, text: event.text || previous?.text || ''});
      this.prune();
      if (revision === null && this.pending === null) {
        this.element.classList.remove('error');
        this.element.textContent = event.text || 'Listening...';
        return;
      }
      this.pending = event;
      if (this.timer === null) this.timer = setTimeout(() => this.flush(), this.delay);
    }
    flush() {
      clearTimeout(this.timer);
      this.timer = null;
      const event = this.pending;
      this.pending = null;
      if (!event || this.sessions.get(event.session_id || 'legacy')?.final) return;
      this.element.classList.remove('error');
      if (typeof event.stable_text !== 'string') {
        this.element.textContent = event.text || 'Listening...';
        return;
      }
      if (!this.element.querySelector('.live-stable')) {
        this.element.replaceChildren();
        const stable = document.createElement('span');
        stable.className = 'live-stable';
        const tail = document.createElement('span');
        tail.className = 'live-provisional';
        this.element.append(stable, tail);
      }
      const stable = this.element.querySelector('.live-stable');
      const tail = this.element.querySelector('.live-provisional');
      const prefix = event.stable_text ? event.stable_text + ' ' : '';
      if (stable.textContent !== prefix) stable.textContent = prefix;
      tail.textContent = event.provisional_text || '';
    }
    finish(event, error = false) {
      if (event.session_id && this.sessions.get(event.session_id)?.final) return false;
      const id = event.session_id || this.activeSession || 'legacy';
      if (this.activeSession && id !== this.activeSession &&
          (error || !this.sessions.get(this.activeSession)?.final)) return false;
      this.activeSession = id;
      const recovered = error ? (event.text || this.sessions.get(id)?.text || '') : '';
      this.sessions.set(id, {revision: event.revision ?? null, final: true, text: recovered || event.text || ''});
      this.prune();
      // Do not let an older scheduled preview repaint a terminal result.
      clearTimeout(this.timer);
      this.timer = null;
      this.pending = null;
      this.element.classList.toggle('error', false);
      this.element.textContent = error ? (recovered || 'No speech detected.') : (event.text || 'No speech detected.');
      return true;
    }
    prune() {
      if (this.sessions.size > 100) this.sessions.delete(this.sessions.keys().next().value);
    }
  }
  root.HushLiveTranscript = LiveTranscript;
  if (typeof module !== 'undefined') module.exports = LiveTranscript;
})(typeof window === 'undefined' ? globalThis : window);
