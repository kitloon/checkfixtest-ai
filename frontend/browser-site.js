export function browserWebsite(target) {
  if (!target) return '';
  let url;
  try { url = new URL(target); } catch { return target; }
  // QA Pilot's bundled demo and test fixtures share the workspace origin.
  const bundled = url.pathname === '/demo' || url.pathname === '/test-system' || url.pathname.startsWith('/test-system/');
  if (url.origin === location.origin && bundled) {
    return target;
  }
  return url.origin + '/';
}

export function browserTargetForSave(value, previous) {
  // Keep the stored URL for existing retest plans when the website itself hasn't changed.
  return value.replace(/\/$/, '') === browserWebsite(previous).replace(/\/$/, '') ? previous || '' : value;
}
