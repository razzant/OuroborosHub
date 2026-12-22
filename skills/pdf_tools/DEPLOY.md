# Preparing pdf_tools in advance

For whoever runs Ouroboros in a container or on a machine with restricted network access. After these steps the PDF
script needs neither network access nor system fonts: it reads the font from the skill. The chat model still uses its
configured provider.

## Install while the machine is online

Run the commands where the Ouroboros server runs, inside the container if there is one:

    ouroboros marketplace ouroboroshub install pdf_tools
    ouroboros skills queue

The first command returns at once and the work goes on in the background: the skill comes from GitHub, its packages
(pypdf, reportlab and what they need) from PyPI. Repeat the second one until the message of the job is
`install pdf_tools: done`. If it goes on with `its packages did not install`, make PyPI reachable and restart
Ouroboros, which installs them at its start.

After that `ouroboros skills list` shows `pdf_tools` with `"enabled": true`. Should it be switched off:

    ouroboros skills toggle pdf_tools --enabled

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

## Update while online, too

    ouroboros marketplace ouroboroshub search pdf_tools
    ouroboros marketplace ouroboroshub update pdf_tools
    ouroboros skills queue

The search shows the version on offer and refreshes the catalog in the background, so repeat it if a release of the
last minutes is missing. An update installs the packages again, even if they have not changed. Without PyPI the job
says that they did not install, and the skill stays unavailable until Ouroboros starts with PyPI reachable.
