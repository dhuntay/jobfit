# Best-effort desktop balloon tip. Requires a logged-in interactive Windows user.
# Windows notification settings / Do Not Disturb can suppress the visible popup.
param(
    [Parameter(Mandatory = $true)][string]$Title,
    [Parameter(Mandatory = $true)][string]$Message
)
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Windows.Forms
Add-Type -AssemblyName System.Drawing
$notify = New-Object System.Windows.Forms.NotifyIcon
try {
    $notify.Icon = [System.Drawing.SystemIcons]::Information
    $notify.Text = 'JobFit Job Alerts'
    $notify.Visible = $true
    $notify.ShowBalloonTip(10000, $Title, $Message, [System.Windows.Forms.ToolTipIcon]::Info)
    # Keep the notification area icon alive long enough for Windows to process it.
    Start-Sleep -Seconds 8
} finally {
    $notify.Visible = $false
    $notify.Dispose()
}
