<img src="icon.png" width="96" align="right" alt="icon">

# Telegram Contacts Cleaner

A small desktop tool (Python + Tkinter + [Telethon](https://github.com/LonamiWebs/Telethon)) that
logs in to an existing Telegram account and deletes some or all of the contacts stored on
Telegram's servers.

Normal Telegram apps make this hard, especially when the contacts were synced from a phone that
no longer has Telegram installed. That phone book stays on the server, and nothing in the apps lists
or removes it. This tool can.

## Features
* Log in by **QR code** or by **phone number + code**, with two-step verification (cloud password).
* The login is remembered: on the next start the app reconnects and opens the contacts of the last
  account by itself.
* **Telegram contacts** (people who have Telegram): list, sort, export to CSV, delete selected or all.
* **Imported phone book** (raw synced entries, including people *without* Telegram): list,
  delete selected numbers, or wipe them all at once.
* **Channels & groups**: list every channel and group you are in, 25 per page, and
  *Unsubscribe and Delete* or *Unsubscribe, Block and Delete* the selected ones.
* Deletes run in batches of 100 with pauses. Telegram flood limits (`FLOOD_WAIT`) are waited out automatically.
* **Log out** ends the session on Telegram's server.

## Requirements
* Python 3.9+ with Tkinter (part of the standard Windows installer). Tested with Python 3.14 on Windows 11.
* Your own **api_id** and **api_hash**: log in at https://my.telegram.org → *API development tools*
  and create an app (any name). It is free.

## Install and run
Windows: double-click `run.bat`. On the first run it creates `.venv` and installs the requirements.

Manually (any OS):
```
python -m venv .venv
.venv\Scripts\python.exe -m pip install -r requirements.txt     # Linux/macOS: .venv/bin/python
.venv\Scripts\python.exe tg_contacts_cleaner.py
```

## How to use
**Login tab.** Enter api_id and api_hash, then use one of these:
* **Phone:** type the number in international format (`+15551234567`) and press *Send code*.
  Enter the code from Telegram (sent to your other devices) or the SMS, then your cloud password if you have one.
* **QR code:** press *Show QR code*. On your phone open Telegram → Settings → Devices →
  *Link Desktop Device* and scan it.

Once you are logged in, a green bar at the top shows the account, with a **Log out** button next to it.

**Telegram contacts tab.** People with Telegram accounts in your contact list.
* Click a column header to sort.
* To select: click, Ctrl+click, Shift+click, **Shift+Up/Down** to extend, **Ctrl+A** for all.
* Use *Export CSV...* first if you want a backup. Then *Delete selected* or *Delete ALL*.

**Imported phone book tab.** Raw phone-book entries uploaded by any of your devices.
* *Delete ALL imported (reset)* removes them all right away (`contacts.resetSaved`).
* *Load imported list (takeout)* shows the entries so you can delete chosen numbers
  (`contacts.deleteByPhones`). Telegram treats the listing as a data export: it may ask you to approve
  it in another Telegram app (a "Data export request" service message), or make a newly logged-in session
  wait about 24 hours. *Delete ALL imported* works without the list.

**Channels & groups tab.** Loads automatically the first time you open it.
* 25 channels/groups per page. *Next 25* loads the next page and *Previous* goes back; pages already
  loaded are not reloaded. *Reload* starts again from the first page. Archived chats are included
  and marked in the *Archived* column.
* Select rows (Ctrl/Shift-click, Shift+Up/Down, Ctrl+A or *Select all* for the whole page), then:
  * **Unsubscribe and Delete**: leaves the channel or group and removes it from your chat list
    (for basic groups the chat history is deleted too, only for you).
  * **Unsubscribe, Block and Delete**: the same, but first puts the channel or group on your blocked list.
    Telegram may refuse to block some basic groups. Those are still left and deleted, and the result
    window lists them.
* The confirmation lists what will be removed and warns about channels or groups you **own**.
  Leaving your own channel does not delete it for other members.
* Items are processed one per second. Telegram flood limits are waited out.

### Remove everything
1. Telegram contacts tab → *Delete ALL*.
2. Imported phone book tab → *Delete ALL imported (reset)*.
3. On every phone that still runs Telegram, turn off **Settings → Privacy and Security → Sync Contacts**.
   Otherwise the phone uploads its contacts again.

## Files
| File | What it is |
|---|---|
| `tg_contacts_cleaner.py` | the application |
| `requirements.txt` | Python dependencies (Telethon, qrcode, Pillow) |
| `run.bat` | Windows launcher; sets up `.venv` on the first run |
| `icon.ico`, `icon.png` | application icon (window, taskbar) |
| `tools/make_icon.py` | regenerates the icon: `python tools/make_icon.py` (needs Pillow) |
| `config.json` | *created at run time*: api_id, api_hash, last phone number |
| `tg_contacts_cleaner.session` | *created at run time*: your Telegram login |

**Keep `tg_contacts_cleaner.session` and `config.json` private.** Anyone with the session file can
use your account. Both files are listed in `.gitignore`. To revoke the session, press *Log out*,
or end it in Telegram → Settings → Devices.

## Notes
* Deleting contacts cannot be undone; export to CSV first if you might need them.
* The app only reads and deletes contacts. It does not read or send messages.
