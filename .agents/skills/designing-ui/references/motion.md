# Motion

Motion in PostHog shows a change of state.
It never decorates.

## Rules

- Animate only a change the person needs to notice: something opened, closed, moved, loaded, failed or finished.
  An entrance animation on static content, a hover that scales a card, or a pulse on data that does not change is decoration. Remove it.
- Quill and LemonUI components already animate their own popups, so do not add a second animation on top.
- A scene loads straight into its content. No staggered or choreographed page-load sequence.
- Loading uses a skeleton that matches the final layout, not a spinner in the middle of the content.
  The choice between Skeleton, Spinner, a loading button and Progress is in [design.md](../../../../frontend/src/design.md) §3 ("Loading and progress").
- A pulsing dot is only for a live state, such as a running process (design.md §3, "Small status").
- Use the quill animation tokens in design.md §2 ("Tokens") before you write a keyframe.

## Reduced motion

- Every animation you add has a `motion-reduce:` variant, or a `prefers-reduced-motion` block in CSS.
- Reduced motion keeps the change of state visible.
  Swap the movement for an instant change or a short fade. Do not remove the feedback.
- The full rule and an example are in [anti-patterns.md](../../writing-ui-components/references/anti-patterns.md) ("Animation without a reduced-motion variant").

## Check

- Turn on reduced motion in the OS or the browser's rendering settings, and use the surface again. Every change of state is still visible.
- Every animation on the surface answers "what changed?". If one does not, remove it.
