# Virtuous API inventory

Reference: [Virtuous CRM+ API collection](https://docs.virtuoussoftware.com/api/collections/19331481/UVeAuTw4?segregateAuth=true&versionTag=latest).
Use a bearer API key. Its permission group must allow reads for each resource below.
Virtuous documents permission groups, not endpoint-specific token scopes.

| Table                     | Route                                   | Required read access      | One row per       | Primary key                    | Sync mode    |
| ------------------------- | --------------------------------------- | ------------------------- | ----------------- | ------------------------------ | ------------ |
| `communications`          | `GET /api/Communication/ByCampaign/:id` | Campaigns, communications | Communication     | `communicationId`              | Full refresh |
| `project_notes`           | `GET /api/ProjectNote/ByProject/:id`    | Projects, project notes   | Project note      | `id`                           | Full refresh |
| `volunteers`              | `GET /api/Volunteer/Search`             | Volunteers                | Volunteer sign-up | `id`                           | Full refresh |
| `volunteer_opportunities` | `POST /api/VolunteerOpportunity/Query`  | Volunteer opportunities   | Opportunity       | `id`                           | Incremental  |
| `volunteer_attendance`    | See the attendance note below           | Volunteers, attendance    | Attendance record | `volunteerOpportunityId`, `id` | Full refresh |

- These routes, except volunteer attendance, return rows in `list` and a count in `total`. The source sends `skip` and `take` as query parameters. The reference omits those parameters for the opportunity query.
- Communications reads campaigns through `POST /api/Campaign/Query` and requests each campaign's communications. The by-campaign route supports sorting by `Id`. It returns `communicationId`, which also identifies a communication in `GET /api/Communication/:communicationId`.
- Opportunity query options list `Last Modified Date` with `OnOrAfter`. The source uses `modifiedDateTimeUtc` as its watermark. The communications and volunteer routes do not document a modified-date filter.
- Authenticated verification is pending. Check the page boundaries and ordering for all five routes. For opportunities, compare an unfiltered page with a query that uses a future modified date.
- Project notes reads projects through `POST /api/Project/Query` and requests each project's notes with `skip` and `take`. Note rows do not carry their project, so the source adds the project id as `_projects_id`. `GET /api/ProjectNote/:noteId` reads a note without its project, so the note id is the key.
- Volunteer attendance reads sign-ups through `GET /api/Volunteer/Search`. It then calls `GET /api/VolunteerOpportunity/:volunteerOpportunityId/Volunteers/:volunteerId/Attendance` once for each sign-up. That route returns a bare JSON array and documents no paging parameters. `GET /api/VolunteerOpportunity/:volunteerOpportunityId/Attendance/:id` scopes the attendance id to its opportunity, so the key includes the opportunity id.
- Neither route documents a modified-date filter, so both tables use full refresh.
- Not built: `GET /api/RecurringGiftPayment/:recurringGiftId` documents `skip` and `take` but shows one payment object, not a page. `GET /api/ProjectExpense` documents `take` and `count` but no `skip`, so later pages cannot be read reliably.
