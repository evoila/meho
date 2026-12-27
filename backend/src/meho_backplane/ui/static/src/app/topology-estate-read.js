// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 evoila Group
//
// Reads one JSON answer for the estate map. Every answer but a good one is an
// error, so that a caller never takes a refusal for an empty list.

const LIMIT_MS = 20000;

export class NotFound extends Error {}

// Gives null when the session ended: the browser goes to the sign-in page.
export async function readJson(path, query) {
  // With HX-Request an ended session answers 204 and says where to sign in.
  // Meho-Tenant is the tenant this page was made for.
  const answer = await fetch(`${path}?${new URLSearchParams(query)}`, {
    headers: {
      "HX-Request": "true",
      Accept: "application/json",
      "Meho-Tenant": document.body.dataset.mehoTenant || "",
    },
    credentials: "same-origin",
    signal: AbortSignal.timeout(LIMIT_MS),
  });
  const signIn = answer.headers.get("HX-Redirect");
  if (answer.status === 204 && signIn) {
    window.location.assign(signIn);
    return null;
  }
  if (answer.status === 409 && answer.headers.get("x-meho-tenant-changed")) {
    window.mehoPageTenant?.probeTenantChanged?.();
    throw new Error("the tenant changed");
  }
  if (answer.status === 404) throw new NotFound("the server does not know it");
  if (answer.status !== 200) throw new Error(`the server answered ${answer.status}`);
  return answer.json();
}
