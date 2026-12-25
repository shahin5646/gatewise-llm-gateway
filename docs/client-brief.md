# Client brief: Kolpona Pay

Invented company. Every fact and number here is a project assumption, not data about a real business.

## The client

Kolpona Pay is a Bangladeshi fintech. Several internal teams have started using AI, each with its own provider account and code.

| Team | Example use |
|---|---|
| Customer support | Draft replies to complaints about payments and refunds |
| Marketing | Write campaign messages in Bangla and English |
| Engineering | Summarise errors and write scripts |
| Operations | Summarise merchant documents sent as text |

## The problem

- Nobody can see which team is spending what, and bills arrive in US dollars.
- Staff paste mobile numbers, NIDs and emails into prompts, which then leave the company.
- When one provider fails, the features built on it stop.
- The same questions are paid for again and again.

## What they want

One gateway that every app calls with its own key. It should:

- limit each app and keep each team within a budget
- mask personal data before anything is sent out, and restore it in the reply
- check for prompt injection
- reuse answers only when that is safe
- choose a cheap or strong model, and use an approved backup on failure
- show usage, delay and cost in BDT

## How people write

English, Bangla and Banglish (Bangla written in Latin letters), often mixed in one message. Numbers may use Bangla digits.

Example (made-up values):

> Customer 01300000001, NID 0000000002, refund ৳500 পায়নি। Ekta reply likhe dao.

The provider must see placeholders instead of the number and the NID. The amount must stay.

## What "trust" means here

- Failing safely beats answering. If a safety check cannot run, the request is rejected.
- A wrong cached answer is worse than paying for a new one.
- Nobody should think protection is complete: names, addresses and account numbers are not masked.

## Constraints

- Budgets reset in Dhaka time.
- SSE streaming (`stream: true`) is supported with rolling safety buffering (or full buffering for JSON and approved-number checks).
- Images, files and tool calls are not accepted yet.
- Legal duties must be checked before any real use (see `rules.md`, "Before any real use").

## Out of scope

- Moving money or changing accounts
- A chat interface for end customers
- Training or fine-tuning models
- Multiple companies on one installation
- Masking names and addresses

## Success measures

Pass marks are set in `docs/rules.md` (TEST-05): masking misses, wrong cache hits, added delay, error rate. Also report cost saved on a fixed workload, stating how often it repeats.
