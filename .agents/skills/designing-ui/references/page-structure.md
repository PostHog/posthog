# Page structure

How a scene is put together: its shell, its skeleton and its sections.
Spacing and grouping inside a section are in [layout.md](layout.md).
What the scene shows is decided in [platform-ux.md](../../../../frontend/src/platform-ux.md).

## The shell is declared

- A scene picks its shell with `layout` in its scene config (`SceneConfig` in `frontend/src/scenes/sceneTypes.ts`, which documents each value).
  The default, `app`, gives the navigation and the scene padding. `app-container` also centers the scene at a max width.
- Do not rebuild a shell in the scene's own markup: no page-level padding, max width, centering or full-height wrapper. Set `layout` instead.
- The other values remove the padding or the navigation. A new scene uses `app` unless it is one tool that fills the space, such as an editor, or a page outside the app, such as sign-up.

## The skeleton

In an `app` or `app-container` scene:

- The root is `SceneContent`. It stacks its children in one column with one gap.
- The title row is `SceneTitleSection`. It renders the LemonUI or the quill title row by itself, so a scene never builds its own.
- A titled block is `SceneSection`. It renders the heading, the description and the section's actions, so a scene never hand-builds a heading and a `div` for one.
- `SceneDivider` separates groups of sections, when spacing does not already ([layout.md](layout.md) "Containers").
- Scene actions follow [layout/scenes/AGENTS.md](../../../../frontend/src/layout/scenes/AGENTS.md).

All four are in `frontend/src/layout/scenes/components/`.

## Custom layout

- The column is the default. Before you write a page-level grid, absolute positioning or a fixed pixel size, find a comparable scene and use its structure ([frontend/src/AGENTS.md](../../../../frontend/src/AGENTS.md) Rule 1).
- When the content needs its own layout, such as a canvas or a two-pane editor, keep that layout inside one section, and say in a comment what the column could not do.

## Check

- Run `ui_scope.py screen <story or scene file>`. Its "Page skeleton" line says which skeleton parts the files in scope use.
- Put the scene next to a comparable one. The title row, the section headings and the spacing between sections match.
