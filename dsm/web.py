"""
This is the web app, allowing the user to check the status of the servers and to interact with
them, and the configs.
"""
import base64
import io
import logging
import os
from datetime import datetime
from enum import Enum
from uuid import uuid4
from pathlib import Path

from flask import Flask, render_template, cli, request, send_file
from flask_basicauth import BasicAuth
from PIL import ImageGrab
from werkzeug.utils import secure_filename
import psutil
import waitress

from dsm import config, jobs, dcs, dcs_updater, srs, logs, VERSION


class MessageKind(Enum):
    """
    Kinds of messages to show in the UI.
    """
    INFO = "info"
    WARNING = "warning"
    ERROR = "error"


class Message:
    """
    A message to show in the ui, with style based on the message kind and optional timeout.
    When created, it automatically adds itself to request.messages.
    """
    def __init__(self, text, kind, timeout=None):
        self.id_ = str(uuid4())
        self.text = text
        self.kind = kind
        self.timeout = timeout

        if not hasattr(request, "messages"):
            request.messages = []

        request.messages.append(self)

    def render(self, as_tag="p"):
        """
        Render this message to html.
        """
        return render_template("messages.html", messages=[self], as_tag=as_tag)


# helpers to build messages with very short code:

def error(text, timeout=None):
    """
    Build an error message.
    """
    return Message(text, MessageKind.ERROR, timeout)


def warn(text, timeout=None):
    """
    Build a warning message.
    """
    return Message(text, MessageKind.WARNING, timeout)


def info(text, timeout=None):
    """
    Build an info message.
    """
    return Message(text, MessageKind.INFO, timeout)


def run_in_background(func):
    """
    Run a function in the background using the scheduler.
    """
    jobs.scheduler.add_job(
        func=func,
        trigger="date",  # run once, immediately
        id=f"background_{uuid4()}",
    )


# web app singleton, we won't need more than one
app = Flask(
    "dcs_server_manager",
    template_folder=config.get_data_path() / "templates",
    static_folder=config.get_data_path() / "static",
)
logger = logging.getLogger(__name__)

SERVERS = {"dcs": dcs, "srs": srs}

# configs that are edited in other parts of the UI, not in the generic manager settings forms
CONFIGS_NOT_IN_MANAGER_FORMS = {"DCS_PRETENSE_ENSURE_PERSISTENCE"}


def launch():
    """
    Configure the web app and launch it.
    """
    debug = os.environ.get("DEBUG", False)

    if not debug:
        # disable all kinds of console output that I don't want to show to the user
        app.logger.disabled = True
        logging.getLogger("werkzeug").disabled = True
        logging.getLogger("apscheduler").disabled = True
        logging.getLogger("apscheduler.scheduler").disabled = True
        logging.getLogger("apscheduler.executors.default").disabled = True
        logging.getLogger('waitress').disabled = True
        logging.getLogger('waitress.queue').disabled = True
        cli.show_server_banner = lambda *args: None

    if config.current["DSM_PASSWORD"]:
        app.config["BASIC_AUTH_USERNAME"] = "admin"
        app.config["BASIC_AUTH_PASSWORD"] = config.current["DSM_PASSWORD"]
        app.config["BASIC_AUTH_FORCE"] = True
        BasicAuth(app)

    jobs.launch()

    logger.info("Running DCS Server Manager %s", VERSION)
    logger.info("Web UI: http://localhost:%s", config.current["DSM_PORT"])
    logger.info("If you don't remember the password, you can edit it in the config file")

    host = config.current["DSM_HOST"]
    port = config.current["DSM_PORT"]
    if debug:
        # in debug mode we run the server directly with flask, so we can debug on errors
        app.run(host=host, port=port, debug=True)
    else:
        # in prod we use waitress, and we need many threads to support the UI asking for
        # status while the server is posting updates, etc
        waitress.serve(app, host=host, port=port, threads=10, _quiet=True)


@app.route("/")
def home():
    """
    Home page.
    """
    return render_template("home.html")


GOOD_ICON = "🟢"
WARNING_ICON = "🟡"
BAD_ICON = "🔴"

STATUS_ICONS = {
    dcs.DCSServerStatus.RUNNING: GOOD_ICON,
    dcs.DCSServerStatus.PLAYING: GOOD_ICON,
    dcs.DCSServerStatus.PAUSED: GOOD_ICON,
    dcs.DCSServerStatus.NON_RESPONSIVE: BAD_ICON,
    dcs.DCSServerStatus.NOT_RUNNING: BAD_ICON,
    dcs.DCSServerStatus.PROBABLY_BOOTING: WARNING_ICON,
    dcs.DCSServerStatus.MAINTENANCE: WARNING_ICON,

    srs.SRSServerStatus.RUNNING: GOOD_ICON,
    srs.SRSServerStatus.NOT_RUNNING: BAD_ICON,
}


@app.route("/global_status")
def global_status():
    statuses = {}

    for server_name, module in SERVERS.items():
        try:
            status = module.current_status()
            statuses[server_name] = {
                "status": status,
                "icon": STATUS_ICONS[status],
                "text": status.name.replace("_", " ").lower(),
                "title": "",
                "resources": module.current_resources(),
            }

            if server_name == "dcs":
                statuses[server_name]["mission"] = dcs.current_mission_status()
                try:
                    statuses[server_name]["update_available"] = dcs_updater.update_available()
                except Exception as err:
                    # not important enough to show errors in the global status
                    statuses[server_name]["update_available"] = None
                    logger.debug("Failed to check if a DCS update is available: %s", err)

        except Exception as err:
            statuses[server_name] = {
                "status": "unknown",
                "icon": WARNING_ICON,
                "text": "failed to get status",
                "title": str(err),
            }

    # job statuses are handled in a different way
    if jobs.enabled:
        statuses["jobs"] = {
            "status": "enabled",
            "icon": GOOD_ICON,
            "text": "enabled",
            "title": "",
        }
    else:
        statuses["jobs"] = {
            "status": "disabled",
            "icon": WARNING_ICON,
            "text": "disabled",
            "title": "automations disabled",
        }

    return render_template("global_status.html", statuses=statuses)


@app.route("/<server_name>/start", methods=["POST"])
def server_start(server_name):
    try:
        SERVERS[server_name].start()
        return info("Server started").render("span")
    except Exception as err:
        return error(f"Failed to start server: {err}").render("span")


@app.route("/<server_name>/restart", methods=["POST"])
def server_restart(server_name):
    # dcs.restart() already refuses to restart while in maintenance, but it runs in the background
    # and the user wouldn't see the error. So we check it here too
    if server_name == "dcs" and dcs.in_maintenance():
        return warn("Can't restart the server while it's in maintenance").render("span")

    try:
        run_in_background(SERVERS[server_name].restart)
        return info("Restarting...", 6).render("span")
    except Exception as err:
        return error(f"Failed to initiate restart: {err}").render("span")


@app.route("/<server_name>/stop", methods=["POST"])
@app.route("/<server_name>/kill", methods=["POST"], defaults={"kill": True})
def server_stop(server_name, kill=False):
    try:
        SERVERS[server_name].stop(kill=kill)
        return info("Server stopped").render("span")
    except Exception as err:
        return error(f"Failed to stop server: {err}").render("span")


@app.route("/<server_name>/manager_config_form", methods=["GET", "POST"])
def server_manager_config_form(server_name):
    prefix = f"{server_name.upper()}_"
    relevant_config_names = [
        config_name for config_name in config.current
        if config_name.startswith(prefix) and config_name not in CONFIGS_NOT_IN_MANAGER_FORMS
    ]
    broken_fields = set()

    if request.method == "POST":
        new_configs = {}
        for config_name in relevant_config_names:
            try:
                if config.SPEC[config_name].type is bool:
                    value = config_name in request.form
                else:
                    value = request.form.get(config_name, "").strip()
                    if config.SPEC[config_name].type is int:
                        if value:
                            value = int(value)
                        else:
                            value = None

                new_configs[config_name] = value

                if config.SPEC[config_name].type is Path and value:
                    try:
                        value_path = Path(value).absolute()
                        if not value_path.exists():
                            warn(f"Warning: path {value_path} does not exist")
                    except Exception as err:
                        # not important to show errors in this check to the user
                        logger.debug("Failed to run path check for %s: %s", config_name, err)
            except ValueError:
                broken_fields.add(config_name)

        if broken_fields:
            error("Settings not saved: some fields are not valid")
        else:
            try:
                config.current.update(new_configs)
                config.save(config.current_path)
                # reload jobs if configs have changed
                jobs.schedule_jobs()

                info("Settings saved", 6)
                if server_name == "dsm":
                    info("You need to restart DCS Server Manager for the changes to take effect")
            except Exception as err:
                error(f"Error while applying the settings: {err}")

    relevant_configs = {
        config_name: config.current[config_name]
        for config_name in relevant_config_names
    }

    if server_name == "dsm" and relevant_configs["DSM_PASSWORD"] == "":
        warn("Warning: password is empty, the web UI is not protected! "
             "It's recommended to set a password.")

    return render_template(
        "server_manager_config_form.html",
        server_name=server_name,
        prefix=prefix,
        configs=relevant_configs,
        configs_spec=config.SPEC,
        broken_fields=broken_fields,
    )


@app.route("/<server_name>/config_form", methods=["GET", "POST"])
@app.route("/<server_name>/config_form/restart", methods=["POST"], defaults={"restart": True})
def server_config_form(server_name, restart=False):
    config_path = SERVERS[server_name].get_config_path()
    config_contents = ""

    if server_name == "dcs" and not config_path:
        error("Can't edit config: you must configure the location of the DCS Server "
              "Saved Games folder in order to edit the config file.")
    elif not config_path.exists():
        error(f"No config file found at {config_path}")
    elif request.method == "POST":
        config_contents = request.form.get("config_contents", "").strip()
        try:
            if config_contents:
                config_path.write_text(config_contents)
                info("Config saved", 6)

                if restart:
                    server_restart(server_name)
            else:
                error("Config not saved: empty config contents")
        except Exception as err:
            error(f"Error trying to save the config: {err}")
    else:
        config_contents = config_path.read_text()

    return render_template(
        "server_config_form.html",
        server_name=server_name,
        config_path=config_path,
        config_contents=config_contents,
    )


def get_files_location(roots, params):
    """
    Get the root id, root path and current folder path for a files explorer, from the request
    params. The root must be specified and be one of the specified roots, and the folder path is
    always guaranteed to be inside the root.
    """
    root_id = params.get("root")
    if not root_id:
        raise ValueError("No files root specified")
    if root_id not in roots:
        raise ValueError(f"Unknown files root: {root_id}")

    root_label, get_root_path = roots[root_id]
    root_path = get_root_path().resolve()
    folder_path = (root_path / params.get("path", "")).resolve()

    if not folder_path.is_relative_to(root_path):
        raise ValueError(f"Folder is outside {root_label}")

    return root_id, root_path, folder_path


def get_file_in_folder(folder_path, file_name):
    """
    Get the path of a file directly inside a folder, making sure the name doesn't point anywhere
    else (like "../something").
    """
    file_path = (folder_path / file_name).resolve()
    if file_path.parent != folder_path:
        raise ValueError(f"Invalid file name: {file_name}")
    return file_path


def selected_files(folder_path):
    """
    Get the paths of the files selected with the checkboxes in the files explorer form.
    """
    return [
        get_file_in_folder(folder_path, key.replace("file-", "", 1))
        for key in request.form
        if key.startswith("file-")
    ]


def files_explorer(roots, explorer_id, glob_filter="*", show_folders=True):
    """
    Files explorer view, allowing to navigate the folders inside the specified roots, and some
    basic interactions with the files.
    The roots are a dict of root id -> (label, function returning the root path), and the user
    can't navigate outside of them. The explorer_id is used to build the html element ids, so
    multiple explorers can coexist in the same page.
    The glob_filter limits which files are listed, and show_folders=False lists only the files in
    the root, without allowing to navigate into subfolders.

    If "download_file" is in the request args, it will download that file instead.
    If it's a POST and "upload_file" is in request.files, it will upload the file to the folder.
    If it's a POST and there are "file-..." keys in request.form, it will delete those files.

    For anything except the file download case, the current folder is returned as html at the end.
    """
    root_id, root_path, folder_path = get_files_location(roots, request.values)
    root_label = roots[root_id][0]

    if not show_folders:
        folder_path = root_path

    if not folder_path.is_dir():
        warn(f"Folder {folder_path} does not exist, going back to {root_label}")
        folder_path = root_path

    if request.method == "POST":
        if "upload_file" in request.files:
            # uploading a file case
            file = request.files["upload_file"]
            # If the user does not select a file, the browser submits an empty file without a
            # filename
            if file.filename == "":
                error("No file selected to be uploaded")
            else:
                filename = secure_filename(file.filename)
                file.save(folder_path / filename)
                info(f"{filename} uploaded", 6)
        elif any(key.startswith("file-") for key in request.form):
            # deleting files case
            deleted_count = 0
            for file_path in selected_files(folder_path):
                if file_path.is_file():
                    file_path.unlink()
                    deleted_count += 1
                else:
                    warn(f"Can't delete {file_path.name}, no longer exist")

            if deleted_count:
                info(f"{deleted_count} files deleted", 6)

    if "download_file" in request.args:
        # downloading a file case
        file_path = get_file_in_folder(folder_path, request.args["download_file"])
        if file_path.is_file():
            return send_file(file_path, as_attachment=True)
        else:
            return warn(f"Can't download {file_path.name}, no longer exists").render(), 404

    if folder_path.is_dir():
        folders = sorted(
            (path for path in folder_path.iterdir() if path.is_dir()),
            key=lambda path: path.name.lower(),
        ) if show_folders else []
        files = sorted(
            (path for path in folder_path.glob(glob_filter) if path.is_file()),
            key=lambda path: path.name.lower(),
        )
    else:
        folders = files = []

    # breadcrumbs to navigate back up, from the root to the current folder
    relative_folder = folder_path.relative_to(root_path)
    breadcrumbs = [(root_label, "")]
    for i, part in enumerate(relative_folder.parts):
        breadcrumbs.append((part, Path(*relative_folder.parts[:i + 1]).as_posix()))

    return render_template(
        "files_list.html",
        explorer_id=explorer_id,
        root_id=root_id,
        current_path=breadcrumbs[-1][1],
        breadcrumbs=breadcrumbs,
        folders=folders,
        files=files,
    )


DCS_FILES_ROOTS = {
    "saved_games": ("DCS Saved Games", dcs.get_saved_games_path),
    "tacview": ("Tacview replays", dcs.get_tacviews_path),
    "install": ("DCS install folder", dcs.get_install_path),
}

SRS_FILES_ROOTS = {
    "install": ("SRS install folder", srs.get_install_path),
}


@app.route("/dcs/files", methods=["GET", "POST"])
def dcs_files():
    return files_explorer(DCS_FILES_ROOTS, "dcs-files")


@app.route("/srs/files", methods=["GET", "POST"])
def srs_files():
    return files_explorer(SRS_FILES_ROOTS, "srs-files")


@app.route("/dcs/missions/run", methods=["POST"])
def dcs_missions_run():
    """
    Takes a list of selected missions and resume mode, updates the DCS server config with them,
    and then restarts the server.
    """
    # dcs.restart() already refuses to restart while in maintenance, but it runs in the background
    # and the user wouldn't see the error. So we check it here too
    if dcs.in_maintenance():
        return warn("Can't run missions while the server is in maintenance").render("span")

    try:
        _, _, folder_path = get_files_location(DCS_FILES_ROOTS, request.form)
        missions = [
            file_path
            for file_path in selected_files(folder_path)
            if file_path.suffix.lower() == "." + dcs.MISSION_FILE_EXTENSION
        ]
        if not missions:
            return warn("No mission files (.miz) selected").render("span")

        resume_mode = request.form.get("resume_mode", 0)
        keep_existing_missions = bool(request.form.get("keep_existing_missions", 0))

        dcs.configure_missions_and_mode(missions, resume_mode, keep_existing_missions)
        run_in_background(dcs.restart)

        return (
            info("Restarting with new config...", 6).render("span"),
            200, {'HX-Trigger': 'trigger-refresh-dcs-config'},
        )
    except Exception as err:
        return (
            error(f"Failed to run missions: {err}").render(),
            # in case we did modify the file
            200, {'HX-Trigger': 'trigger-refresh-dcs-config'},
        )


@app.route("/dcs/mission_status", methods=["POST"])
def dcs_mission_status():
    # POSTs to this endpoint are meant to be used by the DCS server hook to update the
    # current mission status, while also consuming the pending actions. So we both update the
    # mission status, and consume+return the pending actions.
    data = request.get_json()
    dcs.set_mission_status(
        mission=data.get("mission", "Unknown"),
        players=data.get("players", []),
        paused=data.get("paused", "Unknown"),
    )

    return {"actions": dcs.consume_pending_actions()}


@app.route("/dcs/pause", methods=["POST"], defaults={"action": "pause"})
@app.route("/dcs/unpause", methods=["POST"], defaults={"action": "unpause"})
def dcs_queue_pending_action(action):
    dcs.add_pending_action(action)
    return info(f"{action.capitalize()} requested").render("span")


@app.route("/dcs/hook/install", methods=["POST"])
def dcs_install_hook():
    try:
        dcs.install_hook()
        return info("Hook installed, restart the DCS Server to apply changes").render()
    except Exception as err:
        return error(f"Failed to install hook: {err}").render()


@app.route("/dcs/hook/uninstall", methods=["POST"])
def dcs_uninstall_hook():
    try:
        dcs.uninstall_hook()
        return info("Hook uninstalled, restart the DCS Server to apply changes").render()
    except Exception as err:
        return error(f"Failed to uninstall hook: {err}").render()


@app.route("/dcs/hook/check")
def dcs_check_hook():
    try:
        installed, up_to_date, version = dcs.hook_check()
        error_checking = None
    except Exception as err:
        installed = None
        up_to_date = None
        version = None
        error_checking = str(err)

    return render_template(
        "hook_check.html",
        installed=installed,
        up_to_date=up_to_date,
        version=version,
        error_checking=error_checking,
    )


@app.route("/dcs/version")
def dcs_version():
    try:
        version = dcs.get_version()
        return version
    except Exception as err:
        return f"error getting DCS version: {err}"


@app.route("/dcs/updater/status")
def dcs_updater_status():
    """
    Status of the updates and modules changes: what is being done, the result of the last one, etc.
    """
    try:
        installed_version = dcs_updater.get_installed_version()
        branch = dcs_updater.get_branch()
        update_available = dcs_updater.update_available()
    except Exception as err:
        installed_version = branch = update_available = None
        error(f"Failed to read the installed DCS version: {err}")

    try:
        free_disk_gb = psutil.disk_usage(str(dcs.get_install_path())).free / (1024 ** 3)
    except Exception as err:
        free_disk_gb = None
        logger.debug("Failed to get the free disk space: %s", err)

    if dcs.current_maintenance:
        elapsed_minutes = int((datetime.now() - dcs.current_maintenance.started_at).total_seconds() / 60)
    else:
        elapsed_minutes = None

    return render_template(
        "dcs_updater_status.html",
        installed_version=installed_version,
        branch=branch,
        latest_version=dcs_updater.known_latest_version,
        update_available=update_available,
        free_disk_gb=free_disk_gb,
        maintenance=dcs.current_maintenance,
        updater_running=dcs.in_maintenance(),
        elapsed_minutes=elapsed_minutes,
        last_result=dcs_updater.last_result,
    )


@app.route("/dcs/update/check")
def dcs_update_check():
    """
    Ask ED's servers for the latest version. The result is remembered, and shown in the updater
    status and the sidebar.
    """
    try:
        latest_version = dcs_updater.check_latest_version()
        return info(f"Checked for updates, latest version: {latest_version.version}", 6).render()
    except Exception as err:
        return error(f"Failed to check for updates: {err}").render()


@app.route("/dcs/update", methods=["POST"])
def dcs_update():
    if dcs.in_maintenance():
        return warn("Can't update, the server is already in maintenance").render()

    run_in_background(dcs_updater.update)
    return info("Update started", 6).render()


@app.route("/dcs/modules", methods=["GET", "POST"])
def dcs_modules():
    """
    List of modules (maps, etc), allowing the user to choose which ones should be installed.
    When POSTed, it installs and uninstalls modules as needed to match the user selection.
    """
    try:
        installed_modules = set(dcs_updater.get_installed_modules())
    except Exception as err:
        return error(f"Failed to read the installed modules: {err}").render()

    if request.method == "POST":
        # the list of installed modules that the user was seeing when they made their selection
        shown_installed_modules = {
            key.replace("installed-", "", 1)
            for key in request.form
            if key.startswith("installed-")
        }
        checked_modules = {
            key.replace("module-", "", 1)
            for key in request.form
            if key.startswith("module-")
        }
        other_module = request.form.get("other_module", "").strip()
        if other_module:
            checked_modules.add(other_module)

        to_install = sorted(checked_modules - installed_modules)
        to_uninstall = sorted(installed_modules - checked_modules - set(dcs_updater.REQUIRED_MODULES))

        if dcs.in_maintenance():
            warn("Can't change modules while the server is in maintenance")
        elif shown_installed_modules != installed_modules:
            # if the installed modules changed since the user loaded the list, their selection
            # could lead to unwanted changes
            warn("The installed modules changed since you loaded the list. "
                 "Check the updated list and try again.")
        elif not to_install and not to_uninstall:
            info("No changes to apply", 6)
        else:
            run_in_background(lambda: dcs_updater.change_modules(to_install, to_uninstall))
            info(f"Changing modules. To install: {', '.join(to_install) or 'none'}. "
                 f"To uninstall: {', '.join(to_uninstall) or 'none'}.", 6)

    other_installed_modules = sorted(
        module for module in installed_modules
        if module not in dcs_updater.KNOWN_MODULES and module not in dcs_updater.REQUIRED_MODULES
    )

    return render_template(
        "dcs_modules.html",
        installed_modules=installed_modules,
        required_modules=dcs_updater.REQUIRED_MODULES,
        known_modules=dcs_updater.KNOWN_MODULES,
        other_installed_modules=other_installed_modules,
    )


@app.route("/dcs/pretense/check_persistence")
def dcs_pretense_check_persistence():
    try:
        is_persistent = dcs.pretense_is_persistent()
        if is_persistent:
            return info("Pretense persistence is Enabled", 6).render()
        else:
            return info("Pretense persistence is Disabled", 6).render()
    except Exception as err:
        return error(f"Failed to check Pretense persistence: {err}").render()


@app.route("/dcs/pretense/enable_persistence", methods=["POST"])
def dcs_pretense_enable_persistence():
    try:
        dcs.pretense_enable_persistence()
        return info("Pretense persistence enabled", 6).render()
    except Exception as err:
        return error(f"Failed to enable Pretense persistence: {err}").render()


@app.route("/dcs/pretense/disable_persistence", methods=["POST"])
def dcs_pretense_disable_persistence():
    try:
        dcs.pretense_disable_persistence()
        return info("Pretense persistence disabled", 6).render()
    except Exception as err:
        return error(f"Failed to disable Pretense persistence: {err}").render()


@app.route("/dcs/pretense/ensure_persistence", methods=["GET", "POST"])
def dcs_pretense_ensure_persistence():
    config_name = "DCS_PRETENSE_ENSURE_PERSISTENCE"

    if request.method == "POST":
        try:
            config.current[config_name] = config_name in request.form
            config.save(config.current_path)
            info("Setting saved", 6)
        except Exception as err:
            error(f"Error while saving the setting: {err}")

    return render_template(
        "pretense_ensure_persistence.html",
        config_name=config_name,
        value=config.current.get(config_name, False),
        help=config.SPEC[config_name].help,
    )


@app.route("/screenshot")
def screenshot():
    """
    Take a screenshot of the server screen, useful to see things like the DCS updater progress, or
    error popups.
    """
    if dcs.in_maintenance():
        # the updater might be running, and its window is what the user wants to see
        dcs_updater.bring_updater_to_front()

    try:
        image = ImageGrab.grab(all_screens=True)

        # embedded in the html as jpeg, which is way smaller than png for screenshots
        image_file = io.BytesIO()
        image.convert("RGB").save(image_file, format="JPEG", quality=80)
        image_base64 = base64.b64encode(image_file.getvalue()).decode("ascii")

        return render_template(
            "screenshot.html",
            image_base64=image_base64,
            taken_at=datetime.now(),
        )
    except Exception as err:
        return error(f"Failed to take a screenshot: {err}").render()


@app.route("/jobs/enable", methods=["POST"])
def jobs_enable():
    try:
        jobs.enable()
        return info("Jobs enabled").render("span")
    except Exception as err:
        return error(f"Failed to enable jobs: {err}").render("span")


@app.route("/jobs/disable", methods=["POST"])
def jobs_disable():
    try:
        jobs.disable()
        return info("Jobs disabled").render("span")
    except Exception as err:
        return error(f"Failed to disable jobs: {err}").render("span")


@app.route("/logs")
def log_contents():
    try:
        contents = logs.read_contents()
        if contents is None:
            return warn("No log file found").render("span")
        else:
            return contents
    except Exception as err:
        return error(f"Failed to read logs: {err}").render("span")


@app.route("/log/clear", methods=["POST"])
def log_clear():
    try:
        logs.clear()
        return info("Logs emptied").render("span")
    except Exception as err:
        return error(f"Failed to empty logs: {err}").render("span")


@app.route("/log/archive", methods=["POST"])
def log_archive():
    try:
        archive_path = logs.archive()
        if archive_path is None:
            return warn("No log file found").render("span")
        else:
            return info(f"Logs archived to {archive_path}").render("span")
    except Exception as err:
        return error(f"Failed to archive logs: {err}").render("span")


@app.route("/log/size")
def log_size():
    try:
        size_bytes = logs.current_size()
        if size_bytes is None:
            return warn("no file found").render("span")
        else:
            size_mb = size_bytes / (1024 * 1024)
            return f"{size_mb:.2f} MB in {logs.get_path()}"
    except Exception as err:
        return error(f"failed to get logs size: {err}").render("span")


@app.route("/log/files", methods=["GET", "POST"])
def log_files():
    return files_explorer(
        {"logs": ("DSM log files", lambda: Path(logs.get_path()).parent)},
        "log-files",
        glob_filter="*.log",
        show_folders=False,
    )


@app.route("/version")
def version():
    """
    Show the version of the app.
    """
    return VERSION


@app.errorhandler(Exception)
def handle_exception(e):
    """
    Generic error handler for when actions fail.
    """
    return warn(str(e)).render()
