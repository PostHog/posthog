---
npm/hog: patch
---

`hog error-tracking upload` and `process` no longer time out on a slow connection when they send several symbol sets at once: each upload now gets time for the files it shares the connection with.
