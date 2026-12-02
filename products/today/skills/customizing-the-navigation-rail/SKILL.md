---
name: customizing-the-navigation-rail
metadata:
  audience: customer
  feature_flag: today-rail-nav
description: >
  Builds and changes the user's own PostHog navigation rail with the today-places MCP tools. Use when the
  user asks to add a page, product, dashboard, insight or flag to their navigation, make a new place or
  section in the sidebar, group links, rename or reorder places or links, move a link to another place,
  pin a page as its own tile on the rail, show the rail with icons only, or reset the navigation.
---

# Customizing the navigation rail

The rail is the column of tiles on the left of PostHog. Each tile is a **place**.
A place opens a sidebar of **links** and **section headings**: a heading groups the links after it, up to the next heading.
A **link tile** is a place with `link` set: it opens one page and has no sidebar.
The rail belongs to one user in one project, so a change affects nobody else.

## Workflow

1. **Read the rail first.** Call `today-places-list`.
   Every other tool needs the place ids and item ids it returns, so never guess an id.
   If `places` is null, the user has not opened the new navigation yet. Tell them to open PostHog once, then try again.
2. **Find the paths of the pages.** A link's `href` is the page's path inside PostHog without the `/project/<id>` prefix, for example `/insights/abc123`.
   Take a record's path from the tool that returned the record, or from a link already on the rail.
   When you do not know the path of a page, ask the user. Do not invent one.
   A link to another website is refused.
3. **Make the change with the smallest tool that does it:**
   - New place with content: `today-places-create` with `items`, in one call.
   - New section with links in an existing place: `today-places-items-add` with the heading first and its links after it, in one call.
   - One page as its own tile: `today-places-create` with `link`.
   - Rename, new icon, automatic Pinned and Recents sections, or a new position on the rail: `today-places-update`.
   - Rename a link or a heading: `today-places-items-update`.
   - Reorder a link, or move or copy it to another place: `today-places-items-move`.
   - Icons with labels, or icons only: `today-places-display-update`.
4. **Check the result.** Call `today-places-list` again and tell the user what is now on the rail, in their words.
   The app shows the change when the user returns to the PostHog window.

## Decisions to leave to the user

- Ask before `today-places-delete`, `today-places-items-remove` and `today-places-reset`. They remove what the user built.
- Keep the user's names. Rename a place or link only when they ask.
- When the user's request could fit an existing place, ask whether to add to that place or make a new one.

## Limits

A rail holds at most 40 places, and a place holds at most 150 links and headings.
Names are cut to 120 characters.
