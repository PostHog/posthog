import { stripe } from '../../lib/stripe'
import { supabase } from '../../lib/supabase'

export async function POST(request: Request) {
    const { email } = (await request.json()) as { email?: string }
    if (!email?.includes('@')) {
        return Response.json({ error: 'Enter a valid email.' }, { status: 400 })
    }
    const customer = await stripe.customers.create({ email })
    const { data, error } = await supabase
        .from('accounts')
        .insert({ email, stripe_customer_id: customer.id })
        .select('id')
        .single()
    if (error) {
        return Response.json({ error: "We couldn't create your account." }, { status: 500 })
    }
    return Response.json({ id: data.id, email })
}
