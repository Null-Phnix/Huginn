# The container

`docker-compose.yml` runs Huginn with few rights:

- All Linux capabilities are dropped but one. `DAC_OVERRIDE` lets root read the
  key files of the host user, and write to a volume that belongs to another user.
- No program in it can gain more rights (`no-new-privileges`).
- The file system is read-only. Huginn writes to `/data`, its volume, and to
  `/tmp`, which is empty after each start.

Only one server can use a data folder. A second one, in a container or not, ends
with code 3 and names the database. This works through a lock on
`huginn.db.lock` in that folder. The file stays when Huginn stops and holds
nothing. After a crash the lock is free again. On a drive without file locks,
such as some network drives, the log has a warning and you have to take care of
it yourself. `huginn jobs` and the other commands work beside a running server.

Chromium is not in the default image. In the compatibility image
(`HUGINN_INSTALL_PLAYWRIGHT_BROWSER=1`) it runs without its own sandbox, so it
needs no further rights. The container is what keeps it in.

## Run the container as a normal user

The container runs as root unless you say otherwise, because the volumes of
earlier versions belong to root. A normal user is safer. Use the user who owns
the key files on the host. `id -u` and `id -g` print the two numbers, and they
are 1000 on most machines.

**New install.** Set the user before the first start, for example in the `.env`
file next to `docker-compose.yml`:

```bash
HUGINN_CONTAINER_USER=1000:1000
```

**Existing volume, or a user other than 1000.** Give the volume to that user
once. Make a copy of the volume first.

```bash
docker compose stop
docker compose run --rm --no-deps --user 0:0 --cap-add CHOWN huginn chown -R 1000:1000 /data
```

Then set `HUGINN_CONTAINER_USER=1000:1000` and start it with
`docker compose up -d`. Without the second command Huginn does not start,
because it uses only a database of its own user, and its log says so. To go back,
remove the setting and run the second command with `0:0` in place of `1000:1000`.

`HUGINN_SECRET_OWNER_UID` is the owner of the key files. Set it too when that is
not 1000.
