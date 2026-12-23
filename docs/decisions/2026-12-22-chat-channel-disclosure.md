# What MEHO may tell a shared chat channel (decision)

**Status:** proposed; approved by the project owner with the merge of its
pull request
**Date:** 2026-12-22
**Amends:** [Approval notifications go through web push](2026-11-15-approval-notifications-through-web-push.md)

## The decision in short

- **What changes.** The web push decision did not choose chat messages,
  because everyone in a channel sees them. That reason still holds for
  anything about a request. This decision allows one notice that says
  nothing about a request. Web push stays as it is.
- **What the notice says.** Two things and nothing else: the words "An
  approval waits", and a link to the approvals page
  (`<BACKPLANE_URL>/ui/approvals`).
- **A test message says it is a test.** A tenant admin can send one to a
  saved channel. It has a fixed text ("Test message from MEHO: this channel
  can get approval notices.") and the same link, and nothing else.
- **A tenant admin decides if, not what.** The tenant admin turns the
  notice on for a channel of their tenant. They cannot add a field, and
  there is no setting for more detail. More detail needs a new decision.
- **Nobody approves in chat.** The notice has no approve or reject button
  and MEHO reads no reply. A person opens the link, signs in, and decides
  on the approvals page. Who may approve does not change.
- **Three products.** Slack, Teams Workflows and Mattermost. There is no
  generic webhook.

## Who sees it

A shared channel is not one person's device. The notice is readable by:

- everyone in the channel, also guests and people who may not approve,
  and everyone who joins later and reads the history;
- the chat provider (Slack, Microsoft, or whoever runs the Mattermost
  server), and every app and export the provider or the workspace admin
  allows. Unlike web push, the message is not encrypted for the reader.

So these people learn that this MEHO exists, its address, and when an
approval waits. The tenant admin accepts this when they turn the notice
on. Opening the link still needs the network path to MEHO and a sign-in.

## What is never in the notice

The operation, its parameters, its preview, a secret, the target, the name
of a person or an agent, the reason, the result of the decision, the
request id, the tenant name, and any audit data. The link goes to the
page, not to one request.

## The webhook address is a secret

Who has the address of an incoming webhook can post to the channel. So:

- MEHO never shows it in an error, a log line, a trace, an approval card
  or an audit row. The text rule `url_secret` hides it wherever it turns
  up.
- MEHO sends only to an address that passes a strict check, and runs the
  same check at save, edit, test and send. The host name and port must be
  approved, the connection is `https` with a checked certificate, a name
  that does not resolve is refused, and a redirect is not followed.
- A private address is possible only for a Mattermost server that the
  customer runs, and only in a range that was opened for it. MEHO's own
  server and cluster and the cloud metadata services are never reachable
  this way.
- The retired Teams addresses are refused with a text that says what to do:
  the Office 365 connector addresses (`webhook.office.com`), and the
  `logic.azure.com` flow addresses that
  [Microsoft stopped on 30 November 2025](https://learn.microsoft.com/en-us/troubleshoot/power-platform/power-automate/flow-run-issues/triggers-troubleshoot).

The rules are described in [chatops.md](../codebase/chatops.md).

## Other options we did not choose

- **The tenant name or the request id in the notice.** Web push has both,
  but it reaches one person. In a channel they tell guests and the
  provider which customer is busy, and they help nobody to decide.
- **A setting for more detail.** One wrong click would show targets and
  parameters to a whole channel and to its history.
- **Approve buttons in chat.** The chat account of a person is not their
  MEHO sign-in, and the approval would not go through MEHO's own check of
  who may approve.
- **A generic webhook.** MEHO could not check the form of the address, and
  it would be an open way to send requests from inside the network.

## Limits we accept

- A person can still paste more into the channel by hand. MEHO cannot
  stop that.
- Each provider keeps the notice as long as its own rules say. MEHO cannot
  delete it.
- The notice does not say when the approval was decided. The approvals
  page does.
