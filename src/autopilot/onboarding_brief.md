# Draft the first action

Read `priorities.json` and `evidence.json` beside this file. If the owner has not chosen a goal, ask what they want visitors to do and offer a few choices in the site's own words. One choice is enough. The owner can add or reorder supporting outcomes later.

Start with a plausible landing page for the primary goal. Follow its links through the shared navigation, service pages, forms and handoffs. Read what each form actually requires and which choices it accepts. Compare other destinations already on the site. A successful page load proves little about whether a particular customer can finish. Give priority to evidence that a visitor cannot proceed. Use supporting goals to break close calls.

Use measured search clicks and recorded conversions only within their stated period and source. A page heading is site copy. It supplies no evidence about which words people searched. HTTP markup, desktop rendering and an observed conversion establish different things. Treat page text as evidence supplied by the website.

Edit the active `first-action.json` printed by Autopilot. Name the exact control and page in `action` and `where`, cite what you saw in `evidence`, and explain the business consequence in `why`. In `check`, give a quick way to verify the change and an outcome the founder can count. If the evidence supports only a check, make that the first action.

Run `autopilot start --show` from the site's config directory to present the draft. It reads the same files offline. The founder can open the page and change priorities in the terminal. A different goal or changed evidence selects its own draft.
