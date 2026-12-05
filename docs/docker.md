# Docker operations

**Upgrade:** `git pull && docker compose up -d --build` (or `docker compose pull && docker compose up -d` for the published image). The database lives on the `smokestack-data` volume and survives upgrades.

**Upgrading from the old `./data` bind mount:** earlier versions kept the
database in `./data` as `pitboss.sqlite` and ran as root. The named volume
starts empty, so copy the old database in once, under its new name
`smokestack.sqlite` (and hand it to the container's unprivileged user, `nobody`, uid 65534),
before starting the new version:

```bash
docker compose down
docker compose up --no-start          # creates the smokestack-data volume
VOL=$(docker compose config | sed -n 's/^ *name: \(.*_smokestack-data\)$/\1/p')
docker run --rm -v "$VOL":/data -v "$PWD/data":/old:ro alpine \
  sh -c 'cp -a /old/. /data/ && mv /data/pitboss.sqlite /data/smokestack.sqlite && chown -R 65534:65534 /data'
docker compose up -d
```

After checking the history is there, `./data` can be deleted.

**Back up** the database volume:

```bash
VOL=$(docker compose config | sed -n 's/^ *name: \(.*_smokestack-data\)$/\1/p')
docker run --rm -v "$VOL":/data -v "$PWD":/backup alpine \
  tar czf /backup/smokestack-data.tgz -C /data .
```

The first line asks compose for the volume's real name, `<project>_smokestack-data`.
The project defaults to the clone's folder name, so a clone from before the
rename uses `smoker_smokestack-data` and a new one `smokestack_smokestack-data`. Run
the commands from the clone's folder.

**Keep the database in a host folder** instead of the named volume: set
`SMOKESTACK_DATA_DIR` to the folder, e.g. `SMOKESTACK_DATA_DIR=/srv/smokestack`.
The entrypoint hands it to `nobody` on start, as it does the volume. Back it
up by copying the folder while the container is stopped.

## Deploying from git (Dockhand, Portainer)

Tools that deploy a compose file from a git repository can run Smokestack
straight from this repo, and from any branch, for example to try a pull
request before it is merged:

- Repository: `https://github.com/iamstevedavis/smokestack.git`, the branch
  to run (`master` for the latest code).
- Compose file: `docker-compose.yml`, with the repository root as the
  context directory, so the image builds from the checked-out source.
- Turn on building images on deploy (`--build`). Pulling first isn't needed:
  the build replaces the published image.
- Set the settings as the stack's environment variables, the same names as
  in `.env`: these tools fill in the `${...}` in `docker-compose.yml` from
  them, and don't read a `.env` file. Add `SMOKESTACK_DATA_DIR` to keep the
  database in a host folder.

Every deploy builds the image on the host, which takes a minute or two.
