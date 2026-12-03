/** The two places the renderer reads html as a browser would. A server has no DOM, so it registers its own. */
export interface HtmlEnvironment {
    decodeEntities(text: string): string
    /** The `<style>` elements of a whole html document, and its body without them. */
    splitHtmlDocument(html: string): { styles: string; body: string }
}

const browserEnvironment: HtmlEnvironment = {
    decodeEntities(text) {
        const element = document.createElement('textarea')
        element.innerHTML = text
        return element.value
    },
    splitHtmlDocument(html) {
        const doc = new DOMParser().parseFromString(html, 'text/html')
        const styles = Array.from(doc.querySelectorAll('style'))
            .map((style) => style.outerHTML)
            .join('')
        doc.body.querySelectorAll('style').forEach((style) => style.remove())
        return { styles, body: doc.body.innerHTML }
    },
}

let environment = browserEnvironment

export function htmlEnvironment(): HtmlEnvironment {
    return environment
}

export function setHtmlEnvironment(next: HtmlEnvironment): void {
    environment = next
}
