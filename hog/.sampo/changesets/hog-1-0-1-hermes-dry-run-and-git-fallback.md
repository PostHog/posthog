---
npm/hog: patch
---

A dry run of `hog error-tracking upload` for Hermes maps no longer fails after a dry run of `hog error-tracking clone`, which writes no chunk ID.
When the uploaded files aren't in a git repository, like Xcode's DerivedData, hog reads the commit and branch from the repository it runs in.
