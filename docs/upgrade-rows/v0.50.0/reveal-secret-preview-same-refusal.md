## Note
A preview of a call with `reveal_secret: true` (`preview_operation`, `POST /api/v1/operations/preview`, `meho operation preview`) now gives the answer of the call. Outside the web console the call is refused, so the preview answers `status: "error"` with `extras.error_code: "denied"`, the reason code and text of the call's refusal (`reveal_console_only` for a person's token and a service login, `agent_reveal_refused` for an agent), `policy_verdict: "deny"`, and no request or plan. Wrong params and the rate limit come first, as for the call. On the Operations page of the web console, and without `reveal_secret`, a preview is as before. See https://github.com/evoila/meho/blob/main/docs/codebase/dispatch-request-preview.md.

## Action
Take `reveal_secret` out of the params of a preview that a script or an agent sends. No schema action.
