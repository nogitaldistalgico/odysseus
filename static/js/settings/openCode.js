// OpenCode proxy settings card in the Integrations panel (fork).

import { byId as el } from './dom.js';
import { postSettings as _postSettings } from './api.js';

export async function initOpenCodeSettings() {
  const urlInput = el('set-oc-url');
  const userInput = el('set-oc-user');
  const passInput = el('set-oc-pass');
  const projInput = el('set-oc-proj');
  const saveBtn = el('btn-oc-save');
  const msgEl = el('set-oc-msg');
  if (!urlInput || !saveBtn) return;

  try {
    const res = await fetch('/api/auth/settings', { credentials: 'same-origin' });
    const settings = await res.json();
    urlInput.value = settings.opencode_url || '';
    userInput.value = settings.opencode_username || 'opencode';
    passInput.value = settings.opencode_password || '';
    projInput.value = (settings.opencode_projects || []).join(', ');
  } catch (e) {
    console.error('[OpenCode] Failed to load settings:', e);
  }

  saveBtn.addEventListener('click', async () => {
    msgEl.textContent = 'Saving...';
    msgEl.style.color = 'var(--fg)';
    const payload = {
      opencode_url: urlInput.value.trim(),
      opencode_username: userInput.value.trim() || 'opencode',
      opencode_password: passInput.value.trim(),
      opencode_projects: projInput.value.split(',').map(s => s.trim()).filter(Boolean)
    };
    try {
      // postSettings checks response.ok and throws on 4xx/5xx.
      await _postSettings(payload);
      msgEl.textContent = 'Saved!';
      msgEl.style.color = '#2ea043'; // success green
      setTimeout(() => msgEl.textContent = '', 3000);
      // Force the backend proxy to reload its singleton instance
      fetch('/api/opencode-config/reload', { method: 'POST' }).catch(()=>{});
    } catch (err) {
      msgEl.textContent = 'Error: ' + err.message;
      msgEl.style.color = '#f85149';
    }
  });
}
