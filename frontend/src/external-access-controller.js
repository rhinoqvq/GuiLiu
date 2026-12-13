import { createExternalAccessState, externalAccessDirty, externalAccessLoaded, externalAccessPatch, readExternalAccess } from './external-access-model.js';
import { patchExternalAccess } from './external-access-view.js';

// The switch is a draft until the page's one save bar saves it, like the runtime settings; the MCP server rereads the
// file on every call, so a saved change needs no restart.
export function createExternalAccessController({ state, api, source, context, root = () => document }) {
  const scopes = new Map(), mounted = new WeakSet();
  let host;
  function activate() {
    const key = source();
    if (!scopes.has(key)) scopes.set(key, createExternalAccessState(key));
    state.externalAccess = scopes.get(key);
    return state.externalAccess;
  }
  function patch() {
    if (state.route !== 'settings') return false;
    activate();
    return patchExternalAccess(root(), context());
  }
  function update(current) { if (current === state.externalAccess && current.source === source()) patch(); }
  function failure(error, write = false) {
    const key = error.message === 'invalidResponse' ? 'invalidResponse' : ({ 404: 'missing', 409: 'busy', 422: 'invalid', 503: 'unavailable' })[error.status]
      || (write ? 'saveFailed' : 'loadFailed');
    return { key, detail: key === 'invalidResponse' ? '' : String(error.message || '').slice(0, 1500) };
  }
  async function load() {
    const current = activate();
    if (state.settingsSaving || current.loading || current.saving || externalAccessDirty(current)) return false;
    current.loading = true; current.attempted = true; current.error = null; update(current);
    const before = current.draft;
    try {
      const saved = readExternalAccess(await api.getRuntimeSettings(current.source));
      // A switch flipped while the read was under way stays as the user left it.
      if (current.draft === before) current.draft = saved;
      current.saved = saved;
      return true;
    } catch (error) { current.error = failure(error); return false; }
    finally { current.loading = false; update(current); }
  }
  function edit(value) {
    const current = activate();
    if (state.settingsSaving || current.saving || !externalAccessLoaded(current) || typeof value !== 'boolean') return;
    current.draft = value; current.error = null; update(current);
  }
  async function save() {
    const current = activate();
    if (!externalAccessLoaded(current) || current.saving || current.loading) return false;
    if (!externalAccessDirty(current)) return true;
    const wanted = current.draft;
    current.saving = true; current.error = null; update(current);
    try {
      const saved = readExternalAccess(await api.patchRuntimeSettings(externalAccessPatch(wanted), current.source));
      // The reply is what the file now holds; a backend that dropped the group has not saved the switch.
      if (saved !== wanted) throw new Error('invalidResponse');
      current.saved = saved;
      return true;
    } catch (error) { current.error = failure(error, true); return false; }
    finally { current.saving = false; update(current); }
  }
  function discard() {
    const current = activate();
    if (state.settingsSaving || !externalAccessLoaded(current) || current.loading || current.saving) return;
    current.draft = current.saved; current.error = null; update(current);
  }
  function mount() {
    if (state.route !== 'settings') { host = null; return; }
    const current = activate(), next = root().querySelector('[data-external-access]');
    const entered = next !== host; host = next;
    if (!host) return;
    if (!mounted.has(host)) {
      mounted.add(host);
      // Take the value on 'input' too: the page's own input handler repaints this block right after, from the draft.
      const input = event => { if (event.target.matches('[data-external-access-field]')) edit(event.target.checked); };
      host.addEventListener('input', input); host.addEventListener('change', input);
      host.addEventListener('click', event => {
        if (event.target.closest('[data-external-access-reload]')) void load();
      });
    }
    patch();
    if ((entered || !current.attempted) && !externalAccessDirty(current) && !current.saving) void load();
  }
  activate();
  return { activate, load, save, edit, discard, mount, patch };
}
