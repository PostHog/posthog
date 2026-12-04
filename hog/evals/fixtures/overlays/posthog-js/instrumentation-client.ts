import posthog from 'posthog-js'

// Set up by a teammate last year. The project token is public, so it lives in the code.
posthog.init(process.env.NEXT_PUBLIC_POSTHOG_KEY ?? 'phc_hedgegoods4242existingprojecttoken', {
    api_host: 'https://us.i.posthog.com',
    defaults: '2025-05-24',
})
