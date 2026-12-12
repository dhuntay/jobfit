# Clean Windows release check

Use a fresh Windows PC or VM if available, or extract JobFit into a separate new folder on your Windows PC. Record which environment you used.

## Set up a new PC

Follow steps 1 and 2 of [Windows setup](windows-setup.md), starting with opening PowerShell from **Start**. When the JobFit dashboard opens for the first time, close it and return to the PowerShell window in the extracted JobFit folder.

## Which PowerShell window to use

When you launch the dashboard from PowerShell, that window runs JobFit until you close the dashboard. Leave that window open. To run another JobFit command while the dashboard stays open, go back to the extracted JobFit folder in File Explorer, click the address bar, type `powershell`, and press Enter. This gives you a second PowerShell window in the right folder.

Use a PowerShell window opened from the JobFit folder for commands that start with `.\` or open JobFit files. The scheduled task runs in the background from its configured folder, even with the dashboard and PowerShell closed. Commands that look up the task by name can run from any PowerShell folder.

## Try the sample feed offline

> **Warning — fresh folder only:** Run the demo copy commands below only in a fresh extracted folder. Never run them in an existing JobFit folder: they can overwrite your live profile and feed.

Copy only one command at a time. Paste it into PowerShell and press **Enter**. If a command shows an error, stop and save its output before trying the next step.

1. Check that this folder has the example feed, search profile, and local Python environment.

   ```powershell
   (Test-Path .\examples\job-feed.json) -and (Test-Path .\examples\search-profile.json) -and (Test-Path .\.venv\Scripts\python.exe)
   ```

   Continue when it says `True`. If it says `False`, go back to [Windows setup](windows-setup.md#2-open-powershell-in-the-jobfit-folder).

2. Create the folder where JobFit reads imports.

   ```powershell
   if (Test-Path .\examples\job-feed.json -PathType Leaf) { New-Item -ItemType Directory -Force .\data\imports | Out-Null } else { throw 'Open PowerShell in the extracted JobFit folder.' }
   ```

3. Copy the fictional search profile. This command may finish quietly.

   ```powershell
   Copy-Item .\examples\search-profile.json .\data\imports\search-profile.json -ErrorAction Stop
   ```

4. Copy the fictional job feed. This command may finish quietly.

   ```powershell
   Copy-Item .\examples\job-feed.json .\data\imports\job-feed.json -ErrorAction Stop
   ```

5. Run the import.

   ```powershell
   .\.venv\Scripts\python.exe -m jobfit.monitor_cli --import-only
   ```

   Expect **3 added, 0 already listed, 0 rejected**.

6. Run the same import a second time. Expect **0 added, 3 already listed, 0 rejected**.
7. Open JobFit again.

   ```powershell
   .\.venv\Scripts\python.exe -m jobfit.application_cli dashboard
   ```

8. Check **To Apply** for three fictional jobs with scores. Mark one as **Applied**, close the window, and run the command in step 7 again. Check that the same job still appears under **Applied**. The example links are placeholders.

## Scheduled discovery check

Use the PowerShell window you opened from your fresh JobFit folder.

1. Create the folder that holds the job-board settings.

   ```powershell
   if (Test-Path .\pyproject.toml -PathType Leaf) { New-Item -ItemType Directory -Force .\discovery | Out-Null } else { throw 'Open PowerShell in the extracted JobFit folder.' }
   ```

2. Save a configuration for the [Canonical public job board](https://job-boards.greenhouse.io/canonical). Run this in the fresh test folder.

   ```powershell
   '{"sources":[{"provider":"greenhouse","board":"canonical","company":"Canonical"}]}' | Set-Content .\discovery\sources-expanded.json -Encoding UTF8
   ```

3. Open [Optional preview schedule](windows-setup.md#5-optional-preview-schedule) and paste the task-creation block there as one unit into your PowerShell window. It creates a task called **JobFit Profile Preview Discovery**.
4. Run the new task from PowerShell.

   ```powershell
   Start-ScheduledTask -TaskName 'JobFit Profile Preview Discovery'
   ```

5. Open Start, type **Task Scheduler**, and open it. Click **Task Scheduler Library** on the left. Click **JobFit Profile Preview Discovery** in the middle. Press **F5** to refresh if it still says **Running**. Once it completes, check that **Last Run Result** is `0x0`.
6. You can also check the result from PowerShell. If the dashboard is open, leave its PowerShell window alone and open a second one from **Start**. Run:

   ```powershell
   Get-ScheduledTaskInfo -TaskName 'JobFit Profile Preview Discovery' | Select-Object LastRunTime, LastTaskResult, NextRunTime
   ```

   Expect `LastTaskResult` to be `0` after the run finishes. Check that `LastRunTime` is from the run you just started.

7. Confirm the report was created in this test folder. For this command, use a PowerShell window opened from the JobFit folder in File Explorer.

   ```powershell
   Get-Item .\data\reports\latest.json | Select-Object FullName, LastWriteTime
   ```

   The path should point to this release folder, and the timestamp should match this run. A new report can show zero matching jobs and still confirm a successful scan.

Record the Python version, import counts, whether the dashboard and tracking checks passed, and the scheduled task result. Share those results without sending a resume, search profile, or credentials. The offline test does not require Muse, SFTP, or any paid account.
