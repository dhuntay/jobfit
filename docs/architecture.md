# JobFit architecture

![JobFit v1 architecture showing local Windows components and external connections](jobfit-architecture.svg)

JobFit v1 is a local Windows application for discovery, scoring, and manual application tracking. The core path uses Python, Tkinter, SQLite, and local files. A feed producer and local AI drafting are optional.

## How a posting reaches the dashboard

1. The dashboard saves search preferences to data/imports/search-profile.json. The monitor loads that profile once per run.
2. The monitor imports job-feed.json when present and falls back to job-feed.csv if JSON is absent. An authorized tool such as Muse can publish the feed. A person can also prepare the file. Remote producers can use a restricted SFTP connection and atomic file replacement.
3. A normal scan also queries the employer sources in discovery/sources-expanded.json and scores the results. The --import-only option processes the existing feed offline.
4. Native discoveries go into the discovery database. Imported and manually added jobs are stored with tracking data. JobFit deduplicates feed entries using the listing identity or employer link.
5. The dashboard combines the local records. It can open an employer or source listing for review. The user submits in the browser and records the application status in JobFit.

## Components and storage

| Component | Role | Files or entry point |
|---|---|---|
| Dashboard | Search profile, job review, filtering, manual status, and notes | jobfit.application_cli dashboard |
| Scheduler and runner | Invoke the monitor, then run notifications after a successful scan | Windows Task Scheduler and scripts/Run-JobFitHourly.ps1 |
| Monitor | Import, fetch, score, and write discovery reports | jobfit.monitor_cli |
| Import exchange | Search preferences out and completed feed in | data/imports/search-profile.json and data/imports/job-feed.json |
| Discovery and tracking | Store native jobs, imported jobs, and application status | data/discovery.sqlite3 and data/applications/manual-job-tracking.sqlite3 |
| Reports and notifications | Record scan results and identify new shortlisted jobs to notify about | data/reports/latest.json, data/reports/latest.md, data/monitor-state.json, and data/alerts/ |
| Optional résumé drafting | Use the saved job description and master Word file for a user-requested draft via local Ollama | resume/master_resume.docx and the dashboard's résumé review action |

The master résumé is local by default. The user can opt in to including its extracted text in the shared search profile. The supported application workflow is manual review and submission through the employer’s site.

## Related guides

- [Windows setup](windows-setup.md)
- [Producer setup](muse-feed-setup.md)
- [Atomic feed publishing](atomic-feed-publishing.md)
