/** Links that come from job feeds, saved data or the address bar. */

/** The URL if it is a web link; undefined for javascript:, data: and anything else. */
export function webUrl(url?: string | null): string | undefined {
  return url && /^https?:\/\//i.test(url) ? url : undefined;
}

/** A path on this site to return to after sign-in; anything pointing elsewhere becomes "/". */
export function sitePath(path: string | null): string {
  try {
    const base = "https://site.invalid";
    const url = new URL(path ?? "/", base);
    return url.origin === base ? url.pathname + url.search + url.hash : "/";
  } catch {
    return "/";
  }
}
