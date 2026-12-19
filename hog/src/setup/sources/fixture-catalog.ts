// A small tool catalog in the shape PostHog serves at `/api/wizard/tool_catalog/`, for tests.

function tool(
    kind: string,
    mode: 'in-cli' | 'deep-link' | null,
    signals: { env?: string[]; hosts?: string[]; packages?: Record<string, string[]> },
    supersededBy: string[] = []
): Record<string, unknown> {
    return {
        kind,
        label: kind,
        warehouse_source_type: mode === null ? null : kind,
        warehouse_destination_type: null,
        wizard_setup_mode: mode,
        alternative_to: [],
        superseded_by: supersededBy,
        signals: {
            env_key_patterns: signals.env ?? [],
            script_hosts: signals.hosts ?? [],
            packages: signals.packages ?? {},
        },
    }
}

export const FIXTURE_CATALOG = {
    schema_version: 1,
    tools: [
        tool('Hotjar', null, { env: ['^HOTJAR_'], hosts: ['hotjar.com'], packages: { npm: ['@hotjar/browser'] } }),
        tool(
            'Postgres',
            'in-cli',
            {
                env: ['^DATABASE_URL$', '^PG(HOST|DATABASE)$'],
                packages: { npm: ['pg'], pypi: ['psycopg2-binary'], rubygems: ['pg'] },
            },
            ['Neon', 'Supabase']
        ),
        tool('Salesforce', 'deep-link', { packages: { npm: ['jsforce'] } }),
        tool('Stripe', 'in-cli', {
            env: ['^STRIPE_(SECRET|API)_KEY$'],
            hosts: ['js.stripe.com'],
            packages: { npm: ['stripe'], pypi: ['stripe'], go: ['github.com/stripe/stripe-go'] },
        }),
        tool('Supabase', 'in-cli', {
            env: ['^SUPABASE_', '^NEXT_PUBLIC_SUPABASE_'],
            packages: { npm: ['@supabase/supabase-js'] },
        }),
        // Breaks the kind contract, so a reader drops it and keeps the rest.
        tool('Not valid!', 'in-cli', { packages: { npm: ['left-pad'] } }),
    ],
}
