# Payment bridge: Kash tells LoadPilot when a broker pays

**Status:** draft, for LoadPilot 2.0 and the next minor release of Kash.

LoadPilot knows what each broker owes and when it should arrive. Kash sees the money land in the bank through SimpleFIN. The bridge connects the two, so a broker's deposit marks its loads paid on its own when the match is certain, and asks you when it isn't. It's optional: without Kash, LoadPilot works as it does today, and **Mark paid** stays.

## How it works

```mermaid
sequenceDiagram
    participant Bank as Bank (SimpleFIN)
    participant Kash
    participant LP as LoadPilot
    actor You
    Kash->>Bank: Sync (every 12 hours)
    Kash->>LP: GET /api/receivables
    LP-->>Kash: Open invoices, expected dates, payer names
    Kash->>Kash: Score new deposits against them
    Kash->>LP: POST /api/deposit-matches (deposit, invoices, score)
    alt Score 90+ and the amount is exact
        LP->>LP: Mark the loads paid
    else Anything less
        LP->>You: "Kash found a payment" on the load page
        You->>LP: Confirm, or Not this one
    end
    Kash->>LP: GET /api/deposit-matches?updated_since=…
    LP-->>Kash: applied / rejected
    Kash->>Kash: Label the deposit "Freight income · INV-1013"
```

| | LoadPilot | Kash |
|---|---|---|
| Owns | Loads, invoices, brokers, whether a load is paid | Bank transactions, categories |
| Works out | When each invoice should be paid, and which bank names each broker pays under | Which deposits could pay which invoices, and how sure that is (0–100) |
| Decides | Whether a score is enough to mark loads paid without asking, and shows the rest for review | How to label a deposit once LoadPilot says it paid a load |
| Calls the other | Never | After each sync, and from a **Check now** button |

## Decisions

1. **Kash calls LoadPilot; LoadPilot never calls Kash.** This reverses the first idea (LoadPilot asking Kash for a score):
   - LoadPilot already has a token-protected API with a payment endpoint built for this ("a bank feed that marks invoices paid"). Kash has no JSON API or token login at all.
   - The app holding bank data shouldn't take requests from the network for it. With Kash calling out, Kash gets no new way in, and the only bank data that leaves it is a deposit that could pay an open invoice.
   - Kash already has the hard part, in its bill matching: messy bank names (`merchant_tokens`), date windows, amount tolerance, a late payment after a sync outage, and using each transaction only once.
   - Kash knows when a sync has finished, so it checks right away instead of LoadPilot polling on a timer.
2. **LoadPilot makes the final call.** Kash sends a score with its reasons. LoadPilot applies its own threshold (default 90) and checks the amount against its invoices itself, so an incorrect score can't mark a load paid at the wrong amount.
3. **Review happens in LoadPilot**, on the load page, where **Mark paid** already lives.
4. **The expected payment date comes from the broker's history.** It isn't just the payment terms, because many brokers pay well before terms. The ±7-day window goes around that date.
5. **Every confirmed match teaches LoadPilot a payer name.** The second payment from a broker matches on the exact name it uses at the bank.
6. **Requests are idempotent.** Kash can send the same match on every run, and a run that fails halfway can simply run again.
7. **Kash gets its own token, limited to payments.** The existing API token can create and delete loads. Kash doesn't need that, so a stolen Kash token can only report payments.

## LoadPilot API

### Authentication

`Authorization: Bearer <token>`, using the **Kash token** from LoadPilot's Settings → Kash card. It's made, hashed and revoked like the existing API token, starts with `lpk_` instead of `lp_`, and opens only the endpoints below. The full API token opens them too.

Money is sent as a string with two decimals (`"3350.00"`), because Kash uses `Decimal` and LoadPilot compares cents. Dates are ISO `YYYY-MM-DD`.

### `GET /api/receivables`

Every invoice awaiting payment (status Invoiced), oldest first, all in one response with no paging.

```json
{
  "auto_apply_score": 90,
  "invoices": [
    {
      "invoice_number": "INV-1013",
      "load_id": 32,
      "load_reference": "PO-48302",
      "broker": "Bluebird Freight",
      "payer_names": ["BLUEBIRD FRT"],
      "amount_due": "3350.00",
      "invoiced_on": "2026-12-05",
      "due_on": "2027-01-04",
      "expected_on": "2026-12-28",
      "window": { "from": "2026-12-21", "to": "2027-01-04" },
      "search_until": "2027-03-05"
    }
  ]
}
```

- `amount_due`: the rate plus extra charges, the same figure the invoice bills.
- `payer_names`: names this broker has paid under, as Kash's merchant keys, learned from confirmed matches. Empty until the first one.
- `due_on`: `invoiced_on` plus the payment terms in Settings.
- `expected_on`: `invoiced_on` plus the broker's usual days to pay (see below). `window` is 7 days either side of it.
- `search_until`: `due_on` plus 60 days. After that Kash stops looking; it's a collections problem by then.
- `auto_apply_score`: `null` when auto-apply is off, so Kash can say "LoadPilot will ask you about every payment".
- `load_id` lets Kash link to `<LoadPilot URL>/loads/32`.

### `POST /api/deposit-matches`

Kash proposes that one deposit paid one or more invoices.

```json
{
  "deposit": {
    "id": "6f1c2e0a-41d5-4a0e-9b7e-1d2c3b4a5f60",
    "date": "2026-12-29",
    "amount": "3350.00",
    "description": "ACH CREDIT BLUEBIRD FRT LLC PPD ID: 1234567",
    "payer": "BLUEBIRD FRT",
    "account": "Business checking ••4821"
  },
  "invoices": ["INV-1013"],
  "score": 100,
  "reasons": ["Exact amount", "Paid under a name Bluebird Freight used before", "Inside the expected window"]
}
```

- `deposit.id` is Kash's transaction id, which stays the same when the bank re-sends a transaction under a new id.
- `payer` is Kash's merchant key for the deposit: what LoadPilot learns as a payer name when you confirm.
- `invoices`: one invoice, or several from the same broker when one deposit pays them together.
- `reasons`: short sentences shown to you as they are.

**Response** `201` for a new match, `200` for one LoadPilot already has, with its current status:

```json
{ "id": 18, "status": "applied", "invoices": ["INV-1013"], "decided": "auto", "updated_at": "2026-12-29T14:02:11Z" }
```

| `status` | Meaning | What Kash does |
|---|---|---|
| `applied` | The loads are marked paid with this deposit | Label the deposit, never offer it again |
| `pending_review` | Waiting for you in LoadPilot | Check again next run |
| `rejected` | You said "Not this one", or undid an automatic match | Don't offer this deposit for these invoices again |
| `superseded` | Another deposit paid these invoices, or you marked them paid by hand | Free the deposit for other invoices |

**Rules**

- The same deposit and invoice set again: nothing changes, except that a pending match takes the new score and reasons. A match that was applied or rejected stays that way.
- The same deposit with a different invoice set: it replaces a pending match, and is refused with `409 deposit_already_used` if the deposit was already applied.
- `404 unknown_invoice`: an invoice number LoadPilot doesn't have.
- `409 not_awaiting_payment`: an invoice isn't Invoiced anymore (for example, paid by hand). Kash drops it, since it won't be in the next receivables either.
- `422`: amount of zero or less, a date in the future, no invoices, invoices from different brokers, or a score outside 0–100.

### `GET /api/deposit-matches?updated_since=<ISO datetime>`

Matches whose status changed since then, so Kash can label, or un-label, the deposits it sent. Same shape as the POST response, plus the `deposit.id`. Kash keeps the newest `updated_at` it has seen for the next run.

### Unchanged

`POST /api/payments` (invoice number, amount, date) stays as it is for other apps and scripts.

## When a broker should pay

For each broker (by `broker_key`, so "TQL" and "TQL, Inc." are the same broker):

- **Days to pay** = the median of (paid on − invoiced on) over its last 5 paid loads, once there are at least 3. Before that, it's the payment terms from Settings.
- `expected_on` = invoiced on + days to pay. `window` = `expected_on` ± 7 days.

The load page and the broker list can show "Usually pays in 18 days". That's broker performance tracking from data LoadPilot already has.

## Scoring (Kash)

Kash scores each pair of an unmatched deposit and a set of open invoices out of 100. Points:

| | Points |
|---|---|
| **Amount** (exactly one applies; anything else isn't a candidate) | |
| Equals the amount due (or the invoices' total) to the cent | 60 |
| 0.5–5% under it (a quick-pay fee) | 30 |
| 5–20% under it (a short pay) | 10 |
| **Payer** | |
| The deposit's merchant key matches one of the invoice's `payer_names` (Kash's `same_merchant`) | 30 |
| Otherwise, the first word of its key matches the first word of the broker's name, run through the same `merchant_tokens` | 20 |
| **Timing** | |
| Inside `window` | 10 |
| Between `invoiced_on` and `window.from`, or between `window.to` and `search_until` | 5 |
| **Ambiguity** | |
| Another candidate for the same invoices, or for the same deposit, within 10 points | cap at 89 |

**Candidate deposits** are posted (not pending, since a pending one can post under a new id at a new amount), credits, not transfers, not ignored, on the accounts chosen in Kash's LoadPilot settings, dated between `invoiced_on` and `search_until`, and not already in an applied or pending match.

**Several invoices in one deposit:** Kash also tries 2 to 4 open invoices of the same broker whose `amount_due` adds up to the deposit exactly. Only exact sums count, so a short-paid batch is left for you to mark paid by hand.

Kash sends the best invoice set for each deposit when it scores 50 or more. Below that, it's not worth asking you about.

| Deposit | Amount | Payer | Timing | Score | Result |
|---|---|---|---|---|---|
| $3,350.00 "ACH CREDIT BLUEBIRD FRT LLC", 1 day after expected, name learned | 60 | 30 | 10 | **100** | Paid automatically |
| The same deposit, the first time this broker has paid ("BLUEBIRD" = "Bluebird") | 60 | 20 | 10 | **90** | Paid automatically |
| $3,350.00, name matches, 12 days earlier than usual | 60 | 20 | 5 | **85** | Review |
| $3,249.50 (a 3% quick-pay fee), name learned | 30 | 30 | 10 | **70** | Review |
| $3,350.00 "DEPOSIT 88213", no name | 60 | 0 | 10 | **70** | Review |
| $5,800.00 = INV-1013 + INV-1019, name learned | 60 | 30 | 10 | **100** | Both paid automatically |
| Two $2,450.00 Redwood deposits, one open $2,450.00 invoice | | | | **89** each | Review |

## What LoadPilot does with a match

**Applies it without asking** only when all of these hold:

- auto-apply is on, and the score is at least the threshold (Settings, default 90);
- the deposit equals the invoices' total amount due, to the cent (LoadPilot checks this itself);
- every invoice is still Invoiced, and no other pending match includes any of them.

Then each load becomes Paid, with `paid_at` = the deposit date and `amount_paid` = its amount due. The match is `applied` (`decided: auto`), and the deposit's `payer` is saved as a payer name for the broker.

**Otherwise it waits for you** (`pending_review`):

- **Load page:** a card above **Mark paid**: "Kash found a payment: $3,350.00 on Dec 29 into Business checking ••4821, "ACH CREDIT BLUEBIRD FRT LLC" (85)", with the reasons, and the other loads for a batch. Buttons: **Confirm** and **Not this one**.
- **Dashboard:** "Awaiting payment" shows how many payments are waiting for review, linked to their loads.
- **Confirm:** marks the loads paid as above. For one invoice and a smaller deposit, `amount_paid` is the deposit amount, so the short pay or quick-pay fee is recorded. A batch that's short is refused: mark each load paid by hand. Confirming saves the payer name, and the match becomes `applied` (`decided: you`).
- **Not this one:** `rejected`.

**Undo:** an automatically paid load shows "Paid · matched by Kash" on its timeline. **Mark unpaid** puts it back to Invoiced as today, and turns the match `rejected`.

A load marked paid by hand turns any pending match for it `superseded`.

## What Kash does

**Settings → Connections → LoadPilot:** the LoadPilot URL; the Kash token, encrypted at rest like the SimpleFIN URL and AI key; the accounts to watch, none until you choose (the business profile will take over this once it exists); a category for matched deposits, such as "Freight income"; and on/off.

**Each run** (after every sync that finishes, and from **Check now**):

1. `GET /api/receivables`. With nothing open, stop.
2. Score the candidate deposits as above, and `POST` the best match for each deposit scoring 50 or more.
3. `GET /api/deposit-matches?updated_since=…`, then:
   - `applied`: set the chosen category and add the note "LoadPilot: INV-1013 (PO-48302)". The transaction links to the load and is never sent again.
   - `rejected` or `superseded`: remove Kash's note, and the category if it's still the one Kash set.
4. Save when it ran and how it went. If LoadPilot can't be reached or refuses the token, Settings says so, and the next run tries again. The bank sync never waits on LoadPilot or fails because of it.

Kash keeps its side in a small table (transaction id, invoice numbers, LoadPilot match id, status, score). It uses that table to skip deposits it has sent already and to show "Paid INV-1013" on the transaction.

## Data changes in LoadPilot

Migration 11:

- `deposit_matches`: id, deposit_id (unique per invoice set), deposit_date, amount, description, payer, account, score, reasons (JSON), status, decided (`auto` / `you`), created_at, updated_at.
- `deposit_match_invoices`: match_id, load_id.
- `broker_payer_names`: broker_key, payer, learned_at (unique pair).
- Settings keys: `kash_token_hash`, `kash_token_hint`, `kash_token_created`, `kash_auto_apply_score` (`90` by default; empty = never apply without asking).

The full backup already covers all of these, since they live in `loadpilot.db`.

## Security and privacy

- Requests go one way, Kash → LoadPilot. Kash opens no API of its own.
- Bank data leaves Kash only for a deposit that scored 50 or more against an open invoice: its date, amount, bank description and account label. Nothing about spending.
- The Kash token opens only the receivables and deposit match endpoints. LoadPilot stores its hash, Kash stores it encrypted, and it's shown once.
- LoadPilot checks every amount and invoice itself. The score only decides whether to ask you first.
- Use an HTTPS URL, or the internal Docker network when both apps run on the same host.

## Not in 2.0

- Factoring companies (advance and reserve deposits from the factor instead of the broker).
- Splitting a short-paid deposit across several invoices.
- Reviewing matches in Kash.
- Kash's business profile. Watched accounts stand in for it until then.
- Editing payment terms per broker. The expected date is learned from history instead.

## Open questions

1. **Kash token or the existing API token?** The spec uses a separate token limited to payments. Using the existing one is less to build, but it gives Kash access to every load.
2. **Should a batch auto-apply?** The spec treats a batch like a single invoice: it needs an exact total, plus the ambiguity cap. The alternative is to always ask about batches.
3. **Auto-apply threshold:** 90, adjustable in Settings, or fixed?

## Build order

**LoadPilot, on this branch (2.0):**

1. Broker days to pay and the expected window, with "Usually pays in N days" on the load page.
2. Migration 11 and the database methods.
3. The Kash token, and limiting it to its endpoints.
4. `GET /api/receivables`.
5. `POST` and `GET /api/deposit-matches`, with the apply rules.
6. Review on the load page and dashboard; **Mark unpaid** rejects the match.
7. The Settings → Kash card (token, auto-apply threshold), and the README.

**Kash, in its own PR (`feat:`, minor):**

1. LoadPilot connection settings.
2. Scoring, reusing `merchant_tokens`, `description_words` and `same_merchant`.
3. The run after each sync, and **Check now**.
4. The link table, labeling, and status sync.

Then test end to end, with both apps running locally against throwaway data.
