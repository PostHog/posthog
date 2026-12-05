# Hogs in PostHog

Open **Hogs** in the Today navigation rail. **Needs you** gathers decisions from your Hogs. Select a Hog to chat, or use its **Overview** to open tasks, inbox reports, files, routines, mission and goals, facts, sources, or rules. Expand a section to jump to an item. When the overview is hidden, or on a smaller screen, use **Show overview** in the Hog header.

Use the **New Hog** button beside Search to give a Hog a mission. You can rename a Hog, change its appearance, or archive it in **Hog settings**. Archiving or deleting a Hog stops its running reply and tasks. Hog and detail links reopen in the same project.

Hogs starts empty for each project member. When you create a Hog with a mission in the app, Hogs posts the mission as the first message of its conversation. That message creates the conversation task in PostHog Tasks and starts its first run. If the run cannot start, the conversation shows the reason as the reply. A topic created through the REST API only saves the title and mission, and its conversation starts with the first message you send.

The topic conversation can start independent tasks. Each project member can have up to three of these tasks running at once, across all of their Hogs. Each task appears beside the message that started it and in the **Tasks** section. Open a task to see its conversation, tool activity, and results, or send a follow-up. Results and questions return to the topic conversation. When you stop a task, the topic conversation does not continue by itself. New topic conversations receive the delegation scope when they start.

Each rule on a Hog names a kind of action and says Allow, Ask first or Block. The agent gets the Hog's rules with every message and every task it starts. It is told to ask you before an action that a rule marks Ask first, and to skip an action that a rule blocks.

The **Start a follow-up task** rule also covers tasks the topic conversation starts. With Ask first, the task waits in **Needs you** until you approve it, and starts then. With Block, the conversation cannot start tasks, and it tells you which rule stops it. Tasks you start yourself are not affected.

## Local development

Enable the Tasks and MCP intents with `bin/hogli dev:setup`. From the repository root, start PostHog.

```sh
bin/hogli start -y -d
bin/hogli wait
```

Open Hogs in the Today navigation at `http://localhost:8010`. Run the backend tests with `pytest products/hogs/backend/tests`.
