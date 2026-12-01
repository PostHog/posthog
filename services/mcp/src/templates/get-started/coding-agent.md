`hog setup` installs PostHog in the user's app and checks that the first event arrives. `hog` is PostHog's command line. Each run of `hog setup` does the next step and prints JSON. The `next` field of that JSON says what to do before the next run.

1. Install hog with `curl -fsSL https://releases.posthog.com/hog/install.sh | sh` on macOS or Linux, or with `npm install -g hog`.
2. Run `hog setup` in the folder of the user's app.
3. Do what `next` says, then run `hog setup` again. Stop when `next.kind` is `done`.

{region_note}At the login step, the user opens the link from `hog setup` and selects project {project_id}.
