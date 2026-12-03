/**
 * Auto-generated Zod validation schemas from the Django backend OpenAPI schema.
 * To modify these schemas, update the Django serializers or views, then run:
 *   hogli build:openapi
 * Questions or issues? #team-devex on Slack
 *
 * PostHog API - generated
 * OpenAPI spec version: 1.0.0
 */
import * as zod from 'zod'

/**
 * Asks the decision model which of several code excerpts shows what a finding describes. Returns null when it is unsure. 404 when the person may not use Jev.
 * @summary Pick the code excerpt a finding describes
 */
export const todayExcerptChoiceCreateBodyFindingMax = 6000

export const todayExcerptChoiceCreateBodyExcerptsItemMax = 2000

export const todayExcerptChoiceCreateBodyExcerptsMin = 2
export const todayExcerptChoiceCreateBodyExcerptsMax = 5

export const TodayExcerptChoiceCreateBody = /* @__PURE__ */ zod.object({
    finding: zod
        .string()
        .max(todayExcerptChoiceCreateBodyFindingMax)
        .describe('The finding the code excerpts should show.'),
    excerpts: zod
        .array(zod.string().max(todayExcerptChoiceCreateBodyExcerptsItemMax))
        .min(todayExcerptChoiceCreateBodyExcerptsMin)
        .max(todayExcerptChoiceCreateBodyExcerptsMax)
        .describe('Candidate code excerpts, best scored first.'),
})

/**
 * Saves the whole rail at once, as the app does after each edit. base_version must be the version the change starts from.
 * @summary Replace the whole rail
 */
export const todayPlacesUpdateBodyPlacesItemNameMax = 200

export const todayPlacesUpdateBodyPlacesItemIconMax = 40

export const todayPlacesUpdateBodyPlacesItemItemsItemLabelMax = 200

export const todayPlacesUpdateBodyPlacesItemItemsItemHrefMax = 2000

export const todayPlacesUpdateBodyPlacesItemItemsItemTypeMax = 100

export const todayPlacesUpdateBodyPlacesItemItemsItemIconTypeMax = 100

export const todayPlacesUpdateBodyPlacesItemItemsItemIconColorItemMax = 200

export const todayPlacesUpdateBodyPlacesItemItemsItemIconColorMax = 2

export const todayPlacesUpdateBodyPlacesItemItemsItemNameMax = 200

export const todayPlacesUpdateBodyPlacesItemItemsItemIconMax = 40

export const todayPlacesUpdateBodyPlacesItemLinkOneHrefMax = 2000

export const todayPlacesUpdateBodyPlacesItemLinkOneLabelMax = 200

export const todayPlacesUpdateBodyPlacesItemLinkOneTypeMax = 100

export const todayPlacesUpdateBodyPlacesItemLinkOneIconTypeMax = 100

export const todayPlacesUpdateBodyPlacesItemLinkOneIconColorItemMax = 200

export const todayPlacesUpdateBodyPlacesItemLinkOneIconColorMax = 2

export const todayPlacesUpdateBodyBaseVersionMin = 0

export const TodayPlacesUpdateBody = /* @__PURE__ */ zod.object({
    places: zod
        .array(
            zod.object({
                id: zod.string().describe('Id of the place.'),
                name: zod
                    .string()
                    .max(todayPlacesUpdateBodyPlacesItemNameMax)
                    .describe("Name under the place's tile on the rail."),
                icon: zod
                    .string()
                    .max(todayPlacesUpdateBodyPlacesItemIconMax)
                    .describe("Icon key of the tile. Empty on a link tile shows the page's icon."),
                items: zod
                    .array(
                        zod.object({
                            id: zod.string().describe('Id of the item, unique inside its place.'),
                            kind: zod
                                .enum(['link', 'section'])
                                .describe('\* `link` - Link\n\* `section` - Section')
                                .describe(
                                    'link: a row that opens a page. section: a heading that groups the links after it, up to the next section.\n\n\* `link` - Link\n\* `section` - Section'
                                ),
                            label: zod
                                .string()
                                .max(todayPlacesUpdateBodyPlacesItemItemsItemLabelMax)
                                .describe('Name of the page or the section.'),
                            href: zod
                                .string()
                                .max(todayPlacesUpdateBodyPlacesItemItemsItemHrefMax)
                                .nullish()
                                .describe(
                                    'Path of the page inside PostHog, starting with \/, such as \/insights or \/dashboard\/12. Leave out the \/project\/<id> prefix. Links to other sites are rejected.'
                                ),
                            type: zod
                                .string()
                                .max(todayPlacesUpdateBodyPlacesItemItemsItemTypeMax)
                                .nullish()
                                .describe(
                                    'Record type when the link opens one record, such as insight, dashboard or feature_flag. Empty for a product page.'
                                ),
                            icon_type: zod
                                .string()
                                .max(todayPlacesUpdateBodyPlacesItemItemsItemIconTypeMax)
                                .nullish()
                                .describe('Product icon the link shows. Set by the app.'),
                            icon_color: zod
                                .array(zod.string().max(todayPlacesUpdateBodyPlacesItemItemsItemIconColorItemMax))
                                .max(todayPlacesUpdateBodyPlacesItemItemsItemIconColorMax)
                                .nullish()
                                .describe('Colors of the product icon. Set by the app.'),
                            name: zod
                                .string()
                                .max(todayPlacesUpdateBodyPlacesItemItemsItemNameMax)
                                .nullish()
                                .describe(
                                    'Name the person gave the link in this place. Shown in place of label when set.'
                                ),
                            icon: zod
                                .string()
                                .max(todayPlacesUpdateBodyPlacesItemItemsItemIconMax)
                                .nullish()
                                .describe('Icon key. Leave out to show the icon of the product the link points to.'),
                        })
                    )
                    .describe("Links and section headings in the place's sidebar, in order. Empty for a link tile."),
                show_pinned: zod.boolean().describe("Whether the sidebar shows the person's pinned pages."),
                show_recents: zod.boolean().describe('Whether the sidebar shows the pages the person opened recently.'),
                all_products: zod
                    .boolean()
                    .describe(
                        'Whether Pinned and Recents list pages from every product, not only the products in this place.'
                    ),
                builtin: zod.string().nullish().describe('Key of the default place this one started from, if any.'),
                home_href: zod.string().nullish().describe('Page the place opens when it is a default place.'),
                link: zod
                    .union([
                        zod.object({
                            href: zod
                                .string()
                                .max(todayPlacesUpdateBodyPlacesItemLinkOneHrefMax)
                                .describe(
                                    'Path of the page inside PostHog, starting with \/, such as \/insights or \/dashboard\/12. Leave out the \/project\/<id> prefix. Links to other sites are rejected.'
                                ),
                            label: zod
                                .string()
                                .max(todayPlacesUpdateBodyPlacesItemLinkOneLabelMax)
                                .describe('Name of the page.'),
                            type: zod
                                .string()
                                .max(todayPlacesUpdateBodyPlacesItemLinkOneTypeMax)
                                .nullish()
                                .describe('Record type, if any.'),
                            icon_type: zod
                                .string()
                                .max(todayPlacesUpdateBodyPlacesItemLinkOneIconTypeMax)
                                .nullish()
                                .describe('Product icon the tile shows. Set by the app.'),
                            icon_color: zod
                                .array(zod.string().max(todayPlacesUpdateBodyPlacesItemLinkOneIconColorItemMax))
                                .max(todayPlacesUpdateBodyPlacesItemLinkOneIconColorMax)
                                .nullish()
                                .describe('Colors of the product icon. Set by the app.'),
                        }),
                        zod.null(),
                    ])
                    .optional()
                    .describe('Set for a link tile: the tile opens this page with no sidebar.'),
            })
        )
        .nullable()
        .describe('The whole rail, top to bottom. Null resets to defaults.'),
    rail_display: zod
        .enum(['icons-labels', 'icons'])
        .describe('\* `icons-labels` - Icons and labels\n\* `icons` - Icons only')
        .describe(
            'Whether the rail shows icons with labels or icons only.\n\n\* `icons-labels` - Icons and labels\n\* `icons` - Icons only'
        ),
    base_version: zod
        .number()
        .min(todayPlacesUpdateBodyBaseVersionMin)
        .describe(
            'The version the change starts from. The call fails with 409 and the current places when another change came first.'
        ),
})

/**
 * PATCH renames a place, changes its icon or automatic sections, or moves it on the rail. DELETE removes it from the rail.
 * @summary Change or remove a place
 */
export const todayPlacesPartialUpdateBodyNameMax = 120

export const todayPlacesPartialUpdateBodyPositionMin = 0

export const TodayPlacesPartialUpdateBody = /* @__PURE__ */ zod.object({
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
 * Sets the icon of a place's tile on the rail, or of one link in its sidebar when item_id is given. Leave icon out to go back to the default icon.
 * @summary Change the icon of a place or a link
 */
export const todayPlacesIconUpdateBodyItemIdMax = 64

export const TodayPlacesIconUpdateBody = /* @__PURE__ */ zod.object({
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
export const todayPlacesItemsCreateBodyItemsItemLabelMax = 120

export const todayPlacesItemsCreateBodyItemsItemHrefMax = 2000

export const todayPlacesItemsCreateBodyItemsItemTypeMax = 100

export const todayPlacesItemsCreateBodyPositionMin = 0

export const TodayPlacesItemsCreateBody = /* @__PURE__ */ zod.object({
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
export const todayPlacesItemsPartialUpdateBodyLabelMax = 120

export const TodayPlacesItemsPartialUpdateBody = /* @__PURE__ */ zod.object({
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
 * Reorders an item inside its place, or moves or copies it to another place. Returns the place it lands in.
 * @summary Move or copy a link or section
 */
export const todayPlacesItemsMoveCreateBodyPositionMin = 0

export const todayPlacesItemsMoveCreateBodyCopyDefault = false

export const TodayPlacesItemsMoveCreateBody = /* @__PURE__ */ zod.object({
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

export const TodayPlacesCreateCreateBody = /* @__PURE__ */ zod.object({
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
export const TodayPlacesDisplayUpdateBody = /* @__PURE__ */ zod.object({
    rail_display: zod
        .enum(['icons-labels', 'icons'])
        .describe('\* `icons-labels` - Icons and labels\n\* `icons` - Icons only')
        .describe(
            'icons-labels shows names under the icons. icons shows icons only, in a narrower rail.\n\n\* `icons-labels` - Icons and labels\n\* `icons` - Icons only'
        ),
})

/**
 * Replaces the numbers the person keeps at the start of the key numbers, in order. Repeated keys are dropped and only the first 4 are kept. The next highlights request computes the new numbers. 404 when the person does not have the new navigation.
 * @summary Set the numbers the person keeps
 */
export const todayPulsePinsUpdateBodyPinsItemKeyMax = 200

export const todayPulsePinsUpdateBodyPinsItemNameMax = 400

export const TodayPulsePinsUpdateBody = /* @__PURE__ */ zod.object({
    pins: zod
        .array(
            zod.object({
                key: zod
                    .string()
                    .max(todayPulsePinsUpdateBodyPinsItemKeyMax)
                    .describe(
                        'Key of the number to keep: a key metric setting such as signup_event, or insight:<short_id>.'
                    ),
                name: zod
                    .string()
                    .max(todayPulsePinsUpdateBodyPinsItemNameMax)
                    .describe('Name to show for the number until the highlights compute its value.'),
                dashboard_id: zod
                    .number()
                    .nullish()
                    .describe(
                        'For an insight pinned from a dashboard tile, the dashboard whose filters it keeps. Null otherwise.'
                    ),
            })
        )
        .describe(
            'Numbers the person keeps at the start of the key numbers, in order. Suggestions fill the free places. Only the first 4 distinct keys are kept. At most 20 entries.'
        ),
})

/**
 * Replaces the numbers the person hid from the key numbers. Suggestions skip them, so the next highlights request computes other numbers in their places. Repeated keys are dropped and only the last 50 are kept. 404 when the person does not have the new navigation.
 * @summary Set the numbers the person hid
 */
export const todayPulsePinsHiddenUpdateBodyKeysItemMax = 200

export const todayPulsePinsHiddenUpdateBodyKeysMax = 50

export const TodayPulsePinsHiddenUpdateBody = /* @__PURE__ */ zod.object({
    keys: zod
        .array(zod.string().max(todayPulsePinsHiddenUpdateBodyKeysItemMax))
        .max(todayPulsePinsHiddenUpdateBodyKeysMax)
        .describe('Keys of every number to hide, oldest first. Replaces the hidden numbers. At most 50 keys.'),
})

/**
 * Replaces the items the person ticked in the active campaign and whether they hid the checklist. Saved per person and project, so it follows them to every device. Item keys the campaign does not have are dropped. 403 when the caller cannot reach the project that owns this environment. 404 when the person does not have the new navigation or the seasonal checklist flag, or when the campaign is not the active one.
 * @summary Save the person's seasonal checklist progress
 */
export const todaySeasonalChecklistProgressUpdateBodyCampaignMax = 100

export const todaySeasonalChecklistProgressUpdateBodyCompletedKeysItemMax = 100

export const todaySeasonalChecklistProgressUpdateBodyCompletedKeysMax = 20

export const TodaySeasonalChecklistProgressUpdateBody = /* @__PURE__ */ zod.object({
    campaign: zod
        .string()
        .max(todaySeasonalChecklistProgressUpdateBodyCampaignMax)
        .describe('Key of the active campaign. A request for another campaign returns 404.'),
    completed_keys: zod
        .array(zod.string().max(todaySeasonalChecklistProgressUpdateBodyCompletedKeysItemMax))
        .max(todaySeasonalChecklistProgressUpdateBodyCompletedKeysMax)
        .describe(
            'Keys of every item the person ticked. Replaces the saved ticks; keys of items the campaign does not have are dropped. At most 20 keys.'
        ),
    dismissed: zod.boolean().describe('Whether the person chose not to see the checklist again.'),
})
