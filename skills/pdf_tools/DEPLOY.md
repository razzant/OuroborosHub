# Preparing pdf_tools in advance

For whoever runs Ouroboros in a container or on a machine with restricted network access. After these steps the PDF
script needs neither network access nor system fonts: it reads the font from the skill. The chat model still uses its
configured provider.

The commands and fields in the next section need Ouroboros 7.7.1 or later.

## Install or update while the machine is online

Run the commands where the Ouroboros server runs, inside the container if there is one. First look at the offer:

    ouroboros marketplace ouroboroshub search pdf_tools

It answers from a saved catalog and refreshes that in the background, so the first answer on a new machine can be empty
and a later one out of date. Look for `id: ouroboros/pdf_tools`, `official: true`, and `version` 0.2.0 or newer.
Confirm that `repo_url` points to `razzant/OuroborosHub` or your administrator's approved mirror. Then use that
item's `installed` field:

- `null`: `ouroboros marketplace ouroboroshub install ouroboros/pdf_tools`
- an older `version`: `ouroboros marketplace ouroboroshub update pdf_tools`
- the offered `version` or newer: go on to the check below.
- `state: name_taken`: check where the installed copy came from before using update or toggle by name. An older
  installation of the Official skill may appear with `installed.source_id: ouroboros` and no `installed.source_key`.
  If you can confirm it came from the same Hub, check its installed version with `ouroboros skills list` and use the
  update above if it is older. If it came from a different source or its origin is unknown, resolve that first.

Install and update work in the background: the skill comes from GitHub, its packages (pypdf, reportlab and what they
need) from PyPI. If the answer has a `job_id`, repeat `ouroboros skills queue` until the event with that `id` is
`succeeded`, `failed` or `cancelled`, and read its `message` and `error`: a job can succeed and still say
`its packages did not install`. An answer with `already_installed` or an empty `job_id` gives nothing to wait for: go on
to the check.

The queue lives in the server's memory and keeps only its latest jobs. If the `id` is no longer there, for example after
a restart, search again and use the same `installed` and source checks. Run install or update if the Official Hub
copy is still missing or old, then check that the packages are ready as described below.

Once the Official Hub copy is installed in version 0.2.0 or newer, finish with this check:

    ouroboros skills toggle pdf_tools --enabled
    ouroboros skills list

The first command switches the skill on and installs packages that are missing. Check its response for a package
error even if the skill is listed as enabled. If the command reports that packages did not install, make PyPI
reachable and retry. If the answer was interrupted, let the server finish and check its result before trying again.
The list must show `pdf_tools` with `version` 0.2.0 or newer.

An update installs the packages again, even if they have not changed. Without PyPI it leaves the skill unavailable until
they are installed.

## Keep the data folder

The skill, its packages and its settings live in the Ouroboros data folder (`OUROBOROS_DATA_DIR`). Keep that folder on
a volume, or carry a prepared copy of it over: the skill works from there without network. Stay on the operating system,
processor type and Python minor version (3.12, for example) it was prepared on.

Prepare and check the skill online on the new runtime before changing the Python minor version in an offline
deployment. Since 7.10.0 Ouroboros detects a change of the server's Python and rebuilds the local packages. On earlier
versions, prepare a fresh installation for the new Python rather than carrying over the old environment.

Ouroboros 7.11.0 and later can run skills in a separate execution container. If an administrator configured one,
dependency installation uses that container's Python and pip. Make the Python packages available there during
preparation and keep the mapped `execution.staging_root` (prepared payload and packages) and
`execution.skill_state_root` (outputs) on persistent volumes as well. When changing Python inside that container,
prepare a fresh staging area with the new runtime online and keep the outputs. After restricting network access,
check one PDF job in that container. Use `--text` for inline Markdown, or pass `--in` a file in a mapped directory the
skill can read.
