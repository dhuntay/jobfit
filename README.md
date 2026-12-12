# JobFit

JobFit is a free local Windows job discovery and application tracker. Import a job feed or scan configured employer boards, score postings using your search profile, and track applications you submit yourself. The core workflow needs no JobFit account, paid AI API, or Muse subscription.

## Download

Go to the [latest release](https://github.com/dhuntay/jobfit/releases/latest), open **Assets**, and download **Source code (zip)**. Extract the zip into a new folder, then follow the [Windows setup guide](docs/windows-setup.md).

This is a source ZIP, not a Windows installer — there is no setup program to run; you run JobFit from the extracted folder with Python.

## Try JobFit on Windows

![JobFit dashboard with fictional sample data](docs/screenshots/jobfit-demo.png)

*JobFit dashboard with fictional sample data.*

Start with [Windows setup](docs/windows-setup.md#1-get-python-on-a-new-windows-pc). It covers installing Python 3.13 with Tcl/Tk, opening PowerShell in the extracted JobFit folder, and creating the local environment. Once those steps finish, open the dashboard:

```powershell
.\.venv\Scripts\python.exe -m jobfit.application_cli dashboard
```

Open **Search Profile** to enter preferences and optionally import a Word resume. The resume is local by default. Sharing extracted text with a producer is an explicit option.

To try the fictional accounting feed, follow [the offline walkthrough](docs/windows-release-check.md). To configure a job board or Task Scheduler, use the [Windows setup guide](docs/windows-setup.md).

## Optional producer

A producer can read `data/imports/search-profile.json` and publish completed listings in `data/imports/job-feed.json`. See the [producer guide](docs/muse-feed-setup.md) for the file format and optional Muse/SFTP setup. Use authorized access only. The sample feed is fictional and can be imported offline.

## Release scope

JobFit v1 supports discovery, local scoring, opening job links, and manual tracking. Complete employer forms and submit applications yourself. Legacy experiments are retained for regression coverage and are outside the supported v1 workflow. Never commit real resumes, profiles, feeds, database files, or credentials. See [Architecture](docs/architecture.md) for how the pieces fit together.

## Run the offline tests

```powershell
.\.venv\Scripts\python.exe -m pip install -r tests\requirements-lock.txt
.\.venv\Scripts\python.exe -m unittest discover -s tests
```

The lock file targets Python 3.13 on Windows and Linux. Regenerate it with `uv pip compile --universal --python-version 3.13 --extra test --no-header pyproject.toml -o tests/requirements-lock.txt`. Tests use fictional fixtures and local test endpoints without paid account credentials.

## License

[MIT](LICENSE).



