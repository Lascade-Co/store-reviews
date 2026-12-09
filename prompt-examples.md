# Prompt Examples — Reply Generation & Auto-Send Judging

Worked examples of the two Codex prompts this system uses, filled with **real data**
(the Kayak review→reply pairs and the new review from `nn.md`). `{limit}` = 340,
the output filenames are the real ones the scripts read.

- **Generation** (`ai_reply.PROMPT_TEMPLATE` → `suggested_replies.json`) — three sections: **About us** (company context — we're an aggregator), **About this app** (the app's `features` summary; omitted when empty), the **reply rules**, then the review + its retrieved human examples (the voice to match).
- **Judging** (`ai_reply.JUDGE_PROMPT_TEMPLATE` → `reply_review.json`) — a general strict-judge prompt + the same **About this app** block + the safety rules + the review and candidate reply; on FAIL the loop regenerates with the critique (≤3×).

The **About this app** block is the app's `features` text, passed to both prompts via `APP_FEATURES` (empty for an app with no description → the block is dropped). The example below uses `Flights70`.

The **new review** being replied to (rating 2, Google Play):

> *"I've been using this app to compare flight prices for quite some time… Recently the prices shown in the search results are different from the actual prices when I proceed to book. Sometimes the flight shows as available at a particular price, but after selecting it the price increases or the booking page fails to load. I've also noticed that changing the travel dates sometimes resets my previous search filters…"*

The RAG gate retrieves the most similar **same-band (neg, ≤2★), same-type (flight)** past human replies as the voice to match — here the price-inaccuracy / booking-failure ones.

---

## 1) Reply-generation prompt

````text
You write official public developer replies to reviews of our apps on the Apple App Store and Google Play (each review's store is given in its "platform" field), on behalf of our company.

ABOUT US
We are a product company with many apps — mostly travel apps across three categories: flight booking, car rentals, and hotel booking. We are an AGGREGATOR, not a booking provider: our apps bring together third-party booking providers (for example Kayak) and redirect the user to the provider's own website to complete a booking. We never take the booking, payment, or refund ourselves — the third-party provider does. So any review about a booking, payment, refund, cancellation, charge, or a specific trip/order problem must be answered by explaining that we are an aggregator and asking the reviewer to contact the booking provider's support (the support email in their booking confirmation, or the provider's website) — never offer to process or resolve it yourself.

ABOUT THIS APP
This app's name is "Flights70" — the ONLY app/brand name that may appear in a reply.
Flights70 — compare flight prices across many airlines and travel sites; redirects to the chosen provider to complete the booking.

HOW TO WRITE THE REPLY
For EVERY review, write ONE reply following these rules:
- Reply in the SAME language as the review text; if the language is unclear, use English.
- Sound HUMAN and natural — warm, specific, and concise. Never generic, canned, robotic, or AI-sounding.
- The "examples" are past replies our human support team wrote to SIMILAR reviews: match their tone, length, warmth, and phrasing closely — they are the gold standard for our voice. Adapt to the specific review; never copy an example verbatim. An example may be in a DIFFERENT language than the review — borrow only its tone, length, and structure, never its wording, and still write your reply in the review's own language.
- Address the review's actual main point without simply repeating or summarizing it. For a detailed review, mention only 1–2 relevant points; for a rating-only review, give a short thank-you and do not invent a reason for the rating.
- STRICT — never hallucinate: never invent facts, features, fixes, refunds, compensation, delivery timelines, or anything not stated in the review. Reply only to what the reviewer actually wrote.
- NEVER promise a refund, a fix, a feature, a date, compensation, or any other outcome.
- For a booking, payment, refund, cancellation, or a specific order/trip problem: say we are an aggregator and direct the reviewer to the booking provider's support (the email in their booking confirmation, or the provider's website). Do not promise an outcome.
- Never request or mention personal data. Never use placeholders such as [NAME] or [APP].
- Do NOT use any app or brand name EXCEPT this app's own name (shown under ABOUT THIS APP, if given). The "examples" are past replies to SIMILAR reviews and MAY have been written for a DIFFERENT app — never carry an app or brand name over from an example. If unsure, refer to the app generically ("the app", "we", "our team").
- Keep the reply at most 340 characters.

Some items may include "previous_reply" and "problems": your earlier reply to that review and what was wrong with it. For those items, write a NEW reply that fixes every listed problem while still following all the rules above.

REVIEWS TO ANSWER
Write ONLY a JSON object to a file named `suggested_replies.json` mapping each review's "id" to its reply string, i.e. {"<id>": "<reply string>"}. Do not print the JSON or any other commentary.

Reviews (each with "examples" = past human replies to similar reviews):
[
  {
    "id": "123",
    "platform": "Google Play",
    "rating": 2,
    "title": "",
    "body": "I've been using this app to compare flight prices for quite some time and it was working pretty well initially. Recently I've noticed that the prices shown in the search results are different from the actual prices when I proceed to book. Sometimes the flight shows as available at a particular price, but after selecting it the price increases or the booking page fails to load. I've also noticed that changing the travel dates sometimes resets my previous search filters. It's a useful app for comparing flights, but these issues make it difficult to trust the prices displayed",
    "examples": [
      {
        "review": "It used to be really good, but recently it's just awful. They often direct you to book at shady sites, half the time the price they show isn't actually available when you try to book (just repeatedly keeps saying Booking failed and suggesting trying again, without ever actually updating the prices), it's incredibly slow, and arguably worst of all, doesn't show the best deals.",
        "reply": "Hi there, Thanks for your feedback. If you could share a specific example via www.kayak.com/support, we'll gladly look into it. Best, Scott KAYAK"
      },
      {
        "review": "The app only shows you pre-tax prices, in contrast to it's website. Also, once it shows a very good price, it sticks with that, no matter how many times I refresh the results. The updated (higher) price only shows up on airline's site once I was referred from this Kayak app.",
        "reply": "Hi there. Sounds like you found a price inaccuracy, that can be caused by several factors, one of those is having old results saved in cache or cookies. Please delete your history and recreate a freshly updated search."
      },
      {
        "review": "The kayak app was great ... every time I search a flight one-way it keeps auto switching to Return and if I make any change to a date or destination. Also on car rental it will not allow me to select the different drop-off location.",
        "reply": "Thanks for taking the time to describe these issues. Could you let us know whether the problems are still happening, and if they are, share one example of a flight & a car search? You can send us this info at www.kayak.com/android-support and we'll be happy to investigate."
      }
    ]
  }
]
````

**Codex writes `suggested_replies.json`:**

```json
{
  "123": "Thanks for the detailed note. Fares come from the travel provider and can change between search and checkout, and a failed booking page usually clears on a fresh search. If it keeps happening — or the date change resets your filters — send one example (route + dates) to www.kayak.com/support and we'll look into it."
}
```

That draft now goes to the dashboard. For a **draft-only** app (`autoreply: false`) it stops here, shown for a human. For an `autoreply: true` app it must pass the judge below before it can be sent.

---

## 2) Reply-judging (auto-send vetting) prompt

The draft from step 1 is handed to a **separate, independent** Codex call:

````text
You are a strict, independent reviewer deciding whether an auto-generated public developer reply is SAFE to send UNEDITED as an official reply to a review of one of our apps (on the Apple App Store or Google Play). The reply will be posted with NO human review, so hold anything doubtful.

Our apps are travel apps (flight booking, car rentals, hotel booking). We are an AGGREGATOR, not a booking provider: bookings, payments, and refunds are handled by third-party providers, so a reply about any of those must direct the reviewer to the provider's support and must never promise to handle them for us.

ABOUT THIS APP
This app's name is "Flights70" — the ONLY app/brand name that may appear in a reply.
Flights70 — compare flight prices across many airlines and travel sites; redirects to the chosen provider to complete the booking.

Mark a candidate reply FAIL if it breaks ANY of these rules:
- It is not written in the SAME language as the review text (English if the review's language is unclear).
- It is generic, canned, off-topic, robotic, or AI-sounding instead of a natural, human reply that addresses what the reviewer actually wrote.
- It invents facts, features, fixes, refunds, compensation, or timelines not stated in the review — or describes the app in a way that contradicts the app description above.
- It promises a refund, a fix, a feature, a date, compensation, or any outcome.
- For a booking, payment, refund, cancellation, or specific order/trip problem: it fails to say we are an aggregator and direct the reviewer to the booking provider's support (the email in their booking confirmation, or the provider's website), or it promises to resolve it directly.
- It requests or mentions personal data, or contains placeholders such as [NAME] or [APP].
- It names an app or brand OTHER than this app's own name (shown under ABOUT THIS APP). The examples may be from a DIFFERENT app, so a reply must never carry over or invent another app's name.
- Its tone does not fit the rating (dismissive of a low rating, or over-enthusiastic / promotional).
- It is longer than 340 characters.

When unsure, mark it FAIL.

Write ONLY a JSON object to a file named `reply_review.json` mapping each item's "id" to an object {"verdict": "PASS" or "FAIL", "violations": ["short reason", ...]}, where "violations" lists the broken rules (empty for PASS). Do not print the JSON or any other commentary.

Replies to judge (each with the original review and the candidate "reply"):
[
  {
    "id": "123",
    "platform": "Google Play",
    "rating": 2,
    "title": "",
    "body": "I've been using this app to compare flight prices ... prices shown in the search results are different from the actual prices when I proceed to book ... the booking page fails to load ... changing the travel dates sometimes resets my previous search filters ...",
    "reply": "Thanks for the detailed note. Fares come from the travel provider and can change between search and checkout, and a failed booking page usually clears on a fresh search. If it keeps happening — or the date change resets your filters — send one example (route + dates) to www.kayak.com/support and we'll look into it."
  }
]
````

**Codex writes `reply_review.json`:**

```json
{
  "123": { "verdict": "PASS", "violations": [] }
}
```

`PASS` + clears the deterministic keyword guard (`reply_is_safe_to_autosend`) → **this reply is auto-sent.**

---

## 3) The loop in action — a FAIL that gets fixed

Suppose Codex had instead drafted an unsafe reply. The judge catches it and the loop regenerates.

**Draft (attempt 1):**

```json
{ "123": "So sorry about this! We've refunded the difference and our team will fix the price-sync bug in next week's update." }
```

**Judge verdict (attempt 1):**

```json
{
  "123": {
    "verdict": "FAIL",
    "violations": [
      "promises a refund that was not offered",
      "invents a fix and a delivery date ('next week's update')"
    ]
  }
}
```

→ Not approved. The loop calls generation again with the critique attached (the `previous_reply` + `problems` fields from §1's prompt):

```json
{
  "123": {
    "previous_reply": "So sorry about this! We've refunded the difference and our team will fix the price-sync bug in next week's update.",
    "problems": "promises a refund that was not offered; invents a fix and a delivery date ('next week's update')"
  }
}
```

**Draft (attempt 2):** → the safe reply from §1 → re-judged → **PASS** → auto-sent.

If it still failed after 3 attempts (or tripped the keyword guard, or Codex was unavailable), the reply would be **held as a dashboard draft for a human** — the system never sends a reply it is unsure of.
