`hog setup` installs PostHog in the user's app and checks that the first event arrives. `hog setup` works for every kind of app, including a static HTML site. `hog` is PostHog's command line. Each run of `hog setup` does the next step and prints JSON. The `next` field of that JSON says what to do before the next run.

1. Run `hog --version`. If hog is missing, install it. On macOS and Linux, run `curl -fsSL https://posthog.com/install.sh | sh`. On Windows, run `irm https://posthog.com/install.ps1 | iex` in PowerShell. If the install script cannot run, for example because the environment blocks it, install hog with `npm install -g hog` or another method from https://github.com/PostHog/posthog/blob/master/hog/README.md#install.
2. Run `hog setup` in the folder of the user's app.
3. Do what `next` says, then run `hog setup` again. Stop when `next.kind` is `done`. If `hog setup` prints an error, do what the error's `hint` says. If you cannot fix the error, show it to the user and ask them how to go on.

{region_note}At the login step, send the user the link from `hog setup`. Only the user approves the login, and they select project {project_id}. If they reject it or it expires, ask them how to go on.
