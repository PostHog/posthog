# ReviewHog: invariants for agents

Read [ARCHITECTURE.md](ARCHITECTURE.md) when you need how the pipeline works today.
Read [DECISIONS.md](DECISIONS.md) before you change a behavior, because it records why each one exists and what was rejected.
[CONTEXT.md](CONTEXT.md) holds the vocabulary.

## What a review posts

- **Every line a review posts is about this pull request and changes what the reader does with it.** `[review]`
  A review on GitHub carries findings, their tally, and notes about this review only: findings it left out, the round, the size of the diff, when the next automatic review runs.
  It never carries an advert for a feature, a review mode, a command, or a UI, a link to the same review somewhere else, onboarding or "did you know" text, or a teaser for a deeper review mode.
  Most pull requests get a Standard review, and agents read most reviews, so one fixed line costs tokens on every review for every reader.
  The reader already has the review in front of them.
  Discovery belongs in the PostHog Review UI, the docs, and the product's own onboarding, never in review output.
- **A change that adds text to a posted review needs the product owner's approval in that pull request.** `[review]`
  This covers new notes, footers, and summary lines, and longer copy in existing ones.
  A self-driving or Inbox-started task never adds one on its own.
