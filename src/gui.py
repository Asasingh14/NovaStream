"""Tkinter GUI for NovaStream.

One window: a form for a new download, the saved queue beside it, and an
activity panel that shows per-episode progress with pause and cancel. All
network and ffmpeg work runs on worker threads; they hand UI updates to the
Tk thread through a queue that ``root.after`` drains.
"""

import json
import logging
import multiprocessing as mp
import os
import queue
import re
import time
import tkinter as tk
import webbrowser
from importlib import resources
from multiprocessing.dummy import Pool as ThreadPool
from pathlib import Path
from threading import Event, Thread
from tkinter import filedialog, messagebox, simpledialog, ttk
from types import SimpleNamespace

from src import __version__
from src.downloader import DownloadControl, download_episode, sanitize_path_component
from src.scraper import find_episode_links
from src.settings import app_data_dir, load_settings, save_settings, settings_file_path
from src.theme import PALETTES, apply_theme, enable_hidpi, system_appearance
from src.utils import expand_ranges

logger = logging.getLogger(__name__)


EPISODE_URL_PATTERN = re.compile(r"(?:episode|ep)[-_/]?(\d+)", re.IGNORECASE)


def _queue_file_path():
    return os.path.join(app_data_dir(), "drama_queue.json")


def _settings_file_path():
    return settings_file_path()


def max_worker_count(cpu_count=None):
    """Return the largest worker count the GUI offers (1 to 16)."""
    if cpu_count is None:
        cpu_count = mp.cpu_count()
    return max(1, min(16, cpu_count))


def build_config(url, name, output, download_all, episode_list, workers, retries, delay, max_workers):
    """Normalise raw form values into a download config."""
    return {
        "url": url.strip(),
        "name": name.strip(),
        "output": output.strip() or "downloads",
        "download_all": bool(download_all),
        "episode_list": episode_list.strip(),
        "workers": max(1, min(max_workers, workers)),
        "retries": max(0, retries),
        "delay": max(0, delay),
    }


def field_errors(config):
    """Return {field: message} for each invalid form field ("url", "episodes")."""
    errors = {}
    if not re.match(r"^https?://", config.get("url", ""), re.IGNORECASE):
        errors["url"] = "Enter a valid http:// or https:// drama URL."
    if not config.get("download_all"):
        selection = config.get("episode_list", "")
        if not selection:
            errors["episodes"] = "Enter an episode selection or enable Download ALL episodes."
        else:
            try:
                expand_ranges(selection)
            except (TypeError, ValueError):
                errors["episodes"] = "Episode selection must look like 1,3-5."
    return errors


def validate_config(config):
    """Return an error message for an invalid config, or None when it is valid."""
    return next(iter(field_errors(config).values()), None)


def queue_label(config):
    """Text shown for a config in the drama queue list."""
    return config.get("name") or config["url"]


def form_values(config, max_workers):
    """Turn a saved config back into the values the form shows."""
    return {
        "url": config.get("url", ""),
        "name": config.get("name", ""),
        "output": config.get("output", "downloads"),
        "download_all": bool(config.get("download_all", True)),
        "episode_list": config.get("episode_list", ""),
        "workers": max(1, min(max_workers, int(config.get("workers", 4)))),
        "retries": max(0, int(config.get("retries", 3))),
        "delay": max(0, int(config.get("delay", 0))),
    }


def read_queue(queue_file, legacy_queue_file):
    """Load saved queue entries, falling back to the legacy location."""
    load_path = queue_file if os.path.exists(queue_file) else legacy_queue_file
    try:
        with open(load_path, "r", encoding="utf-8") as queue_handle:
            saved = json.load(queue_handle)
    except FileNotFoundError:
        return []
    except (OSError, ValueError, TypeError) as e:
        logger.warning("Failed to load drama queue: %s", e)
        return []
    if not isinstance(saved, list):
        logger.warning("Ignoring drama queue file that is not a list: %s", load_path)
        return []
    return [config for config in saved if isinstance(config, dict) and config.get("url")]


def write_queue(queue_file, drama_queue):
    """Save the queue as JSON. Raises OSError when the file can't be written."""
    os.makedirs(os.path.dirname(queue_file), exist_ok=True)
    with open(queue_file, "w", encoding="utf-8") as queue_handle:
        json.dump(drama_queue, queue_handle, indent=2)


def drama_location(config):
    """Return the folder-safe drama name and the folder its episodes go in."""
    url = config["url"]
    raw_name = config.get("name") or re.sub(r"[^0-9a-zA-Z]+", "_", url.rstrip("/").split("/")[-1])
    drama_name = sanitize_path_component(raw_name, fallback="download").replace(" ", "_")
    return drama_name, os.path.join(config.get("output") or "downloads", drama_name)


def _numbered_episode_urls(url, numbers):
    return [(number, f"{url.rstrip('/')}-episode-{number}/") for number in numbers]


def plan_episodes(config, find_links, ask_total, control=None):
    """Work out which (number, url) pairs to download.

    Returns None when the job was cancelled (including when the user dismisses
    the total-episodes prompt) and an empty list when nothing matched.
    """
    url = config["url"]
    match = EPISODE_URL_PATTERN.search(url)
    if match:
        return [(int(match.group(1)), url)]

    episodes_found = find_links(url, control=control)
    if control is not None and control.cancelled.is_set():
        return None
    if not episodes_found and config.get("download_all"):
        total = ask_total()
        if not total:
            return None
        episodes_found = _numbered_episode_urls(url, range(1, total + 1))
    elif not episodes_found and config.get("episode_list"):
        episodes_found = _numbered_episode_urls(url, expand_ranges(config["episode_list"]))

    if config.get("download_all"):
        episodes = list(episodes_found)
    else:
        requested = set(expand_ranges(config["episode_list"]))
        episodes = [item for item in episodes_found if item[0] in requested]
    episodes.sort(key=lambda item: item[0])
    return episodes


def describe_outcome(successes=0, failures=0, cancelled=False, error_message=None, drama_dir=None,
                     announce_success=True):
    """Return (status bar text, dialog) for a finished job.

    dialog is None or a (messagebox function name, title, message) tuple.
    """
    if cancelled:
        return "Canceled; completed files kept", None
    if error_message:
        return "Failed", ("showerror", "Download Error", error_message)
    if failures:
        if successes:
            return "Completed with errors", (
                "showwarning",
                "Download Incomplete",
                f"{successes} succeeded and {failures} failed. Files saved in:\n{drama_dir}",
            )
        return "Failed", (
            "showerror",
            "Download Failed",
            f"No episodes downloaded successfully; {failures} failed.",
        )
    if announce_success:
        return "Completed", (
            "showinfo",
            "Done",
            f"✅ Done! {successes} succeeded, {failures} failed. Files saved in:\n{drama_dir}",
        )
    return "Completed", None


def queue_summary(successes, failures):
    return f"{successes} drama(s) completed; {failures} failed."


def episodes_label(config):
    """Short text for which episodes a queued config downloads."""
    if config.get("download_all", True):
        return "All"
    return config.get("episode_list", "") or "-"


def progress_text(done, total, failures=0):
    """Summary line for the activity panel."""
    text = f"{done} of {total} episode{'s' if total != 1 else ''} finished"
    if failures:
        text += f", {failures} failed"
    return text


def safe_int(variable, default):
    """Read an IntVar whose spinbox may hold half-typed text."""
    try:
        return int(variable.get())
    except (tk.TclError, ValueError, TypeError):
        return default


def shortcut_modifier(windowing_system):
    """Return (Tk modifier, label) for menu shortcuts on this platform."""
    if windowing_system == "aqua":
        return "Command", "Cmd"
    return "Control", "Ctrl"


def is_digits_or_empty(text):
    """Spinbox validator: allow only whole numbers while typing."""
    return text == "" or text.isdigit()


def open_folder(path):
    """Open ``path`` in the system file manager. Returns False when it can't."""
    if not path or not os.path.isdir(path):
        return False
    return bool(webbrowser.open(Path(path).resolve().as_uri()))


def shortcuts_text(label):
    return "\n".join(
        [
            f"{label}+Enter\tDownload now",
            f"{label}+Shift+Enter\tAdd to queue",
            f"{label}+L\tGo to the URL field",
            f"{label}+O\tChoose the save folder",
            "Esc\tCancel the running download",
            "Delete\tRemove selected queue items",
            "Alt+Up / Alt+Down\tMove a queue item",
            "Enter / double-click\tLoad a queue item into the form",
            "F1\tShow this list",
        ]
    )


QUEUE_STATUS_TAGS = {
    "Pending": "",
    "Waiting": "muted",
    "Downloading": "accent",
    "Done": "success",
    "Partly done": "warning",
    "Canceled": "warning",
    "Failed": "error",
    "Invalid": "error",
}


def _load_logo(root, max_edge):
    """Return the app icon scaled to at most ``max_edge`` pixels, or None."""
    try:
        icon_path = resources.files("src").joinpath("assets/icon.png")
        source = tk.PhotoImage(master=root, file=str(icon_path))
    except (AttributeError, FileNotFoundError, tk.TclError) as e:
        logger.warning("Failed to load logo image: %s", e)
        return None, None
    largest_edge = max(source.width(), source.height())
    factor = max(1, (largest_edge + max_edge - 1) // max_edge)
    return source, source.subsample(factor, factor)


def build_app(root, settings_path=None):
    """Build the NovaStream window inside ``root`` and return its parts.

    The returned namespace exposes the form variables, widgets and actions so
    tests (and other front ends) can drive the GUI without clicking.
    """
    max_workers = max_worker_count()
    settings_path = settings_path or _settings_file_path()
    settings = load_settings(settings_path, max_workers)

    root.title("NovaStream")

    theme_state = {"mode": settings["theme"], "appearance": "light", "palette": PALETTES["light"]}
    theme_state["appearance"], theme_state["palette"] = apply_theme(root, settings["theme"])

    icon_source, logo = _load_logo(root, 40)
    if icon_source is not None:
        root.iconphoto(True, icon_source)
    else:
        logger.warning("Failed to set window icon: no icon image")

    modifier, modifier_label = shortcut_modifier(root.tk.call("tk", "windowingsystem"))

    # ----- Variables -------------------------------------------------------
    url_var = tk.StringVar(master=root)
    name_var = tk.StringVar(master=root)
    output_var = tk.StringVar(master=root, value=settings["output"])
    all_var = tk.BooleanVar(master=root, value=True)
    episodes_var = tk.StringVar(master=root)
    workers_var = tk.IntVar(master=root, value=settings["workers"])
    retries_var = tk.IntVar(master=root, value=settings["retries"])
    schedule_var = tk.IntVar(master=root, value=0)
    theme_var = tk.StringVar(master=root, value=settings["theme"])
    status_var = tk.StringVar(master=root, value="Ready")

    # ----- Menus -----------------------------------------------------------
    menubar = tk.Menu(root)
    file_menu = tk.Menu(menubar, tearoff=False)
    view_menu = tk.Menu(menubar, tearoff=False)
    help_menu = tk.Menu(menubar, tearoff=False)
    menubar.add_cascade(label="File", menu=file_menu, underline=0)
    menubar.add_cascade(label="View", menu=view_menu, underline=0)
    menubar.add_cascade(label="Help", menu=help_menu, underline=0)
    root.config(menu=menubar)

    # ----- Layout ----------------------------------------------------------
    root.grid_columnconfigure(0, weight=1)
    root.grid_rowconfigure(1, weight=0)
    root.grid_rowconfigure(2, weight=1)

    header = ttk.Frame(root, padding=(20, 16, 20, 4))
    header.grid(row=0, column=0, sticky="EW")
    header.columnconfigure(1, weight=1)
    if logo is not None:
        logo_label = ttk.Label(header, image=logo)
        logo_label.grid(row=0, column=0, rowspan=2, padx=(0, 12))
        header.logo_source = icon_source
        header.image = logo
    title_label = ttk.Label(header, text="NovaStream", style="Title.TLabel")
    title_label.grid(row=0, column=1, sticky="W")
    ttk.Label(
        header, text="Download HLS series episodes to your computer", style="Subtitle.TLabel"
    ).grid(row=1, column=1, sticky="W")

    body = ttk.Frame(root, padding=(20, 8, 20, 8))
    body.grid(row=1, column=0, sticky="NSEW")
    body.columnconfigure(0, weight=3, uniform="body")
    body.columnconfigure(1, weight=2, uniform="body")
    body.rowconfigure(0, weight=1)

    # ----- New download form ----------------------------------------------
    form = ttk.Frame(body, style="Card.TFrame", padding=16)
    form.grid(row=0, column=0, sticky="NSEW", padx=(0, 8))
    form.columnconfigure(0, weight=1)
    ttk.Label(form, text="New download", style="Section.TLabel").grid(row=0, column=0, sticky="W")

    ttk.Label(form, text="Series or episode URL").grid(row=1, column=0, sticky="W", pady=(12, 2))
    url_entry = ttk.Entry(form, textvariable=url_var)
    url_entry.grid(row=2, column=0, sticky="EW")
    url_error = ttk.Label(form, text="", style="Error.TLabel")
    url_error.grid(row=3, column=0, sticky="W")

    ttk.Label(form, text="Name (optional)").grid(row=4, column=0, sticky="W", pady=(6, 2))
    name_entry = ttk.Entry(form, textvariable=name_var)
    name_entry.grid(row=5, column=0, sticky="EW")
    ttk.Label(form, text="Used for the folder and file names.", style="Hint.TLabel").grid(
        row=6, column=0, sticky="W"
    )

    ttk.Label(form, text="Save to").grid(row=7, column=0, sticky="W", pady=(6, 2))
    output_row = ttk.Frame(form)
    output_row.grid(row=8, column=0, sticky="EW")
    output_row.columnconfigure(0, weight=1)
    output_entry = ttk.Entry(output_row, textvariable=output_var)
    output_entry.grid(row=0, column=0, sticky="EW")

    def browse_output(_event=None):
        selected = filedialog.askdirectory(
            parent=root, initialdir=output_var.get() or None, title="Choose where to save episodes"
        )
        if selected:
            output_var.set(selected)
        return "break"

    browse_btn = ttk.Button(output_row, text="Browse…", command=browse_output)
    browse_btn.grid(row=0, column=1, padx=(8, 0))

    ttk.Label(form, text="Episodes").grid(row=9, column=0, sticky="W", pady=(10, 2))
    episodes_row = ttk.Frame(form)
    episodes_row.grid(row=10, column=0, sticky="EW")
    episodes_row.columnconfigure(2, weight=1)
    all_radio = ttk.Radiobutton(episodes_row, text="All episodes", variable=all_var, value=True)
    all_radio.grid(row=0, column=0, sticky="W")
    some_radio = ttk.Radiobutton(episodes_row, text="Only:", variable=all_var, value=False)
    some_radio.grid(row=0, column=1, sticky="W", padx=(16, 6))
    episodes_entry = ttk.Entry(episodes_row, textvariable=episodes_var, width=16)
    episodes_entry.grid(row=0, column=2, sticky="EW")
    episodes_hint = ttk.Label(form, text="For example 1, 3-5, 8", style="Hint.TLabel")
    episodes_hint.grid(row=11, column=0, sticky="E")
    episodes_error = ttk.Label(form, text="", style="Error.TLabel")
    episodes_error.grid(row=11, column=0, sticky="W")

    options = ttk.Frame(form)
    options.grid(row=12, column=0, sticky="EW", pady=(10, 0))
    for column in range(3):
        options.columnconfigure(column, weight=1, uniform="options")
    digits_only = (root.register(is_digits_or_empty), "%P")

    def number_field(column, label, variable, low, high, hint):
        ttk.Label(options, text=label).grid(row=0, column=column, sticky="W", padx=(0, 8))
        spin = ttk.Spinbox(
            options,
            from_=low,
            to=high,
            textvariable=variable,
            width=6,
            validate="key",
            validatecommand=digits_only,
        )
        spin.grid(row=1, column=column, sticky="EW", padx=(0, 8), pady=(2, 0))
        ttk.Label(options, text=hint, style="Hint.TLabel").grid(row=2, column=column, sticky="W")
        return spin

    workers_spin = number_field(0, "Parallel downloads", workers_var, 1, max_workers, f"1 to {max_workers}")
    retries_spin = number_field(1, "Retries", retries_var, 0, 10, "Per episode")
    schedule_spin = number_field(2, "Start delay (min)", schedule_var, 0, 1440, "0 starts now")

    actions = ttk.Frame(form)
    actions.grid(row=13, column=0, sticky="E", pady=(16, 0))
    add_btn = ttk.Button(actions, text="Add to queue")
    add_btn.grid(row=0, column=0, padx=(0, 8))
    start_btn = ttk.Button(actions, text="Download now", style="Accent.TButton")
    start_btn.grid(row=0, column=1)

    # ----- Queue -----------------------------------------------------------
    queue_card = ttk.Frame(body, style="Card.TFrame", padding=16)
    queue_card.grid(row=0, column=1, sticky="NSEW", padx=(8, 0))
    queue_card.columnconfigure(0, weight=1)
    queue_card.rowconfigure(1, weight=1)
    queue_title = ttk.Frame(queue_card)
    queue_title.grid(row=0, column=0, columnspan=2, sticky="EW", pady=(0, 8))
    queue_title.columnconfigure(0, weight=1)
    ttk.Label(queue_title, text="Queue", style="Section.TLabel").grid(row=0, column=0, sticky="W")
    queue_count = ttk.Label(queue_title, text="Empty", style="Hint.TLabel")
    queue_count.grid(row=0, column=1, sticky="E")

    queue_tree = ttk.Treeview(
        queue_card, columns=("name", "episodes", "status"), show="headings", selectmode="extended", height=8
    )
    queue_tree.heading("name", text="Name", anchor="w")
    queue_tree.heading("episodes", text="Episodes", anchor="w")
    queue_tree.heading("status", text="Status", anchor="w")
    queue_tree.column("name", width=180, stretch=True)
    queue_tree.column("episodes", width=80, stretch=False)
    queue_tree.column("status", width=100, stretch=False)
    queue_tree.grid(row=1, column=0, sticky="NSEW")
    queue_scroll = ttk.Scrollbar(queue_card, orient="vertical", command=queue_tree.yview)
    queue_scroll.grid(row=1, column=1, sticky="NS")
    queue_tree.configure(yscrollcommand=queue_scroll.set)

    queue_edit = ttk.Frame(queue_card)
    queue_edit.grid(row=2, column=0, columnspan=2, sticky="W", pady=(10, 0))
    up_btn = ttk.Button(queue_edit, text="Move up")
    up_btn.grid(row=0, column=0, padx=(0, 6))
    down_btn = ttk.Button(queue_edit, text="Move down")
    down_btn.grid(row=0, column=1, padx=(0, 6))
    remove_btn = ttk.Button(queue_edit, text="Remove")
    remove_btn.grid(row=0, column=2)
    queue_run = ttk.Frame(queue_card)
    queue_run.grid(row=3, column=0, columnspan=2, sticky="E", pady=(10, 0))
    start_selected_btn = ttk.Button(queue_run, text="Start selected")
    start_selected_btn.grid(row=0, column=0, padx=(0, 8))
    start_all_btn = ttk.Button(queue_run, text="Start all", style="Accent.TButton")
    start_all_btn.grid(row=0, column=1)

    # ----- Activity --------------------------------------------------------
    activity = ttk.Frame(root, padding=(20, 0, 20, 8))
    activity.grid(row=2, column=0, sticky="NSEW")
    activity.columnconfigure(0, weight=1)
    activity.rowconfigure(0, weight=1)
    activity_card = ttk.Frame(activity, style="Card.TFrame", padding=16)
    activity_card.grid(row=0, column=0, sticky="NSEW")
    activity_card.columnconfigure(0, weight=1)
    activity_card.rowconfigure(3, weight=1)

    activity_head = ttk.Frame(activity_card)
    activity_head.grid(row=0, column=0, columnspan=2, sticky="EW")
    activity_head.columnconfigure(1, weight=1)
    ttk.Label(activity_head, text="Activity", style="Section.TLabel").grid(row=0, column=0, sticky="W")
    job_label = ttk.Label(activity_head, text="Nothing running", style="Hint.TLabel")
    job_label.grid(row=0, column=1, sticky="W", padx=(12, 0))
    pause_btn = ttk.Button(activity_head, text="Pause")
    pause_btn.grid(row=0, column=2, padx=(0, 6))
    cancel_btn = ttk.Button(activity_head, text="Cancel")
    cancel_btn.grid(row=0, column=3, padx=(0, 6))
    open_btn = ttk.Button(activity_head, text="Open folder")
    open_btn.grid(row=0, column=4)

    progress = ttk.Progressbar(activity_card, orient="horizontal", mode="determinate", maximum=1, value=0)
    progress.grid(row=1, column=0, columnspan=2, sticky="EW", pady=(12, 4))
    summary_label = ttk.Label(activity_card, text="Downloads you start show up here.", style="Hint.TLabel")
    summary_label.grid(row=2, column=0, columnspan=2, sticky="W")

    episode_tree = ttk.Treeview(
        activity_card, columns=("episode", "status"), show="headings", selectmode="none", height=4
    )
    episode_tree.heading("episode", text="Episode", anchor="w")
    episode_tree.heading("status", text="Status", anchor="w")
    episode_tree.column("episode", width=200, stretch=True)
    episode_tree.column("status", width=160, stretch=False)
    episode_tree.grid(row=3, column=0, sticky="NSEW", pady=(8, 0))
    episode_scroll = ttk.Scrollbar(activity_card, orient="vertical", command=episode_tree.yview)
    episode_scroll.grid(row=3, column=1, sticky="NS", pady=(8, 0))
    episode_tree.configure(yscrollcommand=episode_scroll.set)

    ttk.Separator(root, orient="horizontal").grid(row=3, column=0, sticky="EW")
    status_bar = ttk.Label(root, textvariable=status_var, style="Status.TLabel", anchor="w")
    status_bar.grid(row=4, column=0, sticky="EW")

    # Tab order follows reading order: form, then queue, then activity.
    for widget in (title_label,):
        widget.configure(takefocus=False)

    # ----- Theme -----------------------------------------------------------
    def color_tags():
        palette = theme_state["palette"]
        for tree in (queue_tree, episode_tree):
            for tag in ("success", "warning", "error", "muted", "accent"):
                tree.tag_configure(tag, foreground=palette[tag])

    def set_theme(mode=None):
        mode = mode or theme_var.get()
        theme_state["mode"] = mode
        theme_state["appearance"], theme_state["palette"] = apply_theme(root, mode)
        color_tags()
        save_current_settings()

    def follow_system_theme():
        if theme_state["mode"] == "system" and system_appearance() != theme_state["appearance"]:
            set_theme("system")
        root.after(5000, follow_system_theme)

    color_tags()
    root.after(5000, follow_system_theme)

    # ----- UI event pump (worker threads -> Tk thread) ---------------------
    ui_events = queue.Queue()

    def post_ui(callback):
        ui_events.put(callback)

    def process_ui_events():
        while True:
            try:
                callback = ui_events.get_nowait()
            except queue.Empty:
                break
            try:
                callback()
            except Exception:
                logger.exception("GUI update failed")
        root.after(50, process_ui_events)

    root.after(50, process_ui_events)

    # ----- State -----------------------------------------------------------
    drama_queue = []
    queue_file = _queue_file_path()
    legacy_queue_file = os.path.join("data", "drama_queue.json")
    job_state = {"running": False, "queue_active": False, "control": None, "drama_dir": None}
    validation = {"active": False}
    resume_gate = Event()
    resume_gate.set()

    def save_current_settings():
        save_settings(
            settings_path,
            {
                "theme": theme_state["mode"],
                "output": output_var.get().strip() or "downloads",
                "workers": max(1, min(max_workers, safe_int(workers_var, 4))),
                "retries": max(0, min(10, safe_int(retries_var, 3))),
                "geometry": root.winfo_geometry() if root.winfo_ismapped() else settings["geometry"],
            },
        )

    def config_from_form():
        return build_config(
            url_var.get(),
            name_var.get(),
            output_var.get(),
            all_var.get(),
            episodes_var.get(),
            safe_int(workers_var, min(4, max_workers)),
            safe_int(retries_var, 3),
            safe_int(schedule_var, 0),
            max_workers,
        )

    # ----- Validation ------------------------------------------------------
    error_fields = {"url": (url_entry, url_error), "episodes": (episodes_entry, episodes_error)}

    def show_field_errors(errors):
        for field, (entry, label) in error_fields.items():
            message = errors.get(field, "")
            label.config(text=message)
            entry.state(["invalid"] if message else ["!invalid"])
        episodes_hint.grid_remove() if errors.get("episodes") else episodes_hint.grid()

    def check_form():
        """Validate the form, show inline errors and focus the first bad field."""
        validation["active"] = True
        config = config_from_form()
        errors = field_errors(config)
        show_field_errors(errors)
        if errors:
            first = next(iter(errors))
            error_fields[first][0].focus_set()
            status_var.set("Fix the highlighted fields to continue.")
            return None
        validation["active"] = False
        return config

    def revalidate(*_args):
        if validation["active"]:
            show_field_errors(field_errors(config_from_form()))

    # ----- Queue -----------------------------------------------------------
    def queue_ids():
        return list(queue_tree.get_children())

    def set_queue_status(index, status):
        ids = queue_ids()
        if 0 <= index < len(ids):
            tag = QUEUE_STATUS_TAGS.get(status, "")
            queue_tree.set(ids[index], "status", status)
            queue_tree.item(ids[index], tags=(tag,) if tag else ())

    def queue_status(index):
        return queue_tree.set(queue_ids()[index], "status")

    def insert_queue_row(config, index="end"):
        return queue_tree.insert(
            "", index, values=(queue_label(config), episodes_label(config), "Pending"), tags=()
        )

    def refresh_queue_count():
        count = len(drama_queue)
        queue_count.config(text=f"{count} item{'s' if count != 1 else ''}" if count else "Empty")

    def save_queue():
        try:
            write_queue(queue_file, drama_queue)
        except OSError as e:
            logger.error("Failed to save drama queue: %s", e)
            messagebox.showerror("Queue Error", f"Could not save the queue:\n{e}", parent=root)

    def load_queue():
        for config in read_queue(queue_file, legacy_queue_file):
            drama_queue.append(config)
            insert_queue_row(config)
        refresh_queue_count()

    def add_to_queue(_event=None):
        config = check_form()
        if config is None:
            return "break"
        drama_queue.append(config)
        row = insert_queue_row(config)
        queue_tree.see(row)
        save_queue()
        refresh_queue_count()
        status_var.set(f"Added {queue_label(config)} to the queue.")
        update_controls()
        return "break"

    def selected_indices():
        ids = queue_ids()
        return sorted(ids.index(item) for item in queue_tree.selection())

    def remove_from_queue(_event=None):
        if job_state["queue_active"]:
            return "break"
        indices = selected_indices()
        ids = queue_ids()
        for index in reversed(indices):
            del drama_queue[index]
            queue_tree.delete(ids[index])
        if indices:
            save_queue()
            refresh_queue_count()
            update_controls()
        return "break"

    def move_queue(offset):
        if job_state["queue_active"]:
            return "break"
        selection = selected_indices()
        if len(selection) != 1:
            return "break"
        index = selection[0]
        destination = index + offset
        if not 0 <= destination < len(drama_queue):
            return "break"
        drama_queue.insert(destination, drama_queue.pop(index))
        item = queue_ids()[index]
        queue_tree.move(item, "", destination)
        queue_tree.selection_set(item)
        queue_tree.focus(item)
        queue_tree.see(item)
        save_queue()
        return "break"

    def clear_selection():
        queue_tree.selection_remove(queue_tree.selection())

    def load_selected_config(_event=None):
        selection = selected_indices()
        if not selection:
            return None
        values = form_values(drama_queue[selection[0]], max_workers)
        url_var.set(values["url"])
        name_var.set(values["name"])
        output_var.set(values["output"])
        all_var.set(values["download_all"])
        episodes_var.set(values["episode_list"])
        workers_var.set(values["workers"])
        retries_var.set(values["retries"])
        schedule_var.set(values["delay"])
        status_var.set(f"Loaded {queue_label(drama_queue[selection[0]])} into the form.")
        return "break"

    form_widgets = [
        url_entry,
        name_entry,
        output_entry,
        browse_btn,
        all_radio,
        some_radio,
        episodes_entry,
        workers_spin,
        retries_spin,
        schedule_spin,
        add_btn,
        start_btn,
    ]
    queue_buttons = [up_btn, down_btn, remove_btn, start_selected_btn, start_all_btn]
    controls = {"enabled": True}

    def set_controls_enabled(enabled):
        """Lock (False) or unlock (True) everything that starts or edits a job."""
        controls["enabled"] = enabled
        for widget in form_widgets + queue_buttons:
            try:
                widget.state(["!disabled"] if enabled else ["disabled"])
            except (tk.TclError, AttributeError):
                try:
                    widget.config(state="normal" if enabled else "disabled")
                except tk.TclError:
                    pass
        update_controls()

    def update_controls(*_args):
        idle = not job_state["running"] and not job_state["queue_active"]
        unlocked = controls["enabled"]
        if unlocked:
            episodes_entry.state(["disabled"] if all_var.get() else ["!disabled"])
            start_btn.state(["!disabled"] if idle else ["disabled"])
            has_queue = bool(drama_queue)
            for button in (start_all_btn,):
                button.state(["!disabled"] if has_queue and idle else ["disabled"])
            has_selection = bool(queue_tree.selection())
            start_selected_btn.state(["!disabled"] if has_selection and idle else ["disabled"])
            for button in (remove_btn, up_btn, down_btn):
                button.state(["!disabled"] if has_selection and not job_state["queue_active"] else ["disabled"])
        running = job_state["running"]
        cancel_btn.state(["!disabled"] if running else ["disabled"])
        pause_btn.state(["!disabled"] if running else ["disabled"])
        has_dir = bool(job_state["drama_dir"]) and os.path.isdir(job_state["drama_dir"])
        open_btn.state(["!disabled"] if has_dir else ["disabled"])

    # ----- Activity panel helpers -----------------------------------------
    episode_rows = {}

    def reset_activity(title):
        episode_tree.delete(*episode_tree.get_children())
        episode_rows.clear()
        job_label.config(text=title)
        progress.stop()
        progress.config(mode="indeterminate", value=0)
        progress.start(12)
        summary_label.config(text="Looking for episodes…")

    def show_episodes(episodes):
        progress.stop()
        progress.config(mode="determinate", maximum=max(1, len(episodes)), value=0)
        for position, (number, _url) in enumerate(episodes):
            episode_rows[position] = episode_tree.insert(
                "", "end", values=(f"Episode {number:02d}", "Waiting"), tags=("muted",)
            )
        summary_label.config(text=progress_text(0, len(episodes)))

    def set_episode_status(position, status, tag):
        row = episode_rows.get(position)
        if row is not None and episode_tree.exists(row):
            episode_tree.set(row, "status", status)
            episode_tree.item(row, tags=(tag,))
            if tag == "accent":
                episode_tree.see(row)

    def set_paused(paused):
        if paused:
            resume_gate.clear()
            pause_btn.config(text="Resume")
            status_var.set("Paused. Episodes already downloading will finish; new ones wait.")
        else:
            resume_gate.set()
            pause_btn.config(text="Pause")
            if job_state["running"]:
                status_var.set("Resumed.")

    def toggle_pause():
        set_paused(resume_gate.is_set())

    def open_output_folder():
        if not open_folder(job_state["drama_dir"]):
            status_var.set("Couldn't open the folder.")

    # ----- Jobs ------------------------------------------------------------
    def ask_total_episodes():
        answer = {"value": None}
        answered = Event()

        def prompt():
            answer["value"] = simpledialog.askinteger(
                "Total Episodes",
                "Could not auto-detect episodes. Enter total count:",
                initialvalue=1,
                minvalue=1,
                parent=root,
            )
            answered.set()

        post_ui(prompt)
        answered.wait()
        return answer["value"]

    def request_cancel(_event=None):
        control = job_state["control"]
        if not job_state["running"] or control is None or control.cancelled.is_set():
            return "break"
        control.cancelled.set()
        resume_gate.set()
        cancel_btn.state(["disabled"])
        status_var.set("Cancelling; completed files will be kept…")
        Thread(target=control.cancel, daemon=True).start()
        job_state["finish"](cancelled=True)
        return "break"

    def download_series(config, target_index=None, on_complete=None):
        config = dict(config)
        error = validate_config(config)
        if error:
            if target_index is not None:
                set_queue_status(target_index, "Invalid")
            else:
                messagebox.showerror("Invalid Download", error, parent=root)
            if on_complete:
                on_complete(False, False)
            return
        if job_state["running"]:
            messagebox.showinfo("Download Running", "Wait for the current download to finish first.", parent=root)
            return

        control = DownloadControl()
        finished = {"value": False}
        drama_name, drama_dir = drama_location(config)
        job_state.update(running=True, control=control, drama_dir=None)
        reset_activity(queue_label(config))
        status_var.set(f"Downloading {queue_label(config)}…")
        if target_index is not None:
            set_queue_status(target_index, "Downloading")
        update_controls()

        def finish(successes=0, failures=0, cancelled=False, error_message=None, drama_dir=None):
            if finished["value"]:
                return
            finished["value"] = True
            job_state.update(running=False, control=None)
            if drama_dir:
                job_state["drama_dir"] = drama_dir
            if str(progress.cget("mode")) == "indeterminate":
                # stop() also resets the value, so only use it on the busy bar.
                progress.stop()
                progress.config(mode="determinate", value=0)
            for position, row in episode_rows.items():
                if episode_tree.set(row, "status") in ("Waiting", "Downloading"):
                    set_episode_status(position, "Canceled" if cancelled else "Not started", "warning")

            successful = not cancelled and not error_message and failures == 0
            if target_index is not None:
                if successful:
                    set_queue_status(target_index, "Done")
                elif cancelled:
                    set_queue_status(target_index, "Canceled")
                elif successes:
                    set_queue_status(target_index, "Partly done")
                else:
                    set_queue_status(target_index, "Failed")

            status_text, dialog = describe_outcome(
                successes, failures, cancelled, error_message, drama_dir, announce_success=False
            )
            total = successes + failures
            if error_message:
                summary_label.config(text=error_message)
            elif total:
                summary_label.config(text=progress_text(total, total, failures))
            job_label.config(text=f"{queue_label(config)}: {status_text.lower()}")
            status_var.set(status_text if not successful else f"Completed: {successes} episode(s) saved.")
            if successful:
                root.bell()
            if dialog and target_index is None:
                kind, title, message = dialog
                getattr(messagebox, kind)(title, message, parent=root)

            if cancelled:
                set_paused(False)
            if on_complete:
                on_complete(successful, cancelled)
            update_controls()

        job_state["finish"] = finish

        def post_progress(callback):
            def guarded_update():
                if not finished["value"]:
                    callback()

            post_ui(guarded_update)

        def run_episode(item):
            position, arguments = item
            while not resume_gate.wait(0.1):
                if control.cancelled.is_set():
                    return position, False
            if control.cancelled.is_set():
                return position, False
            post_progress(lambda: set_episode_status(position, "Downloading", "accent"))
            try:
                return position, bool(download_episode(arguments))
            except Exception:
                logger.exception("Episode %s failed", arguments[1])
                return position, False

        def worker():
            pool = None
            try:
                os.makedirs(drama_dir, exist_ok=True)

                delay_seconds = max(0, int(config.get("delay", 0))) * 60
                if delay_seconds:
                    start_at = time.strftime("%H:%M", time.localtime(time.time() + delay_seconds))
                    post_progress(
                        lambda: summary_label.config(
                            text=f"Scheduled to start in {delay_seconds // 60} minute(s), at {start_at}"
                        )
                    )
                    if control.cancelled.wait(delay_seconds):
                        post_ui(lambda: finish(cancelled=True, drama_dir=drama_dir))
                        return
                    post_progress(lambda: summary_label.config(text="Looking for episodes…"))

                episodes = plan_episodes(config, find_episode_links, ask_total_episodes, control)
                if episodes is None:
                    post_ui(lambda: finish(cancelled=True, drama_dir=drama_dir))
                    return
                if not episodes:
                    post_ui(lambda: finish(error_message="No matching episodes were found.", drama_dir=drama_dir))
                    return

                total = len(episodes)
                post_progress(lambda: show_episodes(episodes))

                workers = max(1, min(max_workers, int(config.get("workers", 4))))
                retries = max(0, int(config.get("retries", 3)))
                pool = ThreadPool(workers)
                successes = failures = 0
                items = [
                    (position, (drama_name, number, episode_url, drama_dir, 0, retries, control))
                    for position, (number, episode_url) in enumerate(episodes)
                ]
                for completed, (position, result) in enumerate(pool.imap_unordered(run_episode, items), start=1):
                    if control.cancelled.is_set():
                        break
                    successes += int(result)
                    failures += int(not result)
                    post_progress(
                        lambda done=completed, ok=result, where=position, failed=failures: (
                            set_episode_status(where, "Done" if ok else "Failed", "success" if ok else "error"),
                            progress.config(value=done),
                            summary_label.config(text=progress_text(done, total, failed)),
                        )
                    )

                if control.cancelled.is_set():
                    post_ui(lambda: finish(successes, failures, True, drama_dir=drama_dir))
                else:
                    logger.info("Session complete: %s succeeded, %s failed", successes, failures)
                    post_ui(lambda: finish(successes, failures, drama_dir=drama_dir))
            except Exception as e:
                if control.cancelled.is_set():
                    post_ui(lambda: finish(cancelled=True))
                else:
                    logger.exception("Download job failed")
                    post_ui(lambda message=str(e): finish(error_message=message))
            finally:
                if pool:
                    if control.cancelled.is_set():
                        pool.terminate()
                    else:
                        pool.close()
                        pool.join()

        Thread(target=worker, daemon=True).start()

    def run_queue(indices):
        if job_state["running"] or job_state["queue_active"]:
            messagebox.showinfo("Download Running", "Wait for the current download to finish first.", parent=root)
            return
        jobs = [(index, dict(drama_queue[index])) for index in indices if 0 <= index < len(drama_queue)]
        if not jobs:
            return

        job_state["queue_active"] = True
        results = {"successes": 0, "failures": 0}
        for index, _config in jobs:
            set_queue_status(index, "Waiting")
        update_controls()

        def end_queue(cancelled):
            job_state["queue_active"] = False
            for index, _config in jobs:
                if queue_status(index) == "Waiting":
                    set_queue_status(index, "Pending")
            update_controls()
            if cancelled:
                return
            summary = queue_summary(results["successes"], results["failures"])
            status_var.set(f"Queue finished. {summary}")
            if results["failures"]:
                messagebox.showwarning("Queue Complete", summary, parent=root)

        def start_next(position):
            if position >= len(jobs):
                end_queue(False)
                return
            index, config = jobs[position]

            def completed(successful, cancelled):
                if cancelled:
                    end_queue(True)
                    return
                results["successes" if successful else "failures"] += 1
                start_next(position + 1)

            download_series(config, target_index=index, on_complete=completed)

        start_next(0)

    def start_current(_event=None):
        config = check_form()
        if config is None:
            return "break"
        save_current_settings()
        download_series(config)
        return "break"

    def start_selected():
        selection = selected_indices()
        if not selection:
            messagebox.showinfo("Drama Queue", "Select at least one drama to start.", parent=root)
            return
        run_queue(selection)

    def start_all():
        run_queue(list(range(len(drama_queue))))

    # ----- Wiring ----------------------------------------------------------
    add_btn.config(command=add_to_queue)
    start_btn.config(command=start_current)
    start_selected_btn.config(command=start_selected)
    start_all_btn.config(command=start_all)
    remove_btn.config(command=remove_from_queue)
    up_btn.config(command=lambda: move_queue(-1))
    down_btn.config(command=lambda: move_queue(1))
    pause_btn.config(command=toggle_pause)
    cancel_btn.config(command=request_cancel)
    open_btn.config(command=open_output_folder)

    def focus_url(_event=None):
        url_entry.focus_set()
        url_entry.select_range(0, "end")
        return "break"

    def show_shortcuts(_event=None):
        messagebox.showinfo("Keyboard Shortcuts", shortcuts_text(modifier_label), parent=root)
        return "break"

    def show_about():
        messagebox.showinfo(
            "About NovaStream",
            f"NovaStream {__version__}\nHLS series downloader.\nMIT License.",
            parent=root,
        )

    def on_close(_event=None):
        if job_state["running"]:
            if not messagebox.askyesno(
                "Quit NovaStream?",
                "A download is running. Stop it and quit? Finished episodes are kept.",
                parent=root,
            ):
                return "break"
            request_cancel()
        save_current_settings()
        root.destroy()
        return "break"

    file_menu.add_command(label="Download now", accelerator=f"{modifier_label}+Enter", command=start_current)
    file_menu.add_command(
        label="Add to queue", accelerator=f"{modifier_label}+Shift+Enter", command=add_to_queue
    )
    file_menu.add_separator()
    file_menu.add_command(
        label="Choose save folder…", accelerator=f"{modifier_label}+O", command=browse_output
    )
    file_menu.add_separator()
    file_menu.add_command(label="Quit", accelerator=f"{modifier_label}+Q", command=on_close)
    for label, mode in (("Match system", "system"), ("Light", "light"), ("Dark", "dark")):
        view_menu.add_radiobutton(label=label, value=mode, variable=theme_var, command=set_theme)
    help_menu.add_command(label="Keyboard shortcuts", accelerator="F1", command=show_shortcuts)
    help_menu.add_command(label="About NovaStream", command=show_about)

    root.bind(f"<{modifier}-Return>", start_current)
    root.bind(f"<{modifier}-Shift-Return>", add_to_queue)
    root.bind(f"<{modifier}-o>", browse_output)
    root.bind(f"<{modifier}-l>", focus_url)
    root.bind(f"<{modifier}-q>", on_close)
    root.bind("<Escape>", request_cancel)
    root.bind("<F1>", show_shortcuts)
    queue_tree.bind("<Delete>", remove_from_queue)
    queue_tree.bind("<BackSpace>", remove_from_queue)
    queue_tree.bind("<Alt-Up>", lambda _event: move_queue(-1))
    queue_tree.bind("<Alt-Down>", lambda _event: move_queue(1))
    queue_tree.bind("<Return>", load_selected_config)
    queue_tree.bind("<Double-Button-1>", load_selected_config)
    queue_tree.bind("<<TreeviewSelect>>", update_controls)
    root.protocol("WM_DELETE_WINDOW", on_close)

    for variable in (url_var, episodes_var, all_var):
        variable.trace_add("write", revalidate)
    all_var.trace_add("write", update_controls)

    load_queue()
    update_controls()
    url_entry.focus_set()

    # Size the window from what its content needs, so nothing is clipped at
    # any DPI, then restore the user's last size and position if it fits.
    root.update_idletasks()
    needed_width, needed_height = root.winfo_reqwidth(), root.winfo_reqheight()
    root.minsize(needed_width, needed_height)
    root.geometry(settings["geometry"] or f"{max(1120, needed_width)}x{max(820, needed_height + 120)}")

    return SimpleNamespace(
        root=root,
        menubar=menubar,
        file_menu=file_menu,
        view_menu=view_menu,
        help_menu=help_menu,
        status_bar=status_bar,
        status_var=status_var,
        max_workers=max_workers,
        settings_path=settings_path,
        theme_state=theme_state,
        theme_var=theme_var,
        url_var=url_var,
        name_var=name_var,
        output_var=output_var,
        all_var=all_var,
        episodes_var=episodes_var,
        workers_var=workers_var,
        retries_var=retries_var,
        schedule_var=schedule_var,
        url_entry=url_entry,
        name_entry=name_entry,
        url_error=url_error,
        episodes_error=episodes_error,
        episodes_hint=episodes_hint,
        episodes_entry=episodes_entry,
        all_radio=all_radio,
        some_radio=some_radio,
        workers_spin=workers_spin,
        start_btn=start_btn,
        start_selected_btn=start_selected_btn,
        start_all_btn=start_all_btn,
        add_btn=add_btn,
        remove_btn=remove_btn,
        up_btn=up_btn,
        down_btn=down_btn,
        pause_btn=pause_btn,
        cancel_btn=cancel_btn,
        open_btn=open_btn,
        progress=progress,
        summary_label=summary_label,
        job_label=job_label,
        episode_tree=episode_tree,
        form_widgets=form_widgets,
        queue_buttons=queue_buttons,
        queue_tree=queue_tree,
        queue_count=queue_count,
        drama_queue=drama_queue,
        queue_file=queue_file,
        job_state=job_state,
        resume_gate=resume_gate,
        config_from_form=config_from_form,
        check_form=check_form,
        browse_output=browse_output,
        add_to_queue=add_to_queue,
        remove_from_queue=remove_from_queue,
        move_queue=move_queue,
        clear_selection=clear_selection,
        selected_indices=selected_indices,
        queue_status=queue_status,
        load_selected_config=load_selected_config,
        set_controls_enabled=set_controls_enabled,
        download_series=download_series,
        run_queue=run_queue,
        start_current=start_current,
        start_selected=start_selected,
        start_all=start_all,
        update_controls=update_controls,
        toggle_pause=toggle_pause,
        request_cancel=request_cancel,
        open_output_folder=open_output_folder,
        set_theme=set_theme,
        follow_system_theme=follow_system_theme,
        focus_url=focus_url,
        show_shortcuts=show_shortcuts,
        show_about=show_about,
        on_close=on_close,
        save_current_settings=save_current_settings,
        post_ui=post_ui,
    )


def main():
    enable_hidpi()
    root = tk.Tk(className="NovaStream")
    build_app(root)
    root.mainloop()


if __name__ == "__main__":  # pragma: no cover
    main()
