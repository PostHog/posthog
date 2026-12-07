# Hogs in PostHog

Open **Hogs** in the Today navigation rail. **Needs you** gathers decisions from your Hogs. Select a Hog to chat, or use its **Overview** to open tasks, inbox reports, files, routines, mission and goals, facts, sources, or rules. Expand a section to jump to an item. When the overview is hidden, or on a smaller screen, use **Show overview** in the Hog header.

Use **New Hog** beside Search to ask a question or give a Hog an ongoing responsibility. You can rename a Hog, change its appearance, or archive it in **Hog settings**. Archiving or deleting a Hog stops its running reply and tasks. Hog and detail links reopen in the same project.

Hogs starts empty for each project member. The first message creates the conversation task in PostHog Tasks and starts its first run. A Hog saves a mission when you give it work to own over time. You can give it a mission later from the same chat.

The topic conversation can start independent tasks. Each project member can have up to three of these tasks running at once, across all of their Hogs. Each task appears beside the message that started it and in the **Tasks** section. Open a task to see its conversation, tool activity, and results, or send a follow-up. Results and questions return to the topic conversation. When you stop a task, the topic conversation does not continue by itself. New topic conversations receive the delegation scope when they start.

A watch can alert you when something happens or ask for a digest on a schedule. An alert stays quiet when its condition is not met. A digest asks for a report each time the watch runs. A quiet report can be held by the inbox's report rules.

A Hog may offer a daily check in chat when you return to the same measure. If you accept, the Hog saves a goal using the saved insight and starts checking it daily.

When a task needs an external service, the Hog can link you to its connection settings. Confirm the connection in chat to continue the original request. A watch or routine can use a connection you already shared with that agent. If it needs separate access, the Hog asks before using it.

Each rule on a Hog names a kind of action and says Allow, Ask first or Block. The agent gets the Hog's rules with every message and every task it starts. It is told to ask you before an action that a rule marks Ask first, and to skip an action that a rule blocks.

The **Start a follow-up task** rule also covers tasks the topic conversation starts. With Ask first, the task waits in **Needs you** until you approve it, and starts then. With Block, the conversation cannot start tasks, and it tells you which rule stops it. Tasks you start yourself are not affected.

## Local development

Enable the Tasks and MCP intents with `bin/hogli dev:setup`. From the repository root, start PostHog.

```sh
bin/hogli start -y -d
bin/hogli wait
```

Open Hogs in the Today navigation at `http://localhost:8010`. Run the backend tests with `pytest products/hogs/backend/tests`.

### Run a goal check and dispatch locally

Set `HOGS_GOAL_SCOUT_DISPATCH` in the process running the check. The default is off. To check a local QA Hog and start eligible pending research in one process, replace the project and Hog IDs and run this from the repository root. This can start billable Scout work.

```sh
flox activate -- bash -c 'HOGS_GOAL_SCOUT_DISPATCH=true HOGS_QA_TEAM=PROJECT_ID HOGS_QA_TOPICS=HOG_UUID python manage.py shell' <<'PY'
import os

from django.test import RequestFactory
from rest_framework.request import Request
from rest_framework.test import force_authenticate

from products.hogs.backend.goal_checks import check_goals
from products.hogs.backend.goal_scouts import advance_research, provision_goal_scout
from products.hogs.backend.models import Topic

team_id = int(os.environ["HOGS_QA_TEAM"])
for topic_id in os.environ["HOGS_QA_TOPICS"].split(","):
    hog = Topic.objects.for_team(team_id).get(pk=topic_id, deleted=False, archived=False)
    print(check_goals(team_id, hog.owner_id, hog.pk))
    hog.refresh_from_db()
    pending = {
        row["goal_id"]
        for row in hog.state.get("pending_goal_research", [])
        if row["status"] in {"pending", "record_refused"}
    }
    request = RequestFactory().post("/")
    force_authenticate(request, user=hog.owner)
    for goal in hog.state["topic"]["goals"]:
        if goal["id"] in pending:
            provision_goal_scout(hog, goal, Request(request))
    advance_research(hog)
    hog.refresh_from_db()
    for row in hog.state.get("goal_scout_runs", {}).values():
        print(row["trigger_id"], row["state"], row["workflow_id"])
PY
```
