// Lets Node load browser modules that import each other as "/static/js/x.js" (the URL the
// browser uses): those paths are mapped to app/static/js on disk. Used by room.test.mjs.
export async function resolve(specifier, context, nextResolve) {
  if (specifier.startsWith("/static/js/")) {
    return nextResolve(new URL("../../app" + specifier, import.meta.url).href, context);
  }
  return nextResolve(specifier, context);
}
