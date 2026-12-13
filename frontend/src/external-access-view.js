import { escapeHtml as e, escapeAttr as a } from './utils.js';
import { t } from './i18n.js';
import { externalAccessText } from './external-access-copy.js';
import { createExternalAccessState, externalAccessLoaded } from './external-access-model.js';
import { localizeMarkup } from './language-view.js';
import { patchSettingsSave } from './settings-save.js';

export function externalAccessView(ctx) {
  const state = ctx.state.externalAccess || createExternalAccessState(''), say = key => externalAccessText(ctx.language, key);
  const loaded = externalAccessLoaded(state);
  const error = state.error ? say(state.error.key) + (state.error.detail ? ' ' + state.error.detail : '') : '';
  const status = state.saving ? say('saving') : state.loading ? say('loading') : '';
  return '<section class="settings-group external-access-settings" data-external-access data-external-source="' + a(state.source) +
    '" data-external-loaded="' + loaded + '" aria-labelledby="settings-external-access" aria-busy="' + Boolean(state.loading || state.saving) + '">' +
    '<header><h2 id="settings-external-access">' + e(say('title')) + '</h2><span class="settings-behavior">' + e(t(ctx.language, 'settingsOnSave')) + '</span></header>' +
    // Until the saved value is known the switch is not shown: an "off" that was only a guess could hide that access is on.
    (loaded ? '<label class="setting-switch"><span><strong>' + e(say('enable')) + '</strong></span><input type="checkbox" name="runtime.external_access.mcp_enabled"' +
      ' data-external-access-field aria-describedby="external-access-scope external-access-connect"' + (state.draft === true ? ' checked' : '') +
      (state.saving ? ' disabled' : '') + ' /><i class="switch-track" aria-hidden="true"><b></b></i></label>' : '') +
    '<p class="runtime-note" id="external-access-scope">' + e(say('scope')) + '</p>' +
    '<p class="runtime-note" id="external-access-connect">' + e(say('connect')) + '<code>' + e(say('command')) + '</code></p>' +
    // Like the runtime section: announce the first read, then leave save results to the save bar.
    '<p class="runtime-status" role="status" aria-live="' + (loaded ? 'off' : 'polite') + '">' + e(status) + '</p>' +
    '<p class="runtime-error" role="alert"' + (error ? '' : ' hidden') + '>' + e(error) + '</p>' +
    (loaded ? '' : '<div class="runtime-actions"><button type="button" class="button" data-external-access-reload' +
      (state.loading ? ' disabled' : '') + '>' + e(say('reload')) + '</button></div>') + '</section>';
}

export function patchExternalAccess(root, ctx) {
  const host = root?.querySelector('[data-external-access]'), state = ctx.state.externalAccess;
  if (!host || !state) return false;
  const markup = externalAccessView(ctx), loaded = String(externalAccessLoaded(state));
  // Another backend or the first value read changes which controls exist; otherwise patch in place to keep focus.
  if (host.dataset.externalSource !== state.source || host.dataset.externalLoaded !== loaded) {
    const template = host.ownerDocument.createElement('template'); template.innerHTML = markup;
    host.replaceChildren(...template.content.firstElementChild.childNodes);
    host.dataset.externalSource = state.source; host.dataset.externalLoaded = loaded;
  } else localizeMarkup(host, markup);
  const saving = Boolean(state.saving || ctx.state.settingsSaving);
  host.querySelectorAll('.runtime-error').forEach(node => { node.hidden = !state.error; });
  const input = host.querySelector('[data-external-access-field]');
  if (input) { input.checked = state.draft === true; input.disabled = saving; }
  const reload = host.querySelector('[data-external-access-reload]');
  if (reload) reload.disabled = Boolean(state.loading || saving);
  host.setAttribute('aria-busy', String(state.loading || state.saving));
  patchSettingsSave(root, ctx);
  return true;
}
