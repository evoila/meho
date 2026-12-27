// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 evoila Group
//
// Reads one JSON answer for the estate map. Every answer but a good one is an
// error, so that a caller never takes a refusal for an empty list.

const LIMIT_MS = 20000;

export class NotFound extends Error {}
export class TenantChanged extends Error {}
export class NotAllowed extends Error {}
export class BadQuestion extends Error {}
// `signIn` is where the server wants the browser to go, if it said so.
export class SignedOut extends Error {
  constructor(signIn = null) {
    super("the session ended");
    this.signIn = signIn;
  }
}

// `signal` can stop the request.
export async function askServer(path, query, signal) {
  const limit = AbortSignal.timeout(LIMIT_MS);
  // With HX-Request an ended session answers 204 and says where to sign in.
  // Meho-Tenant is the tenant this page was made for.
  const answer = await fetch(`${path}?${new URLSearchParams(query)}`, {
    headers: {
      "HX-Request": "true",
      Accept: "application/json",
      "Meho-Tenant": document.body.dataset.mehoTenant || "",
    },
    credentials: "same-origin",
    // No good answer is a redirect: it leads to a sign-in page.
    redirect: "manual",
    signal: signal ? AbortSignal.any([signal, limit]) : limit,
  });
  const signIn = answer.headers.get("HX-Redirect");
  if (answer.status === 204 && signIn) throw new SignedOut(signIn);
  if (answer.status === 401 || answer.type === "opaqueredirect" || answer.redirected) {
    throw new SignedOut();
  }
  if (answer.status === 403) throw new NotAllowed("the server refused");
  if (answer.status === 409 && answer.headers.get("x-meho-tenant-changed")) {
    window.mehoPageTenant?.probeTenantChanged?.();
    throw new TenantChanged("the tenant changed");
  }
  if (answer.status === 404) throw new NotFound("the server does not know it");
  if (answer.status === 422) throw new BadQuestion("the server does not take this question");
  if (answer.status !== 200) throw new Error(`the server answered ${answer.status}`);
  // A page instead of data: something in front of MEHO asks for a sign-in.
  const type = answer.headers.get("Content-Type") || "";
  if (!type.startsWith("application/json")) throw new SignedOut();
  return answer.json();
}

// For something the person asked for. Gives null when the session ended: the
// browser goes to the sign-in page.
export async function readJson(path, query, signal) {
  try {
    return await askServer(path, query, signal);
  } catch (error) {
    if (!(error instanceof SignedOut) || !error.signIn) throw error;
    window.location.assign(error.signIn);
    return null;
  }
}
