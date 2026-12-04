/**
 * Auto-generated from the Django backend OpenAPI schema.
 * MCP service uses these Zod schemas for generated tool handlers.
 * To regenerate: hogli build:openapi
 *
 * PostHog API - MCP 12 enabled ops
 * OpenAPI spec version: 1.0.0
 */
import * as zod from 'zod'

/**
 * The person's own navigation rail in this project, top to bottom. Each place is a tile that opens a sidebar of links and section headings, or a link tile that opens one page. Use the ids from here to change places and items. places is null until the person opens the new navigation once. 404 when the person does not have the new navigation.
 * @summary List the places on the rail
 */
export const TodayPlacesRetrieveParams = () => zod.object({
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

/**
 * PATCH renames a place, changes its icon or automatic sections, or moves it on the rail. DELETE removes it from the rail.
 * @summary Change or remove a place
 */
export const todayPlacesPartialUpdatePathPlaceIdRegExp = new RegExp(
    '^(?!(?:display|reset|create|icons)(?:\/|$))[A-Za-z0-9_-]{1,64}$'
)

export const TodayPlacesPartialUpdateParams = () => zod.object({
    place_id: zod.string().regex(todayPlacesPartialUpdatePathPlaceIdRegExp),
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

export const todayPlacesPartialUpdateBodyNameMax = 120

export const todayPlacesPartialUpdateBodyPositionMin = 0

export const TodayPlacesPartialUpdateBody = () => zod.object({
    name: zod.string().max(todayPlacesPartialUpdateBodyNameMax).optional().describe('New name under the tile.'),
    icon: zod
        .enum([
            'home',
            'chats',
            'hogs',
            'analytics',
            'people',
            'release',
            'monitor',
            'automate',
            'data',
            'star',
            'bolt',
            'bug',
            'flask',
            'rocket',
            'heart',
            'target',
            'book',
            'globe',
            'letter',
            'sparkles',
            'folder',
            'bell',
            'code',
            'shield',
            'stack',
            'dashboard',
            'list',
            'graph',
            'pulse',
            'bulb',
            'calendar',
            'cake',
            'megaphone',
            'wrench',
            'testtube',
            'notebook',
            'piggy',
            'coffee',
            'puzzle',
            'lock',
            'headset',
        ])
        .describe(
            '\* `home` - Home\n\* `chats` - Chats\n\* `hogs` - Hogs\n\* `analytics` - Analytics\n\* `people` - People\n\* `release` - Release\n\* `monitor` - Monitor\n\* `automate` - Automate\n\* `data` - Data\n\* `star` - Star\n\* `bolt` - Bolt\n\* `bug` - Bug\n\* `flask` - Flask\n\* `rocket` - Rocket\n\* `heart` - Heart\n\* `target` - Target\n\* `book` - Book\n\* `globe` - Globe\n\* `letter` - Letter\n\* `sparkles` - Sparkles\n\* `folder` - Folder\n\* `bell` - Bell\n\* `code` - Code\n\* `shield` - Shield\n\* `stack` - Stack\n\* `dashboard` - Dashboard\n\* `list` - List\n\* `graph` - Graph\n\* `pulse` - Pulse\n\* `bulb` - Light bulb\n\* `calendar` - Calendar\n\* `cake` - Cake\n\* `megaphone` - Megaphone\n\* `wrench` - Wrench\n\* `testtube` - Test tube\n\* `notebook` - Notebook\n\* `piggy` - Piggy bank\n\* `coffee` - Coffee\n\* `puzzle` - Puzzle\n\* `lock` - Lock\n\* `headset` - Headset'
        )
        .optional()
        .describe(
            'New icon of the tile.\n\n\* `home` - Home\n\* `chats` - Chats\n\* `hogs` - Hogs\n\* `analytics` - Analytics\n\* `people` - People\n\* `release` - Release\n\* `monitor` - Monitor\n\* `automate` - Automate\n\* `data` - Data\n\* `star` - Star\n\* `bolt` - Bolt\n\* `bug` - Bug\n\* `flask` - Flask\n\* `rocket` - Rocket\n\* `heart` - Heart\n\* `target` - Target\n\* `book` - Book\n\* `globe` - Globe\n\* `letter` - Letter\n\* `sparkles` - Sparkles\n\* `folder` - Folder\n\* `bell` - Bell\n\* `code` - Code\n\* `shield` - Shield\n\* `stack` - Stack\n\* `dashboard` - Dashboard\n\* `list` - List\n\* `graph` - Graph\n\* `pulse` - Pulse\n\* `bulb` - Light bulb\n\* `calendar` - Calendar\n\* `cake` - Cake\n\* `megaphone` - Megaphone\n\* `wrench` - Wrench\n\* `testtube` - Test tube\n\* `notebook` - Notebook\n\* `piggy` - Piggy bank\n\* `coffee` - Coffee\n\* `puzzle` - Puzzle\n\* `lock` - Lock\n\* `headset` - Headset'
        ),
    show_pinned: zod.boolean().optional().describe('Whether the sidebar shows pinned pages.'),
    show_recents: zod.boolean().optional().describe('Whether the sidebar shows recent pages.'),
    all_products: zod.boolean().optional().describe('Whether Pinned and Recents list pages from every product.'),
    position: zod
        .number()
        .min(todayPlacesPartialUpdateBodyPositionMin)
        .nullish()
        .describe('New index on the rail, 0 for the top.'),
})

/**
 * PATCH renames a place, changes its icon or automatic sections, or moves it on the rail. DELETE removes it from the rail.
 * @summary Change or remove a place
 */
export const todayPlacesDestroyPathPlaceIdRegExp = new RegExp(
    '^(?!(?:display|reset|create|icons)(?:\/|$))[A-Za-z0-9_-]{1,64}$'
)

export const TodayPlacesDestroyParams = () => zod.object({
    place_id: zod.string().regex(todayPlacesDestroyPathPlaceIdRegExp),
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

/**
 * Sets the icon of a place's tile on the rail, or of one link in its sidebar when item_id is given. Leave icon out to go back to the default icon.
 * @summary Change the icon of a place or a link
 */
export const todayPlacesIconUpdatePathPlaceIdRegExp = new RegExp(
    '^(?!(?:display|reset|create|icons)(?:\/|$))[A-Za-z0-9_-]{1,64}$'
)

export const TodayPlacesIconUpdateParams = () => zod.object({
    place_id: zod.string().regex(todayPlacesIconUpdatePathPlaceIdRegExp),
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

export const todayPlacesIconUpdateBodyItemIdMax = 64

export const TodayPlacesIconUpdateBody = () => zod.object({
    item_id: zod
        .string()
        .max(todayPlacesIconUpdateBodyItemIdMax)
        .nullish()
        .describe("Id of a link inside the place. Leave out to change the icon of the place's tile on the rail."),
    icon: zod
        .union([
            zod
                .enum([
                    'home',
                    'chats',
                    'hogs',
                    'analytics',
                    'people',
                    'release',
                    'monitor',
                    'automate',
                    'data',
                    'star',
                    'bolt',
                    'bug',
                    'flask',
                    'rocket',
                    'heart',
                    'target',
                    'book',
                    'globe',
                    'letter',
                    'sparkles',
                    'folder',
                    'bell',
                    'code',
                    'shield',
                    'stack',
                    'dashboard',
                    'list',
                    'graph',
                    'pulse',
                    'bulb',
                    'calendar',
                    'cake',
                    'megaphone',
                    'wrench',
                    'testtube',
                    'notebook',
                    'piggy',
                    'coffee',
                    'puzzle',
                    'lock',
                    'headset',
                ])
                .describe(
                    '\* `home` - Home\n\* `chats` - Chats\n\* `hogs` - Hogs\n\* `analytics` - Analytics\n\* `people` - People\n\* `release` - Release\n\* `monitor` - Monitor\n\* `automate` - Automate\n\* `data` - Data\n\* `star` - Star\n\* `bolt` - Bolt\n\* `bug` - Bug\n\* `flask` - Flask\n\* `rocket` - Rocket\n\* `heart` - Heart\n\* `target` - Target\n\* `book` - Book\n\* `globe` - Globe\n\* `letter` - Letter\n\* `sparkles` - Sparkles\n\* `folder` - Folder\n\* `bell` - Bell\n\* `code` - Code\n\* `shield` - Shield\n\* `stack` - Stack\n\* `dashboard` - Dashboard\n\* `list` - List\n\* `graph` - Graph\n\* `pulse` - Pulse\n\* `bulb` - Light bulb\n\* `calendar` - Calendar\n\* `cake` - Cake\n\* `megaphone` - Megaphone\n\* `wrench` - Wrench\n\* `testtube` - Test tube\n\* `notebook` - Notebook\n\* `piggy` - Piggy bank\n\* `coffee` - Coffee\n\* `puzzle` - Puzzle\n\* `lock` - Lock\n\* `headset` - Headset'
                ),
            zod.null(),
        ])
        .optional()
        .describe(
            "Icon key from the icon list. Leave out to reset: a link or link tile shows its page's own icon, and a place shows the star.\n\n\* `home` - Home\n\* `chats` - Chats\n\* `hogs` - Hogs\n\* `analytics` - Analytics\n\* `people` - People\n\* `release` - Release\n\* `monitor` - Monitor\n\* `automate` - Automate\n\* `data` - Data\n\* `star` - Star\n\* `bolt` - Bolt\n\* `bug` - Bug\n\* `flask` - Flask\n\* `rocket` - Rocket\n\* `heart` - Heart\n\* `target` - Target\n\* `book` - Book\n\* `globe` - Globe\n\* `letter` - Letter\n\* `sparkles` - Sparkles\n\* `folder` - Folder\n\* `bell` - Bell\n\* `code` - Code\n\* `shield` - Shield\n\* `stack` - Stack\n\* `dashboard` - Dashboard\n\* `list` - List\n\* `graph` - Graph\n\* `pulse` - Pulse\n\* `bulb` - Light bulb\n\* `calendar` - Calendar\n\* `cake` - Cake\n\* `megaphone` - Megaphone\n\* `wrench` - Wrench\n\* `testtube` - Test tube\n\* `notebook` - Notebook\n\* `piggy` - Piggy bank\n\* `coffee` - Coffee\n\* `puzzle` - Puzzle\n\* `lock` - Lock\n\* `headset` - Headset"
        ),
})

/**
 * Adds links and section headings to a place's sidebar. A section heading groups the links after it, up to the next heading, so add a heading and then its links in one call.
 * @summary Add links and sections to a place
 */
export const todayPlacesItemsCreatePathPlaceIdRegExp = new RegExp(
    '^(?!(?:display|reset|create|icons)(?:\/|$))[A-Za-z0-9_-]{1,64}$'
)

export const TodayPlacesItemsCreateParams = () => zod.object({
    place_id: zod.string().regex(todayPlacesItemsCreatePathPlaceIdRegExp),
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

export const todayPlacesItemsCreateBodyItemsItemLabelMax = 120

export const todayPlacesItemsCreateBodyItemsItemHrefMax = 2000

export const todayPlacesItemsCreateBodyItemsItemTypeMax = 100

export const todayPlacesItemsCreateBodyPositionMin = 0

export const TodayPlacesItemsCreateBody = () => zod.object({
    items: zod
        .array(
            zod.object({
                kind: zod
                    .enum(['link', 'section'])
                    .describe('\* `link` - Link\n\* `section` - Section')
                    .describe(
                        'link: a row that opens a page. section: a heading that groups the links after it.\n\n\* `link` - Link\n\* `section` - Section'
                    ),
                label: zod
                    .string()
                    .max(todayPlacesItemsCreateBodyItemsItemLabelMax)
                    .describe('Name of the page or the section.'),
                href: zod
                    .string()
                    .max(todayPlacesItemsCreateBodyItemsItemHrefMax)
                    .nullish()
                    .describe(
                        'Required for a link. Path of the page inside PostHog, starting with \/, such as \/insights or \/dashboard\/12. Leave out the \/project\/<id> prefix. Links to other sites are rejected.'
                    ),
                type: zod
                    .string()
                    .max(todayPlacesItemsCreateBodyItemsItemTypeMax)
                    .nullish()
                    .describe(
                        'Record type when the link opens one record, such as insight, dashboard, feature_flag or cohort. Leave out for a product page.'
                    ),
                icon: zod
                    .union([
                        zod
                            .enum([
                                'home',
                                'chats',
                                'hogs',
                                'analytics',
                                'people',
                                'release',
                                'monitor',
                                'automate',
                                'data',
                                'star',
                                'bolt',
                                'bug',
                                'flask',
                                'rocket',
                                'heart',
                                'target',
                                'book',
                                'globe',
                                'letter',
                                'sparkles',
                                'folder',
                                'bell',
                                'code',
                                'shield',
                                'stack',
                                'dashboard',
                                'list',
                                'graph',
                                'pulse',
                                'bulb',
                                'calendar',
                                'cake',
                                'megaphone',
                                'wrench',
                                'testtube',
                                'notebook',
                                'piggy',
                                'coffee',
                                'puzzle',
                                'lock',
                                'headset',
                            ])
                            .describe(
                                '\* `home` - Home\n\* `chats` - Chats\n\* `hogs` - Hogs\n\* `analytics` - Analytics\n\* `people` - People\n\* `release` - Release\n\* `monitor` - Monitor\n\* `automate` - Automate\n\* `data` - Data\n\* `star` - Star\n\* `bolt` - Bolt\n\* `bug` - Bug\n\* `flask` - Flask\n\* `rocket` - Rocket\n\* `heart` - Heart\n\* `target` - Target\n\* `book` - Book\n\* `globe` - Globe\n\* `letter` - Letter\n\* `sparkles` - Sparkles\n\* `folder` - Folder\n\* `bell` - Bell\n\* `code` - Code\n\* `shield` - Shield\n\* `stack` - Stack\n\* `dashboard` - Dashboard\n\* `list` - List\n\* `graph` - Graph\n\* `pulse` - Pulse\n\* `bulb` - Light bulb\n\* `calendar` - Calendar\n\* `cake` - Cake\n\* `megaphone` - Megaphone\n\* `wrench` - Wrench\n\* `testtube` - Test tube\n\* `notebook` - Notebook\n\* `piggy` - Piggy bank\n\* `coffee` - Coffee\n\* `puzzle` - Puzzle\n\* `lock` - Lock\n\* `headset` - Headset'
                            ),
                        zod.null(),
                    ])
                    .optional()
                    .describe(
                        'Icon key. Leave out to show the icon of the product the link points to.\n\n\* `home` - Home\n\* `chats` - Chats\n\* `hogs` - Hogs\n\* `analytics` - Analytics\n\* `people` - People\n\* `release` - Release\n\* `monitor` - Monitor\n\* `automate` - Automate\n\* `data` - Data\n\* `star` - Star\n\* `bolt` - Bolt\n\* `bug` - Bug\n\* `flask` - Flask\n\* `rocket` - Rocket\n\* `heart` - Heart\n\* `target` - Target\n\* `book` - Book\n\* `globe` - Globe\n\* `letter` - Letter\n\* `sparkles` - Sparkles\n\* `folder` - Folder\n\* `bell` - Bell\n\* `code` - Code\n\* `shield` - Shield\n\* `stack` - Stack\n\* `dashboard` - Dashboard\n\* `list` - List\n\* `graph` - Graph\n\* `pulse` - Pulse\n\* `bulb` - Light bulb\n\* `calendar` - Calendar\n\* `cake` - Cake\n\* `megaphone` - Megaphone\n\* `wrench` - Wrench\n\* `testtube` - Test tube\n\* `notebook` - Notebook\n\* `piggy` - Piggy bank\n\* `coffee` - Coffee\n\* `puzzle` - Puzzle\n\* `lock` - Lock\n\* `headset` - Headset'
                    ),
            })
        )
        .describe('Links and section headings to add, in order. A section groups the links after it.'),
    position: zod
        .number()
        .min(todayPlacesItemsCreateBodyPositionMin)
        .nullish()
        .describe("Index in the place's item list where the new items go. Leave out to add them last."),
})

/**
 * PATCH renames a link or a section heading, or changes a link's icon. DELETE removes it from the place. Removing a heading keeps its links.
 * @summary Change or remove a link or section
 */
export const todayPlacesItemsPartialUpdatePathItemIdRegExp = new RegExp('^[A-Za-z0-9_-]{1,64}$')
export const todayPlacesItemsPartialUpdatePathPlaceIdRegExp = new RegExp(
    '^(?!(?:display|reset|create|icons)(?:\/|$))[A-Za-z0-9_-]{1,64}$'
)

export const TodayPlacesItemsPartialUpdateParams = () => zod.object({
    item_id: zod.string().regex(todayPlacesItemsPartialUpdatePathItemIdRegExp),
    place_id: zod.string().regex(todayPlacesItemsPartialUpdatePathPlaceIdRegExp),
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

export const todayPlacesItemsPartialUpdateBodyLabelMax = 120

export const TodayPlacesItemsPartialUpdateBody = () => zod.object({
    label: zod
        .string()
        .max(todayPlacesItemsPartialUpdateBodyLabelMax)
        .optional()
        .describe('New name. For a link, the name shown in this place; for a section, its heading.'),
    icon: zod
        .union([
            zod
                .enum([
                    'home',
                    'chats',
                    'hogs',
                    'analytics',
                    'people',
                    'release',
                    'monitor',
                    'automate',
                    'data',
                    'star',
                    'bolt',
                    'bug',
                    'flask',
                    'rocket',
                    'heart',
                    'target',
                    'book',
                    'globe',
                    'letter',
                    'sparkles',
                    'folder',
                    'bell',
                    'code',
                    'shield',
                    'stack',
                    'dashboard',
                    'list',
                    'graph',
                    'pulse',
                    'bulb',
                    'calendar',
                    'cake',
                    'megaphone',
                    'wrench',
                    'testtube',
                    'notebook',
                    'piggy',
                    'coffee',
                    'puzzle',
                    'lock',
                    'headset',
                ])
                .describe(
                    '\* `home` - Home\n\* `chats` - Chats\n\* `hogs` - Hogs\n\* `analytics` - Analytics\n\* `people` - People\n\* `release` - Release\n\* `monitor` - Monitor\n\* `automate` - Automate\n\* `data` - Data\n\* `star` - Star\n\* `bolt` - Bolt\n\* `bug` - Bug\n\* `flask` - Flask\n\* `rocket` - Rocket\n\* `heart` - Heart\n\* `target` - Target\n\* `book` - Book\n\* `globe` - Globe\n\* `letter` - Letter\n\* `sparkles` - Sparkles\n\* `folder` - Folder\n\* `bell` - Bell\n\* `code` - Code\n\* `shield` - Shield\n\* `stack` - Stack\n\* `dashboard` - Dashboard\n\* `list` - List\n\* `graph` - Graph\n\* `pulse` - Pulse\n\* `bulb` - Light bulb\n\* `calendar` - Calendar\n\* `cake` - Cake\n\* `megaphone` - Megaphone\n\* `wrench` - Wrench\n\* `testtube` - Test tube\n\* `notebook` - Notebook\n\* `piggy` - Piggy bank\n\* `coffee` - Coffee\n\* `puzzle` - Puzzle\n\* `lock` - Lock\n\* `headset` - Headset'
                ),
            zod.null(),
        ])
        .optional()
        .describe(
            "New icon of a link. Null shows the page's own icon.\n\n\* `home` - Home\n\* `chats` - Chats\n\* `hogs` - Hogs\n\* `analytics` - Analytics\n\* `people` - People\n\* `release` - Release\n\* `monitor` - Monitor\n\* `automate` - Automate\n\* `data` - Data\n\* `star` - Star\n\* `bolt` - Bolt\n\* `bug` - Bug\n\* `flask` - Flask\n\* `rocket` - Rocket\n\* `heart` - Heart\n\* `target` - Target\n\* `book` - Book\n\* `globe` - Globe\n\* `letter` - Letter\n\* `sparkles` - Sparkles\n\* `folder` - Folder\n\* `bell` - Bell\n\* `code` - Code\n\* `shield` - Shield\n\* `stack` - Stack\n\* `dashboard` - Dashboard\n\* `list` - List\n\* `graph` - Graph\n\* `pulse` - Pulse\n\* `bulb` - Light bulb\n\* `calendar` - Calendar\n\* `cake` - Cake\n\* `megaphone` - Megaphone\n\* `wrench` - Wrench\n\* `testtube` - Test tube\n\* `notebook` - Notebook\n\* `piggy` - Piggy bank\n\* `coffee` - Coffee\n\* `puzzle` - Puzzle\n\* `lock` - Lock\n\* `headset` - Headset"
        ),
})

/**
 * PATCH renames a link or a section heading, or changes a link's icon. DELETE removes it from the place. Removing a heading keeps its links.
 * @summary Change or remove a link or section
 */
export const todayPlacesItemsDestroyPathItemIdRegExp = new RegExp('^[A-Za-z0-9_-]{1,64}$')
export const todayPlacesItemsDestroyPathPlaceIdRegExp = new RegExp(
    '^(?!(?:display|reset|create|icons)(?:\/|$))[A-Za-z0-9_-]{1,64}$'
)

export const TodayPlacesItemsDestroyParams = () => zod.object({
    item_id: zod.string().regex(todayPlacesItemsDestroyPathItemIdRegExp),
    place_id: zod.string().regex(todayPlacesItemsDestroyPathPlaceIdRegExp),
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

/**
 * Reorders an item inside its place, or moves or copies it to another place. Returns the place it lands in.
 * @summary Move or copy a link or section
 */
export const todayPlacesItemsMoveCreatePathItemIdRegExp = new RegExp('^[A-Za-z0-9_-]{1,64}$')
export const todayPlacesItemsMoveCreatePathPlaceIdRegExp = new RegExp(
    '^(?!(?:display|reset|create|icons)(?:\/|$))[A-Za-z0-9_-]{1,64}$'
)

export const TodayPlacesItemsMoveCreateParams = () => zod.object({
    item_id: zod.string().regex(todayPlacesItemsMoveCreatePathItemIdRegExp),
    place_id: zod.string().regex(todayPlacesItemsMoveCreatePathPlaceIdRegExp),
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

export const todayPlacesItemsMoveCreateBodyPositionMin = 0

export const todayPlacesItemsMoveCreateBodyCopyDefault = false

export const TodayPlacesItemsMoveCreateBody = () => zod.object({
    to_place_id: zod
        .string()
        .nullish()
        .describe('Id of the place to move the item to. Leave out to reorder it inside its place.'),
    position: zod
        .number()
        .min(todayPlacesItemsMoveCreateBodyPositionMin)
        .nullish()
        .describe("Index in the target place's item list. Leave out to put it last."),
    copy: zod
        .boolean()
        .default(todayPlacesItemsMoveCreateBodyCopyDefault)
        .describe('Keep the item in its place and add a copy to the target.'),
})

/**
 * Adds a tile to the rail. Give items to fill its sidebar with links and section headings in one call. Give link instead to make a link tile, which opens one page with no sidebar.
 * @summary Create a place on the rail
 */
export const TodayPlacesCreateCreateParams = () => zod.object({
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

export const todayPlacesCreateCreateBodyNameMax = 120

export const todayPlacesCreateCreateBodyItemsItemLabelMax = 120

export const todayPlacesCreateCreateBodyItemsItemHrefMax = 2000

export const todayPlacesCreateCreateBodyItemsItemTypeMax = 100

export const todayPlacesCreateCreateBodyLinkOneHrefMax = 2000

export const todayPlacesCreateCreateBodyLinkOneLabelMax = 200

export const todayPlacesCreateCreateBodyLinkOneTypeMax = 100

export const todayPlacesCreateCreateBodyLinkOneIconTypeMax = 100

export const todayPlacesCreateCreateBodyLinkOneIconColorItemMax = 200

export const todayPlacesCreateCreateBodyLinkOneIconColorMax = 2

export const todayPlacesCreateCreateBodyPositionMin = 0

export const todayPlacesCreateCreateBodyShowPinnedDefault = true
export const todayPlacesCreateCreateBodyShowRecentsDefault = true
export const todayPlacesCreateCreateBodyAllProductsDefault = false

export const TodayPlacesCreateCreateBody = () => zod.object({
    name: zod.string().max(todayPlacesCreateCreateBodyNameMax).describe('Name under the tile on the rail.'),
    icon: zod
        .union([
            zod
                .enum([
                    'home',
                    'chats',
                    'hogs',
                    'analytics',
                    'people',
                    'release',
                    'monitor',
                    'automate',
                    'data',
                    'star',
                    'bolt',
                    'bug',
                    'flask',
                    'rocket',
                    'heart',
                    'target',
                    'book',
                    'globe',
                    'letter',
                    'sparkles',
                    'folder',
                    'bell',
                    'code',
                    'shield',
                    'stack',
                    'dashboard',
                    'list',
                    'graph',
                    'pulse',
                    'bulb',
                    'calendar',
                    'cake',
                    'megaphone',
                    'wrench',
                    'testtube',
                    'notebook',
                    'piggy',
                    'coffee',
                    'puzzle',
                    'lock',
                    'headset',
                ])
                .describe(
                    '\* `home` - Home\n\* `chats` - Chats\n\* `hogs` - Hogs\n\* `analytics` - Analytics\n\* `people` - People\n\* `release` - Release\n\* `monitor` - Monitor\n\* `automate` - Automate\n\* `data` - Data\n\* `star` - Star\n\* `bolt` - Bolt\n\* `bug` - Bug\n\* `flask` - Flask\n\* `rocket` - Rocket\n\* `heart` - Heart\n\* `target` - Target\n\* `book` - Book\n\* `globe` - Globe\n\* `letter` - Letter\n\* `sparkles` - Sparkles\n\* `folder` - Folder\n\* `bell` - Bell\n\* `code` - Code\n\* `shield` - Shield\n\* `stack` - Stack\n\* `dashboard` - Dashboard\n\* `list` - List\n\* `graph` - Graph\n\* `pulse` - Pulse\n\* `bulb` - Light bulb\n\* `calendar` - Calendar\n\* `cake` - Cake\n\* `megaphone` - Megaphone\n\* `wrench` - Wrench\n\* `testtube` - Test tube\n\* `notebook` - Notebook\n\* `piggy` - Piggy bank\n\* `coffee` - Coffee\n\* `puzzle` - Puzzle\n\* `lock` - Lock\n\* `headset` - Headset'
                ),
            zod.null(),
        ])
        .optional()
        .describe(
            "Icon of the tile. Defaults to star, or to the page's icon for a link tile.\n\n\* `home` - Home\n\* `chats` - Chats\n\* `hogs` - Hogs\n\* `analytics` - Analytics\n\* `people` - People\n\* `release` - Release\n\* `monitor` - Monitor\n\* `automate` - Automate\n\* `data` - Data\n\* `star` - Star\n\* `bolt` - Bolt\n\* `bug` - Bug\n\* `flask` - Flask\n\* `rocket` - Rocket\n\* `heart` - Heart\n\* `target` - Target\n\* `book` - Book\n\* `globe` - Globe\n\* `letter` - Letter\n\* `sparkles` - Sparkles\n\* `folder` - Folder\n\* `bell` - Bell\n\* `code` - Code\n\* `shield` - Shield\n\* `stack` - Stack\n\* `dashboard` - Dashboard\n\* `list` - List\n\* `graph` - Graph\n\* `pulse` - Pulse\n\* `bulb` - Light bulb\n\* `calendar` - Calendar\n\* `cake` - Cake\n\* `megaphone` - Megaphone\n\* `wrench` - Wrench\n\* `testtube` - Test tube\n\* `notebook` - Notebook\n\* `piggy` - Piggy bank\n\* `coffee` - Coffee\n\* `puzzle` - Puzzle\n\* `lock` - Lock\n\* `headset` - Headset"
        ),
    items: zod
        .array(
            zod.object({
                kind: zod
                    .enum(['link', 'section'])
                    .describe('\* `link` - Link\n\* `section` - Section')
                    .describe(
                        'link: a row that opens a page. section: a heading that groups the links after it.\n\n\* `link` - Link\n\* `section` - Section'
                    ),
                label: zod
                    .string()
                    .max(todayPlacesCreateCreateBodyItemsItemLabelMax)
                    .describe('Name of the page or the section.'),
                href: zod
                    .string()
                    .max(todayPlacesCreateCreateBodyItemsItemHrefMax)
                    .nullish()
                    .describe(
                        'Required for a link. Path of the page inside PostHog, starting with \/, such as \/insights or \/dashboard\/12. Leave out the \/project\/<id> prefix. Links to other sites are rejected.'
                    ),
                type: zod
                    .string()
                    .max(todayPlacesCreateCreateBodyItemsItemTypeMax)
                    .nullish()
                    .describe(
                        'Record type when the link opens one record, such as insight, dashboard, feature_flag or cohort. Leave out for a product page.'
                    ),
                icon: zod
                    .union([
                        zod
                            .enum([
                                'home',
                                'chats',
                                'hogs',
                                'analytics',
                                'people',
                                'release',
                                'monitor',
                                'automate',
                                'data',
                                'star',
                                'bolt',
                                'bug',
                                'flask',
                                'rocket',
                                'heart',
                                'target',
                                'book',
                                'globe',
                                'letter',
                                'sparkles',
                                'folder',
                                'bell',
                                'code',
                                'shield',
                                'stack',
                                'dashboard',
                                'list',
                                'graph',
                                'pulse',
                                'bulb',
                                'calendar',
                                'cake',
                                'megaphone',
                                'wrench',
                                'testtube',
                                'notebook',
                                'piggy',
                                'coffee',
                                'puzzle',
                                'lock',
                                'headset',
                            ])
                            .describe(
                                '\* `home` - Home\n\* `chats` - Chats\n\* `hogs` - Hogs\n\* `analytics` - Analytics\n\* `people` - People\n\* `release` - Release\n\* `monitor` - Monitor\n\* `automate` - Automate\n\* `data` - Data\n\* `star` - Star\n\* `bolt` - Bolt\n\* `bug` - Bug\n\* `flask` - Flask\n\* `rocket` - Rocket\n\* `heart` - Heart\n\* `target` - Target\n\* `book` - Book\n\* `globe` - Globe\n\* `letter` - Letter\n\* `sparkles` - Sparkles\n\* `folder` - Folder\n\* `bell` - Bell\n\* `code` - Code\n\* `shield` - Shield\n\* `stack` - Stack\n\* `dashboard` - Dashboard\n\* `list` - List\n\* `graph` - Graph\n\* `pulse` - Pulse\n\* `bulb` - Light bulb\n\* `calendar` - Calendar\n\* `cake` - Cake\n\* `megaphone` - Megaphone\n\* `wrench` - Wrench\n\* `testtube` - Test tube\n\* `notebook` - Notebook\n\* `piggy` - Piggy bank\n\* `coffee` - Coffee\n\* `puzzle` - Puzzle\n\* `lock` - Lock\n\* `headset` - Headset'
                            ),
                        zod.null(),
                    ])
                    .optional()
                    .describe(
                        'Icon key. Leave out to show the icon of the product the link points to.\n\n\* `home` - Home\n\* `chats` - Chats\n\* `hogs` - Hogs\n\* `analytics` - Analytics\n\* `people` - People\n\* `release` - Release\n\* `monitor` - Monitor\n\* `automate` - Automate\n\* `data` - Data\n\* `star` - Star\n\* `bolt` - Bolt\n\* `bug` - Bug\n\* `flask` - Flask\n\* `rocket` - Rocket\n\* `heart` - Heart\n\* `target` - Target\n\* `book` - Book\n\* `globe` - Globe\n\* `letter` - Letter\n\* `sparkles` - Sparkles\n\* `folder` - Folder\n\* `bell` - Bell\n\* `code` - Code\n\* `shield` - Shield\n\* `stack` - Stack\n\* `dashboard` - Dashboard\n\* `list` - List\n\* `graph` - Graph\n\* `pulse` - Pulse\n\* `bulb` - Light bulb\n\* `calendar` - Calendar\n\* `cake` - Cake\n\* `megaphone` - Megaphone\n\* `wrench` - Wrench\n\* `testtube` - Test tube\n\* `notebook` - Notebook\n\* `piggy` - Piggy bank\n\* `coffee` - Coffee\n\* `puzzle` - Puzzle\n\* `lock` - Lock\n\* `headset` - Headset'
                    ),
            })
        )
        .optional()
        .describe('Links and section headings to fill the place with, in order. A section groups the links after it.'),
    link: zod
        .union([
            zod.object({
                href: zod
                    .string()
                    .max(todayPlacesCreateCreateBodyLinkOneHrefMax)
                    .describe(
                        'Path of the page inside PostHog, starting with \/, such as \/insights or \/dashboard\/12. Leave out the \/project\/<id> prefix. Links to other sites are rejected.'
                    ),
                label: zod.string().max(todayPlacesCreateCreateBodyLinkOneLabelMax).describe('Name of the page.'),
                type: zod
                    .string()
                    .max(todayPlacesCreateCreateBodyLinkOneTypeMax)
                    .nullish()
                    .describe('Record type, if any.'),
                icon_type: zod
                    .string()
                    .max(todayPlacesCreateCreateBodyLinkOneIconTypeMax)
                    .nullish()
                    .describe('Product icon the tile shows. Set by the app.'),
                icon_color: zod
                    .array(zod.string().max(todayPlacesCreateCreateBodyLinkOneIconColorItemMax))
                    .max(todayPlacesCreateCreateBodyLinkOneIconColorMax)
                    .nullish()
                    .describe('Colors of the product icon. Set by the app.'),
            }),
            zod.null(),
        ])
        .optional()
        .describe(
            'Makes a link tile instead of a place: the tile opens this page with no sidebar, and items are ignored.'
        ),
    position: zod
        .number()
        .min(todayPlacesCreateCreateBodyPositionMin)
        .nullish()
        .describe('Index on the rail, 0 for the top. Leave out to add it last.'),
    show_pinned: zod
        .boolean()
        .default(todayPlacesCreateCreateBodyShowPinnedDefault)
        .describe('Whether the sidebar shows pinned pages.'),
    show_recents: zod
        .boolean()
        .default(todayPlacesCreateCreateBodyShowRecentsDefault)
        .describe('Whether the sidebar shows recent pages.'),
    all_products: zod
        .boolean()
        .default(todayPlacesCreateCreateBodyAllProductsDefault)
        .describe('Whether Pinned and Recents list pages from every product.'),
})

/**
 * Sets whether the rail shows icons with labels, or only icons in a narrower rail.
 * @summary Show the rail with or without labels
 */
export const TodayPlacesDisplayUpdateParams = () => zod.object({
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

export const TodayPlacesDisplayUpdateBody = () => zod.object({
    rail_display: zod
        .enum(['icons-labels', 'icons'])
        .describe('\* `icons-labels` - Icons and labels\n\* `icons` - Icons only')
        .describe(
            'icons-labels shows names under the icons. icons shows icons only, in a narrower rail.\n\n\* `icons-labels` - Icons and labels\n\* `icons` - Icons only'
        ),
})

/**
 * Every icon key with what it shows. Pick a key from here before you set an icon.
 * @summary List the icons a place or link can show
 */
export const TodayPlacesIconsRetrieveParams = () => zod.object({
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

/**
 * Removes every custom place and change. The person gets the default places the next time PostHog loads.
 * @summary Reset the rail to the default places
 */
export const TodayPlacesResetCreateParams = () => zod.object({
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})
