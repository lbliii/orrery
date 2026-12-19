/* Pasted bytes remain in memory until an explicit submission. */
(() => {
  function init() {
    document.querySelectorAll('[data-receipt-check]').forEach((panel) => {
      if (panel.dataset.initialized) return;
      panel.dataset.initialized = 'true';
      const form = panel.querySelector('form');
      const input = panel.querySelector('textarea');
      const submit = panel.querySelector('[data-receipt-submit]');
      const clear = panel.querySelector('[data-receipt-clear]');
      const status = panel.querySelector('[data-receipt-status]');
      let generation = 0;
      let pending;
      const show = (state, message) => {
        status.dataset.state = state;
        status.textContent = message;
        status.classList.toggle('is-sealed', state === 'verified');
      };
      const reset = () => {
        generation++;
        pending?.abort();
        pending = null;
        submit.disabled = false;
        panel.removeAttribute('aria-busy');
        show('unchecked', 'Unchecked');
      };
      input.value = '';
      const erase = () => { input.value = ''; reset(); };
      input.addEventListener('input', reset);
      window.addEventListener('pagehide', erase);
      window.addEventListener('pageshow', (event) => { if (event.persisted) erase(); });
      document.addEventListener('htmx:beforeHistorySave', erase);
      clear.addEventListener('click', () => { input.value = ''; reset(); input.focus(); });
      clear.disabled = false;
      submit.disabled = false;
      form.addEventListener('submit', async (event) => {
        event.preventDefault();
        reset();
        let body;
        try {
          body = JSON.parse(input.value);
          if (!body || typeof body !== 'object' || Array.isArray(body)) throw new Error();
        } catch {
          show('malformed', 'Paste a complete JSON object. Nothing was sent.');
          return;
        }
        if (new TextEncoder().encode(input.value).length > 256 * 1024) {
          show('malformed', 'This receipt exceeds 256 KiB. Check it locally. Nothing was sent.');
          return;
        }
        const current = generation;
        const bytes = input.value;
        pending = new AbortController();
        submit.disabled = true;
        panel.setAttribute('aria-busy', 'true');
        show('checking', 'Checking signature…');
        try {
          const tokenResponse = await fetch('/receipts/check', {
            credentials: 'same-origin', cache: 'no-store', signal: pending.signal,
          });
          if (!tokenResponse.ok) throw new Error();
          const token = await tokenResponse.json();
          if (current !== generation || input.value !== bytes || !panel.isConnected) return;
          const response = await fetch('/receipts/check', {
            method: 'POST', headers: { 'Content-Type': 'application/json',
              'X-CSRF-Token': token.csrf_token },
            body: bytes, signal: pending.signal,
            credentials: 'same-origin', cache: 'no-store', redirect: 'error',
          });
          if (current !== generation || input.value !== bytes || !panel.isConnected) return;
          if (!response.ok) throw new Error();
          const result = await response.json();
          if (current !== generation || input.value !== bytes || !panel.isConnected) return;
          if (result?.verified === true) {
            show('verified', 'Signature verified · tool result not assessed.');
          } else if (result?.verified === false) {
            show('invalid', 'Couldn’t verify the signature. Check the receipt and publisher’s key.');
          } else throw new Error();
        } catch (error) {
          if (current === generation && input.value === bytes && panel.isConnected) {
            show('unavailable', 'Check unavailable. Try again or verify locally.');
          }
        } finally {
          if (current === generation) {
            submit.disabled = false;
            panel.removeAttribute('aria-busy');
          }
        }
      });
    });
  }
  init();
  document.addEventListener('DOMContentLoaded', init);
  document.addEventListener('htmx:load', init);
})();
