# Payment tracking: invoices out, payments back

**Status:** draft, for LoadPilot 2.0. The other side already exists: Kash's API v1 (Kash #82), documented in Kash's `docs/API.md`.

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
| `paid`, on an Invoiced load | Marks it Paid with `paid_at` = `payment.paid_on` and `amount_paid` = `payment.amount`, so a quick-pay fee is recorded. The timeline shows "Paid · matched by Kash (100)", or "confirmed in Kash", or "marked paid in Kash", with the reasons. For a batch it adds "paid together with INV-1033". |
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
- **Test connection** calls `GET /api/v1/me`. It answers with something like "Connected to Northwind Trucking LLC as LoadPilot. Kash marks an invoice paid on its own at a score of 90 or more with the exact amount." When `match_threshold` is `null`, it says "Kash asks you to confirm every payment." A token without the `receivables` scope is refused with a message saying so.
- **Saving** turns tracking on and sends every Invoiced load.
- **Last sync**, the last error, and **Sync now**.
- **Turn off** stops syncing and keeps everything in both apps. **Disconnect** also forgets the token.

## Running it

- A background task, started at app startup, runs every 15 minutes while tracking is on. Generating an invoice, marking a load paid by hand, deleting a load and **Sync now** each start a run right away in the background. Only one run happens at a time, and no page waits on one.
- **A run:**
  1. Send what changed (`PUT`, `void`).
  2. Read the changes since the saved `updated_since`.
  3. Apply them.
  4. Save the newest `updated_at`, when the run happened, and how it went.

  Kash may send the last change again. Each change is applied by `external_id`, so a repeat changes nothing.
- **Errors:**

  | Error | What LoadPilot does |
  |---|---|
  | `401` | Settings says the token was refused, and runs stop until it's fixed |
  | `429` | Waits for `Retry-After` |
  | Network error or `5xx` | Tries again on the next run |
  | `422 invalid_field` | Shows the error on that load, and the other loads carry on |
  | `409 receivable_paid` on a void | Kash had already matched it: LoadPilot reads the invoice and handles it as `paid` |
  | `409 receivable_void` on a `PUT` | Handled as a void made in Kash |
- `httpx`, which LoadPilot already depends on, with a 10-second timeout.

## Data changes in LoadPilot

**Migration 11, the `receivable_sync` table, one row per invoice sent:**

- `load_id`: unique, and `NULL` once the load is deleted (the row stays, so the void can be retried)
- `external_id`: unique
- `sent`: the JSON body last sent, and `sent_at`
- `pending_void`: a reason, or `NULL`
- `status` and `remote_updated_at`: Kash's latest
- `review`: the score and reasons
- `payment`: the JSON Kash sent
- `followed`: whether LoadPilot marked the load paid because of it
- `ignored_payment`: the payment left behind by **Mark unpaid**
- `error`: the last error for this invoice

**Settings keys:** `tracking_url`, `tracking_token`, `tracking_name`, `tracking_self_url`, `tracking_enabled`, `tracking_since`, `tracking_last_run`, `tracking_last_error`.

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

## Open questions

1. **What should LoadPilot call it?** The spec calls it "Payment tracking", with an optional name ("Kash") for messages, so LoadPilot names no app. The alternative is calling it Kash throughout LoadPilot, which is simpler to read but ties the two together.
2. **Should paid history be sent on connecting?** The spec sends only Invoiced loads. Sending the last 90 days of paid loads would let Kash link those deposits to their invoices and learn each broker's payer names sooner. The cost is a batch of receivables that LoadPilot already counts as paid.

## Build order (this branch, 2.0)

1. Broker days to pay, with "Usually pays in N days" on the load page and in Analytics.
2. Migration 11 and the database methods.
3. The client (`me`, `put`, `void`, `changes`), tested against a fake server (`httpx.MockTransport`).
4. The run: send, read, apply; the background task and what starts a run.
5. The Settings → Payment tracking card.
6. The load page and dashboard: the notes, "Paid · matched by Kash", Mark unpaid's note, **Send again**.
7. The README.

Then test end to end, with Kash and LoadPilot running locally against throwaway data.
