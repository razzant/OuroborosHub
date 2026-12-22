# Preparing pdf_tools in advance

For whoever runs Ouroboros in a container or on a machine with restricted network access. After these steps the PDF
script needs neither network access nor system fonts: it reads the font from the skill. The chat model still uses its
configured provider.

The commands and fields below exist in Ouroboros 7.7.1 and later. The bundled font needs at least 7.1.0: skill review in
earlier versions refuses binary files.

## Install or update while the machine is online

Run the commands where the Ouroboros server runs, inside the container if there is one. First look at the offer:

    ouroboros marketplace ouroboroshub search pdf_tools

It answers from a saved catalog and refreshes that in the background, so the first answer on a new machine can be empty
and a later one out of date. Repeat it until `pdf_tools` is listed with `version` 0.2.0 or newer. The `installed` field
of that item decides what to run:

- `null`: `ouroboros marketplace ouroboroshub install pdf_tools`
- an older `version`: `ouroboros marketplace ouroboroshub update pdf_tools`
- the offered `version` or newer: go on to the check below.
- `state: name_taken`: a copy from another source already uses the name. Check that source before replacing anything.

Install and update work in the background: the skill comes from GitHub, its packages (pypdf, reportlab and what they
need) from PyPI. If the answer has a `job_id`, repeat `ouroboros skills queue` until the event with that `id` is
`succeeded`, `failed` or `cancelled`, and read its `message` and `error`: a job can succeed and still say
`its packages did not install`. An answer with `already_installed` or an empty `job_id` gives nothing to wait for: go on
to the check.

The queue lives in the server's memory and keeps only its latest jobs. If the `id` is no longer there, for example after
a restart, do not wait for it: search again, compare the `installed` version, run install or update if it is still
missing or old, and go on to the check, which also covers the packages.

In every case finish with this check:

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
processor type and Python minor version (3.12, for example) it was prepared on. Another Python minor version makes
Ouroboros download the packages again.

If an administrator configured a separate execution container, dependency installation uses that container's Python
and pip. Make the Python packages available there during preparation and keep the mapped `execution.staging_root`
(prepared payload and packages) and `execution.skill_state_root` (outputs) on persistent volumes as well. After
restricting network access, check one PDF job in that container. Use `--text` for inline Markdown, or pass `--in`
a file in a mapped directory the skill can read.
