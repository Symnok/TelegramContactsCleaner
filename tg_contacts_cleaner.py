"""
Telegram Cloud Contacts Cleaner
-------------------------------
Log in to an existing Telegram account (QR code or phone number) and delete
some or all contacts stored on Telegram's servers.

Two kinds of server-side contacts exist:
  1. Telegram contacts   - people who have Telegram and are in your contact
                           list (contacts.getContacts / contacts.deleteContacts).
  2. Imported / synced   - raw phone-book entries uploaded by any of your
     phone-book entries    devices, including people WITHOUT Telegram
                           (contacts.getSaved needs a "takeout" session;
                           contacts.resetSaved wipes them all;
                           contacts.deleteByPhones removes chosen ones).

Requires your own api_id / api_hash from https://my.telegram.org
"""

import asyncio
import concurrent.futures
import csv
import json
import os
import queue
import threading
import time
import tkinter as tk
from tkinter import ttk, messagebox, simpledialog, filedialog

import qrcode
from PIL import ImageTk
from telethon import TelegramClient, errors, functions, types

APP_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(APP_DIR, "config.json")
SESSION_PATH = os.path.join(APP_DIR, "tg_contacts_cleaner")  # Telethon adds .session
BATCH = 100


# --------------------------------------------------------------------------
# Background asyncio loop (Telethon) + thread-safe hand-off to Tk
# --------------------------------------------------------------------------
class AsyncRunner:
    def __init__(self, ui_queue):
        self.loop = asyncio.new_event_loop()
        self.ui_queue = ui_queue
        threading.Thread(target=self.loop.run_forever, daemon=True).start()

    def run(self, coro, on_ok=None, on_err=None):
        fut = asyncio.run_coroutine_threadsafe(coro, self.loop)

        def done(f):
            try:
                res = f.result()
            except BaseException as exc:  # noqa: BLE001
                if on_err:
                    self.ui_queue.put(lambda: on_err(exc))
                return
            if on_ok:
                self.ui_queue.put(lambda: on_ok(res))

        fut.add_done_callback(done)
        return fut


async def retry_flood(make_coro, status=None):
    """Await make_coro(); if Telegram says FLOOD_WAIT, sleep the asked time and retry."""
    while True:
        try:
            return await make_coro()
        except errors.FloodWaitError as exc:
            if status:
                status(f"Telegram flood limit - waiting {exc.seconds} s...")
            await asyncio.sleep(exc.seconds + 1)


async def call_with_flood_wait(client, request, status=None):
    return await retry_flood(lambda: client(request), status)


CHAT_TYPES = (types.Channel, types.Chat, types.ChannelForbidden, types.ChatForbidden)
PAGE_SIZE = 25


def chat_kind(e):
    if isinstance(e, types.Chat):
        return "Group"
    if isinstance(e, types.ChatForbidden):
        return "Group (no access)"
    if isinstance(e, types.ChannelForbidden):
        return "Channel (no access)"
    if getattr(e, "megagroup", False):
        return "Supergroup"
    if getattr(e, "gigagroup", False):
        return "Broadcast group"
    return "Channel"


def chat_role(e):
    if getattr(e, "creator", False):
        return "Owner"
    if getattr(e, "admin_rights", None):
        return "Admin"
    if getattr(e, "left", False):
        return "Left"
    if isinstance(e, (types.ChatForbidden, types.ChannelForbidden)):
        return "Removed"
    return "Member"


def user_name(u):
    return " ".join(p for p in (u.first_name, u.last_name) if p) or "(no name)"


# --------------------------------------------------------------------------
# GUI
# --------------------------------------------------------------------------
class App:
    def __init__(self, root):
        self.root = root
        root.title("Telegram Cloud Contacts Cleaner")
        root.geometry("900x620")
        self.set_icon()
        self.q = queue.Queue()
        self.runner = AsyncRunner(self.q)
        self.client = None
        self.qr_future = None
        self.qr_image = None
        self.users = {}   # iid -> types.User
        self.saved = {}   # iid -> types.SavedPhoneContact

        cfg = self.load_config()
        self.api_id = tk.StringVar(value=cfg.get("api_id", ""))
        self.api_hash = tk.StringVar(value=cfg.get("api_hash", ""))
        self.phone = tk.StringVar(value=cfg.get("phone", ""))
        self.status = tk.StringVar(value="Not connected")

        self.nb = ttk.Notebook(root)
        self.nb.pack(fill="both", expand=True, padx=6, pady=6)
        self.build_login_tab()
        self.build_contacts_tab()
        self.build_saved_tab()
        self.build_channels_tab()
        bottom = ttk.Frame(root)
        bottom.pack(fill="x", side="bottom", before=self.nb)
        ttk.Button(bottom, text="Exit", command=self.on_close).pack(side="right", padx=4, pady=2)
        ttk.Label(bottom, textvariable=self.status, relief="sunken",
                  anchor="w").pack(fill="x", side="left", expand=True, padx=(4, 0))
        # Selecting a contacts tab puts keyboard focus on its list, so Shift+arrows / Ctrl+A work at once.
        self.nb.bind("<<NotebookTabChanged>>", self.on_tab_changed)

        self.root.after(100, self.pump)
        root.protocol("WM_DELETE_WINDOW", self.on_close)
        self.root.after(200, self.auto_connect)

    def set_icon(self):
        ico = os.path.join(APP_DIR, "icon.ico")
        png = os.path.join(APP_DIR, "icon.png")
        try:
            if os.name == "nt" and os.path.exists(ico):
                self.root.iconbitmap(default=ico)   # default= also covers dialogs
            elif os.path.exists(png):
                self._icon_img = tk.PhotoImage(file=png)
                self.root.iconphoto(True, self._icon_img)
        except tk.TclError:
            pass  # a missing or broken icon must not stop the app

    # ---------------- infrastructure ----------------
    def pump(self):
        while True:
            try:
                fn = self.q.get_nowait()
            except queue.Empty:
                break
            try:
                fn()
            except Exception as exc:  # noqa: BLE001
                messagebox.showerror("Error", str(exc))
        self.root.after(100, self.pump)

    def ui(self, fn):
        """Schedule fn on the Tk thread (callable from the asyncio thread)."""
        self.q.put(fn)

    def set_status(self, text):
        self.ui(lambda: self.status.set(text))

    def err(self, title):
        def handler(exc):
            self.status.set(f"{title}: {exc}")
            messagebox.showerror(title, f"{type(exc).__name__}: {exc}")
        return handler

    @staticmethod
    def load_config():
        try:
            with open(CONFIG_PATH, encoding="utf-8") as f:
                return json.load(f)
        except (OSError, ValueError):
            return {}

    def save_config(self):
        with open(CONFIG_PATH, "w", encoding="utf-8") as f:
            json.dump({"api_id": self.api_id.get().strip(),
                       "api_hash": self.api_hash.get().strip(),
                       "phone": self.phone.get().strip()}, f, indent=2)

    def on_close(self):
        # The window must close even if the disconnect fails or hangs.
        try:
            if self.client:
                self.cancel_qr()

                # disconnect() is not a coroutine function in Telethon, so call it on the loop.
                async def shutdown():
                    res = self.client.disconnect()
                    if asyncio.iscoroutine(res) or isinstance(res, asyncio.Future):
                        await res

                self.runner.run(shutdown()).result(timeout=3)
        except Exception:  # noqa: BLE001
            pass
        finally:
            self.root.destroy()

    # ---------------- Login tab ----------------
    def build_login_tab(self):
        f = ttk.Frame(self.nb, padding=10)
        self.nb.add(f, text="1. Login")

        api = ttk.LabelFrame(f, text="API credentials (from https://my.telegram.org → API development tools)", padding=8)
        api.pack(fill="x")
        ttk.Label(api, text="api_id:").grid(row=0, column=0, sticky="w")
        ttk.Entry(api, textvariable=self.api_id, width=20).grid(row=0, column=1, sticky="w", padx=4)
        ttk.Label(api, text="api_hash:").grid(row=0, column=2, sticky="w", padx=(12, 0))
        ttk.Entry(api, textvariable=self.api_hash, width=40).grid(row=0, column=3, sticky="w", padx=4)
        ttk.Button(api, text="Connect", command=self.connect).grid(row=0, column=4, padx=8)

        body = self.login_body = ttk.Frame(f)
        body.pack(fill="both", expand=True, pady=10)

        ph = ttk.LabelFrame(body, text="Login by phone number", padding=8)
        ph.pack(side="left", fill="both", expand=True, padx=(0, 5))
        ttk.Label(ph, text="Phone (international, e.g. +15551234567):").pack(anchor="w")
        ttk.Entry(ph, textvariable=self.phone, width=30).pack(anchor="w", pady=2)
        ttk.Button(ph, text="Send code", command=self.send_code).pack(anchor="w", pady=4)
        ttk.Label(ph, text="The code arrives in Telegram on another device, or by SMS.",
                  foreground="gray").pack(anchor="w")

        qr = ttk.LabelFrame(body, text="Login by QR code", padding=8)
        qr.pack(side="left", fill="both", expand=True, padx=(5, 0))
        ttk.Label(qr, text="On your phone: Telegram → Settings → Devices → Link Desktop Device",
                  wraplength=380).pack(anchor="w")
        btns = ttk.Frame(qr)
        btns.pack(anchor="w", pady=4)
        ttk.Button(btns, text="Show QR code", command=self.start_qr).pack(side="left")
        ttk.Button(btns, text="Cancel", command=self.cancel_qr).pack(side="left", padx=4)
        self.qr_label = ttk.Label(qr)
        self.qr_label.pack(pady=4)

        self.login_state = ttk.Label(f, text="Not logged in.", foreground="gray",
                                     font=("Segoe UI", 10, "bold"))
        self.login_state.pack(anchor="w")

        # Account bar above the tabs: shown only while logged in, visible on every tab.
        self.account_bar = tk.Frame(self.root, bg="#e3f4e3", bd=1, relief="solid")
        self.me_label = tk.Label(self.account_bar, text="", bg="#e3f4e3", fg="#1b5e20",
                                 font=("Segoe UI", 10, "bold"))
        self.me_label.pack(side="left", padx=8, pady=4)
        ttk.Button(self.account_bar, text="Log out",
                   command=self.logout).pack(side="right", padx=6, pady=3)

    def ensure_client(self):
        try:
            api_id = int(self.api_id.get().strip())
        except ValueError:
            messagebox.showwarning("API", "api_id must be a number (get it at my.telegram.org).")
            return False
        api_hash = self.api_hash.get().strip()
        if len(api_hash) < 10:
            messagebox.showwarning("API", "Enter api_hash (get it at my.telegram.org).")
            return False
        self.save_config()
        if self.client is None:
            # Client must be created on the asyncio loop's thread.
            async def make():
                return TelegramClient(SESSION_PATH, api_id, api_hash,
                                      device_model="Contacts Cleaner",
                                      app_version="1.0")
            self.client = self.runner.run(make()).result()
        return True

    def connect(self, then=None):
        if not self.ensure_client():
            return

        async def go():
            if not self.client.is_connected():
                await self.client.connect()
            if await self.client.is_user_authorized():
                return await self.client.get_me()
            return None

        def ok(me):
            if me:
                self.logged_in(me)
            else:
                self.status.set("Connected. Not logged in - use phone or QR.")
            if then:
                then(me)

        self.status.set("Connecting...")
        self.runner.run(go(), ok, self.err("Connect failed"))

    def auto_connect(self):
        """On startup: if a saved login exists, reconnect and open the contacts directly."""
        if not os.path.exists(SESSION_PATH + ".session"):
            return
        if not (self.api_id.get().strip() and self.api_hash.get().strip()):
            return
        self.login_state.config(text="Reconnecting to the last account...", foreground="gray")

        def after(me):
            if not me:
                self.login_state.config(
                    text="The saved login is no longer valid (logged out elsewhere?). Log in again.",
                    foreground="#b00020")
        self.connect(after)

    def logged_in(self, me):
        who = user_name(me)
        if me.username:
            who += f"  @{me.username}"
        who += f"  +{me.phone or '?'}  (id {me.id})"
        self.me_label.config(text=f"✔ Logged in as: {who}")
        self.account_bar.pack(side="top", fill="x", padx=6, pady=(6, 0), before=self.nb)
        self.login_state.config(text=f"✔ Logged in as: {who}", foreground="#1b5e20")
        self.status.set("Logged in.")
        self.qr_label.config(image="")
        self.login_body.pack_forget()   # no phone/QR boxes while logged in
        if me.phone:
            self.phone.set("+" + me.phone)
            self.save_config()
        self.nb.select(1)
        self.load_contacts()

    # phone login
    def send_code(self):
        phone = self.phone.get().strip()
        if not phone:
            messagebox.showwarning("Phone", "Enter phone number first.")
            return

        def after_connect(me):
            if me:
                return
            self.save_config()
            self.status.set("Requesting login code...")
            self.runner.run(self.client.send_code_request(phone),
                            lambda _: self.ask_code(phone),
                            self.err("Send code failed"))
        self.connect(after_connect)

    def ask_code(self, phone):
        self.status.set("Code sent.")
        code = simpledialog.askstring("Login code", "Enter the code Telegram sent you:",
                                      parent=self.root)
        if not code:
            return

        async def go():
            try:
                await self.client.sign_in(phone=phone, code=code.strip())
            except errors.SessionPasswordNeededError:
                return "password"
            return await self.client.get_me()

        self.runner.run(go(), self.after_sign_in, self.err("Sign-in failed"))

    def after_sign_in(self, res):
        if res == "password":
            self.ask_password()
        else:
            self.logged_in(res)

    def ask_password(self):
        pw = simpledialog.askstring("Two-step verification",
                                    "This account has a cloud password (2FA). Enter it:",
                                    parent=self.root, show="*")
        if not pw:
            return

        async def go():
            await self.client.sign_in(password=pw)
            return await self.client.get_me()

        def bad(exc):
            if isinstance(exc, errors.PasswordHashInvalidError):
                messagebox.showerror("2FA", "Wrong password, try again.")
                self.ask_password()
            else:
                self.err("2FA failed")(exc)

        self.runner.run(go(), self.logged_in, bad)

    # QR login
    def start_qr(self):
        def after_connect(me):
            if me:
                return

            async def flow():
                qr = await self.client.qr_login()
                while True:
                    self.ui(lambda url=qr.url: self.show_qr(url))
                    try:
                        await qr.wait()
                        return await self.client.get_me()
                    except asyncio.TimeoutError:
                        await qr.recreate()
                    except errors.SessionPasswordNeededError:
                        return "password"

            self.status.set("Scan the QR code with Telegram on your phone...")
            self.qr_future = self.runner.run(flow(), self.after_sign_in, self.qr_err)
        self.connect(after_connect)

    def qr_err(self, exc):
        if isinstance(exc, (asyncio.CancelledError, concurrent.futures.CancelledError)):
            self.status.set("QR login cancelled.")
            return
        self.err("QR login failed")(exc)

    def cancel_qr(self):
        if self.qr_future and not self.qr_future.done():
            self.qr_future.cancel()
        self.qr_label.config(image="")

    def show_qr(self, url):
        img = qrcode.make(url, box_size=6, border=2).get_image().convert("RGB")
        self.qr_image = ImageTk.PhotoImage(img)
        self.qr_label.config(image=self.qr_image)

    def logout(self):
        if not self.client:
            return
        if not messagebox.askyesno("Log out", "Terminate this session on Telegram's server "
                                   "and delete the local session file?"):
            return

        def ok(_):
            self.client = None
            self.account_bar.pack_forget()
            self.login_state.config(text="Not logged in.", foreground="gray")
            self.login_body.pack(fill="both", expand=True, pady=10, before=self.login_state)
            self.nb.select(0)
            self.clear_tree(self.tree)
            self.clear_tree(self.stree)
            self.reset_channels()
            self.status.set("Logged out.")

        self.runner.run(self.client.log_out(), ok, self.err("Log out failed"))

    # ---------------- Contacts tab (Telegram users) ----------------
    def make_tree(self, parent, cols):
        frame = ttk.Frame(parent)
        frame.pack(fill="both", expand=True)
        tree = ttk.Treeview(frame, columns=[c[0] for c in cols], show="headings",
                            selectmode="extended")
        for key, title, width in cols:
            tree.heading(key, text=title, command=lambda k=key, t=tree: self.sort_tree(t, k))
            tree.column(key, width=width, anchor="w")
        sb = ttk.Scrollbar(frame, orient="vertical", command=tree.yview)
        tree.configure(yscrollcommand=sb.set)
        tree.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")
        return tree

    @staticmethod
    def bind_select_all(tree):
        def select_all(_event=None):
            tree.selection_set(tree.get_children(""))
            return "break"
        for seq in ("<Control-a>", "<Control-A>"):
            tree.bind(seq, select_all)

        # Shift+Down / Shift+Up extend the selection from the anchor row (like Explorer).
        def extend(step):
            def handler(_event=None):
                rows = tree.get_children("")
                if not rows:
                    return "break"
                cur = tree.focus() or (tree.selection()[0] if tree.selection() else rows[0])
                anchor = getattr(tree, "_anchor", None)
                if anchor not in rows:
                    anchor = cur
                i = max(0, min(len(rows) - 1, rows.index(cur) + step))
                a = rows.index(anchor)
                lo, hi = sorted((a, i))
                tree._anchor = anchor
                tree.selection_set(rows[lo:hi + 1])
                tree.focus(rows[i])
                tree.see(rows[i])
                return "break"
            return handler

        tree.bind("<Shift-Down>", extend(1))
        tree.bind("<Shift-Up>", extend(-1))

        # A click, or arrow keys without Shift, set a new anchor.
        def reset_anchor(_event=None):
            tree.after_idle(lambda: setattr(tree, "_anchor", tree.focus() or None))
        for seq in ("<ButtonRelease-1>", "<KeyRelease-Up>", "<KeyRelease-Down>",
                    "<KeyRelease-Home>", "<KeyRelease-End>"):
            tree.bind(seq, lambda e: None if e.state & 0x1 else reset_anchor(), add="+")

    def on_tab_changed(self, _event=None):
        idx = self.nb.index(self.nb.select())
        tree = {1: getattr(self, "tree", None), 2: getattr(self, "stree", None),
                3: getattr(self, "ctree", None)}.get(idx)
        if tree is not None:
            tree.focus_set()
        # First visit to the channels tab: load the first page.
        if idx == 3 and self.client and not self.ch_pages and not self.ch_loading:
            self.load_channels()

    @staticmethod
    def sort_tree(tree, col):
        rows = [(tree.set(i, col).lower(), i) for i in tree.get_children("")]
        rev = getattr(tree, "_rev", False)
        rows.sort(reverse=rev)
        for idx, (_, i) in enumerate(rows):
            tree.move(i, "", idx)
        tree._rev = not rev

    @staticmethod
    def clear_tree(tree):
        tree.delete(*tree.get_children(""))

    def build_contacts_tab(self):
        f = ttk.Frame(self.nb, padding=8)
        self.nb.add(f, text="2. Telegram contacts")
        ttk.Label(f, text="People with Telegram accounts in your contact list. "
                          "Select rows (Ctrl/Shift-click, Ctrl+A) and delete.",
                  foreground="gray").pack(anchor="w")
        bar = ttk.Frame(f)
        bar.pack(fill="x", pady=4)
        ttk.Button(bar, text="Reload", command=self.load_contacts).pack(side="left")
        ttk.Button(bar, text="Export CSV...", command=lambda: self.export_csv(self.tree)).pack(side="left", padx=4)
        ttk.Button(bar, text="Select all", command=lambda: self.tree.selection_set(self.tree.get_children(""))).pack(side="left")
        ttk.Button(bar, text="Delete ALL", command=self.delete_all_contacts).pack(side="right")
        ttk.Button(bar, text="Delete selected", command=self.delete_selected_contacts).pack(side="right", padx=4)
        self.count_label = ttk.Label(bar, text="")
        self.count_label.pack(side="left", padx=10)
        self.tree = self.make_tree(f, [("name", "Name", 230), ("username", "Username", 140),
                                       ("phone", "Phone", 140), ("mutual", "Mutual", 60),
                                       ("id", "User id", 110)])
        self.bind_select_all(self.tree)

    def need_login(self):
        if not self.client:
            messagebox.showinfo("Login", "Log in first (tab 1).")
            return True
        return False

    def load_contacts(self):
        if self.need_login():
            return

        async def go():
            return await self.client(functions.contacts.GetContactsRequest(hash=0))

        def ok(res):
            self.clear_tree(self.tree)
            self.users.clear()
            for u in getattr(res, "users", []):
                iid = str(u.id)
                self.users[iid] = u
                self.tree.insert("", "end", iid=iid, values=(
                    user_name(u), ("@" + u.username) if u.username else "",
                    ("+" + u.phone) if u.phone else "", "yes" if u.mutual_contact else "",
                    u.id))
            self.count_label.config(text=f"{len(self.users)} contacts")
            self.status.set(f"Loaded {len(self.users)} Telegram contacts.")

        self.status.set("Loading contacts...")
        self.runner.run(go(), ok, self.err("Load contacts failed"))

    def delete_selected_contacts(self):
        sel = list(self.tree.selection())
        if not sel:
            messagebox.showinfo("Delete", "Nothing selected.")
            return
        self._delete_users(sel)

    def delete_all_contacts(self):
        all_ids = list(self.tree.get_children(""))
        if not all_ids:
            messagebox.showinfo("Delete", "List is empty - press Reload.")
            return
        self._delete_users(all_ids)

    def _delete_users(self, iids):
        if not messagebox.askyesno("Confirm delete",
                                   f"Delete {len(iids)} contact(s) from your Telegram account?\n"
                                   "This cannot be undone (consider Export CSV first)."):
            return
        users = [self.users[i] for i in iids if i in self.users]

        async def go():
            done = 0
            for k in range(0, len(users), BATCH):
                chunk = users[k:k + BATCH]
                await call_with_flood_wait(self.client, functions.contacts.DeleteContactsRequest(
                    id=[types.InputUser(u.id, u.access_hash) for u in chunk]), self.set_status)
                done += len(chunk)
                self.set_status(f"Deleted {done}/{len(users)}...")
                if done < len(users):
                    await asyncio.sleep(2)
            return done

        def ok(n):
            messagebox.showinfo("Done", f"Deleted {n} contact(s).")
            self.load_contacts()

        self.runner.run(go(), ok, self.err("Delete failed"))

    # ---------------- Imported / synced phone book tab ----------------
    def build_saved_tab(self):
        f = ttk.Frame(self.nb, padding=8)
        self.nb.add(f, text="3. Imported phone book")
        ttk.Label(f, wraplength=860, foreground="gray", text=(
            "Raw phone-book entries uploaded by any of your devices (also people who have no "
            "Telegram). Listing them needs a 'data export' (takeout) session: Telegram may ask "
            "you to approve it in another Telegram app, or make you wait if this login is new. "
            "'Delete ALL imported' works without listing.")).pack(anchor="w")
        bar = ttk.Frame(f)
        bar.pack(fill="x", pady=4)
        ttk.Button(bar, text="Load imported list (takeout)", command=self.load_saved).pack(side="left")
        ttk.Button(bar, text="Export CSV...", command=lambda: self.export_csv(self.stree)).pack(side="left", padx=4)
        ttk.Button(bar, text="Select all", command=lambda: self.stree.selection_set(self.stree.get_children(""))).pack(side="left")
        ttk.Button(bar, text="Delete ALL imported (reset)", command=self.reset_saved).pack(side="right")
        ttk.Button(bar, text="Delete selected", command=self.delete_selected_saved).pack(side="right", padx=4)
        self.scount_label = ttk.Label(bar, text="")
        self.scount_label.pack(side="left", padx=10)
        self.stree = self.make_tree(f, [("name", "Name", 260), ("phone", "Phone", 180),
                                        ("date", "Imported on", 160)])
        self.bind_select_all(self.stree)

    def load_saved(self):
        if self.need_login():
            return

        async def go():
            async with self.client.takeout(finalize=True, contacts=True) as tk_client:
                return await tk_client(functions.contacts.GetSavedRequest())

        def ok(res):
            self.clear_tree(self.stree)
            self.saved.clear()
            for n, c in enumerate(res):
                iid = f"s{n}"
                self.saved[iid] = c
                name = " ".join(p for p in (c.first_name, c.last_name) if p)
                when = time.strftime("%Y-%m-%d %H:%M", time.localtime(c.date.timestamp())) if c.date else ""
                self.stree.insert("", "end", iid=iid, values=(name, c.phone, when))
            self.scount_label.config(text=f"{len(self.saved)} imported entries")
            self.status.set(f"Loaded {len(self.saved)} imported phone-book entries.")

        def bad(exc):
            if isinstance(exc, errors.TakeoutInitDelayError):
                hrs = exc.seconds / 3600
                messagebox.showwarning("Takeout delayed", (
                    f"Telegram requires waiting ~{hrs:.1f} h before this new session may export data, "
                    "OR approve the request: open Telegram on another device, find the "
                    "'Data export request' service message and allow it, then try again.\n\n"
                    "You can still use 'Delete ALL imported (reset)' right now."))
                self.status.set("Takeout delayed by Telegram.")
            else:
                self.err("Load imported failed")(exc)

        self.status.set("Starting takeout session...")
        self.runner.run(go(), ok, bad)

    def delete_selected_saved(self):
        sel = list(self.stree.selection())
        if not sel:
            messagebox.showinfo("Delete", "Nothing selected.")
            return
        phones = sorted({self.saved[i].phone for i in sel if i in self.saved and self.saved[i].phone})
        if not messagebox.askyesno("Confirm delete",
                                   f"Delete {len(phones)} phone number(s) from Telegram's server?"):
            return

        async def go():
            for k in range(0, len(phones), BATCH):
                await call_with_flood_wait(self.client, functions.contacts.DeleteByPhonesRequest(
                    phones=phones[k:k + BATCH]), self.set_status)
                self.set_status(f"Deleted {min(k + BATCH, len(phones))}/{len(phones)}...")
                if k + BATCH < len(phones):
                    await asyncio.sleep(2)
            return len(phones)

        def ok(n):
            for i in sel:
                if self.stree.exists(i):
                    self.stree.delete(i)
                self.saved.pop(i, None)
            self.scount_label.config(text=f"{len(self.saved)} imported entries")
            messagebox.showinfo("Done", f"Deleted {n} number(s). Reload to verify.")
            self.status.set("Done.")

        self.runner.run(go(), ok, self.err("Delete failed"))

    def reset_saved(self):
        if self.need_login():
            return
        if not messagebox.askyesno("Confirm", (
                "Remove ALL imported phone-book entries from Telegram's server "
                "(contacts.resetSaved)?\n\nThis removes synced entries of people without Telegram. "
                "Telegram users in tab 2 are deleted separately.\n\n"
                "Tip: also turn off 'Sync contacts' in Telegram on your current phone, "
                "or it will upload them again.")):
            return

        def ok(res):
            self.clear_tree(self.stree)
            self.saved.clear()
            self.scount_label.config(text="")
            messagebox.showinfo("Done", "Imported contacts reset." if res else
                                "Server answered 'false' (nothing to reset?).")
            self.status.set("Imported contacts reset.")
            self.load_contacts()

        self.runner.run(self.client(functions.contacts.ResetSavedRequest()), ok,
                        self.err("Reset failed"))

    # ---------------- Channels & groups tab ----------------
    def build_channels_tab(self):
        self.ch_pages = []      # list of pages; each page is a list of telethon Dialogs
        self.ch_page = 0
        self.ch_iter = None
        self.ch_done = False
        self.ch_loading = False
        self.ch_items = {}      # iid -> Dialog, for the page on screen

        f = ttk.Frame(self.nb, padding=8)
        self.nb.add(f, text="4. Channels & groups")
        ttk.Label(f, wraplength=860, foreground="gray", text=(
            f"Channels and groups you are in, {PAGE_SIZE} per page. Select rows (Ctrl/Shift-click, "
            "Shift+Up/Down, Ctrl+A or 'Select all' for the whole page), then choose an action. "
            "'Block' also puts the channel/group itself on your blocked list "
            "(Telegram may refuse this for some basic groups).")).pack(anchor="w")

        bar = ttk.Frame(f)
        bar.pack(fill="x", pady=4)
        ttk.Button(bar, text="Reload", command=self.load_channels).pack(side="left")
        ttk.Button(bar, text="Export CSV...", command=lambda: self.export_csv(self.ctree)).pack(side="left", padx=4)
        ttk.Button(bar, text="Select all", command=lambda: self.ctree.selection_set(self.ctree.get_children(""))).pack(side="left")
        ttk.Button(bar, text="Unsubscribe, Block and Delete",
                   command=lambda: self.channel_action(block=True)).pack(side="right")
        ttk.Button(bar, text="Unsubscribe and Delete",
                   command=lambda: self.channel_action(block=False)).pack(side="right", padx=4)

        self.ctree = self.make_tree(f, [("title", "Title", 280), ("kind", "Type", 120),
                                        ("username", "Username", 140), ("members", "Members", 80),
                                        ("role", "My role", 80), ("archived", "Archived", 70)])
        self.bind_select_all(self.ctree)

        pager = ttk.Frame(f)
        pager.pack(fill="x", pady=(4, 0))
        self.ch_prev_btn = ttk.Button(pager, text="◀ Previous", command=self.channels_prev,
                                      state="disabled")
        self.ch_prev_btn.pack(side="left")
        self.ch_next_btn = ttk.Button(pager, text=f"Next {PAGE_SIZE} ▶", command=self.channels_next,
                                      state="disabled")
        self.ch_next_btn.pack(side="right")
        self.ch_page_label = ttk.Label(pager, text="Not loaded", anchor="center")
        self.ch_page_label.pack(side="left", fill="x", expand=True)

    def reset_channels(self):
        self.ch_pages, self.ch_page, self.ch_iter = [], 0, None
        self.ch_done, self.ch_items = False, {}
        self.clear_tree(self.ctree)
        self.ch_page_label.config(text="Not loaded")
        self.update_pager()

    def update_pager(self):
        busy = self.ch_loading
        self.ch_prev_btn.config(state="normal" if self.ch_page > 0 and not busy else "disabled")
        more = self.ch_page + 1 < len(self.ch_pages) or not self.ch_done
        self.ch_next_btn.config(state="normal" if self.ch_pages and more and not busy else "disabled")

    def load_channels(self):
        """(Re)start from the first page."""
        if self.need_login() or self.ch_loading:
            return
        self.reset_channels()
        self.fetch_channel_page()

    def fetch_channel_page(self):
        """Read dialogs until PAGE_SIZE more channels/groups are found (users and bots are skipped)."""
        self.ch_loading = True
        self.update_pager()
        self.status.set("Loading channels and groups...")

        async def go():
            if self.ch_iter is None:
                self.ch_iter = self.client.iter_dialogs()   # all folders, archived included
            page = []
            while len(page) < PAGE_SIZE:
                try:
                    d = await self.ch_iter.__anext__()
                except StopAsyncIteration:
                    self.ch_done = True
                    break
                if isinstance(d.entity, CHAT_TYPES):
                    page.append(d)
            return page

        def ok(page):
            self.ch_loading = False
            if page:
                self.ch_pages.append(page)
                self.ch_page = len(self.ch_pages) - 1
            self.show_channel_page()
            if not page and not self.ch_pages:
                self.ch_page_label.config(text="You are not in any channels or groups.")
            self.status.set("Loaded." if not self.ch_done else "Loaded - this is the last page.")

        def bad(exc):
            self.ch_loading = False
            self.update_pager()
            self.err("Load channels failed")(exc)

        self.runner.run(go(), ok, bad)

    def show_channel_page(self):
        self.clear_tree(self.ctree)
        self.ch_items.clear()
        page = self.ch_pages[self.ch_page] if self.ch_pages else []
        for n, d in enumerate(page):
            e = d.entity
            iid = f"c{d.id}"
            self.ch_items[iid] = d
            members = getattr(e, "participants_count", None)
            self.ctree.insert("", "end", iid=iid, values=(
                d.name or "(no title)", chat_kind(e),
                ("@" + e.username) if getattr(e, "username", None) else "",
                members if members is not None else "",
                chat_role(e), "yes" if d.folder_id == 1 else ""))
        if self.ch_pages:
            first = self.ch_page * PAGE_SIZE + 1
            tail = "" if self.ch_done and self.ch_page == len(self.ch_pages) - 1 else "  (more available)"
            self.ch_page_label.config(
                text=f"Page {self.ch_page + 1}: {len(page)} item(s), from #{first}{tail}")
        self.update_pager()
        self.ctree.focus_set()

    def channels_next(self):
        if self.ch_loading:
            return
        if self.ch_page + 1 < len(self.ch_pages):
            self.ch_page += 1
            self.show_channel_page()
        elif not self.ch_done:
            self.fetch_channel_page()

    def channels_prev(self):
        if self.ch_page > 0 and not self.ch_loading:
            self.ch_page -= 1
            self.show_channel_page()

    def channel_action(self, block):
        if self.need_login():
            return
        sel = [i for i in self.ctree.selection() if i in self.ch_items]
        if not sel:
            messagebox.showinfo("Channels & groups", "Select rows first ('Select all' takes the whole page).")
            return
        dialogs = [self.ch_items[i] for i in sel]
        what = "Unsubscribe, BLOCK and delete" if block else "Unsubscribe and delete"
        msg = f"{what} {len(dialogs)} channel(s)/group(s)?\n\n"
        msg += "\n".join("  • " + (d.name or "(no title)") for d in dialogs[:10])
        if len(dialogs) > 10:
            msg += f"\n  ... and {len(dialogs) - 10} more"
        owned = [d.name for d in dialogs if getattr(d.entity, "creator", False)]
        if owned:
            msg += (f"\n\nWARNING: you OWN {len(owned)} of these ({', '.join(owned[:3])}"
                    f"{'...' if len(owned) > 3 else ''}). Leaving does not delete them for others, "
                    "but you lose them from your list.")
        msg += "\n\nThis cannot be undone."
        if not messagebox.askyesno("Confirm", msg, icon="warning"):
            return

        async def go():
            results = []
            for n, (iid, d) in enumerate(zip(sel, dialogs), 1):
                self.set_status(f"{n}/{len(dialogs)}: {d.name}")
                block_note = None
                try:
                    if block:
                        try:
                            await call_with_flood_wait(
                                self.client, functions.contacts.BlockRequest(id=d.input_entity),
                                self.set_status)
                        except errors.RPCError as exc:
                            block_note = exc.message or type(exc).__name__
                    await retry_flood(lambda: self.client.delete_dialog(d.input_entity), self.set_status)
                    results.append((iid, d.name, None, block_note))
                except errors.RPCError as exc:
                    results.append((iid, d.name, exc.message or type(exc).__name__, block_note))
                except Exception as exc:  # noqa: BLE001
                    results.append((iid, d.name, f"{type(exc).__name__}: {exc}", block_note))
                if n < len(dialogs):
                    await asyncio.sleep(1)   # gentle pace, avoids flood limits
            return results

        def ok(results):
            done_ids = {iid for iid, _, err, _ in results if not err}
            page = self.ch_pages[self.ch_page]
            self.ch_pages[self.ch_page] = [d for d in page if f"c{d.id}" not in done_ids]
            self.show_channel_page()
            failed = [(name, err) for _, name, err, _ in results if err]
            no_block = [(name, note) for _, name, err, note in results if note and not err]
            text = f"Left and deleted: {len(done_ids)} of {len(results)}."
            if block:
                text += f"\nBlocked: {sum(1 for r in results if r[3] is None)}."
            if no_block:
                text += "\n\nTelegram refused to block (left and deleted anyway):\n" + "\n".join(
                    f"  • {n}: {e}" for n, e in no_block[:10])
            if failed:
                text += "\n\nFailed:\n" + "\n".join(f"  • {n}: {e}" for n, e in failed[:10])
            (messagebox.showwarning if failed else messagebox.showinfo)("Done", text)
            self.status.set(f"Done: {len(done_ids)} left and deleted, {len(failed)} failed.")

        self.runner.run(go(), ok, self.err("Action failed"))

    # ---------------- misc ----------------
    def export_csv(self, tree):
        rows = tree.get_children("")
        if not rows:
            messagebox.showinfo("Export", "List is empty.")
            return
        path = filedialog.asksaveasfilename(defaultextension=".csv",
                                            filetypes=[("CSV", "*.csv")],
                                            initialfile="telegram_contacts_backup.csv")
        if not path:
            return
        cols = tree["columns"]
        with open(path, "w", newline="", encoding="utf-8-sig") as f:
            w = csv.writer(f)
            w.writerow([tree.heading(c)["text"] for c in cols])
            for i in rows:
                w.writerow(tree.item(i)["values"])
        self.status.set(f"Exported {len(rows)} rows to {path}")


def main():
    if os.name == "nt":
        # Own taskbar identity, so Windows shows our icon instead of python.exe's.
        try:
            import ctypes
            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(
                "Symnok.TelegramContactsCleaner")
        except (AttributeError, OSError):
            pass
    root = tk.Tk()
    App(root)
    root.mainloop()


if __name__ == "__main__":
    main()
