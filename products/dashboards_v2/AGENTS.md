# Dashboards v2 agent guide

Dashboards v2 is a set of primitives that a host composes: grid, tiles, sections, tabs, panels, filters and the time range picker.
The `/dashboard-v2` scene, behind the `dashboard-v2` and `dashboard-v2-users` feature flags, is one host.
Other products, such as APM and web analytics, compose the same primitives on their own pages.

## Read the guide for your area first

Topic rules live in [`.agents/`](.agents/).
Before you write or review code in an area below, open its guide.
Each row is the only place that says when to read a guide, so a new guide gets a new row here.

| Guide                                            | Read it before you write or review                                                                                       |
| ------------------------------------------------ | ------------------------------------------------------------------------------------------------------------------------ |
| [.agents/primitives.md](.agents/primitives.md)   | Any file under `frontend/`, or a change to what one primitive imports from another or from the host                      |
| [.agents/performance.md](.agents/performance.md) | A change to how tiles, panels or the grid render, what a context holds, or when a query runs                             |
| [.agents/composing.md](.agents/composing.md)     | Putting a dashboard, a tile or a filter bar on another product's page, or a change to the props or JSON a host passes in |
| [.agents/filters.md](.agents/filters.md)         | A kind of filter, a breakdown, the time range, how a chart combines filters, or how a query runner applies them          |

## Skills

- `/adding-dashboard-v2-panel-types`: before you add or change a panel type under `frontend/panels/`.
- `/adding-dashboard-v2-custom-content`: before you put a product's own component in a tile, or change a content package.
- `/verifying-dashboards-v2`: before you report a change a person would see on a board as done, including imports.
