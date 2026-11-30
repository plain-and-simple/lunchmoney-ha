# Worklog

## 2026-11-30 — Links to each card's benefits page (0.3.1)

### Decisions and why

**A link on the card's device, not a new entity.** Home Assistant has no link
entity, and a sensor whose state is a URL clutters the entity list and records
a pointless history. The device's `configuration_url` gives a built-in "Visit"
button next to the balance and benefit sensors. Every benefit sensor also has a
`benefits_url` attribute for dashboards and notifications.

**The issuer's public card page.** It lists current benefits without a login.
The in-account benefits pages are more complete but need a login and differ by
issuer. Custom cards can set `benefits_url` in the file.

**Untracking a card clears its link.** The link arrives through the benefit
sensors' device info, so removing those sensors would otherwise leave it
behind. Sensor setup clears the link on every account that isn't tracked.

### Open items

- The URLs come from issuer-limited search results; the issuer sites are blocked
  from the build container. Click a few after release to confirm.

## 2026-11-30 — 15 ready-made cards, fees in the dropdown (0.3.0)

### Decisions and why

**Southwest Priority removed.** Its $75 travel credit ended on Dec 31, 2025.
The card was written from memory and the user caught it. What is left (7,500
anniversary points, bags, upgrades) has no dollar amount that can expire unused.
Anyone who picked it sees it in `missing_cards` until they set it to Not tracked.

**Every card is checked against an issuer source** and has a "Checked
2026-11-30" line in its file. Issuer sites are blocked from the build
container, so verification was web search limited to issuer domains
(americanexpress.com, chase.com, capitalone.com, citi.com, delta.com,
hilton.com, marriott.com) plus recent third-party sources. Corrections found:
Sapphire Preferred's hotel credit is $100, not $50 (since June 15, 2026). Amex
Gold dining partners are now Grubhub/Seamless, Cheesecake Factory, Five Guys,
Buffalo Wild Wings and Wonder; Goldbelly and Wine.com are gone.

**The 15 are the most popular cards that have credits that reset.** No-credit
cards (Freedom Unlimited, Double Cash, Active Cash) would only be empty dropdown
entries. Gold and Sapphire Preferred count towards the 15.

**Left out on purpose**, each explained in its file: spend-unlocked credits
(Delta Gold flight credit, United $100 travel credit), set-and-forget
memberships whose charges look like ordinary spending (Uber One, Walmart+),
in-app promos (DoorDash), per-stay credits (Waldorf/Conrad), TravelBank cash
(United Avis), one-off 2026 credits, and Global Entry credits.

**`annual_fee` and `month_amounts` added to the card format.** The fee is shown
in the dropdown ("Amex Gold ($325/yr)", "(no annual fee)") because people know
cards by it. `month_amounts` exists for Platinum's Uber Cash ($15, $35 in
December); the sensor's `amount` attribute is now the period's amount.

### Open items

- Credit descriptors (`credit_names`) are best guesses; issuers don't publish
  them. Credit-only benefits (Reserve travel, Brilliant dining, Aspire resort)
  need confirming against a real statement.
- CLEAR+ is $209 on some Amex pages and $219 on others; $209 is used.
- `disney`, `uber` and `hilton` also match spending that doesn't qualify
  (Disney parks, Uber Eats for rideshare credits, a Hilton gift shop).

## 2026-11-30 — Benefits validation fixes (0.2.1)

Fixes from validating 0.2.0 against a real budget.

### Decisions and why

**Duplicates are dropped on (date, amount, card, normalised payee).** One Dunkin'
purchase was imported twice in two separate months, with different transaction
ids, so the id check alone missed it. Dropping can only under-count, which shows
as "unused" — a nudge, never a missed deadline. Dropped rows are listed in
`duplicates_ignored` so a real second identical purchase is visible.

**Text is normalised on both sides** (lower-case, punctuation to spaces), and
patterns are also tried with spaces removed. Truncation is handled by short
catalog stems rather than fuzzy matching: Southwest is now `southwes`, so the
award-ticket taxes posting as "SOUTHWES 5262…" count. Amex `cheesecake factory`
became `cheesecake` for the same reason.

**Each sensor lists what it counted.** `transactions` (date, payee, amount,
`purchase`/`credit`), `counted_by`, and `duplicates_ignored`, capped at 25 rows
because attributes are stored on every state change. That makes a wrong period
start or a missed merchant visible without opening Lunch Money.

**Anniversaries are checked against the last annual fee.** Card-year cards now
fetch ~400 days back so last year's fee is in range. A saved date more than 7
days from the fee's posting date is a `mismatch`: an attribute, a Repairs
notice that clears itself once fixed, and a ⚠️ line on the anniversary screen,
which also pre-fills the fee date when nothing is saved. 7 days rather than a
month, because a 19-day-off placeholder (Oct 20 vs a fee on Oct 1) still
shifted the period and a looser tolerance would have let it through.

### Open items

- The tolerance will flag issuers that post the fee a few weeks after the
  anniversary. The notice says "check", and saving the fee date clears it.
- Duplicate detection would merge two genuinely identical purchases on one day.

## 2026-11-29 — Card benefits move into the UI (beta)

Card benefits are now set up from screens, not a file. After the token step, a
new optional screen lists every credit card account with a dropdown of known
cards. Existing users find the same screen under **Configure → Card benefits
(beta)**; Configure is now a menu, and the old options form is its "settings"
step. Choices are stored in the entry's options (`benefit_cards`: account key →
card id, `benefit_anniversaries`: account key → "MM-DD", plus the two windows).
Everything says "beta", in the screens and in the README.

### Decisions and why

**The file only defines cards; the screen assigns them.** `lunchmoney_benefits.yaml`
is now optional and only needed for a card missing from `catalog/`. Its cards
appear in the same dropdown, marked "(your file)". A file entry whose `id`
matches a shipped card starts from that card, so `skip:` or one corrected
benefit is enough to fix a shipped definition.

**Account names are the field labels.** The fields are the user's own
accounts, so there is nothing to translate; the label is the friendly name plus
the last four digits (and the account key if two still collide).

**Guess once, then respect the answer.** Cards are pre-selected only until the
screen has been saved once. Saving stores `benefit_cards` even when empty, so
an account deliberately left on "Not tracked" is not re-guessed on every visit.
Guessing errs towards no answer: all of a card's name words must match, the
institution must match when listed, and an exclude word (e.g. "delta" for
Gold) always wins.

**Card keys are `<account key>_<card id>`.** That keeps entity unique ids
stable, and lets two accounts hold the same card (a partner's Gold).

**The benefits step can never fail setup.** Any error preparing it — accounts,
definitions, or something unexpected — logs and finishes setup without it.

**Duplicate transaction rows are dropped by id.** Found by a test: the same row
returned twice would push a $4.10 Dunkin' spend past a $7 credit.

### Open items

- Added Southwest Rapid Rewards Priority ($75 card-year travel credit). The
  $99 Southwest Plus card is deliberately not in the catalog: it has no dollar
  credit that resets, so there is nothing to track. Problems go to
  help@plainandsimple.app, linked from the screens and the README.
- More ready-made cards (requested).
- The anniversary date picker shows a full date; only month and day are kept.
- The earlier open items still apply: the transactions request shape is
  unverified against Lunch Money, pending transactions are not counted, and
  none of this has run against a live Home Assistant.

## 2026-11-29 — Card benefit tracking

Added opt-in tracking of card credits that reset on a schedule (Uber Cash,
dining credits, Resy, card-year hotel credits). A `lunchmoney_benefits.yaml` in
the Home Assistant config folder turned it on (superseded by the UI setup
above). It adds a status sensor per
benefit on the card's own device, plus two hub sensors: **Benefits due soon**
(unused, expiring within 30 days) and **Benefits: hurry up** (within 5 days).
Ready-made definitions for Amex Gold and Chase Sapphire Preferred ship in
`catalog/`.

### Decisions and why

**The integration ships logic, not a list of every card.** Each user describes
their own cards; the catalog is a convenience anyone can add to with a PR. That
keeps this from becoming a benefits database someone has to maintain.

**`benefits.py` imports nothing from Home Assistant.** Config parsing, periods
and matching are plain Python over plain data, so they test in milliseconds and
can be lifted into a script, a GitHub Action or a web demo unchanged.

**A second coordinator, on a 3-hour interval.** Balances are worth polling
every few minutes; benefit usage is not, and a year of one card's transactions
is a heavier request. Keeping them apart also means a broken benefits file or
a failing transactions call leaves balances untouched. Both have tests.

**Transactions are fetched per card, filtered server-side.** Only the accounts
named in the file are requested, back to the start of the oldest open period.
Paged with a 10-page hard stop.

**Spending and credits are compared, not added.** A $15 ride and the $10 credit
it earned are the same use seen from both sides. The larger of the two counts,
capped at the benefit amount.

**Account matching is exact, ignoring case.** It matches against name, display
name, the institution + name label, or the last four digits. A substring match
would let "Gold" grab "Gold Delta SkyMiles". Unmatched cards still get sensors
(reported unused, `account_matched: false`) and are listed in
`unmatched_cards`, so a typo is visible.

**`days_left` counts today.** The last day of a period reads 1, not 0, and
`hurry_days: 5` means the final five calendar days.

**The file is re-read on every refresh.** Edits take effect on the next check
or a press of **Refresh from banks**. A newly created file still needs a reload,
because the coordinator is only built when the file exists at setup.

### Open items

- The transactions request shape (`/transactions` with `start_date`,
  `end_date`, `plaid_account_id` / `manual_account_id` / `asset_id`, `limit`,
  `offset`, `has_more`) is written from memory of Lunch Money's docs; the docs
  and mock server were unreachable from the build environment. Check with
  `scripts/live_check.py` against the mock server before release.
- Pending transactions are not requested, so a credit that has not posted yet
  is not counted.
- Catalog benefit amounts and merchant names are as published in late 2026 and
  unverified against a live statement. The Sapphire `chase travel` merchant
  also matches flights; the statement credit name is the reliable signal.
- Benefits are left out of diagnostics for now, so the README's "what is kept"
  list stays accurate.
- Not tested against a live Home Assistant instance.

## 2026-07-28 — A core-only freshness table

Added a plain Markdown card to `dashboards/SETUP.md` — account name and the
moment its balance was last known to be correct, ordered by that timestamp — plus
a pointer from the README to `dashboards/`, which nothing linked to before. No
integration code was touched.

### Decisions and why

**It selects on `device_class: timestamp` rather than the `_last_updated$`
suffix.** `last_updated` is the only per-account sensor carrying that device
class, so one filter lands on exactly one sensor per account and steps over the
balance sensors, the connection sensors and the three budget totals at the same
time. No `device_entities(device_id(...))` hop, and it survives a user renaming
their entity ids — which the suffix match does not.

**First card here that needs no HACS frontend plugin.** Everything in
`lunch-money.yaml` that renders account data is `auto-entities` or Mushroom.
Freshness is the view people want first, and two plugin installs is a steep floor
to put in front of it.

**The timestamp sensor's state is read directly, rather than `last_changed`.**
The state *is* `balance_as_of`, so it answers "when was this balance correct"
instead of "when did Home Assistant last see this number move" — very different
answers for an account whose balance happens to be flat.

### Open items

- The `balance_as_of`-as-attribute idea below is weaker than it was. This card
  reaches the timestamp with no `device_id` hop and no per-state-change attribute
  cost, so the hop is now only a cost in the `auto-entities` views.
- Untested against a live instance, like the rest of `dashboards/`.

## 2026-07-26 — Dashboards

Added `dashboards/lunch-money.yaml` and `dashboards/SETUP.md`. No integration
code was touched.

### Two views

- **Stale data** — every account whose `last_updated` is older than an
  adjustable threshold, most stale first, colour-coded, with a red badge on
  Plaid accounts whose bank link is broken.
- **Groups** — accounts sectioned by `account_type` (credit cards, banking,
  investments, loans, property), with a per-group total, plus a label-driven
  section for groupings that do not follow type.

### Decisions and why

**Built on `auto-entities` + Mushroom, not a custom card.** A HACS repository
declares a single category, so shipping a Lovelace card would need a second
repo, its own JS build, and a separate install step per user. The two plugins
already cover it.

**Grouping reads the `account_type` attribute rather than a group helper.**
Group helpers give one combined *state* with hand-maintained membership — wrong
shape for a list, and stale the moment a card is added. The attribute filter
self-maintains.

**HA Labels for non-type groupings**, over group helpers: UI-managed, an entity
can hold several, and the same label works in automations.

**Both views are driven off the balance sensors**, hopping to the timestamp
sensor via `device_entities(device_id(...))`. All the grouping metadata lives on
the balance sensor (`sensor.py:103-112`); `last_updated` carries none. Entities
are selected on the `source` attribute — unique to per-account balance sensors —
so no entity id or budget name is hard-coded anywhere.

**Never-updated accounts sort as most stale** rather than being filtered out.

### Open items

- Templates are untested against a live instance. `auto-entities`' template
  parser is the likely source of any breakage.
- If the templates prove awkward, the cheap fix is on the integration side:
  adding `balance_as_of` to the balance sensor's attributes would remove the
  `device_entities` / `device_id` hop from the stale view entirely. Deliberately
  not done yet — it is a real attribute-storage cost per state change, and worth
  paying only if the current approach actually hurts.
