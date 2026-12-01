export const WITHOUT_CREDENTIALS_HOG = `
fun withoutCredentials(source) {
  if (typeof(source) != 'object') {
    return source
  }
  let kept := {}
  for (let key, value in source) {
    let name := replaceAll(replaceAll(replaceAll(lower(key), '-', '_'), '[', '.'), ']', '')
    let isCredential := match(name, '(^|[.])(auth|authorization|key|apikey|password|passwd|secret|signature|token|accesskey|accesstoken|refreshtoken|authtoken|idtoken|apitoken|sessiontoken|bearertoken|clientsecret|apisecret|secretkey|secretaccesskey|privatekey)$') or match(name, '(api_key|secret_key|access_key|private_key|_token|_secret|password)$')
    if (not isCredential) {
      kept[key] := value
    }
  }
  return kept
}
`
