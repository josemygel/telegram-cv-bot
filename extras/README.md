# extras/

Private add-ons for a deployment go here. They are **never committed to this public repository**:
the public template ships this folder empty (only this file and `.gitkeep`).

The `Dockerfile` copies the whole folder to `/app/extras/`, so an add-on that a private deployment repo
places here is inside the image. The bot only looks for one add-on today: an external search tool at
`extras/job-radar/` (a folder holding a `radar` Python package, started as `python -m radar`). When that
package is missing, the integration stays off and the bot starts normally. See `DEPLOY.md`
("Optional external search tool") and `CHANGELOG.md` v1.5.0.

The container's root filesystem is read-only: an add-on must write only under `/app/data` (the persisted
volume) and never rely on writing next to its own code.
