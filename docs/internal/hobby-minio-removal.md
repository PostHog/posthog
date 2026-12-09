# Hobby: moving object storage off MinIO

PostHog's hobby stack used two object stores: MinIO on `objectstorage:19000` for general storage, and SeaweedFS on `seaweedfs:8333` for session replay v2.
MinIO stopped publishing Docker images, so the `objectstorage` service now runs SeaweedFS as well.

SeaweedFS cannot read the MinIO on-disk format, and there is no in-place conversion.
The service starts on a new `objectstorage-data` volume, and the MinIO data stays where it is, on the `objectstorage` volume.

## What becomes unavailable

Until you copy the objects across, PostHog cannot read:

- exported assets (CSV, PNG, PDF, video)
- uploaded media, such as images in notebooks
- error tracking symbol sets, so stack traces stay unsymbolicated
- session recordings that are still in MinIO

Postgres and ClickHouse are untouched.
Events, persons, insights, dashboards, feature flags and experiments all survive the upgrade.

## Option 1: copy the objects after the upgrade

This is the usual path.
`bin/upgrade-hobby` asks you to acknowledge the change before it pulls the new version, and it keeps the old volume.

Upgrade first, wait for the stack to come up, then run this from the directory that holds your `docker-compose.yml`:

```bash
./posthog/bin/migrate-storage-hobby --dry-run   # see what would be copied
./posthog/bin/migrate-storage-hobby             # copy it
```

The script starts a temporary MinIO container on the stack's network, mounted on the old volume, and copies bucket contents through the running services.
It copies:

- the whole `posthog` bucket into `objectstorage`, session recordings included, so a prefix that no list here mentions still comes across
- the `ai-blobs` bucket into `objectstorage`

The query cache is the one thing left behind, because PostHog rebuilds it.

The copy skips objects that already exist in the destination, so it is safe to run again after a failure.
It exits non-zero if any object failed, and it only suggests deleting the old volume after a complete run.

Check your data in PostHog before you free the disk space:

```bash
docker volume rm <project>_objectstorage
```

The script prints the volume name it read.
It picks that volume by name (`<project>_objectstorage`) and refuses to guess when a host holds more than one, so pass `--volume <id>` if you run several installs on one machine.

## Upgrading through the installer instead

`bin/hobby-installer` does not run `bin/upgrade-hobby`, so it cannot show that prompt.
Its preflight checks warn instead, whenever the legacy volume is still on the host, and ask you to confirm before the upgrade continues.
The warning clears once you copy the objects across and delete the old volume.

## One object store

Hobby later ran two SeaweedFS servers: `objectstorage`, and an open-access `seaweedfs` server for session recordings and the symbol sets cymbal reads.
Django wrote symbol sets to `objectstorage`, so cymbal never found source maps uploaded with `posthog-cli`.
Hobby now runs only `objectstorage`, and every service signs its requests with the install's keys.

- `objectstorage` runs on the old `seaweedfs` volume, so session recordings, usually the largest data, stay in place.
- Recordings stay in the `posthog` bucket, which Caddy never routes. Everything else (exports, uploaded media, symbol sets, the flags cache) lives in `posthog-files`, the only bucket browsers reach. SeaweedFS cannot move files between buckets without copying them, so the small data moves and recordings do not.
- It takes over the old server's container name, `seaweedfs-main`. SeaweedFS does not lock its data directory, and Compose refuses to start a second container with that name, so two servers never share the volume.
- `bin/merge-objectstorage-hobby` copies the old `objectstorage-data` volume (exports, uploaded media, symbol sets, AI blobs) into `objectstorage`, writing the `posthog` bucket into `posthog-files`. `bin/upgrade-hobby`, a re-run of `bin/deploy-hobby` and the installer run it before the stack starts.
- Only `objectstorage` runs during the copy. A running PostHog would delete expired exports that the copy then restores, and an upload could land between the copy's existence check and its write. Run by hand, the script stops a running stack and starts it again when it finishes.
- The copy streams each object from the old server to the new one, so its memory use stays flat however large an export is.
- The copy keeps each object's headers and metadata, such as `Content-Encoding`. It takes an MD5 of the bytes it streams and checks it against the ETag the new server returns, and against the source's ETag unless that came from a multipart upload. On a mismatch it deletes the copy, so the next upgrade copies the object again.
- The copy skips objects that already exist, so a failed run continues on the next upgrade. It records `OBJECTSTORAGE_MERGED=done` in `.env` when it finishes, and it never deletes the old volume. It prints the `docker volume rm` command instead.
- At each start, `objectstorage` deletes every identity except `posthog`, `replay` and `cymbal`. The open-access server accepted identity changes from any container, so an identity added to the old volume does not survive the upgrade.
- Every objectstorage start deletes any bucket policy on `posthog`, `posthog-files` and `ai-blobs` before it reports ready. PostHog never sets one, and a policy a client of the open-access server set can grant anonymous reads that keys do not override. An object ACL set the same way also survives the upgrade. Nothing resets those, because that means a request per object, and a client that could set one could already read every object on that server.
- The merge runs the copy tool from the `posthog` checkout, because the plugins image an upgrade pulls can be older than the checkout.
- A merge that fails against an existing old volume records `OBJECTSTORAGE_MERGED=failed` in `.env`. A run that finds another run holding the lock changes nothing. While it says so, `bin/upgrade-hobby` and the installer's checks warn that the old objects are still unavailable, and each upgrade runs the merge again.
- Do not roll back past this change. The old `seaweedfs` server signs with `any`/`any`, and the volume now requires the install's keys, so it cannot read the recordings.
- Start the stack with `--remove-orphans`, as `bin/upgrade-hobby` and the installer do. A plain `docker compose up -d` leaves the old `seaweedfs-main` container, and Compose then refuses to start `objectstorage` under that name.

## Upgrade rendering checks

The hobby smoke test starts the Go installer, which copies the Compose file directly.
It does not execute `bin/upgrade-hobby` or its environment substitution step.
The separate `Test hobby upgrade rendering` CI job exercises `bin/helpers/render-hobby-compose.sh`, which the upgrade script calls.
It checks that deployment values render while container shell variables and Compose defaults stay intact.
It also renders the hobby Compose file with `docker compose config`.
It fails if a service gets the shared object storage keys, directly or from `.env.services`, or if a reference to the install, replay or cymbal keys has a default.

## Option 2: stay on your current version

Answer `N` at the upgrade prompt.
Nothing changes, and you keep a running MinIO.
Copy the `posthog` bucket out with any S3 client against `http://127.0.0.1:19000`, with access key `object_storage_root_user` and secret `object_storage_root_password`, then upgrade.

This option matters most if you cannot pull `quay.io/minio/minio`, which option 1 needs.

## If the copy does not work

The temporary container reads a pinned MinIO release from Quay.
MinIO archived its source repository in October 2025, so that image can disappear.
If the pull fails, the objects are still on the volume.
Mount it on any host that can still run MinIO, start MinIO against it, and copy the bucket out with an S3 client.

## Why the anonymous identity is off in hobby

Dev and CI no longer register an `anonymous` identity either: they sign requests with the shared dev keys, and the host port is published on loopback only.
Hobby goes further, because Caddy proxies `/posthog-files/*` straight to `objectstorage`.
An anonymous identity there makes every object readable and writable from the internet.
Only the `posthog` identity is registered, so SeaweedFS rejects unsigned requests and the presigned URLs Django hands out keep working.

SeaweedFS serves S3 without authentication while it has no identities: on a new volume, on the `seaweedfs` volume the open-access server used, and for a moment while each start registers the `posthog` identity again.
So `objectstorage` starts SeaweedFS without the S3 gateway first, writes and checks the identities, and only then starts S3.
Until then, Caddy's `/posthog-files/*` route gets no answer from it, and the healthcheck passes only once S3 refuses an unsigned request.

The proxy's `OBJECT_STORAGE_PUBLIC_BUCKET` names the bucket Caddy routes, `posthog-files` in hobby, and Caddy answers every request for `/posthog/*` with a 403.
On that route it passes only the requests that Django's presigned URLs make:

- GET, HEAD and PUT on one object outside `session_recordings`, with only the presign parameters in the query string.
- A POST policy upload to the bucket root, with an empty query string.

It refuses everything else, before SeaweedFS sees it.
This covers listing, deletes, copies, renames, ACLs and bucket settings, requests signed in an `Authorization` header, and paths with dot segments, double slashes or encoded slashes.
Recordings are in a bucket Caddy never routes, so a leaked key cannot list, read, overwrite, delete or move them from the internet.
That includes a POST policy upload: Caddy cannot read the object key from the upload form, but the form can only reach `posthog-files`.

## What else listens on the network

`objectstorage` runs the SeaweedFS master, volume server and filer next to the S3 gateway.
Their HTTP and gRPC ports have no authentication, so they bind to loopback inside the container, and only S3 listens on the stack's network.
Hobby pins SeaweedFS 4.54, because releases before 4.49 accept identity changes over the S3 gateway's gRPC port from any container.
The Iceberg and Lance catalogs that newer SeaweedFS releases start are off.

## Per-install object storage keys

For the same reason, every install has its own keys for the `posthog` identity.
Every install used to share `object_storage_root_user` and `object_storage_root_password`.
Now `.env` holds `OBJECT_STORAGE_ACCESS_KEY_ID` and `OBJECT_STORAGE_SECRET_ACCESS_KEY`, random hex values that `bin/deploy-hobby` or the hobby installer writes.
`bin/upgrade-hobby`, a re-run of `bin/deploy-hobby` and an installer upgrade add missing keys, and replace the shared keys if `.env` holds them.
Both installers restrict `.env` to its owner.

At each start, `objectstorage` deletes the `posthog` identity and registers it again with only the install's key.
This removes the shared key and any key from before a rotation.
Stored objects stay readable.

Without the keys, Compose refuses to start and reports that `OBJECT_STORAGE_ACCESS_KEY_ID` is missing a value.
An upgrade that runs `bin/upgrade-hobby` from a checkout older than this change copies the new Compose file before it adds the keys, so that first run stops at `docker-compose pull`.
Run `bin/upgrade-hobby` again to add the keys and finish the upgrade.

The replay services and cymbal get keys of their own, which `objectstorage` limits to the data they use:

| Service                                    | Key in `.env`             | Allowed                                                                                             |
| ------------------------------------------ | ------------------------- | --------------------------------------------------------------------------------------------------- |
| `ingestion-sessionreplay`, `recording-api` | `OBJECT_STORAGE_REPLAY_*` | read, write and list the `posthog` bucket, which holds only recordings                              |
| `cymbal`, `cymbal-resolution`              | `OBJECT_STORAGE_CYMBAL_*` | read and write `symbolsets*` in `posthog-files`, and list that bucket, which cymbal does at startup |

The installers and `bin/upgrade-hobby` generate these keys, and Compose refuses to start without them, so a compromised replay or cymbal container never holds the install's Admin keys.
An older upgrade script that does not add them stops at `docker-compose pull`, like it does for the install's keys, and the next run of `bin/upgrade-hobby` adds them.

Tools that used the shared keys against `127.0.0.1:19000` must use the keys in `.env`.
Use hex only: the keys go through `weed shell`, which splits on spaces.
