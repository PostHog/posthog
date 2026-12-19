import { singleFlight } from './singleFlight'

describe('singleFlight', () => {
    it('submits once while a submit is pending, and again after it settles', async () => {
        const submitted: string[] = []
        let finishFirst: () => void = () => {}
        const submit = singleFlight(async (title: string) => {
            submitted.push(title)
            if (submitted.length === 1) {
                await new Promise<void>((resolve) => {
                    finishFirst = resolve
                })
            }
        })

        const first = submit('Checkout fails')
        const second = submit('Checkout fails')
        expect(second).toBe(first)
        finishFirst()
        await first
        await submit('Checkout fails again')

        expect(submitted).toEqual(['Checkout fails', 'Checkout fails again'])
    })
})
