let loading;

function loadApi() {
  if (window.turnstile) return Promise.resolve(window.turnstile);
  if (!loading) {
    loading = new Promise((resolve, reject) => {
      const script = document.createElement('script');
      const fail = () => {
        clearTimeout(timeout);
        script.remove();
        loading = undefined;
        reject();
      };
      const timeout = setTimeout(fail, 15000);
      script.src = 'https://challenges.cloudflare.com/turnstile/v0/api.js?render=explicit';
      script.onerror = fail;
      script.onload = () => {
        clearTimeout(timeout);
        if (window.turnstile) resolve(window.turnstile);
        else fail();
      };
      document.head.appendChild(script);
    });
  }
  return loading;
}

export function removeChallenges(container) {
  container.querySelectorAll('[data-turnstile]').forEach(box => box.disposeChallenge?.());
}

export function initChallenges(container) {
  container.querySelectorAll('[data-turnstile]').forEach(box => {
    if (box.disposeChallenge) return;
    const form = box.closest('form');
    const retry = box.querySelector('button');
    const alert = box.querySelector('[role=alert]');
    const target = box.querySelector('[data-challenge]');
    let current;
    let id;
    let ready = false;
    let sending = false;
    const fail = () => {
      if (sending || box.disposeChallenge !== current) return true;
      ready = false;
      alert.textContent = box.dataset.error;
      retry.hidden = false;
      return true;
    };
    const submit = event => {
      if (!ready || sending) {
        event.preventDefault();
        event.stopImmediatePropagation();
        if (!sending) alert.textContent = box.dataset.error;
        return;
      }
      sending = true;
    };
    form.addEventListener('submit', submit, true);
    box.disposeChallenge = () => {
      form.removeEventListener('submit', submit, true);
      delete box.disposeChallenge;
      if (id !== undefined) window.turnstile.remove(id);
    };
    current = box.disposeChallenge;
    retry.onclick = () => {
      if (sending) return;
      current();
      initChallenges(form);
    };
    retry.hidden = true;
    alert.textContent = '';
    loadApi().then(api => {
      if (!box.isConnected || box.disposeChallenge !== current) return;
      id = api.render(target, {
        sitekey: box.dataset.sitekey,
        action: box.dataset.turnstile,
        language: box.dataset.language,
        theme: 'dark',
        appearance: 'interaction-only',
        size: form.clientWidth < 300 ? 'compact' : 'flexible',
        retry: 'never',
        'refresh-expired': 'manual',
        callback: () => {
          if (sending || box.disposeChallenge !== current) return;
          ready = true;
          retry.hidden = true;
          alert.textContent = '';
        },
        'expired-callback': fail,
        'timeout-callback': fail,
        'error-callback': fail,
      });
    }).catch(fail);
  });
}
