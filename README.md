# Lunch Money for Home Assistant

[![HACS: custom](https://img.shields.io/badge/HACS-Custom-41BDF5.svg)](https://hacs.xyz)
[![Validate](https://github.com/plain-and-simple/lunchmoney-ha/actions/workflows/validate.yml/badge.svg)](https://github.com/plain-and-simple/lunchmoney-ha/actions/workflows/validate.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)

Put your [Lunch Money](https://lunchmoney.app) balances into Home Assistant, as
real entities you can chart, template against and automate on.

Paste in an access token and every account you have — bank-linked or typed in by
hand — arrives as its own device with a balance, a "last updated" timestamp, and,
for bank-linked accounts, a connection-health sensor. On top of that you get net
worth, total assets and total liabilities for the whole budget.

No `configuration.yaml`. No REST templates. No restart to pick up a new account.

## What you get

For each account, its own device:

| Entity | What it is |
| --- | --- |
| **Balance** | The current balance, as a `monetary` sensor in the account's own currency. Charts, history and long-term statistics all work. |
| **Last updated** | When Lunch Money last knew that balance to be correct. Answers "is this number stale?" — especially useful for manual accounts. |
| **Connection** | Bank-linked accounts only. `active`, `relink`, `error`, `revoked` and friends, so you can be told when a bank link dies instead of finding out weeks later. |

And for the budget as a whole:

| Entity | What it is |
| --- | --- |
| **Net worth** | Assets minus liabilities. Credit cards and loans are subtracted, not added. |
| **Total assets** | Everything you own. |
| **Total liabilities** | Everything you owe, as a positive number. |
| **Refresh from banks** | A button that asks Lunch Money to go back out to your banks now, rather than waiting for its own schedule. |

Totals use the balance Lunch Money has already converted into your primary
currency, so a household with accounts in more than one currency still gets one
coherent number.

## Install

### 1. Add the repository to HACS

In Home Assistant, go to **HACS → ⋮ → Custom repositories**, paste

```
https://github.com/plain-and-simple/lunchmoney-ha
```

choose **Integration** as the category, and click **Add**.

### 2. Install and restart

Find **Lunch Money** in HACS, click **Download**, then restart Home Assistant.

### 3. Get an access token

In Lunch Money, open **Settings → Developers** and choose **Request new access
token**. Give it a label you will recognise later — `Home Assistant` works well —
and copy the token.

### 4. Add the integration

**Settings → Devices & services → Add integration → Lunch Money**, then paste the
token.

That is the whole setup. Your accounts appear as devices within a few seconds.

### 5. Put it on a dashboard

Every balance is an ordinary sensor, so an Entities card is enough to start:

```yaml
type: entities
title: Accounts
entities:
  - sensor.family_budget_net_worth
  - sensor.chase_checking_balance
  - sensor.pennys_visa_balance
```

Your entity IDs will differ — they are built from your own account names.

For something more finished, [`dashboards/`](dashboards/) carries a two-view
dashboard — accounts past a staleness threshold, and accounts grouped by type —
with [`SETUP.md`](dashboards/SETUP.md) explaining what it needs. That one wants
two HACS frontend plugins; the plain Markdown table documented alongside it needs
none.

## Things worth automating

**Tell me when a bank link breaks.** Lunch Money quietly stops updating a balance
when a bank needs re-authorising. The connection sensor makes that visible:

```yaml
automation:
  - alias: Lunch Money bank link needs attention
    triggers:
      - trigger: state
        entity_id: sensor.chase_checking_connection
        to:
          - relink
          - revoked
          - error
    actions:
      - action: notify.mobile_app
        data:
          message: >
            {{ trigger.to_state.attributes.friendly_name }} needs reconnecting
            in Lunch Money.
```

**Tell me when a manual balance goes stale.** Manual accounts only change when
you update them, so the timestamp is the interesting part:

```yaml
template:
  - binary_sensor:
      - name: Brokerage balance is stale
        state: >
          {{ (now() - states('sensor.fidelity_brokerage_last_updated') | as_datetime)
             .days > 30 }}
```

## Card benefits (beta)

> **Beta.** This is new. The ready-made cards and how a credit is spotted in
> your transactions may be wrong for your account. If something looks off,
> email [help@plainandsimple.app](mailto:help@plainandsimple.app).

Many credit cards give you credits that reset on a schedule — $10 of Uber every
month, $50 at Resy every half year — and anything you don't use is gone. This
integration can read your card transactions and tell you which credits are still
unused, and how long you have left.

### Turn it on

- **New setup:** after you paste your token, you're asked which card each of
  your credit card accounts is. Pick from the list, or leave everything on
  **Not tracked** to skip it.
- **Already set up:** **Settings → Devices & services → Lunch Money →
  Configure → Card benefits (beta)**.

Cards we recognise are pre-selected; check each one. The dropdown shows each
card's annual fee, e.g. "Amex Gold ($325/yr)". If a card has a credit
that resets on your card anniversary (Sapphire Preferred's hotel credit, for
example), you're asked for that date next. It's optional — the calendar year is
used until you set it.

### Cards in the list

Checked against the issuers' own pages on 2026-11-30:

| Card | Annual fee | Credits tracked |
| --- | --- | --- |
| Amex Blue Cash Everyday | $0 | Disney streaming $7/mo, Home Chef $15/mo |
| Amex Blue Cash Preferred | $95 | Disney streaming $10/mo |
| Amex Gold | $325 | Uber Cash $10/mo, dining $10/mo, Dunkin' $7/mo, Resy $50 per half year |
| Amex Platinum | $895 | Uber Cash $15/mo ($35 in Dec), digital entertainment $25/mo, Resy $100/qtr, lululemon $75/qtr, hotel $300 per half year, airline fee $200/yr, CLEAR+ $209/yr, Equinox $300/yr, Oura $200/yr |
| Capital One Venture X | $395 | Capital One Travel $300 per card year |
| Chase Sapphire Preferred | $95 | Chase Travel hotel $100 per card year |
| Chase Sapphire Reserve | $795 | Travel $300 per card year, The Edit $500/yr, dining $150 and StubHub $150 per half year, Lyft $10/mo, Peloton $10/mo |
| Citi Strata Premier | $95 | Citi Travel hotel $100/yr |
| Delta SkyMiles Gold | $150 | Delta Stays $100/yr |
| Delta SkyMiles Platinum | $350 | Delta Stays $150/yr, Resy $10/mo, rideshare $10/mo |
| Delta SkyMiles Reserve | $650 | Delta Stays $200/yr, Resy $20/mo, rideshare $10/mo |
| Hilton Honors Aspire | $550 | Resort $200 per half year, flight $50/qtr, CLEAR+ $209/yr |
| Hilton Honors Surpass | $150 | Hilton $50/qtr |
| Marriott Bonvoy Brilliant | $650 | Dining $25/mo |
| United Explorer | $150 | Instacart $10/mo, rideshare $5/mo, United Hotels $100 and JSX $100 per card year |

Only credits that reset and can be spotted in transactions are tracked. Perks
like free bags, lounge access or anniversary points aren't. Each card's file in
[`catalog/`](custom_components/lunchmoney/catalog/) says what was left out and
why.

### My card isn't in the list

Create a file called `lunchmoney_benefits.yaml` in your Home Assistant config
folder (the one with `configuration.yaml` in it) and describe the card:

```yaml
cards:
  - id: my_card                       # letters, digits, underscores
    name: My Card                     # what the dropdown shows
    annual_fee: 95                    # optional, shown in the dropdown
    benefits_url: https://example.com/my-card  # optional, the card's benefits page
    benefits:
      - key: streaming
        name: Streaming credit
        amount: 7
        resets: monthly               # monthly, quarterly, semiannual, annual, card_year
        merchants: [netflix, hulu]    # spending here counts
        credit_names: [streaming credit]  # so does a credit with this name
      - key: rides
        name: Ride credit
        amount: 15
        resets: monthly
        month_amounts: {12: 35}       # optional: a month worth a different amount
        merchants: [uber]
```

Then open **Configure → Card benefits (beta)** again. Your card is in the
dropdown, marked "(your file)". No restart needed.

To **correct a ready-made card**, use its `id` (the file name in
[`catalog/`](custom_components/lunchmoney/catalog/), e.g. `amex_gold`) and list
only what changes. A benefit with the same `key` replaces the shipped one, and
`skip: [key]` hides one:

```yaml
cards:
  - id: amex_gold
    skip: [dunkin]
```

If you describe a card others hold too, a pull request adding it to `catalog/`
gets it into everyone's list.

### What you get

| Entity | What it is |
| --- | --- |
| **One sensor per benefit**, on the card's own device | `used`, `open`, `due_soon` or `hurry`, with `remaining`, `days_left` and `period_end` attributes. |
| **Benefits due soon** | How many unused benefits expire within 30 days, with the list. |
| **Benefits: hurry up** | How many expire within 5 days, with the list. |

**Full benefits list.** Each tracked card's device has a **Visit** link to the
issuer's page for that card, and every benefit sensor has the same link in its
`benefits_url` attribute. To put it on a dashboard:

```yaml
type: button
name: Amex Gold benefits
icon: mdi:open-in-new
tap_action:
  action: url
  url_path: https://www.americanexpress.com/us/credit-cards/card/gold-card/
```

Change the two windows on the **Card benefits (beta)** screen. Benefits are
checked every 3 hours, and right away when you press **Refresh from banks**.

### How a benefit counts as used

Spending on the right card at a matching merchant, or a statement credit on
that card whose name matches `credit_names`. Matching ignores case, punctuation
and spacing, and looks at both the payee and the bank's original description,
so "FIVEGUYS #12" matches `five guys`. Bank descriptors are often cut off, so
patterns are short stems: `southwes` also catches "SOUTHWES 5262…".

Some credits can only be seen as the statement credit, because the purchase
looks like any other: Sapphire Reserve's travel credit covers any travel, and
Marriott Brilliant's dining credit any restaurant. Those count once the credit
posts, which can take a few days after the purchase.

**Duplicates.** Lunch Money sometimes imports one purchase twice. Two rows with
the same date, payee, amount and card count once, and the extra one is listed
in the sensor's `duplicates_ignored` attribute.

**Check the working.** Each benefit sensor lists what it counted this period
in its `transactions` attribute (date, payee, amount, and `purchase` or
`credit`), and `counted_by` says which of the two set the total. If a benefit
you have used still shows unused, compare that list with Lunch Money and add
the missing text to the benefit's `merchants` or `credit_names` in your file,
as above.

**Anniversaries.** For cards with a card-year credit, the sensor also shows the
`anniversary` in use, the `last_annual_fee` found in Lunch Money, and an
`anniversary_check` of `ok`, `mismatch`, `not_set` or `no_fee_found`. A
mismatch — saved date more than a week from the fee's posting date — also
raises a notice in **Settings → Repairs**. Correct it under **Configure → Card
benefits (beta)**: the anniversary screen shows the fee it found and pre-fills
that date when none is saved. Periods are recalculated as soon as you save.

### Tell me before credits expire

```yaml
automation:
  - alias: Card benefits about to expire
    triggers:
      - trigger: time
        at: "09:00:00"
    conditions:
      - condition: numeric_state
        entity_id: sensor.family_budget_benefits_hurry_up
        above: 0
    actions:
      - action: notify.mobile_app
        data:
          title: Use these credits now
          message: >
            {% for b in state_attr('sensor.family_budget_benefits_hurry_up', 'benefits') %}
            {{ b.card }} {{ b.benefit }}: ${{ b.remaining }} left, {{ b.days_left }} days
            {% endfor %}
```

## Options

**Settings → Devices & services → Lunch Money → Configure**

- **Update interval** — default 15 minutes, minimum 5. Lunch Money itself only
  syncs with your banks a few times a day, so checking more often rarely shows
  you anything new.
- **Include closed accounts** — off by default, because a closed account's
  balance never changes again.
- **API version** — leave on **Automatic**. See below.

## About the API

Lunch Money has two API generations. This integration uses **v2**, which is
current, and falls back to **v1** on its own if v2 stops responding usefully —
Lunch Money describes v2 as an open alpha that may change. Your token works with
both, so nothing is needed from you either way; the fallback is logged as a
warning so a bug report can say which path was in use.

The integration only ever *reads* your data, plus asking Lunch Money to refresh
from your banks when you press the button. It never creates, edits or deletes
anything in your budget.

Your token is stored in Home Assistant and sent only to `api.lunchmoney.dev`.
Diagnostics downloads have it redacted, along with card mask digits — but read
**Reporting a bug** below before attaching one anywhere public, because your
balances are deliberately still in there.

## Development

```bash
python3.13 -m venv .venv
.venv/bin/pip install -r requirements_test.txt
.venv/bin/pytest -q
```

The test fixtures are captured verbatim from Lunch Money's public mock server, so
the suite runs against real field names and real balance formats:

```bash
curl -H "Authorization: Bearer mocktoken123456" https://mock.lunchmoney.dev/v2/plaid_accounts
```

There is also a live check that boots a real Home Assistant against that mock
server — no real credentials involved — and proves the boot, storage and restart
paths that unit tests mock away:

```bash
./scripts/run_live_check.sh
```

## Reporting a bug

**Settings → Devices & services → Lunch Money → ⋮ → Download diagnostics** gives
you a file with most of what a bug report needs. Read it before you attach it
anywhere — a GitHub issue is public, and this file is not fully anonymous.

**Removed** — your access token, your account ID, the last four digits of each
card, and Plaid's internal identifiers.

**Kept, on purpose** — your account names, the institutions you bank with, your
balances and your credit limits.

That last part is a deliberate trade, not an oversight. Nearly every bug worth
reporting here is some version of "the number is wrong", and that is not
diagnosable without the numbers. Redacting them would mostly mean asking you for
them again.

So: it tells anyone reading where you bank and how much is in each account. If
that's fine, attach it as-is — it is by far the most useful thing you can send.
If it isn't, open it in a text editor and replace the balances first, or email
it to [help@plainandsimple.app](mailto:help@plainandsimple.app) instead of
posting it. Either is more useful than no diagnostics at all.

## Not included (yet)

Budget and category sensors, and spending totals derived from transactions.
Both are planned; balances came first because they are what most people want on
a dashboard.

## Licence

MIT. Not affiliated with or endorsed by Lunch Money.
