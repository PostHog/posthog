export const hogApiErrorMessageFn = `fun apiErrorMessage(response) {
  return response.body.error ?? response.body.detail ?? response.body
}`

export const hogErrorTrackingStacktraceFn = `fun errorTrackingHasSecret(text) {
  if (match(text, '[0-9A-Fa-f]{8}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{12}')) {
    return true
  }
  let parts := text
  for (let separator in ['_', '-', '.', '$', ':', '<', '>', '(', ')', '#', ',', '[', ']', ' ', '+', '=']) {
    parts := replaceAll(parts, separator, '/')
  }
  for (let part in splitByString('/', parts)) {
    if (length(part) >= 16 and match(part, '[0-9]')) {
      return true
    }
  }
  return false
}

fun errorTrackingFunctionName(name) {
  let text := toString(name)
  if (not match(text, '^[]A-Za-z0-9_$.:<>()#,[ -]{1,100}$') or errorTrackingHasSecret(text)) {
    return '[redacted]'
  }
  return text
}

fun errorTrackingFileName(source) {
  let path := splitByString('#', splitByString('?', replaceAll(toString(source), '\\\\', '/'))[1])[1]
  let parts := splitByString('/', path)
  let name := parts[length(parts)]
  if (not match(name, '^[A-Za-z0-9_.-]{1,64}[.](js|mjs|cjs|jsx|ts|tsx|mts|cts|vue|svelte|py|rb|php|go|java|kt|kts|scala|rs|swift|dart|ex|exs|erl|cs|c|cc|cpp|h|hpp|m|mm|lua)$')) {
    return '[redacted]'
  }
  return errorTrackingHasSecret(name) ? '[redacted]' : name
}

fun errorTrackingStacktrace(exceptionList) {
  try {
    let frames := exceptionList[1].stacktrace.frames
    let last := length(frames)
    if (empty(frames) or last > 2000) {
      return ''
    }
    let lines := []
    let first := last > 50 ? last - 49 : 1
    for (let i := last; i >= first and length(lines) < 5; i := i - 1) {
      let frame := frames[i]
      if (frame.resolved and frame.in_app) {
        let line := concat('  File "', notEmpty(frame.source) ? errorTrackingFileName(frame.source) : 'unknown', '"')
        if (notEmpty(frame.line)) {
          line := concat(line, ', line: ', frame.line)
        }
        let name := frame.resolved_name ?? frame.mangled_name
        if (notEmpty(name)) {
          line := concat(line, ', in: ', errorTrackingFunctionName(name))
        }
        lines := arrayPushBack(lines, replaceAll(substring(line, 1, 200), '\`', '\\''))
      }
    }
    if (empty(lines)) {
      return ''
    }
    return concat('\\n\\n\`\`\`\\n', arrayStringConcat(lines, '\\n'), '\\n\`\`\`')
  } catch (error) {
    return ''
  }
}`
