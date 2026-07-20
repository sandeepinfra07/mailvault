import os
import subprocess
import re
import uuid
import csv
import io
import time
import json
import tempfile
import logging
from pathlib import Path
from flask import Flask, render_template, request, redirect, url_for, session, flash, jsonify, Response
import pymysql
from functools import wraps

app = Flask(__name__)
_secret_file = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".secret_key")
if os.environ.get("SECRET_KEY"):
    app.secret_key = os.environ["SECRET_KEY"]
elif os.path.exists(_secret_file):
    with open(_secret_file) as f:
        app.secret_key = f.read().strip()
else:
    app.secret_key = os.urandom(32).hex()
    with open(_secret_file, "w") as f:
        f.write(app.secret_key)
app.config["APPLICATION_ROOT"] = "/admin"
app.config["SESSION_COOKIE_PATH"] = "/admin"

class ReverseProxied:
    def __init__(self, app):
        self.app = app
    def __call__(self, environ, start_response):
        script_name = environ.get("HTTP_X_SCRIPT_NAME", "")
        if script_name:
            environ["SCRIPT_NAME"] = script_name
            path_info = environ["PATH_INFO"]
            if path_info.startswith(script_name):
                environ["PATH_INFO"] = path_info[len(script_name):]
                environ["SCRIPT_NAME"] = script_name
        return self.app(environ, start_response)

app.wsgi_app = ReverseProxied(app.wsgi_app)

@app.context_processor
def inject_role():
    return dict(role=session.get("role", ""))

DOVECOT_USERS = "/etc/dovecot/users-local"
MAIL_BASE = "/var/mail"
VMAIL_HOME = "/home/vmail"
XAPIAN_BASE = "mail/indexes/.imap/xapian-indexes"
LOG_DIR = "/var/log"
ADMIN_PASSWORD = os.environ.get("ADMIN_PASSWORD", "CHANGE_ME")
VIEWER_PASSWORD = os.environ.get("VIEWER_PASSWORD", "")
ROUNDCUBE_DB_PASS = os.environ.get("ROUNDCUBE_DB_PASS", "CHANGE_ME")
logger = logging.getLogger(__name__)

dir_path = os.path.dirname(os.path.abspath(__file__))
VAULTS_DB = os.path.join(dir_path, "vault_grants.json")

def _get_vaults():
    if not os.path.exists(VAULTS_DB):
        return []
    try:
        with open(VAULTS_DB) as f:
            return json.load(f)
    except Exception as e:
        logger.warning(f"Failed to read vault grants: {e}")
        return []

def _save_vaults(vaults):
    with open(VAULTS_DB, "w") as f:
        json.dump(vaults, f, indent=2)

def _vault_add(username, requested_by, notes):
    vaults = _get_vaults()
    vaults.append({
        "id": uuid.uuid4().hex[:8],
        "username": username.strip(),
        "requested_by": requested_by.strip(),
        "notes": notes.strip(),
        "created_at": time.strftime("%Y-%m-%dT%H:%M:%S")
    })
    _save_vaults(vaults)
    return vaults

def _vault_edit(entry_id, username, requested_by, notes):
    vaults = _get_vaults()
    for v in vaults:
        if v["id"] == entry_id:
            v["username"] = username.strip()
            v["requested_by"] = requested_by.strip()
            v["notes"] = notes.strip()
            break
    _save_vaults(vaults)
    return vaults

def _vault_delete(entry_id):
    vaults = _get_vaults()
    vaults = [v for v in vaults if v["id"] != entry_id]
    _save_vaults(vaults)
    return vaults




def sudo(cmd, timeout=120, input=None):
    full = ["sudo"] + cmd
    try:
        r = subprocess.run(full, capture_output=True, text=True, timeout=timeout, input=input)
        return r.returncode, r.stdout.strip(), r.stderr.strip()
    except subprocess.TimeoutExpired:
        return -1, "", "Command timed out"
    except Exception as e:
        return -1, "", str(e)

def format_size(b):
    if b >= 1024**4: return f"{b/(1024**4):.1f}T"
    if b >= 1024**3: return f"{b/(1024**3):.1f}G"
    if b >= 1024**2: return f"{b/(1024**2):.1f}M"
    return f"{b//1024:.0f}K"

def get_users():
    code, out, _ = sudo(["cat", DOVECOT_USERS])
    users = []
    if code != 0:
        return users

    code_ps, ps_out, _ = sudo(["ps", "aux"])
    ps_text = ps_out if code_ps == 0 else ""

    for line in out.split("\n"):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split(":")
        username = parts[0]
        mbox_path = os.path.join(MAIL_BASE, username)
        mbox_size = 0
        code2, size_out, _ = sudo(["stat", "--format=%s", mbox_path])
        if code2 == 0:
            mbox_size = int(size_out)

        index_path = os.path.join(VMAIL_HOME, username, XAPIAN_BASE)
        index_display = "NO INDEX DIR"

        code3, _, _ = sudo(["test", "-d", index_path])
        doveadm_running = f"doveadm index -u {username}" in ps_text
        if code3 == 0:
            code_glass, glass_out, _ = sudo(["find", index_path, "-maxdepth", "2", "-name", "*.glass", "-type", "f"])
            glass_files = [g for g in glass_out.split("\n") if g.strip()] if glass_out else []
            if doveadm_running:
                code_cs, size_out, _ = sudo(["du", "-sb", index_path])
                if code_cs == 0 and size_out.strip():
                    index_size = int(size_out.split()[0])
                    index_display = f"INDEXING ({format_size(index_size)})"
                else:
                    index_display = "INDEXING"
            elif not glass_files:
                index_display = "STUB (not indexed)"
            else:
                code_size, size_out, _ = sudo(["du", "-sb", index_path])
                index_size = 0
                if code_size == 0:
                    index_size = int(size_out.split()[0])
                    index_display = format_size(index_size)

                done_test = sudo(["test", "-f", f"/var/run/mbox-index-{username}.done"])[0] == 0
                fail_test = sudo(["test", "-f", f"/var/run/mbox-index-{username}.fail"])[0] == 0
                if done_test:
                    index_display = f"INDEXED ({format_size(index_size)})"
                elif fail_test:
                    index_display = f"FAILED ({format_size(index_size)})"
                elif index_size > 0:
                    index_display = f"INDEXED ({format_size(index_size)})"
                else:
                    index_display = f"PARTIAL ({format_size(index_size)})"

        users.append({
            "username": username,
            "mbox_size": mbox_size,
            "mbox_display": format_size(mbox_size) if mbox_size else "N/A",
            "index_display": index_display,
            "requested_by": parts[7] if len(parts) > 7 else "",
        })
    return users

def get_system_info():
    info = {}
    code, out, _ = sudo(["free", "-h"])
    if code == 0:
        lines = out.split("\n")
        if len(lines) > 1:
            parts = lines[1].split()
            info["ram_total"] = parts[1]
            info["ram_used"] = parts[2]
            info["ram_free"] = parts[3]
    code, out, _ = sudo(["df", "-h", "/"])
    if code == 0:
        parts = out.split("\n")[1].split()
        info["hdd_total"] = parts[1]
        info["hdd_used"] = parts[2]
        info["hdd_free"] = parts[3]
    code, out, _ = sudo(["df", "-h", "/mnt/ssd"])
    if code == 0:
        parts = out.split("\n")[1].split()
        info["ssd_total"] = parts[1]
        info["ssd_used"] = parts[2]
        info["ssd_free"] = parts[3]
    code, out, _ = sudo(["hostname"])
    if code == 0:
        info["hostname"] = out
    code, out, _ = sudo(["uptime", "-p"])
    if code == 0:
        info["uptime"] = out
    code, out, _ = sudo(["ps", "aux"])
    running = []
    if code == 0:
        for line in out.split("\n"):
            if "doveadm index -u" in line and "grep" not in line:
                m = re.search(r"-u\s+(\S+)", line)
                if m:
                    parts = re.split(r'\s+', line.strip())
                    running.append({
                        "user": m.group(1),
                        "pid": parts[1] if len(parts) > 1 else "?",
                        "cpu": parts[2] if len(parts) > 2 else "?",
                        "time": parts[9] if len(parts) > 9 else "?",
                        "state": parts[7] if len(parts) > 7 else "?",
                    })
    info["running"] = running
    return info

def require_auth(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        if not session.get("authenticated"):
            return redirect(url_for("login"))
        return f(*args, **kwargs)
    return decorated

def require_admin(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        if not session.get("authenticated"):
            return redirect(url_for("login"))
        if session.get("role") != "admin":
            flash("You do not have permission to perform this action", "error")
            return redirect(url_for("index"))
        return f(*args, **kwargs)
    return decorated

@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        password = request.form.get("password", "")
        if password == ADMIN_PASSWORD:
            session["authenticated"] = True
            session["role"] = "admin"
            return redirect(url_for("index"))
        elif VIEWER_PASSWORD and password == VIEWER_PASSWORD:
            session["authenticated"] = True
            session["role"] = "viewer"
            return redirect(url_for("index"))
        flash("Incorrect password", "error")
    return render_template("login.html")

@app.route("/logout")
def logout():
    session.clear()
    return redirect(url_for("login"))

@app.route("/")
@require_auth
def index():
    users = get_users()
    vault = _get_vaults()
    system = get_system_info()
    indexed = sum(1 for u in users if "INDEXED" in u["index_display"] and "INDEXING" not in u["index_display"])
    indexing = sum(1 for u in users if "INDEXING" in u["index_display"])
    pending = len(users) - indexed - indexing
    return render_template("index.html", system=system, indexed=indexed, indexing=indexing, pending=pending, total=len(users), users=users, vault_users=vault, vault_count=len(vault))

@app.route("/users")
@require_auth
def user_list():
    users = get_users()
    q = request.args.get("q", "").strip().lower()
    status = request.args.get("status", "")
    if q:
        users = [u for u in users if q in u["username"].lower()]
    if status:
        users = [u for u in users if u["index_display"].lower().startswith(status.lower())]
    return render_template("users.html", users=users, total=len(users))

@app.route("/logs")
@require_auth
def log_list():
    log_files = sorted(Path(LOG_DIR).glob("mbox-index-*.log"), reverse=True)
    logs = []
    for f in log_files:
        code, out, _ = sudo(["tail", "-50", str(f)])
        lines = out.split("\n") if code == 0 else ["(error reading log)"]
        m = re.search(r"mbox-index-(.+)\.log", f.name)
        username = m.group(1) if m else f.name
        logs.append({"name": f.name, "username": username, "lines": lines})
    return render_template("logs.html", logs=logs)

@app.route("/log/<username>")
@require_auth
def view_log(username):
    logs = []
    files = sorted(Path(LOG_DIR).glob(f"*{username}*"))
    if not files:
        logs.append({"name": "No log found", "lines": ["No log file found for this user."]})
    for f in files:
        code, out, _ = sudo(["tail", "-200", str(f)])
        lines = out.split("\n") if code == 0 else ["(error reading log)"]
        logs.append({"name": f.name, "lines": lines})
    return render_template("log.html", username=username, logs=logs)

def _write_users_local(lines):
    content = "\n".join(lines) + ("\n" if lines else "")
    try:
        tf = tempfile.NamedTemporaryFile(mode="w", delete=False)
        tf.write(content)
        tf.close()
        code2, _, err2 = sudo(["cp", tf.name, DOVECOT_USERS])
        os.unlink(tf.name)
        if code2 != 0:
            return -1, f"Failed to write users file: {err2}"
        sudo(["chown", "root:dovecot", DOVECOT_USERS])
        sudo(["chmod", "640", DOVECOT_USERS])
        return 0, "OK"
    except Exception as e:
        return -1, str(e)

def update_users_local(username, new_password_hash=None, delete=False):
    code, out, _ = sudo(["cat", DOVECOT_USERS])
    if code != 0:
        return -1, "Failed to read users file"
    lines = out.split("\n")
    new_lines = []
    found = False
    for line in lines:
        orig = line
        line = line.strip()
        if not line or line.startswith("#"):
            new_lines.append(orig)
            continue
        parts = line.split(":")
        if parts[0] == username:
            found = True
            if delete:
                continue
            if new_password_hash:
                parts[1] = new_password_hash
                new_lines.append(":".join(parts))
            else:
                new_lines.append(orig)
        else:
            new_lines.append(orig)
    if delete and not found:
        return 0, "User not found in users file (nothing to delete)"
    return _write_users_local(new_lines)

def rename_in_users_local(old_username, new_username):
    code, out, _ = sudo(["cat", DOVECOT_USERS])
    if code != 0:
        return -1, "Failed to read users file"
    lines = out.split("\n")
    new_lines = []
    found = False
    for line in lines:
        orig = line
        line = line.strip()
        if not line or line.startswith("#"):
            new_lines.append(orig)
            continue
        parts = line.split(":")
        if parts[0] == old_username:
            found = True
            parts[0] = new_username
            new_lines.append(":".join(parts))
        else:
            new_lines.append(orig)
    if not found:
        return -1, f"User {old_username} not found"
    return _write_users_local(new_lines)

@app.route("/user/<username>/reset-password", methods=["POST"])
@require_admin
def reset_password(username):
    new_pass = request.form.get("new_password", "")
    if len(new_pass) < 6:
        flash("Password must be at least 6 characters", "error")
        return redirect(url_for("user_list"))
    code, hash_out, _ = sudo(["doveadm", "pw", "-s", "SHA512-CRYPT"], input=new_pass)
    if code != 0:
        flash("Failed to generate password hash", "error")
        return redirect(url_for("user_list"))
    hash_val = hash_out.strip()
    code2, msg = update_users_local(username, new_password_hash=hash_val)
    if code2 == 0:
        flash(f"Password for {username} reset successfully", "info")
    else:
        flash(f"Failed to update password for {username}: {msg}", "error")
    return redirect(url_for("user_list"))

@app.route("/user/<username>/delete", methods=["POST"])
@require_admin
def delete_user(username):
    confirm = request.form.get("confirm", "")
    if confirm != "DELETE":
        flash("Type DELETE to confirm user deletion", "error")
        return redirect(url_for("user_list"))
    errors = []
    code1, _, err1 = sudo(["rm", "-f", os.path.join(MAIL_BASE, username)])
    if code1 != 0:
        errors.append(f"mbox: {err1}")
    code2, _, err2 = sudo(["rm", "-rf", os.path.join(VMAIL_HOME, username)])
    if code2 != 0:
        errors.append(f"home: {err2}")
    for f in Path(LOG_DIR).glob(f"mbox-index-{username}*"):
        sudo(["rm", "-f", str(f)])
    code3, msg = update_users_local(username, delete=True)
    if code3 != 0:
        errors.append(f"users-local: {msg}")
    try:
        conn = pymysql.connect(host="localhost", user="roundcube",
                           password=ROUNDCUBE_DB_PASS, database="roundcube")
        with conn.cursor() as cur:
            cur.execute("DELETE FROM users WHERE username = %s AND mail_host = 'localhost'", [username])
            conn.commit()
            if cur.rowcount:
                app.logger.info(f"Deleted Roundcube user: {username}")
        conn.close()
    except Exception as e:
        app.logger.warning(f"Roundcube delete skipped for {username}: {e}")
    if errors:
        flash(f"User {username} deleted with issues: {'; '.join(errors)}", "warning")
    else:
        flash(f"User {username} and all associated data deleted", "info")
    return redirect(url_for("user_list"))

@app.route("/user/<username>/rename", methods=["POST"])
@require_admin
def rename_user(username):
    new = request.form.get("new_username", "").strip().lower()
    if not new or not re.match(r'^[a-z0-9][a-z0-9_.@-]*$', new):
        flash("Invalid new username. Use lowercase letters, numbers, dots, hyphens, underscores, or @.", "error")
        return redirect(url_for("user_list"))
    if new == username:
        flash("New username is identical to current name", "warning")
        return redirect(url_for("user_list"))
    code2, all_users_out, _ = sudo(["cut", "-d:", "-f1", DOVECOT_USERS])
    if any(n.strip().lower() == new for n in all_users_out.split()):
        flash(f"Username '{new}' already exists", "error")
        return redirect(url_for("user_list"))
    errors = []
    mbox_old = os.path.join(MAIL_BASE, username)
    mbox_new = os.path.join(MAIL_BASE, new)
    c1, _, _ = sudo(["test", "-f", mbox_old])
    if c1 == 0:
        c1m, _, e1m = sudo(["mv", mbox_old, mbox_new])
        if c1m != 0: errors.append("mbox")
    home_old = os.path.join(VMAIL_HOME, username)
    home_new = os.path.join(VMAIL_HOME, new)
    c2, _, _ = sudo(["test", "-d", home_old])
    if c2 == 0:
        c2m, _, e2m = sudo(["mv", home_old, home_new])
        if c2m != 0: errors.append("home dir")
    for f in Path(LOG_DIR).glob(f"mbox-index-{username}*"):
        f_new = f.name.replace(username, new, 1)
        sudo(["mv", str(f), os.path.join(LOG_DIR, f_new)])
    c3, msg3 = rename_in_users_local(username, new)
    if c3 != 0:
        errors.append(f"users-local: {msg3}")
    if errors:
        flash(f"User {username} renamed to {new} but had issues: {', '.join(errors)}", "warning")
    else:
        flash(f"User {username} successfully renamed to {new}", "info")
    return redirect(url_for("user_list"))

def _set_user_field(username, field_index, value):
    code, out, _ = sudo(["cat", DOVECOT_USERS])
    if code != 0:
        return -1, "Failed to read users file"
    lines = out.split("\n")
    new_lines = []
    found = False
    for line in lines:
        orig = line
        line_s = line.strip()
        if not line_s or line_s.startswith("#"):
            new_lines.append(orig)
            continue
        parts = line_s.split(":")
        if parts[0] == username:
            found = True
            while len(parts) <= field_index:
                parts.append("")
            parts[field_index] = value
            new_lines.append(":".join(parts))
        else:
            new_lines.append(orig)
    if not found:
        return -1, "User not found"
    return _write_users_local(new_lines)

@app.route("/user/<username>/set-requested-by", methods=["POST"])
@require_admin
def set_requested_by(username):
    value = request.form.get("requested_by", "").strip()
    code, msg = _set_user_field(username, 7, value)
    if code == 0:
        flash(f"Requested by updated for {username}", "info")
    else:
        flash(f"Failed to update: {msg}", "error")
    return redirect(url_for("user_list"))

@app.route("/action/start", methods=["POST"])
@require_admin
def action_start():
    username = request.form.get("username", "").strip()
    if not username:
        flash("No username specified", "error")
        return redirect(url_for("user_list"))
    code_ps, ps_out, _ = sudo(["ps", "aux"])
    pattern = f"doveadm index -u {username}"
    already = [l for l in ps_out.split("\n") if pattern in l and "grep" not in l]
    if already:
        flash(f"Indexing already running for {username}", "warning")
        return redirect(url_for("user_list"))
    sudo(["nohup", "/usr/local/bin/mbox-index.sh", username], timeout=5)
    time.sleep(1)
    code_v, ps_v, _ = sudo(["ps", "aux"])
    started = [l for l in ps_v.split("\n") if pattern in l and "grep" not in l]
    if started:
        flash(f"Indexing started for {username}", "info")
    else:
        flash(f"Index command issued for {username} — verify manually", "warning")
    return redirect(request.referrer or url_for("index"))

@app.route("/action/stop", methods=["POST"])
@require_admin
def action_stop():
    username = request.form.get("username", "").strip()
    if not username:
        flash("No username specified", "error")
        return redirect(url_for("user_list"))
    pattern = f"doveadm index -u {username}"
    killed = 0
    for attempt in range(3):
        code, out, _ = sudo(["ps", "aux"])
        pids = []
        for line in out.split("\n"):
            if pattern in line and "grep" not in line:
                parts = re.split(r'\s+', line.strip())
                pids.append(parts[1])
        if not pids:
            break
        for pid in pids:
            sudo(["kill", "-9", pid])
            killed += 1
        if attempt < 2:
            time.sleep(1)
    remaining = 0
    code, out, _ = sudo(["ps", "aux"])
    remaining = sum(1 for l in out.split("\n") if pattern in l and "grep" not in l)
    if killed:
        msg = f"Stopped {killed} process(es) for {username}"
        if remaining:
            msg += f", but {remaining} still running"
        flash(msg, "info")
    else:
        flash(f"No running indexing found for {username}", "warning")
    return redirect(request.referrer or url_for("index"))

@app.route("/export/users.csv")
@require_auth
def export_users_csv():
    users = get_users()
    si = io.StringIO()
    w = csv.writer(si)
    w.writerow(["username", "mbox_size", "index_status", "requested_by"])
    for u in users:
        w.writerow([u["username"], u["mbox_display"], u["index_display"], u["requested_by"]])
    return Response(
        si.getvalue(),
        mimetype="text/csv",
        headers={"Content-Disposition": "attachment; filename=users.csv"}
    )

@app.route("/add-user", methods=["GET", "POST"])
@require_admin
def add_user():
    if request.method == "GET":
        return render_template("add_user.html")
    gcs_url = request.form.get("gcs_url", "").strip()
    username = request.form.get("username", "").strip().lower()
    password = request.form.get("password", "").strip()
    if not gcs_url or not gcs_url.startswith("gs://"):
        flash("Invalid GCS URL. Must start with gs://", "error")
        return redirect(url_for("add_user"))
    if not re.match(r'^[a-z0-9][a-z0-9_.@-]*$', username):
        flash("Invalid username. Use lowercase letters, numbers, dots, hyphens, underscores, or @.", "error")
        return redirect(url_for("add_user"))
    if len(password) < 6:
        flash("Password must be at least 8 characters", "error")
        return redirect(url_for("add_user"))
    log_file = open(f"/tmp/mbox-{username}.log", "w")
    env = os.environ.copy()
    env["MBOX_USER_PASSWORD"] = password
    subprocess.Popen(["sudo", "-E", "nohup", "/usr/local/bin/mbox-setup-gcs.sh", gcs_url, username],
                     stdout=log_file, stderr=subprocess.STDOUT, env=env)
    log_file.close()
    state_path = os.path.join(os.path.dirname(__file__), "setups_in_progress.json")
    state = {}
    if os.path.exists(state_path):
        try:
            with open(state_path) as f:
                state = json.load(f)
        except (json.JSONDecodeError, OSError) as e:
            logger.warning(f"Failed to read setup state: {e}")
    state[username] = {"started_at": time.strftime("%Y-%m-%dT%H:%M:%S"), "gcs_url": gcs_url}
    with open(state_path, "w") as f:
        json.dump(state, f)
    flash(f"Setup started for {username}", "info")
    return redirect(url_for("user_list"))

@app.route("/google-vault-users", methods=["GET", "POST"])
@require_auth
def vault_grants():
    vaults = _get_vaults()
    q = request.args.get("q", "").strip().lower()
    if request.method == "POST":
        if session.get("role") != "admin":
            flash("You do not have permission to perform this action", "error")
            return redirect(url_for("vault_grants"))
        username = request.form.get("username", "").strip()
        requested_by = request.form.get("requested_by", "").strip()
        notes = request.form.get("notes", "").strip()
        if not username or not requested_by:
            flash("Username and Requested By are required", "error")
            return redirect(url_for("vault_grants"))
        _vault_add(username, requested_by, notes)
        flash(f"Entry added for {username}", "info")
        return redirect(url_for("vault_grants"))
    if q:
        vaults = [v for v in vaults if q in v["username"].lower() or q in v["requested_by"].lower() or q in v.get("notes", "").lower()]
    return render_template("vault_grants.html", vaults=vaults, total=len(vaults), q=q)

@app.route("/google-vault-users/<entry_id>/edit", methods=["POST"])
@require_admin
def vault_grant_edit(entry_id):
    username = request.form.get("username", "").strip()
    requested_by = request.form.get("requested_by", "").strip()
    notes = request.form.get("notes", "").strip()
    if not username or not requested_by:
        flash("Username and Requested By are required", "error")
        return redirect(url_for("vault_grants"))
    _vault_edit(entry_id, username, requested_by, notes)
    flash("Entry updated", "info")
    return redirect(url_for("vault_grants"))

@app.route("/google-vault-users/<entry_id>/delete", methods=["POST"])
@require_admin
def vault_grant_delete(entry_id):
    _vault_delete(entry_id)
    flash("Entry deleted", "info")
    return redirect(url_for("vault_grants"))

@app.route("/export/vault-users.csv")
@require_auth
def export_vault_csv():
    vaults = _get_vaults()
    si = io.StringIO()
    w = csv.writer(si)
    w.writerow(["Username", "Requested By", "Notes"])
    for v in vaults:
        w.writerow([v["username"], v["requested_by"], v.get("notes", "")])
    return Response(
        si.getvalue(),
        mimetype="text/csv",
        headers={"Content-Disposition": "attachment; filename=vault-users.csv"}
    )

def _strip_ansi(text):
    return re.sub(r'\033\[[0-9;]*m', '', text)

_SIZE_UNITS = {"B": 1, "KiB": 1024, "MiB": 1024**2, "GiB": 1024**3, "TiB": 1024**4}
def _parse_size(s):
    s = s.strip()
    for unit, mul in _SIZE_UNITS.items():
        if s.endswith(unit):
            try:
                return int(float(s[:-len(unit)]) * mul)
            except (ValueError, IndexError):
                pass
    return 0

def _extract_size_progress(line, result):
    for m in re.finditer(r'\[\s*([\d.]+)\s*(\w+)/\s*([\d.]+)\s*(\w+)\]', line):
        a = _parse_size(m.group(1) + m.group(2))
        b = _parse_size(m.group(3) + m.group(4))
        if b > 0 and a > 0 and b < 1024**5:
            result["size_done"] = m.group(1) + " " + m.group(2)
            result["size_total"] = m.group(3) + " " + m.group(4)
            result["progress"] = int(a * 100 / b)
            result["status"] = "Downloading"
            return True
    for m in re.finditer(r'\[\s*[\d.]+\s*\w+/\s*([\d.]+)\s*(\w+)\]', line):
        b = _parse_size(m.group(1) + m.group(2))
        if b > 0 and b < 1024**5:
            result["size_total"] = m.group(1) + " " + m.group(2)
    return False

def _get_setup_progress(username):
    result = {"username": username, "progress": 0, "size_done": "", "size_total": "", "status": "Starting", "finished": False}
    log_path = f"/tmp/mbox-{username}.log"
    log_lines = []
    if os.path.exists(log_path):
        try:
            with open(log_path) as f:
                raw = f.read()
            log_lines = [_strip_ansi(l) for l in raw.splitlines()]
        except (OSError, UnicodeDecodeError) as e:
            logger.warning(f"Failed to read setup log: {e}")
    result["log"] = log_lines[-10:]
    for line in log_lines:
        m = re.search(r'\[\s*([\d.]+ \w+)/([\d.]+ \w+)\]\s+(\d+)%', line)
        if m:
            result["size_done"] = m.group(1)
            result["size_total"] = m.group(2)
            result["progress"] = int(m.group(3))
            result["status"] = "Downloading"
        else:
            _extract_size_progress(line, result)
        if "Copying MBOX file" in line:
            result["status"] = "Copying"
        if "Error:" in line:
            result["status"] = "Failed"
    combined = "\n".join(log_lines)
    if "Building index" in combined:
        result["status"] = "Indexing"
    if "Setup Complete" in combined or "INDEXING COMPLETE" in combined:
        result["status"] = "Complete"
    if result["status"] == "Starting" and result["progress"] > 0:
        result["status"] = "Downloading"
    code, out, _ = sudo(["cut", "-d:", "-f1", DOVECOT_USERS])
    user_exists = any(n.strip().lower() == username for n in out.split() if n.strip())
    result["finished"] = user_exists
    return result

@app.route("/api/setups")
@require_auth
def api_setups():
    state_path = os.path.join(os.path.dirname(__file__), "setups_in_progress.json")
    state = {}
    if os.path.exists(state_path):
        try:
            with open(state_path) as f:
                state = json.load(f)
        except (json.JSONDecodeError, OSError) as e:
            logger.warning(f"Failed to read setup state: {e}")
    results = []
    to_remove = []
    for username in state:
        p = _get_setup_progress(username)
        results.append(p)
        if p["finished"] or p["status"] == "Failed":
            to_remove.append(username)
    for u in to_remove:
        del state[u]
    with open(state_path, "w") as f:
        json.dump(state, f)
    return jsonify(results)

if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5050))
    host = os.environ.get("HOST", "0.0.0.0")
    app.run(host=host, port=port, debug=False)
