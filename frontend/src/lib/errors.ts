import toast from "react-hot-toast";

/** The reason to show a user: the server's own, else ours, else the fallback. */
export function errorText(err: unknown, fallback: string): string {
  const e = err as { response?: { data?: { detail?: unknown } }; name?: string; message?: string };
  const detail = e?.response?.data?.detail;
  if (typeof detail === "string" && detail) return detail;
  // A plain Error is one we threw with a readable reason (a failed job); axios and code errors are not.
  return (e?.name === "Error" && e.message) || fallback;
}

export function showError(err: unknown, fallback: string) {
  // 12 s: a stopped request names the support address and a reference, too much to read in the usual 4.
  toast.error(errorText(err, fallback), { duration: 12_000 });
}
