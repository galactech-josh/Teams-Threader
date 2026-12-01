# Teams Threader

[![Download teams_threader.py](https://img.shields.io/badge/Download-teams__threader.py-5E6AD2?style=for-the-badge&logo=python&logoColor=white)](https://github.com/galactech-josh/Teams-Threader/releases/latest/download/teams_threader.py)

[![Latest release](https://img.shields.io/github/v/release/galactech-josh/Teams-Threader?color=5E6AD2)](https://github.com/galactech-josh/Teams-Threader/releases/latest) [![Licence: MIT](https://img.shields.io/badge/licence-MIT-5E6AD2)](LICENSE)

Turn a Microsoft Purview eDiscovery **PST export** of Teams chats into something a person can actually read.

Purview hands you Teams messages as one hidden folder of raw mailbox items. Outlook can't open them, and a PST full of them is unreadable. Teams Threader reads the PST, rebuilds each conversation, and shows it in a Teams-style chat view. From there you can export HTML, PDF and CSV.

It runs **entirely offline**. Nothing is uploaded and no network calls are made while it reads or exports your data.

> **Status:** personal project. It has been run against a real Purview export (710 messages, 1:1 and group chats) and the output was checked, but it has not been tested across many tenants or PST variants. Always spot-check results against the source before relying on them.

## Screenshots

All screenshots use **made-up chats between invented people**. No real data is shown.

**Dark and light**

![Teams Threader, dark theme](docs/screenshots/app-dark.png)

![Teams Threader, light theme](docs/screenshots/app-light.png)

**Compact mode** puts each message on one line. This is the same chat as above:

![Teams Threader, compact mode](docs/screenshots/app-compact.png)

**Exports**

| Standard HTML page | Compact HTML page |
|---|---|
| ![Exported HTML page](docs/screenshots/export-standard.png) | ![Exported compact HTML page](docs/screenshots/export-compact.png) |

**Mono + compact** is the black-and-white, ink-saving layout used for PDFs and printing:

![Mono and compact export](docs/screenshots/export-mono-compact.png)

## Features

- **Reads Purview Teams PSTs** and rebuilds conversations by Teams thread ID, so each chat comes out as one transcript.
- **In-app viewer** with Teams-style bubbles, avatars, day dividers and grouped consecutive messages.
- **Filters:** by user or email (up to two), by date range (type it or pick it from a calendar), and *Hide group chats* for one-to-one chats only.
- **Exports:** per-conversation HTML, PDF, an `index.html`, and a combined `all_messages.csv`.
- **Colour or Mono** output. Mono is black on white with no fills, to save ink.
- **Compact mode:** one line per message (time, name, text). A real 586-message chat went from 42 printed pages to 13.
- **Light and dark** themes and a choice of accent colour.
- **You choose where files go** every time you export.
- **De-duplication:** the same message found twice (for example in both users' mailboxes) is kept once.
- **Command-line mode** for scripting.

## Requirements

- **Windows 10 or 11** (developed and tested on Windows 11). The code is mostly portable, but macOS and Linux are untested.
- **Python 3.9 or newer** (tested on 3.13).
- **Microsoft Edge or Google Chrome**, used offline to turn the exported HTML into PDFs. Edge is built into Windows.
- Python packages, which the app offers to install for you on first run:
  - [`libpff-python`](https://pypi.org/project/libpff-python/) reads the PST (LGPL).
  - [`pywebview`](https://pywebview.flowrl.com/) provides the app window (BSD).

## Install and run

**Quickest:** click the **Download** button at the top of this page. It saves the single file `teams_threader.py`. Put it anywhere and run it:

```powershell
python teams_threader.py
```

**Or clone the repo:**

```powershell
git clone https://github.com/galactech-josh/Teams-Threader.git
cd Teams-Threader
python teams_threader.py
```

If either package is missing, a dialog asks whether to install it. You can also install manually:

```powershell
python -m pip install libpff-python pywebview
```

## Using the app

1. **PST file:** click *Browse* and pick your export. A suggested output folder is filled in next to it.
2. **Filter user / email 1 and 2 (optional):** a name or an email address. Both must appear in a chat for it to be listed. Leave both blank to list every chat.
3. **From / To (optional):** type `YYYY-MM-DD` or use the calendar button.
4. Tick **Hide group chats** to show one-to-one chats only. Tick **Also scan non-Teams folders** only if no chats are found (see [Troubleshooting](#troubleshooting)). Ticking either reloads the list.
5. Click **Load chats**. Conversations appear in the middle column; click one to read it on the right.
6. Choose what to export and how:
   - **All conversations (into a folder)** or **Selected conversation (choose a file)**
   - **Colour** or **Mono (saves ink)**
   - **Compact mode** on or off
7. Click **Export HTML** or **Export PDF**. A folder picker or Save As dialog opens so you choose the destination every time.

### Keyboard shortcuts

| Keys | Action |
|---|---|
| `Ctrl` `Enter` | Load chats |
| `Ctrl` `O` | Browse for a PST |
| `Ctrl` `T` | Toggle light / dark |
| `Ctrl` `M` | Toggle compact mode |
| `Ctrl` `K` | Command palette: actions, accent colours and a search of the loaded conversations |

### What gets written

For *All conversations* into a folder:

```
<folder>/
  index.html                                   list of every conversation
  2026-10-14_Name_One_Name_Two.html            one transcript per chat
  2026-10-14_Name_One_Name_Two_compact.html    compact versions end in _compact
  all_messages.csv                             every message in one file
  pdf/
    2026-10-14_Name_One_Name_Two.pdf
```

`index.html` and `all_messages.csv` are rewritten by each export, so they list the most recent run. The HTML transcripts have their own **Dark mode**, **Mono**, **Compact** and **Print / PDF** buttons.

## Command line

Use it without the window:

```powershell
python teams_threader.py --pst "C:\path\export.pst" --out "C:\out" --users alice bob --pdf mono --compact
```

| Option | Meaning |
|---|---|
| `--pst`, `--out` | PST to read and folder to write to. Both are needed for command-line mode. |
| `--users A B` | Keep only chats involving every name or email given. |
| `--from`, `--to` | Date range, `YYYY-MM-DD`. |
| `--hide-groups` | Hide group chats. |
| `--scan-all` | Also scan non-Teams folders. |
| `--pdf colour` or `--pdf mono` | Also write PDFs. |
| `--compact` | One line per message. |
| `--accent "#RRGGBB"` | Accent colour for exported HTML and PDF. |
| `--selftest --out ./demo` | Run on built-in fake chats, no PST needed. |

## Getting a PST from Purview

In short: run an eDiscovery search over the two people's mailboxes (Teams chats are stored in a hidden folder of each participant's mailbox), then export the results as **PST**. Exact menu names and options vary by tenant and licence, so check Microsoft's current documentation. Get written authorisation from the data owner, HR or legal before you search anyone's chats.

Chats that were deleted and purged by a retention policy are not in the export, so the results show what was retained, not everything ever said.

## How it works

Purview stores each Teams message in the PST as a generic item (message class `IPM.SkypeTeams.Message`) with no ordinary subject or body fields. Teams Threader reads the raw properties directly:

- **Who and when:** sender name and address, recipients, and send time.
- **Text:** the HTML body, converted to plain text.
- **Which chat:** the Teams thread ID (`19:…@unq.gbl.spaces` for one-to-one, `…@thread.v2` for groups) groups messages into conversations.
- **Chat type:** Teams' own `P2PChat` or `GroupChat` tag decides what *Hide group chats* removes.

Identical messages (same sender, time and text) are merged. All times are shown **in UTC**, as stored.

## Limitations

- **Text only.** Files, images and other attachments are not included; files shared in chat live in the sender's OneDrive, not the mailbox.
- **Formatting is simplified.** Each message's HTML is converted to plain text, so rich formatting is lost. Reactions and link previews are not shown.
- **Names, not accounts.** Participants are matched by display name and sender email. A person whose display name changed may appear under two names.
- **Windows-first.** Developed on Windows. The Edge/Chrome lookup for PDFs and the *Open folder* button are written with Windows in mind; other systems are untested.
- **Large PSTs** load in memory, which can be slow and heavy for very big files.

## Troubleshooting

| Problem | Try |
|---|---|
| *No conversations found* | Untick **Hide group chats**, clear the user filters or dates, then tick **Also scan non-Teams folders**. |
| What does *Also scan non-Teams folders* do? | By default only Teams folders such as `TeamsMessagesData` are read. This reads every folder, including normal email, and treats each item as a possible message. It's only needed when Teams data sits in an unexpected folder. |
| *Missing dependencies* appears | Accept the install, or run `python -m pip install libpff-python pywebview`. If `libpff-python` fails to build, you need a C build toolchain or a wheel for your Python version. |
| PDF export fails | Install Edge or Chrome. As a fallback, export HTML, open it and use **Print / PDF**. |
| Window is blank on Windows | Install the Microsoft Edge WebView2 Runtime, which pywebview uses. |

## Privacy and responsibility

- The app makes **no network calls** while working with your data. The only network use is `pip` if you accept the dependency install.
- It stores a small settings file, `.pst_chat_export.json` in your home folder (theme, accent colour, compact mode and last export folder). No chat content is stored there.
- Exports contain the full text of people's private conversations. Keep them somewhere appropriate, and delete them when finished.
- The included `.gitignore` blocks `*.pst`, generated chat folders and `all_messages.csv` so they aren't committed by accident. Don't override that.
- You are responsible for having the right to access and process the data you load. This tool is provided as is (see the licence); it is not legal advice and gives no assurance about the completeness of an export.

## Development

```powershell
python teams_threader.py --selftest --out ./demo
```

The self-test runs fake chats through grouping, filtering, HTML and (if Edge or Chrome is found) PDF export.

The whole app is one file, `teams_threader.py`, with the UI embedded as HTML. [`violet-issue-DESIGN.md`](violet-issue-DESIGN.md) is the design reference for the interface.

## Credits

- **Design:** the interface follows the **[Violet Issue](https://designmd.ai/chef/violet-issue)** design system by **[chef](https://designmd.ai/chef)** on [designmd.ai](https://designmd.ai). A copy of the spec is included as [`violet-issue-DESIGN.md`](violet-issue-DESIGN.md) with credit at the top. Accent colours, the light theme and the Teams-style chat view were added on top of it.
- **Libraries:** [`libpff-python`](https://pypi.org/project/libpff-python/) reads the PST, and [`pywebview`](https://pywebview.flowrl.com/) provides the app window.

## Licence

[MIT](LICENSE) © 2026 Galactech. Free for anyone to use, copy, change and share. Provided as is, with no warranty and no liability.

The licence covers the Teams Threader code. The Violet Issue design spec in `violet-issue-DESIGN.md` belongs to its original author (see [Credits](#credits)).
