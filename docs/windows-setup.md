# Set up JobFit on Windows

Run these steps as your normal Windows user. JobFit's own discovery task scans configured sources, imports completed feeds, writes reports and can show desktop notifications. The dashboard can be closed during scheduled scans.

## 1. Get Python on a new Windows PC

1. Click the Windows **Start** button and type **PowerShell**.
2. Click **Windows PowerShell** or **PowerShell**. A window with a prompt beginning with `PS` opens.
3. Copy the next command, paste it into that window, and press **Enter**. This downloads and installs Python 3.13.

   ```powershell
   winget install --id Python.Python.3.13 --exact --source winget
   ```

4. Wait for the installation to finish. If the Python installer opens, keep the defaults for the **Python launcher**, **pip**, and **Tcl/Tk and IDLE**. Click **Install Now**.
5. Close PowerShell, then open it again from **Start**. Paste this command and press **Enter**.

   ```powershell
   py -3.13 --version
   ```

   You should see `Python 3.13.x`. If it gives an error, stop here and use the installer instructions below.

### If WinGet or the launcher is missing

Open the [Python downloads page](https://www.python.org/downloads/windows/). Find a **Python 3.13** release and click **Windows installer (64-bit)** for most PCs, or **Windows installer (ARM64)** for a Windows on ARM PC. In your **Downloads** folder, double-click the downloaded installer. Keep the launcher, pip, and Tcl/Tk enabled. Check **Add python.exe to PATH** if shown, then click **Install Now**. After it finishes, reopen PowerShell and run the version check above again. See the [WinGet install guide](https://learn.microsoft.com/windows/package-manager/winget/install) and the [Python Windows guide](https://docs.python.org/3.13/using/windows.html).

## 2. Open PowerShell in the JobFit folder

1. Open **File Explorer** and choose **Downloads**.
2. Right-click the JobFit ZIP, choose **Extract All**, and click **Extract**.
3. Open the extracted folder. If you see another folder named `jobfit-release-candidate`, open it. You’re in the right folder when you see `jobfit`, `scripts`, and `pyproject.toml`.
4. Click File Explorer's **address bar** at the top. Type `powershell` there and press **Enter**. Use the new PowerShell window for the rest of setup.
5. Paste the next command and press **Enter**.

   ```powershell
   Test-Path .\pyproject.toml
   ```

   Continue when it says `True`. If it says `False`, go back to step 3 and open PowerShell in the folder containing `pyproject.toml`.

6. Run this command to create JobFit’s own Python environment. It may finish quietly.

   ```powershell
   if (Test-Path .\pyproject.toml -PathType Leaf) { py -3.13 -m venv .venv } else { throw 'Open PowerShell in the extracted JobFit folder.' }
   ```

7. Run the next command to add time-zone support. Continue when it finishes without an error.

   ```powershell
   .\.venv\Scripts\python.exe -m pip install tzdata
   ```

8. Open JobFit.

   ```powershell
   .\.venv\Scripts\python.exe -m jobfit.application_cli dashboard
   ```

   Leave the PowerShell window open while JobFit is running. If you want to run another command with the dashboard open, use File Explorer to [open a second PowerShell window in the JobFit folder](windows-release-check.md#which-powershell-window-to-use). Closing the dashboard returns control to the original PowerShell window.

   A desktop window opens. Click **Search Profile** to enter your preferences, then click **Save search profile**. For a first test with fictional jobs, follow the [offline import walkthrough](windows-release-check.md#try-the-sample-feed-offline).

## 3. Add a candidate profile and job sources

Create the folders from the JobFit root:

```powershell
New-Item -ItemType Directory -Force -Path 'profile', 'discovery', 'data\imports', 'resume' | Out-Null
```

Save this example as `profile\candidate.json` in UTF-8. Replace the example claim with your own experience, and give each extra claim a unique ID.

```json
{
  "evidence": [
    {
      "id": "work-01",
      "category": "professional",
      "claim": "Supported Kubernetes deployments and automated operational tasks with Ansible."
    }
  ]
}
```

Save a sources list as `discovery\sources-expanded.json`. The scanner needs at least one working source. The example contains a placeholder. Replace `your-board-token` and `Example Employer` with details from a real board before the first run. For example, a Greenhouse URL ending in `/your-board-token` uses `your-board-token` as the board value. Supported provider values include `greenhouse`, `lever`, `ashby`, `weworkremotely`, and `remoteok`. Use the board token, category, or tag in `board` rather than the full address.

```json
{
  "sources": [
    {
      "provider": "greenhouse",
      "board": "your-board-token",
      "company": "Example Employer"
    }
  ]
}
```

Open **Search Profile** in the preview dashboard and save a custom search. The candidate evidence file above is needed only by the original screening mode when no Search Profile is saved.

## 4. Run one scan and open the dashboard

Run the same script the scheduled task will use:

```powershell
powershell.exe -NoProfile -NonInteractive -ExecutionPolicy Bypass -File .\scripts\Run-JobFitHourly.ps1
```

Check that at least one source succeeded and that `data\reports\latest.json` was updated. `0 new relevant` can be a successful scan. The script also runs the desktop notification step.

Open the dashboard:

```powershell
.\.venv\Scripts\python.exe -m jobfit.application_cli dashboard
```

Select **Refresh** after a scan. Use **Open listing** to view the source posting or **Manual Apply** when there's a direct employer link. After submitting in your browser, use **Update status / notes** or **Mark checked as applied**. Confirm the entry appears under **Applied**.

## 5. Optional preview schedule

The example below creates one task with daily triggers at every hour from **8:00 AM through 8:00 PM**, using the Windows machine's local timezone. It runs under your signed-in account, including while Windows is locked, and skips a trigger if a previous run is still active. Run it once from the JobFit folder.

```powershell
$taskName = 'JobFit Profile Preview Discovery'
if (Get-ScheduledTask -TaskName $taskName -ErrorAction SilentlyContinue) {
    throw "Task already exists. Review it in Task Scheduler before creating another."
}

$projectRoot = (Get-Location).Path
$runner = (Resolve-Path '.\scripts\Run-JobFitHourly.ps1').Path
$arguments = '-NoProfile -NonInteractive -WindowStyle Hidden -ExecutionPolicy Bypass -File "{0}"' -f $runner
$action = New-ScheduledTaskAction -Execute 'powershell.exe' -Argument $arguments -WorkingDirectory $projectRoot
$triggers = 8..20 | ForEach-Object {
    New-ScheduledTaskTrigger -Daily -At ([datetime]::Today.AddHours($_))
}
$windowsUser = [Security.Principal.WindowsIdentity]::GetCurrent().Name
$principal = New-ScheduledTaskPrincipal -UserId $windowsUser -LogonType Interactive -RunLevel Limited
$settings = New-ScheduledTaskSettingsSet -MultipleInstances IgnoreNew -ExecutionTimeLimit (New-TimeSpan -Minutes 45)
Register-ScheduledTask -TaskName $taskName -Action $action -Trigger $triggers -Principal $principal -Settings $settings
```

If you prefer the GUI, open **Task Scheduler → Task Scheduler Library → Create Task**. Use **Run only when user is logged on** under **General**, add daily triggers at your chosen times, and under **Actions** set:

| Field | Value |
|---|---|
| Program/script | `powershell.exe` |
| Add arguments | `-NoProfile -NonInteractive -WindowStyle Hidden -ExecutionPolicy Bypass -File "C:\path\to\JobFit\scripts\Run-JobFitHourly.ps1"` |
| Start in | Your JobFit folder, for example `C:\path\to\JobFit` |

Under **Settings**, choose **Do not start a new instance** if the task is already running. Under **Conditions**, enable **Wake the computer to run this task** if you want the PC to wake and its power settings permit wake timers. Review the AC power conditions if using a laptop. Keep the default interactive logon if you use a Windows Hello PIN and want desktop notifications. The scheduled task does not need the dashboard open. See [Microsoft's daily triggers](https://learn.microsoft.com/powershell/module/scheduledtasks/new-scheduledtasktrigger) and [interactive logon behavior](https://learn.microsoft.com/windows/win32/taskschd/taskschedulerschema-logontype-principaltype-element).

## 6. Verify the task and connect Muse

Start the task once, then check it after the run has finished:

```powershell
Start-ScheduledTask -TaskName 'JobFit Profile Preview Discovery'
Get-ScheduledTask -TaskName 'JobFit Profile Preview Discovery' | Select-Object State
Get-ScheduledTaskInfo -TaskName 'JobFit Profile Preview Discovery' |
    Select-Object LastRunTime, LastTaskResult, NextRunTime
```

When the task has finished, `LastTaskResult = 0` indicates success. If it fails, run the Step 4 command in a visible PowerShell window and check its output. Refresh the dashboard, or inspect the report and its feed counts:

```powershell
(Get-Content .\data\reports\latest.json -Raw | ConvertFrom-Json).job_feed | Format-List
```

Now follow the [Muse feed setup](muse-feed-setup.md). Muse starts at **:30**, publishes `data\imports\job-feed.json`, and JobFit imports the completed file at **:00**. In a remote setup that uses a staging folder, run the local feed handoff before the JobFit scan. Start both with one test listing. Look for `added` on the first import and `existing` on a repeat.

## 7. Enable resume review if you want it

Save your master Word document as `resume\master_resume.docx`. In PowerShell, install Word document support:

```powershell
.\.venv\Scripts\python.exe -m pip install -e .
.\.venv\Scripts\python.exe -m pip install python-docx==1.2.0
```

Install [Ollama for Windows](https://ollama.com/download/windows), start it, then run `ollama pull qwen3:8b`. In JobFit, select **Review resume** for a posting with a description. Open and review the base or tailored resume before submitting it yourself. The Resume column's context menu also provides cover letter drafting.
