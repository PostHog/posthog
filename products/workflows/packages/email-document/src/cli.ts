import { setSocialIconOrigin } from './emailSocialIcons'
import { setHtmlEnvironment } from './htmlEnvironment'
import { nodeHtmlEnvironment } from './nodeHtmlEnvironment'
import { emailDocumentProblems, renderEmailDocument } from './renderEmailDocument'

// Reads {"doc": <document>, "siteUrl": <the instance's address>} on stdin and writes {"html", "text", "design"} or {"problems": [...]} on stdout.
setHtmlEnvironment(nodeHtmlEnvironment)

const chunks: Buffer[] = []
process.stdin.on('data', (chunk: Buffer) => chunks.push(chunk))
process.stdin.on('end', () => {
    const input = JSON.parse(Buffer.concat(chunks).toString('utf8'))
    if (typeof input?.siteUrl === 'string') {
        setSocialIconOrigin(input.siteUrl)
    }
    const problems = emailDocumentProblems(input?.doc)
    if (problems.length) {
        process.stdout.write(JSON.stringify({ problems }))
        return
    }
    let rendered
    try {
        rendered = renderEmailDocument(input.doc)
    } catch (error) {
        // The document passed the checks but holds a value the renderer can't use, such as a style that isn't an object.
        process.stdout.write(JSON.stringify({ problems: [`The document can't be rendered: ${String(error)}`] }))
        return
    }
    process.stdout.write(JSON.stringify(rendered))
})
