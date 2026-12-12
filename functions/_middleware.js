// Canonical-host middleware. Cloudflare Pages `_redirects` sources are
// path-based only, so the *.pages.dev origin cannot be redirected from that
// file; this middleware is the in-repo equivalent. It 301s the production
// alias onto the apex, preserving path and query, and deliberately matches
// ONLY the exact production hostname so hashed preview deployments
// (<hash>.horowitz-law.pages.dev) keep working for review.
//
// Scope: public/_routes.json limits Functions to /api/subscribe and /mcp, so this
// middleware now runs only on those routes. It used to run on every request on
// every host, which made each page, image, font and script fetch a billed
// Functions invocation and pushed the account past the free plan's 100,000
// requests a day. Static pages on the pages.dev alias are no longer redirected;
// _headers marks that host noindex and every page carries rel=canonical. Adding
// a route to _routes.json brings this middleware back in front of it.
export async function onRequest(context) {
  const url = new URL(context.request.url);
  if (url.hostname === "horowitz-law.pages.dev") {
    url.hostname = "horowitz.law";
    return Response.redirect(url.toString(), 301);
  }
  return context.next();
}
