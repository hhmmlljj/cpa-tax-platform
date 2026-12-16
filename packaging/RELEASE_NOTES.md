Payroll, payroll taxes and filings for small businesses (contractors, trades and other small crews), as an app you download and run on your own computer. No account to create online, no Python or database to install. Your data stays on your computer.

## Download

| Your computer | Download |
|---|---|
| Mac with Apple chip (M1, M2, M3, M4 and later) | `CPA-Tax-Platform-macOS-Apple-Silicon.dmg` |
| Mac with Intel chip | `CPA-Tax-Platform-macOS-Intel.dmg` |
| Windows 10 or 11 | `CPA-Tax-Platform-Windows.zip` |
| Linux (x86-64) | `CPA-Tax-Platform-Linux.tar.gz` |

Not sure which Mac you have? Click the Apple menu > About This Mac. "Chip: Apple M…" means Apple chip; "Processor: Intel…" means Intel.

## Install on a Mac

1. Open the `.dmg` you downloaded and drag **CPA Tax Platform** into **Applications**.
2. Open **Applications** and double-click **CPA Tax Platform**. macOS will say it "cannot verify" the app, because this first version is not yet signed with an Apple developer certificate. Click **Done** (not Move to Trash).
3. Open **System Settings > Privacy & Security**, scroll down to the message about CPA Tax Platform, and click **Open Anyway**. Enter your Mac password if asked, then click **Open Anyway** again.
4. Your browser opens the app. You only need to do steps 2 and 3 once.

## Install on Windows

1. Right-click the `.zip` you downloaded and choose **Extract All**. Pick a folder you will remember, such as Documents.
2. Open the extracted **CPA Tax Platform** folder and double-click **CPA Tax Platform.exe**.
3. If Windows shows "Windows protected your PC", click **More info**, then **Run anyway**. This appears because this first version is not yet code-signed.
4. Your browser opens the app. Tip: right-click the .exe and choose **Send to > Desktop (create shortcut)**.

## Install on Linux

Extract the archive and run `cpa-tax-platform/cpa-tax-platform`. Your browser opens the app.

## First steps

1. The first time, the app asks you to **Set up your business**: business name, state, EIN, and a password. This account lives only on your computer.
2. Follow the **Getting started** list on the Home page: state unemployment rate, first employee, first payroll.
3. Go to **Taxes & filings** to see what is due, download the 941, 940, W-2, 1099 and state reports (PDF and CSV), and pay through IRS Direct Pay or EFTPS.

## Your data and backups

- Everything is saved on your computer only. The app works without internet and listens only to your own computer, not your network.
  - Mac: `~/Library/Application Support/CPA Tax Platform`
  - Windows: `%APPDATA%\CPA Tax Platform`
  - Linux: `~/.local/share/cpa-tax-platform`
- SSNs and tax IDs are encrypted with a key kept in that folder.
- Use **Settings > Download backup** regularly (after each payroll is a good habit), and keep the backup somewhere safe. To move to a new computer, install the app there and use **Settings > Restore from backup**.
- Click **Quit app** at the bottom of the sidebar when you are done. Opening the app again picks up where you left off.

## Good to know

- Supported states: Texas, Florida, Washington, Nevada, Tennessee, South Dakota, Wyoming, Alaska, New Hampshire (no state income tax). California is planned next.
- Tax tables are for 2026. Check the numbers before you file; this app helps you prepare filings, it does not file them with the IRS for you.
- Requirements: macOS 12 or later, Windows 10 or later, or a recent 64-bit Linux.
