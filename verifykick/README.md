# VerifyKick — Red cog

Automatically kicks human members who have none of the configured verification roles after a configurable wait from 1 minute to 365 days.
Settings are separate for each server and survive restarts. Enforcement starts disabled.

## Install

Requires Red 3.5+ with the Server Members Intent enabled in the Discord Developer
Portal and in the bot. Give the bot Kick Members and position its highest role
above the members it needs to kick. Optional notifications require View Channel
and Send Messages in the selected channel.

This folder is the `verifykick` cog package. Its layout is:

```text
verifykick/
├── tests/
├── README.md
├── __init__.py
├── info.json
├── policy.py
└── verifykick.py
```

## Configure

Server administrators can use:

```text
[p]verifykickset roles @Member @Verified
[p]verifykickset time 5d
[p]verifykickset channel #mod-log
[p]verifykickset settings
[p]verifykickset enable
[p]verifykickset preview
```

- `verifykickset time 3m`, `time 1h`, and `time 5d` set minutes, hours, and days.
  Use a positive whole number and one unit (`m`, `h`, or `d`, case-insensitive).
  The default is 7 days. The old `verifykickset days 7` command still works.
  Existing day-based settings and deadlines are preserved when updating.
- `verifykickset channel` without a channel turns notifications off.
- `verifykickset disable` stops enforcement.
- Changing the role or waiting period disables enforcement. Enable again to start a fresh grace period.
- Repeating `enable` while already enabled does not reset deadlines.

## Behavior

Checks run every 30 seconds, so kicks can occur up to approximately 30 seconds
after the deadline (longer during outages or Discord rate limits). The countdown
starts at the later of the server join date and the most recent enable time.
Existing members therefore get a full grace period. Deadlines survive bot restarts;
overdue members can be kicked when the bot comes back online.

Bots, the server owner, administrators, and members at or above the bot's highest
role are skipped. Missing join dates are skipped. If any configured role is deleted, kicks pause until the accepted roles are configured again. Roles are refreshed before each kick. Like all
Discord moderation actions, a role update racing the kick cannot be made atomic.

Having ANY accepted role prevents a kick. Members are eligible only if they have
NONE of the accepted roles when their deadline passes. Losing all accepted roles
after the deadline makes them eligible at the next check.

`verifykickset roles @Member @Verified` replaces the entire accepted list.
The old `verifykickset role` command remains an alias and accepts multiple roles.
Existing single-role settings continue working without resetting deadlines.
Changing the list disables enforcement; run `verifykickset enable` afterward.
Kicks include an audit-log reason. Optional channel notices name the member and
ID, required role, and waiting period without pinging anyone. Notices are sent
only after successful kicks; failed kicks or notices are logged to Red's logs.
Failed notices are not retried. Removal DMs are optional and disabled by default.

`preview` counts currently eligible members without kicking them; it does not pause
the automatic checker. No member-specific data is stored.


## Instant channel kicks

Use this independent rule to kick members as soon as they post in a specified
text channel without any exempt role. There is no waiting period or join-age
requirement. Configure roles first, then activate the channel:

```text
[p]verifykickset instant roles @Member @Verified
[p]verifykickset instant channel #verification-trap
[p]verifykickset settings
```

Having ANY listed exempt role prevents a kick. The list is separate from the
timed verification roles. `instant roles` replaces the entire list and deactivates
the channel rule; set `instant channel` again to reactivate it.

`[p]verifykickset instant disable` stops this rule. The normal `enable` and
`disable` commands affect only timed kicks. Both rules start disabled on a new
installation; existing timed settings are unchanged by this update.

The bot needs Kick Members, View Channel, the guild message intent, and a higher
role than the accounts it should kick. This rule reacts to new messages in the
exact configured text channel, including attachment-only posts. It does not scan
old messages or include threads. Message content is not inspected. Bot accounts
are eligible too; the bot itself, webhooks, the server owner, administrators, and
members at or above the bot's highest role are excluded. Any deleted exempt role
pauses the rule until the list is configured again.

Roles are refreshed before kicking. Enforcement happens when Discord delivers the
message, subject to network latency and rate limits. Messages are not deleted.
Successful kicks include an audit-log reason and, if configured with
`verifykickset channel`, a notification. Failed kicks and notices are logged.


## Optional removal DMs

Paimon can send a custom DM after a successful verification kick (both timed and
instant channel kicks). DMs start disabled. Set your message, then enable them:

```text
[p]verifykickset dm message You were removed because you did not finish verification. Please rejoin and complete verification to stay in the server.
[p]verifykickset dm toggle true
```

Use `[p]verifykickset dm toggle false` to stop DMs while keeping the saved message.
Use `[p]verifykickset dm` to view the toggle and saved message. Messages are sent
exactly as configured, with no placeholders, and can contain up to 1800 characters.
This setting is separate for each server and does not reset verification deadlines.

DMs are attempted only after a kick succeeds. Discord may block delivery, especially
when the bot and user no longer share a server. Failed DMs are logged and do not
prevent kicks or channel notifications. No DM is sent for failed kicks or previews.
