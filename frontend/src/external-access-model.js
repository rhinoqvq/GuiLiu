// Settings → External AI access: the one switch the GuiLiu MCP server reads from the runtime settings file before every
// tool call. Saved through the runtime settings API like the other backend settings, but on its own, so a problem with
// another runtime field never hides or blocks it.
export const createExternalAccessState = source => ({ source, saved: null, draft: null, loading: false, saving: false,
  error: null, attempted: false });
export const externalAccessLoaded = state => typeof state?.saved === 'boolean';
export const externalAccessDirty = state => externalAccessLoaded(state) && state.draft !== state.saved;
const plainObject = value => Boolean(value) && typeof value === 'object' && !Array.isArray(value);

export function readExternalAccess(response) {
  const settings = response?.result?.settings;
  if (response?.success !== true || !plainObject(settings) || settings.schema_version !== 1) throw new Error('invalidResponse');
  // A backend from before this switch has no such group; that reads as off rather than as a broken document.
  if (!Object.hasOwn(settings, 'external_access')) return false;
  const group = settings.external_access;
  if (!plainObject(group)) throw new Error('invalidResponse');
  if (!Object.hasOwn(group, 'mcp_enabled')) return false;
  if (typeof group.mcp_enabled !== 'boolean') throw new Error('invalidResponse');
  return group.mcp_enabled;
}

export const externalAccessPatch = enabled => ({ external_access: { mcp_enabled: enabled } });
