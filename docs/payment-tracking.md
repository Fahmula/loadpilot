# Payment tracking: invoices out, payments back

**Status:** built for LoadPilot 2.0, in `loadpilot/tracking.py`. The other side is Kash's API v1 (Kash #82), documented in Kash's `docs/API.md`. Checked end to end against Kash `main`.

LoadPilot knows what each broker owes and when it should arrive. A finance app that syncs your bank can see which deposit paid which invoice. Payment tracking connects the two:

- LoadPilot sends each invoice to the finance app.
- When the finance app says an invoice was paid, LoadPilot marks the load paid.

Payment tracking is optional, and LoadPilot works the same without it: **Mark paid** stays. LoadPilot doesn't name any particular app. It uses a small receivables API, and Kash is the app that offers it today. Kash, for its part, works without LoadPilot, for any kind of business.

## How it works

```mermaid
sequenceDiagram
    actor You
    participant LP as LoadPilot
    participant FA as Finance app (Kash)
    participant Bank as Bank (SimpleFIN)
    You->>LP: Generate invoice
    LP->>FA: PUT /api/v1/receivables/INV-1032
    FA->>Bank: Sync
    FA->>FA: Match deposits to receivables
    alt Score at its threshold, exact amount
        FA->>FA: Mark it paid
    else Likely, not certain
        FA->>You: Confirm it in Kash
    end
    LP->>FA: GET /api/v1/receivables?updated_since=… (every 15 minutes)
    FA-->>LP: INV-1032 paid Dec 29, $3,350.00, score 100
    LP->>LP: Mark the load paid
```

| | LoadPilot | Finance app |
|---|---|---|
| Owns | Loads, invoices, brokers | Bank transactions, receivables, the names customers pay under |
| Works out | When each broker usually pays | Which deposit paid which invoice, and how sure it is (0–100) |
| Decides | Nothing about matching. It follows what the finance app reports. | Whether to mark an invoice paid without asking (Kash: score 90+ and the exact amount), or to ask you |
| Calls the other | Yes: it sends invoices and reads back what changed | Never |

## Decisions

1. **LoadPilot calls the finance app, and the finance app calls no one.** This reverses the earlier draft of this spec, in which Kash called a LoadPilot API made for Kash. Now Kash offers one general receivables API that any invoicing app can use, and LoadPilot is just one client of it. Neither app depends on the other, and LoadPilot opens no new endpoint.
2. **The finance app matches, scores and asks.** Kash's matching (its ADR-024) decides whether a deposit paid an invoice, and the review happens in Kash. LoadPilot shows what Kash reports and follows the outcome. So LoadPilot has no threshold setting, no table of matches and no Confirm button.
3. **LoadPilot never sees bank data.** For each invoice, all that comes back is a date, an amount, how it was matched, a score and some fixed sentences. Bank descriptions, accounts and transactions stay in Kash.
4. **The invoice number is the id.** Load ids are `AUTOINCREMENT`, so an invoice number is never reused. In Kash, a void is final for that id. So an invoice that has to be reopened after a void goes back under a new id, `INV-1032~2`, while keeping the same invoice number as its `reference`.
5. **The broker key is the customer id.** Kash learns the bank names each customer pays under. Keyed by `broker_key`, those names survive a rename, and "TQL" and "TQL, Inc." count as one customer.
6. **Every run sends whatever differs from what was last sent.** LoadPilot doesn't rely on catching each edit. A run builds each invoice from its load, compares that with what it last sent, and sends the difference. A send that failed (Kash down, the network out) is sent again on the next run, and Kash ignores a repeat that's identical.
7. **A payment a person entered wins.** LoadPilot never overwrites a payment entered in LoadPilot, whether through **Mark paid** or `POST /api/payments`.
8. **LoadPilot asks only for the `receivables` scope.** LoadPilot doesn't read Kash's profit and loss: money is Kash's job.
9. **The expected payment date comes from the broker's history.** Many brokers pay well before terms, so the date is the broker's usual days to pay, not just the terms.

## What LoadPilot sends

`PUT /api/v1/receivables/{external_id}`, one invoice per call:

| Field | From |
|---|---|
| `external_id` | The invoice number, `INV-1032`; `INV-1032~2` once it's been reissued after a void |
| `customer.name` | `broker_name` |
| `customer.id` | `broker_key(broker_name)` |
| `amount` | `total_amount`: the rate plus extra charges, as two decimals (`"3350.00"`) |
| `issued_on` | The date in `invoiced_at` |
| `due_on` | `issued_on` plus the payment terms in Settings |
| `expected_on` | `issued_on` plus the broker's usual days to pay. Left out until LoadPilot knows it (see below). |
| `reference` | The invoice number |
| `source_url` | LoadPilot's address + `/loads/{id}`, when Settings has the address; left out otherwise |

`payer_hints` is left out, because Kash learns payer names from paid invoices.

**When LoadPilot sends:**

| In LoadPilot | Call |
|---|---|
| An invoice is generated | `PUT` |
| An invoiced load changes what it sends: its rate, charges or broker | `PUT` |
| Marked paid by hand, or through `POST /api/payments` | `POST …/void` with `paid_elsewhere` |
| Deleted, or moved back from Invoiced through the API | `POST …/void` with `cancelled` |
| **Mark unpaid** on a load that was paid by hand | `PUT` under the next id, `INV-1032~2`, since the old one is void |
| Payment tracking is connected | `PUT` for every load that's Invoiced. Paid loads from before aren't sent. |

Only Invoiced loads are sent. A Paid load isn't sent again, so editing one later doesn't change it in Kash.

## What LoadPilot reads back

`GET /api/v1/receivables?updated_since=<the newest updated_at seen>`, following `next_cursor` until it's `null`.

| Kash says | LoadPilot does |
|---|---|
| `open` | Nothing to show; any "to confirm" note goes away |
| `needs_review` | Load page: "Kash found a likely payment (85). Confirm it in Kash.", with the reasons and a link to Kash. Dashboard, in Awaiting payment: "2 payments to confirm in Kash". |
| `paid`, on an Invoiced load | Marks it Paid with `paid_at` = `payment.paid_on` and `amount_paid` = `payment.amount`, so a quick-pay fee is recorded. The load page's payment shows "Matched by Kash (100)", "Confirmed in Kash (85)" or "Marked paid in Kash", with the reasons. For a batch it adds "Paid together with INV-1033". |
| `paid`, on a load already marked paid in LoadPilot | Keeps the payment you entered |
| `paid` back to `open` (undone in Kash, or the account moved to other books) | If LoadPilot marked the load paid from Kash, it goes back to Invoiced. A payment you entered stays. |
| `void`, when LoadPilot didn't void it (someone voided it in Kash) | Load page: "Kash stopped tracking this invoice (cancelled)", with **Send again**, which sends it under the next id. The load stays Invoiced. |

The name shown ("Kash") is the name entered in Settings, or "your finance app" when it's left blank.

**Mark unpaid on a load that Kash paid.** The API has no call to undo a payment, on purpose: review lives in Kash. So **Mark unpaid** puts the load back to Invoiced, and LoadPilot stops following that payment. The load page then says "Kash still shows INV-1032 paid by a deposit on Dec 29. Undo it in Kash too." When Kash later reports the invoice open, the note goes away. A different payment for it later is followed as usual.

## When a broker should pay

For each broker (by `broker_key`):

- **Days to pay** is the median of (paid on − invoiced on) over its last 5 paid loads, once it has at least 3. Until then LoadPilot doesn't know it, and `expected_on` is left out, so Kash uses `due_on`.
- `expected_on` is invoiced on + days to pay. Kash puts its matching window around that date.

The load page and the brokers in Analytics show "Usually pays in 18 days". This works without payment tracking: it's broker performance tracking from data LoadPilot already has.

## Settings → Payment tracking

- **Finance app address** (`https://kash.example.com`) and **token** (`kash_…`), both from Kash → Settings → Connected apps. The token is stored like the AI key and the email password, and shown masked.
- **Name**, optional, shown in LoadPilot's messages ("Kash").
- **LoadPilot's address**, for the links back to loads. It's filled in from the address the page was opened at.
- **Connect** (and **Save**, later) checks the address and token with `GET /api/v1/me` before saving them. A token that's refused, or that lacks the `receivables` scope, is refused with a message saying so, and nothing is saved.
- Once connected, it turns tracking on and sends every Invoiced load. The card then shows the business ("Northwind Trucking LLC") and what Kash does with a match: "Kash marks an invoice paid on its own at a score of 90 or more with the exact amount, and asks you about the rest", or, when `match_threshold` is `null`, "Kash asks you to confirm every payment."
- **Open invoices**, how many are **to confirm** (linked to Kash), the last sync, the last error, and **Sync now**.
- **Track payments**, a switch: off stops syncing and keeps everything in both apps. **Disconnect** also forgets the token and what was sent.
- Saving another address, or a token for other books, starts over: the invoices sent so far are forgotten, and the open ones are sent there.

## Running it

- A background task, started at app startup, runs at startup and then every 15 minutes while tracking is on. Generating an invoice, editing an invoiced load or its charges, marking a load paid or unpaid, deleting a load, and the loads API each start a run right away in the background, so no page waits on one. **Connect**, **Sync now** and **Send Again** wait for theirs, so the page shows the result. Only one run happens at a time.
- **A run:**
  1. Read the changes since the saved `updated_since`, following `next_cursor`, and apply them. Only this read moves `updated_since`.
  2. Send what changed (`PUT`, `void`), and apply each answer too: Kash scores an invoice as soon as it arrives, so a `PUT` can come back already paid.
  3. Save when the run happened, and how it went.

  Kash may send the last change again. Each change is applied by `external_id`, so a repeat changes nothing.
- **Errors:**

  | Error | What LoadPilot does |
  |---|---|
  | `401` | Settings says the token was refused, and the timer stops trying. **Sync now** or saving the card tries again. |
  | `429` | Stops this run; the next one tries again |
  | Network error, `5xx`, or an answer that isn't the API's | Stops this run and shows the error in Settings; the next run tries again |
  | `404`, `413` or `422` on a `PUT` | Shows the error on that load, and the other loads carry on. The next run sends it again. |
  | `409 receivable_paid` on a void | Kash had already matched it: LoadPilot reads the invoice and handles it as `paid` |
  | `409 receivable_void` on a `PUT` | Handled as a void made in Kash |
- `httpx`, which LoadPilot already depends on, with a 10-second timeout.

## Data changes in LoadPilot

**Migration 11, the `tracked_invoices` table, one row per invoice sent (`TrackedInvoice` in `loadpilot/models.py`):**

- `load_id`: unique, and `NULL` once the load is deleted (the row stays, so the void can be retried)
- `external_id`: unique
- `sent`: the JSON body last sent, and `sent_at`
- `pending_void`: a reason, or `NULL`
- `status` and `remote_updated_at`: Kash's latest
- `review`, `payment` and `void`: what Kash sent with the status
- `voided_here`: whether LoadPilot voided it, rather than someone in Kash
- `followed`: whether LoadPilot marked the load paid because of it
- `ignored_payment`: the payment left behind by **Mark unpaid**
- `error`: the last error for this invoice

**Settings keys:** `tracking_url`, `tracking_token`, `tracking_name`, `tracking_self_url`, `tracking_enabled`, `tracking_me` (Kash's answer to `/me`), `tracking_since`, `tracking_refused`, `tracking_last_run`, `tracking_last_error`.

The `loads` table doesn't change. Migration 10 (expenses) stays, as before.

## Security and privacy

- LoadPilot sends broker names, invoice numbers, amounts and dates. It never sends rate cons, BOLs, addresses or anything about the load itself.
- LoadPilot never receives bank text, account details or transactions, because Kash's API never returns them.
- LoadPilot opens nothing new: no endpoint and no token. Its own API is unchanged.
- The Kash token sits in `loadpilot.db`, like the AI key, so the full backup includes it. It can only send and read LoadPilot's own receivables, and Kash can replace it at any time.
- Use an HTTPS address, or the internal Docker network when both apps run on the same host.

## Dropped from the earlier draft

- LoadPilot's `GET /api/receivables`, `POST`/`GET /api/deposit-matches` and the `lpk_` token
- The `deposit_matches`, `deposit_match_invoices` and `broker_payer_names` tables
- The auto-apply threshold, and the review card and buttons in LoadPilot
- The scoring, which is now Kash's (ADR-024), with "up to 5% under" for quick-pay fees

## Not in 2.0

- Factoring companies (advance and reserve deposits from the factor instead of the broker).
- Short pays. Kash v1 has no partial payments: mark the load paid by hand, and Kash's invoice is voided as `paid_elsewhere`.
- Confirming Kash's suggestions from LoadPilot. It waits on Kash's question about doing review through the API.
- Reading profit and loss (Kash's `reports` scope).
- Payer names typed into LoadPilot (`payer_hints`).

## Settled

1. **Its name in LoadPilot** is "Payment tracking", with an optional name ("Kash") for messages, so LoadPilot names no app.
2. **Connecting sends only Invoiced loads.** Paid loads from before aren't sent.

## Code

- `loadpilot/tracking.py`: the API client, what's sent for a load, and the run.
- `loadpilot/analytics.py`: `broker_days_to_pay`.
- `tests/test_tracking.py`, against `tests/fake_finance_app.py`: an in-memory finance app with Kash's API.
