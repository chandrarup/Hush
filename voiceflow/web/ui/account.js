// Follow the dashboard theme choice (Midnight dark unless light was chosen).
try { if (localStorage.getItem('hush-theme') === 'light') document.documentElement.dataset.theme = 'light'; } catch (_) {}

const form = document.getElementById('account-login');
const submitButton = form.querySelector('button');
const email = document.getElementById('account-email');
const password = document.getElementById('account-password');
const signOut = document.getElementById('account-sign-out');
const connectMac = document.getElementById('account-desktop');
const status = document.getElementById('account-status');
const handoff = new URLSearchParams(window.location.hash.slice(1));
const challenge = handoff.get('challenge') || '';
const state = handoff.get('state') || '';
const port = Number(handoff.get('port'));
const hasMacRequest = /^[A-Za-z0-9_-]{43}$/.test(challenge) &&
  /^[A-Za-z0-9_-]{43}$/.test(state) && Number.isInteger(port) && port > 1023 && port <= 65535;
if (location.hash) history.replaceState(null, '', location.pathname);

function renderSession({connected, dashboard}) {
  if (connected && dashboard && !hasMacRequest) {
    location.replace('/');
    return;
  }
  document.getElementById('account-heading').textContent = connected && hasMacRequest ? 'Connect your Mac' : connected ? 'You’re signed in' : 'Sign in to Hush';
  form.hidden = connected;
  signOut.hidden = !connected;
  connectMac.hidden = !connected || !dashboard || !hasMacRequest;
  status.textContent = connected
    ? (connectMac.hidden ? 'Signed in to the Hush account preview.' : 'Allow the Hush app on this Mac to use your account for cloud dictation.')
    : 'Use the email address that received your invitation.';
}

async function sessionRequest(options) {
  const response = await fetch('/account/session', options);
  const payload = await response.json();
  if (!response.ok) throw new Error(payload.error || 'Could not reach Hush.');
  return payload;
}

connectMac.addEventListener('click', async () => {
  connectMac.disabled = true;
  status.textContent = 'Connecting your Mac…';
  try {
    const response = await fetch('/account/desktop/authorize', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({challenge}),
    });
    const result = await response.json();
    if (!response.ok) throw new Error(result.error || 'Could not connect your Mac.');
    const callback = new URL(`http://127.0.0.1:${port}/callback`);
    callback.search = new URLSearchParams({state, code: result.code}).toString();
    location.replace(callback.href);
  } catch (error) {
    status.textContent = error.message;
    connectMac.disabled = false;
  }
});

form.addEventListener('submit', async event => {
  event.preventDefault();
  submitButton.disabled = true;
  status.textContent = 'Signing in…';
  try {
    renderSession(await sessionRequest({
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({email: email.value, password: password.value}),
    }));
  } catch (error) {
    status.textContent = error.message;
  } finally {
    password.value = '';
    submitButton.disabled = false;
  }
});

signOut.addEventListener('click', async () => {
  signOut.disabled = true;
  try {
    renderSession(await sessionRequest({method: 'DELETE'}));
  } catch (error) {
    status.textContent = error.message;
  } finally {
    signOut.disabled = false;
  }
});

sessionRequest().then(renderSession).catch(error => {
  status.textContent = error.message;
});
