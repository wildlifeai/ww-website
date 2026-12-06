# Detection smoke check

A set of camera-trap photos with known answers, so a developer can check that detection works on
their stack before trusting it (#437). [`manifest.csv`](manifest.csv) names 27 photos and the label
each should get; [`scripts/detection_smoke.py`](../../scripts/detection_smoke.py) fetches them,
uploads them to a local backend, waits for the AI and compares the labels.

## Run it

```bash
python scripts/detection_smoke.py fetch                      # once: the LILA photos, about 15 MB
python scripts/detection_smoke.py run --project-id <uuid>    # a project your account can upload to
```

`fetch` needs only Python and checks each photo against the SHA-256 in the manifest. The photos go
to `images/` here, which git ignores: no downloaded photo is committed.

`run` needs:

- the Docker stack, both compose files, which has the model packages
  ([Running the AI/ML pipeline locally](../../readme.md#running-the-aiml-pipeline-locally)),
  started after `aws sso login` with `AWS_PROFILE` set, so it stores the uploads:

  ```bash
  docker compose -f docker-compose.yml -f docker-compose.dev.yml up -d
  ```

- an AI step on in `.env` before the stack starts, for example `FF_SPECIESNET_ENABLED=true`:
  `fetch-env` turns every model flag off, and with none on nothing is labelled;
- the script run from a backend venv with `backend/requirements.txt`, no model packages, as it
  reads EXIF and verdicts with the backend's own code;
- `E2E_EMAIL` and `E2E_PASSWORD`, an account that can upload to the project, as the
  [browser flows](../../e2e/README.md) take them, and `SUPABASE_URL` and `SUPABASE_ANON_KEY` from
  the environment or `.env`.

With the fetched `.env` the stack's database and bucket are cloud dev's, so the photos land on
dev: sign in as a [seed user](../../documentation/resources/testing-with-seed-users.md) and use a
test project.

It prints one line per photo and ends with `N of M photos match`. The exit status is 0 when all
match, 1 when one does not or has no AI result, and 2 when the run could not start or finish.

It refuses a backend that takes uploads through S3: on AWS the AI waits for the REANNZ GPU batch,
hours rather than minutes.

## How the photos are placed and judged

- The LILA photos go to a new deployment, "Detection smoke check" and the time, with no location,
  or to the one `--deployment-id` names. A photo already in a deployment is not stored again, so a
  reused deployment shows the labels of its first run; a new one makes the AI run again.
- The WW500 frames carry their deployment's id in EXIF, so they go to their deployments in the dev
  seed ([`camera-trap`](../camera-trap/README.md)), as a camera's card does, and stay there. A
  frame already there, from an earlier run or the getting-started upload check, is judged on the
  labels it has: with the AI off when it went in, it shows `no AI result`.
- The label compared is the photo's verdict as the grid shows it, from the cloud AI's rows only.
- An animal matches when the AI names the expected taxon or a broader or narrower one: `Rattus`
  matches `Rattus rattus`, and `Turdus merula` matches `Aves` through the `taxa` table. Goat and
  dog are expected at genus (`Capra`, `Canis`), as models name the domestic forms differently.
  `min_count` asks for at least that many animals.

## The set

| Source | Photos | Covers |
|---|---|---|
| Wellington Camera Traps | 18 | cat, hedgehog, possum, ship rat, rabbit, mustelid, dog, goats, birds, two empty; day and night IR |
| ENA24-detection | 3 | two vehicles, four chickens in one frame |
| WW500 frames from [`camera-trap`](../camera-trap/README.md) | 6 | blackbird, cat, bird, two people, one empty; their [demo labels](../camera-trap/demo-labels.csv) |

The LILA datasets label each sequence, not each photo, so every LILA photo here was checked by eye
for what it shows. Neither dataset has a person in it (ENA24 removed its human images), so the
people come from the WW500 frames.

## Credits and licences

The LILA photos are hosted by [LILA BC](https://lila.science) and are not part of this
repository's licence.

- **Wellington Camera Traps**
  ([dataset page](https://lila.science/datasets/wellingtoncameratraps)), under the
  [Community Data License Agreement, Permissive, 1.0](https://cdla.dev/permissive-1-0/). Anton V.,
  Hartley S., Geldenhuis A., Wittmer H.U. (2018), "Monitoring the mammalian fauna of urban areas
  using remote cameras and citizen science", *Journal of Urban Ecology* 4(1).
- **ENA24-detection** ([dataset page](https://lila.science/datasets/ena24detection)), under the
  [Community Data License Agreement, Permissive, 1.0](https://cdla.dev/permissive-1-0/). Yousif H.,
  Kays R., He Z. (2019), "Dynamic Programming Selection of Object Proposals for Sequence-Level
  Animal Species Classification in the Wild", *IEEE Transactions on Circuits and Systems for Video
  Technology*.

The WW500 frames are this repository's own.
