import Papa from 'papaparse'

import { LazyLemonMarkdown } from 'lib/lemon-ui/LemonMarkdown/LazyLemonMarkdown'

export function HogTaskReply({ text }: { text: string }): JSX.Element {
    const blocks = text.split(/(^```[^\n]*\n[\s\S]*?^```[^\n]*$)/gm)
    return (
        <>
            {blocks.map((block, i) => {
                if (!block.trim()) {
                    return null
                }
                const formatted = block.startsWith('```')
                    ? block
                    : block.replace(
                          /^(?:(?:WITH|SELECT)\s+[^\n]*(?:\n(?!\s*$)[^\n]+)+|[\w -]+(?:,[\w -]+){1,}\n(?:[^\n]+,[^\n]+(?:\n|$))+)/gim,
                          (part) => {
                              if (/^(WITH|SELECT)\s/i.test(part)) {
                                  return '\n```sql\n' + part.trimEnd() + '\n```\n'
                              }
                              const parsed = Papa.parse<string[]>(part.trimEnd())
                              if (
                                  parsed.errors.length ||
                                  parsed.data.some((row) => row.length !== parsed.data[0].length)
                              ) {
                                  return part
                              }
                              const rows = parsed.data.map(
                                  (row) => '| ' + row.map((cell) => cell.replaceAll('|', '\\|')).join(' | ') + ' |'
                              )
                              rows.splice(1, 0, '| ' + parsed.data[0].map(() => '---').join(' | ') + ' |')
                              return '\n' + rows.join('\n') + '\n'
                          }
                      )
                return (
                    <LazyLemonMarkdown key={i} disableImages="all" disableMentions>
                        {formatted}
                    </LazyLemonMarkdown>
                )
            })}
        </>
    )
}
