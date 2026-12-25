#!/usr/bin/env python3
"""
docker-updater — poll registries for image digest changes, apply updates with approval.
Supports multiple Docker hosts via SSH or TCP.
"""

import base64
import datetime
from contextlib import closing
from datetime import timedelta
import warnings
warnings.filterwarnings("ignore", category=DeprecationWarning, module="paramiko")
import hashlib
import hmac
import json
import os
import posixpath
import re
import secrets
import shlex
import socket
import subprocess
import sys
import tempfile
import threading
import time
import types
from urllib.parse import urlsplit

import apprise
import docker
import requests
from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger
from flask import Flask, jsonify, redirect, render_template, request, session, url_for

app = Flask(__name__)


def _load_or_create_secret_key() -> str:
    """Prefer FLASK_SECRET_KEY; otherwise persist a generated key in DATA_DIR."""
    env_key = os.environ.get("FLASK_SECRET_KEY", "").strip()
    if env_key:
        return env_key

    path = os.path.join(DATA_DIR, ".secret_key")
    try:
        os.makedirs(DATA_DIR, exist_ok=True)
        if os.path.isfile(path):
            with open(path, "r", encoding="utf-8") as f:
                existing = f.read().strip()
            if existing:
                try:
                    os.chmod(path, 0o600)
                except OSError:
                    pass
                return existing
    except OSError as e:
        # Local development may not be allowed to create /app/data. Flask can
        # still run with an ephemeral key, but sessions will reset on restart.
        print(f"[auth] WARNING: could not read persistent secret key: {e}")

    key = secrets.token_hex(32)
    try:
        with open(path, "w", encoding="utf-8") as f:
            f.write(key)
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
    except OSError as e:
        print(f"[auth] WARNING: could not persist secret key; using an ephemeral key: {e}")
    return key


# DATA_DIR is defined below; secret key applied after constants.

APP_VERSION          = "2.7.3"
# Dashboard themes. Keep in sync with the [data-theme="..."] blocks in
# templates/index.html — an unknown value falls back to DEFAULT_THEME.
THEMES               = ["github", "midnight", "nord", "dracula", "carbon", "light"]
DEFAULT_THEME        = "github"
DATA_DIR             = "/app/data"
app.secret_key = _load_or_create_secret_key()
app.config["PERMANENT_SESSION_LIFETIME"] = timedelta(days=7)
app.config["SESSION_COOKIE_HTTPONLY"] = True
app.config["SESSION_COOKIE_SAMESITE"] = "Lax"

STATE_FILE           = os.path.join(DATA_DIR, "state.json")
HOSTS_FILE           = os.path.join(DATA_DIR, "hosts.json")
HOSTS_STATE_DIR      = os.path.join(DATA_DIR, "hosts")
LOG_DIR              = os.path.join(DATA_DIR, "logs")
CHECK_TIME            = os.environ.get("CHECK_TIME", "03:00")
TIMEZONE              = os.environ.get("TIMEZONE", "Australia/Melbourne")
NOTIFY_URL            = os.environ.get("NOTIFY_URL", "").strip()
GITHUB_WEBHOOK_SECRET = os.environ.get("GITHUB_WEBHOOK_SECRET", "")
# Also look at images no running container uses (issue #31). Off unless asked
# for; this is only the initial default — a choice saved in Settings wins.
CHECK_UNRUNNING_IMAGES = os.environ.get("CHECK_UNRUNNING_IMAGES", "").strip().lower() in (
    "1", "true", "yes", "on")
CHECK_IMAGES_WITHOUT_DIGEST = os.environ.get("CHECK_IMAGES_WITHOUT_DIGEST", "").strip().lower() in (
    "1", "true", "yes", "on")

# Optional Docker Hub credentials for digest checks (issue #17). Anonymous
# requests are rate limited per IP, and every container costs one manifest
# request per check — enough containers or frequent enough checks and you run
# out. Authenticating raises the limit. Use a personal access token, not your
# password. Both must be set to take effect.
DOCKERHUB_USERNAME    = os.environ.get("DOCKERHUB_USERNAME", "").strip()
DOCKERHUB_TOKEN       = os.environ.get("DOCKERHUB_TOKEN", "").strip()

# Optional dashboard auth. Both must be set (non-empty) to enable login.
_AUTH_USER_RAW = os.environ.get("AUTH_USERNAME", "").strip()
_AUTH_PASS_RAW = os.environ.get("AUTH_PASSWORD", "").strip()
if bool(_AUTH_USER_RAW) ^ bool(_AUTH_PASS_RAW):
    print("[auth] WARNING: set both AUTH_USERNAME and AUTH_PASSWORD to enable login; "
          "ignoring partial configuration.")
    AUTH_USERNAME = ""
    AUTH_PASSWORD = ""
    AUTH_ENABLED = False
else:
    AUTH_USERNAME = _AUTH_USER_RAW
    AUTH_PASSWORD = _AUTH_PASS_RAW
    AUTH_ENABLED = bool(AUTH_USERNAME and AUTH_PASSWORD)

# Optional read-only API key for dashboards and integrations. A request with
# "Authorization: Bearer <key>" may read GET /api/status without a session, so
# a widget need not hold the admin password. Only meaningful when login is
# enabled (otherwise everything is open anyway); too-short keys are ignored.
_API_KEY_MIN_LEN = 16
_API_KEY_RAW = os.environ.get("API_KEY", "").strip()
if _API_KEY_RAW and len(_API_KEY_RAW) < _API_KEY_MIN_LEN:
    print(f"[auth] WARNING: API_KEY is shorter than {_API_KEY_MIN_LEN} characters; ignoring it.")
    _API_KEY_RAW = ""
API_KEY = _API_KEY_RAW if AUTH_ENABLED else ""
if _API_KEY_RAW and not AUTH_ENABLED:
    print("[auth] API_KEY has no effect without AUTH_USERNAME and AUTH_PASSWORD.")


_state_lock    = threading.Lock()
_check_lock    = threading.Lock()
_logs_lock     = threading.Lock()   # guards _update_logs, _update_running and _update_cancel
_check_running = False
_update_logs: dict[str, list[str]] = {}
_update_running: set[str] = set()
_update_cancel: set[str] = set()    # keys whose in-flight pull the user asked to cancel
_pulls_lock = threading.Lock()
_active_pulls: dict[str, dict] = {}
_OWN_CONTAINER_ID: str | None = None  # set at startup via _detect_own_container()
_OWN_HOSTNAME: str | None = None      # gethostname(), fallback self-update match

# Image cleanup jobs (issue #13). Runs in a background thread and is polled by
# the UI, rather than one long request — a "select all" batch of many
# multi-GB images can easily outlast a reverse proxy's read timeout.
_prune_lock = threading.Lock()
_prune_jobs: dict[str, dict] = {}

# Opt-in compose-stack restart (issue #12). Debounced per stack so a bulk update
# of several members triggers only one round of sibling restarts.
STACK_RESTART_QUIET = 8               # seconds of quiet after the last stack update
_stack_lock     = threading.Lock()
_stack_timers: dict[str, threading.Timer] = {}
_stack_updated: dict[str, set] = {}   # stack key -> names just updated (excluded)


# ── Helpers ───────────────────────────────────────────────────────────────────

def _is_helper_container(name: str) -> bool:
    """True for containers docker-updater creates during an operation: `_old`
    backups and the `_rollingback` container parked mid-rollback. Neither is a
    managed service, so both must stay out of update checks and the dashboard.
    `_oldtmp` is the Compose-safe backup copy while it is being prepared."""
    return name.endswith(("_old", "_rollingback", "_oldtmp"))


def _container_is_up(client, name: str, checks: int = 3,
                     interval: int = 2) -> tuple[bool, bool, str]:
    """Check that a freshly started container actually stayed up.

    Returns `(ok, health_confirmed, reason)`.

    A single status peek two seconds after starting treated `restarting` as
    success — so a crash-looping container counted as a good update, and the
    known-good container it replaced was then removed. Polling a few times
    catches that without turning every update into a long wait.

    `health_confirmed` is deliberately separate from `ok`: if the image defines
    a HEALTHCHECK that hasn't reported healthy yet, the container is serving but
    unproven, which is not a good enough reason to destroy the only way back.
    """
    last_status = "unknown"
    has_healthcheck = False
    healthy = False
    for i in range(max(1, checks)):
        if i:
            time.sleep(interval)
        try:
            c = client.containers.get(name)
        except docker.errors.NotFound:
            return False, False, "container disappeared"
        except Exception as e:
            return False, False, f"could not inspect container: {e}"
        state = c.attrs.get("State") or {}
        last_status = state.get("Status") or getattr(c, "status", None) or "unknown"
        if last_status in ("exited", "dead", "removing", "paused"):
            code = state.get("ExitCode")
            extra = f" (exit {code})" if code not in (None, "", 0) else ""
            return False, False, f"container {last_status}{extra}"
        if last_status == "restarting":
            return False, False, "container is restarting (crash loop)"
        health = ((state.get("Health") or {}).get("Status") or "").lower()
        if health:
            has_healthcheck = True
            if health == "unhealthy":
                return False, False, "healthcheck reports unhealthy"
            healthy = health == "healthy"

    if last_status != "running":
        return False, False, f"container is {last_status}"
    if has_healthcheck and not healthy:
        return True, False, "running, but its healthcheck has not passed yet"
    return True, True, "running"


def _container_key(name: str, host_id: str = "local") -> str:
    """Unique key for _update_logs / _update_running across hosts."""
    return name if host_id == "local" else f"{host_id}:{name}"


def _reserve_operation(name: str, host_id: str = "local") -> str | None:
    """Atomically claim a container for an update/rollback, or return None if
    one is already in flight.

    The claim must happen under the same lock as the check: previously the
    route checked membership, released the lock, and only the worker thread
    added the key — so two quick requests could both pass and spawn two
    workers against the same container. Callers own the release (the worker's
    `finally` discards the key).
    """
    key = _container_key(name, host_id)
    with _logs_lock:
        if key in _update_running:
            return None
        _update_running.add(key)
        _update_logs[key] = []
        _update_cancel.discard(key)  # clear any stale flag from a prior run
    return key


def _release_operation(key: str) -> None:
    with _logs_lock:
        _update_running.discard(key)


# ── Local state ───────────────────────────────────────────────────────────────

def load_state() -> dict:
    os.makedirs(DATA_DIR, exist_ok=True)
    if os.path.exists(STATE_FILE):
        try:
            with open(STATE_FILE) as f:
                return json.load(f)
        except Exception:
            pass
    return {"available": {}, "deferred": {}, "history": [], "last_check": None,
            "notify_url": None, "rollbacks": {}, "backup_enabled": False,
            "backup_hours": 24, "restart_stack": False, "cleanup_images": False,
            "theme": DEFAULT_THEME}


def _write_json(path, state):
    """Readers must see a complete file, including after an interrupted write."""
    tmp = tempfile.NamedTemporaryFile(mode="w", dir=os.path.dirname(path), delete=False)
    try:
        with tmp:
            json.dump(state, tmp, indent=2, default=str)
            tmp.flush()
            os.fsync(tmp.fileno())
        os.replace(tmp.name, path)
    finally:
        try:
            os.unlink(tmp.name)
        except FileNotFoundError:
            pass


def save_state(state: dict) -> None:
    os.makedirs(DATA_DIR, exist_ok=True)
    _write_json(STATE_FILE, state)


# ── Host config ───────────────────────────────────────────────────────────────

def load_hosts() -> list:
    """Load remote host configs. The local host is always implicit."""
    if os.path.exists(HOSTS_FILE):
        try:
            with open(HOSTS_FILE) as f:
                return json.load(f)
        except Exception:
            pass
    return []


def save_hosts(hosts: list) -> None:
    os.makedirs(DATA_DIR, exist_ok=True)
    with open(HOSTS_FILE, "w") as f:
        json.dump(hosts, f, indent=2)


def load_host_state(host_id: str) -> dict:
    os.makedirs(HOSTS_STATE_DIR, exist_ok=True)
    path = os.path.join(HOSTS_STATE_DIR, f"{host_id}.json")
    if os.path.exists(path):
        try:
            with open(path) as f:
                return json.load(f)
        except Exception:
            pass
    return {"available": {}, "deferred": {}, "history": [], "last_check": None,
            "status": "unknown"}


def save_host_state(host_id: str, state: dict) -> None:
    os.makedirs(HOSTS_STATE_DIR, exist_ok=True)
    path = os.path.join(HOSTS_STATE_DIR, f"{host_id}.json")
    _write_json(path, state)


def get_docker_client(url: str | None = None, timeout: int = 300):
    """Return a DockerClient for a local socket, SSH, or TCP URL.

    timeout defaults to 300 s (5 min) — large LSIO images can take that long
    to pull, and some first-boot init scripts run apt-get before the server
    starts.  Pass a shorter value for quick status-check calls if needed.
    """
    if not url or url.startswith("unix://") or url.startswith("npipe://"):
        return docker.from_env(timeout=timeout)
    if url.startswith("ssh://"):
        # use_ssh_client=True delegates to the system SSH binary instead of
        # paramiko, so it respects ~/.ssh/config (including our persistent
        # UserKnownHostsFile in the data volume).
        return docker.DockerClient(base_url=url, use_ssh_client=True, timeout=timeout)
    return docker.DockerClient(base_url=url, timeout=timeout)


def _setup_ssh_config() -> None:
    """Point the system SSH client at a known_hosts file on the data volume, so
    accepted host keys survive container restarts.

    Two things this must never do, both reported in #22: crash startup, and
    overwrite a config the operator supplied. `~/.ssh` is commonly bind-mounted
    to provide keys and Host entries — read-only, in which case writing raised
    OSError and killed the container before it served anything; or read-write,
    in which case we clobbered their config and destroyed their host mappings.
    """
    known_hosts = os.path.join(DATA_DIR, "known_hosts")
    try:
        if not os.path.exists(known_hosts):
            open(known_hosts, "w").close()
            os.chmod(known_hosts, 0o600)
    except Exception as e:
        print(f"[ssh] WARNING: could not create {known_hosts}: {e}")

    ssh_dir = os.path.expanduser("~/.ssh")
    config_path = os.path.join(ssh_dir, "config")

    # An existing config is the operator's, not ours — leave it alone.
    if os.path.exists(config_path):
        try:
            with open(config_path) as f:
                existing = f.read()
        except Exception:
            existing = ""
        print(f"[ssh] Using the existing {config_path} as-is (not overwritten).")
        if "UserKnownHostsFile" not in existing:
            print(f"[ssh] Note: it doesn't set UserKnownHostsFile, so SSH will use "
                  f"~/.ssh/known_hosts rather than {known_hosts}. Host keys accepted "
                  f"via Test Connection won't persist unless that path is writable. "
                  f"To use the data volume instead, add to your config:")
            print(f"[ssh]     Host *")
            print(f"[ssh]         UserKnownHostsFile {known_hosts}")
        return

    try:
        os.makedirs(ssh_dir, mode=0o700, exist_ok=True)
        with open(config_path, "w") as f:
            f.write(
                f"Host *\n"
                f"    UserKnownHostsFile {known_hosts}\n"
                f"    StrictHostKeyChecking yes\n"
            )
        print(f"[ssh] Persistent known_hosts: {known_hosts}")
    except OSError as e:
        # Almost always a read-only bind mount of ~/.ssh. Not fatal: SSH will
        # fall back to whatever the mount provides.
        print(f"[ssh] Could not write {config_path} ({e.strerror or e}).")
        print(f"[ssh] Continuing — SSH will use the mounted directory as-is. "
              f"If remote hosts fail to verify, add a 'UserKnownHostsFile' line "
              f"to your own config, or mount ~/.ssh read-write.")


def _ssh_keyscan_and_accept(url: str) -> bool:
    """Run ssh-keyscan for the host in a ssh:// URL and append its key to
    the persistent known_hosts file. Returns True on success.
    This implements Trust On First Use (TOFU) — host keys are verified on
    every subsequent connection via StrictHostKeyChecking=yes."""
    m = re.match(r"ssh://(?:[^@]+@)?([^:/]+)(?::(\d+))?", url)
    if not m:
        return False
    host, port = m.group(1), m.group(2) or "22"
    known_hosts = os.path.join(DATA_DIR, "known_hosts")
    try:
        result = subprocess.run(
            ["ssh-keyscan", "-H", "-p", port, host],
            capture_output=True, text=True, timeout=10,
        )
        lines = [
            ln for ln in result.stdout.splitlines()
            if ln.strip() and not ln.startswith("#")
        ]
        if not lines:
            return False
        with open(known_hosts, "a") as f:
            f.write("\n".join(lines) + "\n")
        print(f"[ssh] Accepted host key for {host}:{port}")
        return True
    except Exception as exc:
        print(f"[ssh] ssh-keyscan failed for {host}:{port}: {exc}")
        return False


def _detect_own_container() -> None:
    """Record our own container ID so apply_update can detect self-updates.

    The hostname normally equals the short container ID, but it stops matching
    once a container has been recreated carrying a stale hostname (e.g. after a
    previous self-update). Read the real container ID from /proc/self/mountinfo
    (present regardless of hostname) and keep the hostname as a fallback match
    against Config.Hostname.
    """
    global _OWN_CONTAINER_ID, _OWN_HOSTNAME
    try:
        _OWN_HOSTNAME = socket.gethostname()
    except Exception:
        _OWN_HOSTNAME = None
    try:
        for _p in ("/proc/self/mountinfo", "/proc/self/cgroup"):
            try:
                with open(_p) as f:
                    data = f.read()
            except Exception:
                continue
            m = re.search(r"containers/([0-9a-f]{64})", data) or \
                re.search(r"\b([0-9a-f]{64})\b", data)
            if m:
                _OWN_CONTAINER_ID = m.group(1)
                break
    except Exception:
        pass
    if not _OWN_CONTAINER_ID:
        _OWN_CONTAINER_ID = _OWN_HOSTNAME  # fall back to old behaviour
    print(f"[self-update] Own container id: {_OWN_CONTAINER_ID} "
          f"(hostname: {_OWN_HOSTNAME})")


def _recreate_hostname(cfg: dict) -> str:
    """Hostname to set when recreating a container.

    Docker auto-assigns the short container ID (12 hex chars) as the hostname.
    Carrying that into the recreated container leaves it permanently mismatched
    from its own ID — which silently broke self-update detection after the first
    successful self-update. Drop an auto-generated hostname so Docker assigns a
    fresh matching one; preserve any hostname the user actually set.
    """
    h = (cfg.get("Hostname") or "")
    return "" if re.fullmatch(r"[0-9a-f]{12}", h) else h


def _mounts_from_hcfg(hcfg: dict):
    """Rebuild HostConfig.Mounts (named volumes, --mount entries) for recreation.

    docker-updater historically restored only HostConfig.Binds. Compose-managed
    named volumes live in HostConfig.Mounts (Binds is null), so updating such a
    container recreated it with NO volume attached and silently dropped its data
    (e.g. a Grafana update wiping all dashboards). We now also carry over .Mounts.
    Targets already present in Binds are skipped so docker-run -v + --mount combos
    don't produce a duplicate-mount error.
    """
    bind_targets = set()
    for b in (hcfg.get("Binds") or []):
        parts = b.split(":")
        if len(parts) >= 2:
            bind_targets.add(parts[1])
    out = []
    for m in (hcfg.get("Mounts") or []):
        target = m.get("Target")
        if not target or target in bind_targets:
            continue
        try:
            kwargs = {
                "target": target,
                "source": m.get("Source"),
                "type": m.get("Type", "volume"),
                "read_only": m.get("ReadOnly", False),
            }
            prop = (m.get("BindOptions") or {}).get("Propagation")
            if prop:
                kwargs["propagation"] = prop
            out.append(docker.types.Mount(**kwargs))
        except Exception as e:
            print(f"[recreate] could not rebuild mount {target}: {e}")
    return out or None


def _keep_anonymous_volumes(attrs: dict) -> dict:
    """The container's HostConfig, naming the volumes Docker created for it (an
    image's VOLUME line, `-v /path`, a volume mount with no source). Those names
    are only in the top-level Mounts, so a recreate from HostConfig alone starts
    on new, empty volumes and the data is left behind."""
    hcfg = dict(attrs.get("HostConfig") or {})
    volumes = {posixpath.normpath(m["Destination"]): m for m in (attrs.get("Mounts") or [])
               if m.get("Type") == "volume" and m.get("Name") and m.get("Destination")}
    listed = set()
    binds = []
    for bind in hcfg.get("Binds") or []:
        parts = bind.split(":")
        if len(parts) >= 2:
            listed.add(posixpath.normpath(parts[1]))
        elif posixpath.normpath(bind) in volumes:
            continue          # a bare path: named below instead
        binds.append(bind)
    mounts = []
    for mount in hcfg.get("Mounts") or []:
        target = posixpath.normpath(mount.get("Target") or "")
        listed.add(target)
        if mount.get("Type", "volume") == "volume" and not mount.get("Source") and target in volumes:
            mount = dict(mount, Source=volumes[target]["Name"])
        mounts.append(mount)
    binds += [f"{m['Name']}:{m['Destination']}" + ("" if m.get("RW", True) else ":ro")
              for target, m in volumes.items() if target not in listed]
    hcfg["Binds"] = binds or None
    hcfg["Mounts"] = mounts or None
    return hcfg


# HostConfig keys the recreate code sets itself, plus the one that belongs to the
# old container alone. Every other key is carried over as the daemon reported it.
_HOSTCONFIG_HANDLED = frozenset({
    "Binds", "Mounts", "PortBindings", "NetworkMode", "RestartPolicy",
    "ContainerIDFile",
})


def _carry_over_hostconfig(hc: dict, hcfg: dict) -> dict:
    """Copy the HostConfig settings `create_host_config` was not told about.

    Recreation used to rebuild HostConfig from a short list of fields, so
    anything else the container was started with (a GPU reservation such as
    `--gpus` or `runtime: nvidia`, memory and CPU limits, ulimits, shm size, log
    options, init, a read-only root and so on) silently vanished on every
    update. An nvidia image then crash-looped without its GPU (issue #32). The
    values come from the daemon's own inspect output, so it accepts them back.
    """
    for key, value in hcfg.items():
        if key not in _HOSTCONFIG_HANDLED and key not in hc:
            hc[key] = value
    return hc


def _own_healthcheck(client, cfg: dict, old_image_id: str | None) -> dict | None:
    """The healthcheck the container carries that its image does not (issue #40):
    one set in a Compose file or with `docker run --health-*`. `create_container`
    only falls back to the image's own healthcheck, so this one is lost on a
    recreate unless it is passed explicitly. A healthcheck that is just the old
    image's own is left out, so the new image's version of it applies. If the old
    image cannot be read, the container's own healthcheck is kept to be safe."""
    hc = cfg.get("Healthcheck")
    if not hc:
        return None
    try:
        image_hc = client.images.get(old_image_id).attrs.get("Config", {}).get("Healthcheck")
    except Exception:
        return hc
    return None if hc == image_hc else hc


def _container_extras(cfg: dict, healthcheck: dict | None = None) -> dict:
    """Container-level settings `create_container` needs beyond the ones passed
    explicitly: the terminal and stdin flags, the stop signal and timeout, and a
    healthcheck the image does not supply (see _own_healthcheck)."""
    extras: dict = {}
    if healthcheck:
        extras["healthcheck"] = healthcheck
    if cfg.get("Tty"):
        extras["tty"] = True
    if cfg.get("OpenStdin"):
        extras["stdin_open"] = True
    if cfg.get("StopSignal"):
        extras["stop_signal"] = cfg["StopSignal"]
    if cfg.get("StopTimeout") is not None:
        extras["stop_timeout"] = cfg["StopTimeout"]
    return extras


# ── Containers that share another container's namespace ───────────────────────
# `network_mode: "service:x"` (likewise `pid:` and `ipc:`) is stored as
# `container:<ID of x>`. Recreating x changes that ID, and the containers that
# joined it keep running cut off and then cannot start at all ("No such
# container"). Docker cannot edit the reference, so they are recreated too.
_NAMESPACE_KEYS = ("NetworkMode", "PidMode", "IpcMode")
_REJOIN_WAIT_SECONDS = 900
_replaced_ids: dict[str, str] = {}   # old ID -> replacement, since startup


def _namespace_ref(value) -> str | None:
    text = str(value or "")
    return text[len("container:"):] if text.startswith("container:") else None


def _refers_to(ref: str, name: str, container_id: str | None) -> bool:
    return ref == name or (len(ref) >= 12 and (container_id or "").startswith(ref))


def _joins(hcfg: dict, name: str, container_id: str | None) -> bool:
    refs = (_namespace_ref(hcfg.get(key)) for key in _NAMESPACE_KEYS)
    return any(ref and _refers_to(ref, name, container_id) for ref in refs)


def _identity_kwargs(cfg: dict, network_mode) -> dict:
    """Hostname and exposed ports for create_container. Docker refuses both on a
    container that joins another container's network."""
    if _namespace_ref(network_mode):
        return {"hostname": "", "ports": None}
    return {"hostname": _recreate_hostname(cfg), "ports": _exposed_ports(cfg) or None}


def _remap_namespaces(hcfg: dict) -> dict:
    """Follow a referenced container that was replaced while this one was being
    updated, so it is not recreated against an ID that has gone."""
    out = dict(hcfg)
    for key in _NAMESPACE_KEYS:
        ref = _namespace_ref(out.get(key))
        if ref in _replaced_ids:
            out[key] = f"container:{_replaced_ids[ref]}"
    return out


def _namespace_dependents(client, name: str, container_id: str | None, emit) -> dict:
    """{name: (was it running, its own dependents)} for everything that joins
    `name`, the whole tree. Read before the target is stopped: stopping it can
    stop the containers below it, at any depth."""
    try:
        others = [c for c in client.containers.list(all=True, ignore_removed=True)
                  if not _is_helper_container(c.name)]   # our own backups
        seen = {name}

        def below(target: str, target_id: str | None) -> dict:
            found = {}
            for c in others:
                if c.name in seen or c.id == target_id:
                    continue
                if _joins(c.attrs.get("HostConfig") or {}, target, target_id):
                    seen.add(c.name)
                    running = c.status in ("running", "restarting")
                    found[c.name] = (running, below(c.name, c.id))
            return found

        return below(name, container_id)
    except Exception as exc:
        emit(f"  Warning: could not check which containers share this one's network: {exc}")
        return {}


def _rejoin_dependents(client, host_id: str, name: str, dependents: dict,
                       old_id: str | None, new_id: str | None, emit) -> None:
    """Point everything that joined `name` at the container now holding that
    name: restart it if its reference is still good, otherwise recreate it.
    Never raises: the target's own update has already finished."""
    if not old_id or not new_id:
        return
    if old_id != new_id:
        for key, value in list(_replaced_ids.items()):
            if value == old_id:
                _replaced_ids[key] = new_id
        _replaced_ids[old_id] = new_id
        _replaced_ids.pop(new_id, None)
    if not dependents:
        return
    emit(f"▶ Reconnecting containers that share '{name}': {', '.join(dependents)}")
    for dep, (was_running, below) in dependents.items():
        advice = (f"Recreate it yourself, for Compose: docker compose up -d "
                  f"--no-deps --force-recreate <service of {dep}>")
        claimed = None
        try:
            # It may be in the middle of its own update: wait, don't skip it.
            for _ in range(_REJOIN_WAIT_SECONDS // 5):
                claimed = _reserve_operation(dep, host_id)
                if claimed is not None:
                    break
                time.sleep(5)
            if claimed is None:
                raise RuntimeError("it is still busy with another operation")
            _rejoin_one(client, host_id, name, dep, was_running, below, old_id, new_id, emit)
        except Exception as exc:
            emit(f"  WARNING: '{dep}' is not connected to '{name}': {exc}")
            emit(f"  {advice}")
        finally:
            if claimed is not None:
                with _logs_lock:
                    _update_running.discard(_container_key(dep, host_id))


def _rejoin_one(client, host_id: str, name: str, dep: str, was_running: bool,
                below: dict, old_id: str, new_id: str, emit) -> None:
    container = client.containers.get(dep)
    attrs = container.attrs
    cfg, hcfg = attrs["Config"], attrs["HostConfig"]
    stale = [key for key in _NAMESPACE_KEYS
             if old_id != new_id and (ref := _namespace_ref(hcfg.get(key)))
             and ref != name and _refers_to(ref, name, old_id)]
    if not stale and not _joins(hcfg, name, new_id):
        return
    # By ID only: a container that joins our network has our hostname too.
    if host_id == "local" and _OWN_CONTAINER_ID and container.id.startswith(_OWN_CONTAINER_ID):
        raise RuntimeError("this is docker-updater itself, which cannot do that to itself here")
    if _auto_remove(attrs):
        raise RuntimeError("it was started with --rm, so stopping it would delete it")
    if not stale:
        if was_running:
            container.restart(timeout=30)
            _ok, _, why = _container_is_up(client, dep)
            if not _ok:
                raise RuntimeError(f"did not stay up after a restart: {why}")
            emit(f"  '{dep}' restarted.")
            _rejoin_dependents(client, host_id, dep, below, container.id, container.id, emit)
        return
    if host_id == "local":
        with _state_lock:
            if dep in load_state().get("pending_operations", {}):
                raise RuntimeError("resolve its interrupted operation first")

    image = cfg.get("Image")
    if not _same_image_content(client, image, attrs.get("Image")):
        raise RuntimeError(f"the '{image}' tag has moved since it was created, so recreating "
                           "it here would also upgrade it")
    new_hcfg = _remap_namespaces(_keep_anonymous_volumes(attrs))
    for key in stale:
        new_hcfg[key] = f"container:{new_id}"
    network_mode = new_hcfg.get("NetworkMode", "bridge")
    hc = client.api.create_host_config(
        binds=new_hcfg.get("Binds") or [],
        mounts=_mounts_from_hcfg(new_hcfg),
        port_bindings=new_hcfg.get("PortBindings") or {},
        network_mode=network_mode,
        restart_policy=new_hcfg.get("RestartPolicy"),
        cap_add=new_hcfg.get("CapAdd"), cap_drop=new_hcfg.get("CapDrop"),
        privileged=new_hcfg.get("Privileged", False),
        security_opt=new_hcfg.get("SecurityOpt"), devices=new_hcfg.get("Devices"),
        extra_hosts=new_hcfg.get("ExtraHosts"), dns=new_hcfg.get("Dns"),
        dns_search=new_hcfg.get("DnsSearch"), volumes_from=new_hcfg.get("VolumesFrom"),
        pid_mode=new_hcfg.get("PidMode") or "", ipc_mode=new_hcfg.get("IpcMode") or "",
        tmpfs=new_hcfg.get("Tmpfs"),
    )
    _carry_over_hostconfig(hc, new_hcfg)
    specs = _network_specs(attrs["NetworkSettings"]["Networks"], container.id)
    first = next(iter(specs), None)
    nc = None
    if first:
        nc = client.api.create_networking_config(
            {first: client.api.create_endpoint_config(**_endpoint_kwargs(specs[first]))})

    cutover = _Cutover(client, dep, container, None, emit, track=host_id == "local")
    # Its own `_old` backup is left alone. The original cannot start any more
    # (its reference has gone), so a restore must not try to.
    cutover.park = f"{dep}_rollingback"
    cutover.was_running = False
    created = None
    try:
        cutover.begin()
        created = client.api.create_container(
            image=image, name=dep, user=cfg.get("User", ""),
            detach=True, environment=cfg.get("Env"), command=cfg.get("Cmd"),
            entrypoint=cfg.get("Entrypoint"), labels=cutover.labels(cfg),
            volumes=list((cfg.get("Volumes") or {}).keys()) or None,
            working_dir=cfg.get("WorkingDir", ""),
            host_config=hc, networking_config=nc,
            **_identity_kwargs(cfg, network_mode),
            **_container_extras(cfg, _own_healthcheck(client, cfg, attrs.get("Image"))),
        )
        for net, spec in specs.items():
            if net != first:
                client.api.connect_container_to_network(created["Id"], net, **_endpoint_kwargs(spec))
        if was_running:
            client.api.start(created["Id"])
            _ok, _, why = _container_is_up(client, dep)
            if not _ok:
                raise RuntimeError(f"the new container did not stay up: {why}")
    except Exception:
        cutover.restore(created)
        raise
    cutover.commit()
    try:
        container.remove()
    except Exception as exc:
        emit(f"  '{cutover.park}' needs manual cleanup: {exc}")
    emit(f"  '{dep}' recreated against the new '{name}'"
         + (" and running." if was_running else " (left stopped)."))
    _rejoin_dependents(client, host_id, dep, below, container.id, created["Id"], emit)


def _missing_namespace(client, hcfg: dict) -> str | None:
    """The reference a container cannot start with: its target is gone or stopped."""
    for key in _NAMESPACE_KEYS:
        ref = _namespace_ref(hcfg.get(key))
        if not ref:
            continue
        try:
            if client.containers.get(ref).status != "running":
                return ref
        except docker.errors.NotFound:
            return ref
    return None


# ── Compose-managed containers and their rollback backup (issue #39) ──────────
# Docker Compose finds a service's containers by their `com.docker.compose.*`
# labels, never by name, and a container's labels cannot be changed once it
# exists. A backup made by renaming the old container to `<name>_old` therefore
# still looks like a second copy of the service. `docker compose up` then tried
# to tidy it away while recreating the live one, which left the live container
# Created but never started (and deleted the backup). For a Compose-managed
# container the backup is instead a stopped copy that carries no Compose labels.
_COMPOSE_LABEL_PREFIX = "com.docker.compose."
_BACKUP_OF_LABEL = "io.docker-updater.backup-of"
_BACKUP_NETS_LABEL = "io.docker-updater.networks"
_BACKUP_TMP_SUFFIX = "_oldtmp"
_OPERATION_LABEL = "io.docker-updater.operation"
_BACKUP_TMP_MAX_AGE = datetime.timedelta(hours=2)


def _containerd_image_store(client) -> bool:
    """True when the daemon uses the containerd image store (Docker 29's default
    for new installs). There an image whose tag has moved on is no longer
    addressable, even while a container made from it exists."""
    try:
        status = client.info().get("DriverStatus") or []
        return any("io.containerd.snapshotter" in str(value) for _, value in status)
    except Exception:
        return False


def _compose_project(cfg: dict) -> str | None:
    return (cfg.get("Labels") or {}).get("com.docker.compose.project") or None


def _without_compose_labels(labels: dict | None) -> dict:
    return {k: v for k, v in (labels or {}).items() if not k.startswith(_COMPOSE_LABEL_PREFIX)}


def _chosen_mac(d: dict) -> str | None:
    """The container's MAC address on one network, unless Docker made it up.

    A MAC set in the Compose file (`mac_address:` under the network, issue #41) or
    with `--mac-address` is part of the container's configuration and has to be
    given again to the replacement, or the container comes back with a new one and
    anything keyed on the old one (a DHCP reservation, a router rule) stops
    working. Inspect reports the MAC either way, so the addresses Docker derives
    from the container's IPv4 address (02:42:ac:11:00:02 for 172.17.0.2) are left
    out: those follow the address anyway and are not a choice.
    """
    mac = (d.get("MacAddress") or "").strip().lower()
    if not mac:
        return None
    ip = (d.get("IPAddress") or "").strip()
    try:
        octets = [int(o) for o in ip.split(".")]
        if len(octets) == 4 and mac == "02:42:" + ":".join(f"{o:02x}" for o in octets):
            return None
    except ValueError:
        pass
    return mac


def _network_specs(nets: dict, own_id: str) -> dict:
    """What `docker network connect` needs for each network a container is on."""
    short = (own_id or "")[:12]
    return {
        n: {
            "aliases": [a for a in (d.get("Aliases") or []) if a != short],
            "ipv4_address": (d.get("IPAMConfig") or {}).get("IPv4Address") or None,
            "ipv6_address": (d.get("IPAMConfig") or {}).get("IPv6Address") or None,
            "mac_address": _chosen_mac(d),
            "driver_opt": dict(d.get("DriverOpts") or {}) or None,
        }
        for n, d in (nets or {}).items()
    }


def _endpoint_kwargs(spec: dict) -> dict:
    """The per-network settings, in the form create_endpoint_config and
    connect_container_to_network take them. Specs saved by an older version have
    no `mac_address` or `driver_opt`, which simply means none."""
    return {
        "aliases": spec.get("aliases") or None,
        "ipv4_address": spec.get("ipv4_address"),
        "ipv6_address": spec.get("ipv6_address"),
        "mac_address": spec.get("mac_address") or None,
        "driver_opt": spec.get("driver_opt") or None,
    }


def _same_image_content(client, image_name: str, image_id: str | None) -> bool:
    """True when the tag still resolves to the very filesystem the container runs.
    Image IDs can't be compared directly: on the containerd image store the ID of
    a tag and the image ID a container reports are not the same kind of digest."""
    try:
        if not image_id:
            return False
        a = (client.images.get(image_name).attrs.get("RootFS") or {}).get("Layers")
        b = (client.images.get(image_id).attrs.get("RootFS") or {}).get("Layers")
        return bool(a) and a == b
    except Exception:
        return False



def _verified_backup(container, name, record):
    """A name alone is never evidence. Older Compose copies have a label only."""
    if container.status not in ("exited", "created") or not record or record.get("review_id"):
        return False
    owner = (container.labels or {}).get(_BACKUP_OF_LABEL)
    if owner and owner != name:
        return False
    saved = record.get("container_id")
    return container.id == saved if saved else owner == name


def _backup_name(name, record):
    # A self-upgrade from an older release can have an unverified _old.
    # Keep it untouched and store the new fallback under its own name.
    saved = (record or {}).get("backup_name")
    if saved and re.fullmatch(re.escape(name) + r"(?:_[0-9a-f]{16})?_old", saved):
        return saved
    return f"{name}_old"


def _belongs_to_operation(container, marker):
    token = marker.get("operation")
    return bool(token and (container.labels or {}).get(_OPERATION_LABEL) == token)


def _operation_marker(name, marker):
    """Record local cutovers before stop. Never infer an interruption from a suffix."""
    with _state_lock:
        state = load_state()
        pending = state.setdefault("pending_operations", {})
        if marker is None:
            pending.pop(name, None)
        else:
            if name in pending:
                raise RuntimeError(f"Interrupted operation for {name} still needs review")
            pending[name] = marker
        save_state(state)


def _auto_remove(attrs: dict) -> bool:
    """Started with `--rm`: Docker deletes the container as soon as it stops, so
    it cannot be parked, restored or rolled back. Never stop one."""
    return bool((attrs.get("HostConfig") or {}).get("AutoRemove"))


class _OriginalGone(RuntimeError):
    """The container being replaced no longer exists, so nothing can restore it."""


class _Cutover:
    """Hold Docker objects by ID through stop, rename, recreate and verification."""
    def __init__(self, client, name, original, record, emit, *, track=False, rollback=False):
        self.client, self.name, self.original = client, name, original
        self.record, self.emit, self.track = record, emit, track
        self.park = name + "_rollingback" if rollback else _backup_name(name, record)
        self.operation = secrets.token_hex(16)
        self.marker = {}
        self.supervised = False
        self.previous = None
        self.rollback = rollback
        self.policy = original.attrs["HostConfig"].get("RestartPolicy") or {"Name": "no"}
        self.was_running = original.status in ("running", "restarting")
        self.stopping = False
        self.marked = False

    def labels(self, cfg):
        return {**(cfg.get("Labels") or {}), _OPERATION_LABEL: self.operation}

    def begin(self, *, self_update=False):
        try:
            existing = self.client.containers.get(self.park)
        except docker.errors.NotFound:
            existing = None
        if (self_update and existing is not None and existing.status in ("exited", "created")
                and (existing.labels or {}).get(_BACKUP_OF_LABEL) in (None, self.name)
                and not (self.record or {}).get("container_id") and not _verified_backup(existing, self.name, self.record)):
            self.park = f"{self.name}_{self.operation[:16]}_old"
            self.emit(f"Leaving the legacy backup untouched. Using {self.park} for this update.")
            existing = None
        marker = self.marker = {"id": self.original.id, "park": self.park,
                                "policy": self.policy, "running": self.was_running,
                                "operation": self.operation, "prior": self.record}
        if self_update:
            marker["self_update"] = True
        if existing is not None:
            if self.rollback or not _verified_backup(existing, self.name, self.record):
                # Offer Review backup only when that screen can accept this container.
                reviewable = (not self.rollback and self.record and not self.record.get("container_id")
                              and existing.status in ("exited", "created")
                              and (existing.labels or {}).get(_BACKUP_OF_LABEL) in (None, self.name))
                advice = ("Open Backups, choose Review backup, then try again." if reviewable
                          else "Check it in Docker, then rename or remove it and try again.")
                raise RuntimeError(f"Cannot verify ownership of {self.park}. {advice}")
            marker.update(previous_id=existing.id, previous_name=f"{self.name}_{secrets.token_hex(8)}_old")
        if self_update:
            if self.supervised:
                _arm_helper_recovery(self.client, self.name, marker)
        if self.track:
            _operation_marker(self.name, marker)
            self.marked = True
        if existing is not None:
            self.previous = existing
            existing.rename(marker["previous_name"])
        self.stopping = True
        self.original.stop(timeout=30)
        self.original.rename(self.park)
        self.client.api.update_container(self.original.id, restart_policy={"Name": "no"})

    def _free_name(self, created_id):
        """Handle lost Docker responses without touching a different container."""
        def replacement():
            try:
                current = self.client.containers.get(self.name)
            except docker.errors.NotFound:
                return None
            if current.id != created_id:
                raise RuntimeError("Replacement identity changed, leaving it untouched")
            return current

        failed = replacement()
        if failed is None:
            return
        try:
            failed.stop(timeout=10)
            failed.remove()
            return
        except Exception as exc:
            # A timeout may mean Docker already removed or stopped the container.
            failed = replacement()
            if failed is None:
                return
            if failed.status not in ("exited", "created"):
                raise RuntimeError(f"Cannot free {self.name} ({failed.status}): {exc}") from exc
            self.emit(f"  Failed replacement could not be removed: {exc}")

        # Prefer the known-good original. Park the stopped copy for manual cleanup.
        aside = f"{self.name}_failed_{secrets.token_hex(8)}_old"
        try:
            self.client.api.update_container(failed.id, restart_policy={"Name": "no"})
            failed.rename(aside)
        except Exception as exc:
            occupant = replacement()
            if occupant is not None:
                if self.was_running and occupant.status in ("exited", "created"):
                    occupant.start()
                    self.emit("  Restarted the unverified replacement. Check its health immediately.")
                raise RuntimeError(f"Could not free {self.name}: {exc}") from exc
        self.emit(f"  Failed replacement left stopped as {aside} for manual cleanup.")

    def restore(self, created=None):
        if created:
            self._free_name(created["Id"])
        elif self.stopping and not self.rollback:
            # Docker may have created the replacement but lost the response.
            try:
                candidate = self.client.containers.get(self.name)
            except docker.errors.NotFound:
                pass
            else:
                if candidate.id != self.original.id and _belongs_to_operation(candidate, self.marker):
                    self._free_name(candidate.id)
        gone = False
        if self.stopping:
            try:
                self._restart_original()
            except Exception as exc:
                gone = self._original_gone(exc)
                if not gone:
                    raise
        if self.previous is not None:
            try:
                occupant = self.client.containers.get(self.park)
            except docker.errors.NotFound:
                self.previous.rename(self.park)
            else:
                if occupant.id != self.previous.id:
                    raise RuntimeError(f"Cannot restore previous backup {self.previous.id} to {self.park}")
        self.clear()
        if gone:
            raise _OriginalGone(
                f"The old '{self.name}' container no longer exists, so it cannot be restored. "
                f"Recreate it from image {self.original.attrs.get('Image') or '(unknown)'}.")

    def _restart_original(self):
        try:
            primary = self.client.containers.get(self.name)
        except docker.errors.NotFound:
            self.original.rename(self.name)
        else:
            if primary.id != self.original.id:
                raise RuntimeError(f"{self.name} is occupied; check {self.park}")
        try:
            self.client.api.update_container(self.original.id, restart_policy=self.policy)
        finally:
            if self.was_running:
                self.original.start()

    def _original_gone(self, exc) -> bool:
        if "marked for removal" in str(exc):
            return True
        try:
            return _find_container(self.client, self.original.id) is None
        except Exception:
            return False   # cannot tell, so keep the record

    def clear(self):
        if self.marked:
            if self.marker.get("self_update"):
                _finish_recovery(self.name, self.marker)
            else:
                _operation_marker(self.name, None)
            self.marked = False

    def commit(self):
        self.clear()
        if self.previous is not None:
            try:
                self.previous.remove()
            except Exception as exc:
                self.emit(f"Previous backup {self.previous.id} needs manual cleanup: {exc}")


def _create_backup_clone(client, name: str, cfg: dict, hcfg: dict, nets: dict,
                         image_name: str, old_id: str | None, old_image_id: str | None, emit, *, rollback=False):
    """Create `<name>_oldtmp`: a stopped copy of the running container without
    its Compose labels, to become the `_old` backup once the update has worked.

    It must be created BEFORE the new image is pulled: the tag then still points
    at the image the container runs. Once it has moved, the old image can no
    longer be used to create anything on the containerd image store. Returns the
    container, or None when a faithful copy is not possible, in which case the
    caller keeps the renamed original as the backup, as it always did.
    """
    tmp = f"{name}{_BACKUP_TMP_SUFFIX}"
    try:
        exact = rollback and old_image_id and client.images.get(image_name).id == old_image_id
        if not exact and not _same_image_content(client, image_name, old_image_id):
            emit("  (the image tag no longer points at what this container runs, so a "
                 "Compose-safe backup copy can't be made; the renamed container will be "
                 "the backup instead)")
            return None
        try:
            client.containers.get(tmp)
        except docker.errors.NotFound:
            pass
        else:
            tmp = f"{name}_{secrets.token_hex(8)}{_BACKUP_TMP_SUFFIX}"
            emit(f"  Temporary name occupied; preparing the backup as {tmp}.")

        specs = _network_specs(nets, old_id or "")
        net_mode = hcfg.get("NetworkMode", "bridge")
        hc = client.api.create_host_config(
            binds=hcfg.get("Binds") or [],
            mounts=_mounts_from_hcfg(hcfg),
            port_bindings=hcfg.get("PortBindings") or {},
            network_mode=net_mode,
            restart_policy={"Name": "no"},
            cap_add=hcfg.get("CapAdd"), cap_drop=hcfg.get("CapDrop"),
            privileged=hcfg.get("Privileged", False),
            security_opt=hcfg.get("SecurityOpt"), devices=hcfg.get("Devices"),
            extra_hosts=hcfg.get("ExtraHosts"), dns=hcfg.get("Dns"),
            dns_search=hcfg.get("DnsSearch"), volumes_from=hcfg.get("VolumesFrom"),
            pid_mode=hcfg.get("PidMode") or "", ipc_mode=hcfg.get("IpcMode") or "",
            tmpfs=hcfg.get("Tmpfs"),
        )
        _carry_over_hostconfig(hc, hcfg)

        # Only the primary network, and without its fixed addresses: the live
        # container still holds them. A rollback reconnects the lot (see
        # _restore_backup_networks) from the specs kept in a label.
        first = next(iter(specs), None)
        nc = None
        if first:
            nc = client.api.create_networking_config({
                first: client.api.create_endpoint_config(aliases=specs[first]["aliases"] or None)
            })

        labels = _without_compose_labels(cfg.get("Labels"))
        labels[_BACKUP_OF_LABEL] = name
        labels[_BACKUP_NETS_LABEL] = json.dumps(specs)
        created = client.api.create_container(
            image=image_name, name=tmp,
            user=cfg.get("User", ""),
            detach=True, environment=cfg.get("Env"), command=cfg.get("Cmd"),
            entrypoint=cfg.get("Entrypoint"), labels=labels,
            volumes=list((cfg.get("Volumes") or {}).keys()) or None,
            working_dir=cfg.get("WorkingDir", ""),
            host_config=hc, networking_config=nc,
            **_identity_kwargs(cfg, net_mode),
            **_container_extras(cfg, _own_healthcheck(client, cfg, old_image_id)),
        )
        clone = client.containers.get(tmp)
        if clone.id != created["Id"]:
            raise RuntimeError("Temporary copy identity changed")
        return clone
    except Exception as e:
        emit(f"  Could not prepare a Compose-safe backup copy ({e}); the renamed "
             f"container will be the backup instead.")
        return None


def _promote_backup_clone(client, clone, original, name: str, emit, *, target=None) -> bool:
    """Swap the Compose-labelled original (currently `<name>_old`) for the
    label-free copy. True when the copy is now the `_old` backup."""
    old_name, aside = target or f"{name}_old", f"{name}_oldorig"
    try:
        original.rename(aside)
    except Exception as e:
        emit(f"  Could not swap in the Compose-safe backup ({e}); keeping the renamed container.")
        return False
    try:
        clone.rename(old_name)
    except Exception as e:
        emit(f"  Could not swap in the Compose-safe backup ({e}); keeping the renamed container.")
        try:
            original.rename(old_name)
        except Exception as e2:
            emit(f"  Could not put the backup back to '{old_name}': {e2} (it is '{aside}').")
        return False
    try:
        original.remove()
    except Exception as e:
        emit(f"  Note: could not remove '{aside}' ({e}). It still carries the Compose "
             f"labels, so remove it before the next `docker compose up`.")
    emit("  The backup is a copy without Docker Compose's labels, so `docker compose up` "
         "leaves it alone.")
    return True


def _restore_backup_networks(client, container, emit) -> None:
    """Re-attach a Compose-safe backup to every network, with the aliases and
    fixed addresses the original had. It was created on its primary network
    only and without fixed addresses, because the live container held those."""
    try:
        specs = json.loads((container.attrs.get("Config", {}).get("Labels") or {})
                           .get(_BACKUP_NETS_LABEL) or "{}")
    except Exception:
        return
    if not specs:
        return
    try:
        container.reload()
    except Exception:
        pass
    attached = (container.attrs.get("NetworkSettings") or {}).get("Networks") or {}
    for net, spec in specs.items():
        if net in ("host", "none") or net.startswith("container:"):
            continue
        try:
            if net in attached:
                client.api.disconnect_container_from_network(container.id, net, force=True)
            client.api.connect_container_to_network(container.id, net, **_endpoint_kwargs(spec))
        except Exception as e:
            emit(f"  Could not reconnect the backup to network '{net}': {e}")


def _human_size(n: float) -> str:
    n = float(n or 0)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:.0f}{unit}" if unit == "B" else f"{n:.2f}{unit}"
        n /= 1024
    return f"{n:.2f}TB"


def _cleanup_old_image(client, old_image_id: str | None, new_image_id: str | None,
                       emit=print) -> None:
    """Remove a superseded image after an update (issue #13, opt-in via
    Settings). Only ever touches the specific image the just-updated container
    used to run — never a blanket prune. Silently does nothing if the image is
    still referenced by any container (e.g. shared by another service, or a
    kept `_old` backup), so this is always safe to call speculatively.
    """
    if not old_image_id or old_image_id == new_image_id:
        return
    try:
        if client.containers.list(all=True, filters={"ancestor": old_image_id}):
            return  # still in use (e.g. a kept backup) — leave it alone
        size = client.images.get(old_image_id).attrs.get("Size", 0)
        client.images.remove(old_image_id, force=False)
        emit(f"▶ Removed superseded image ({_human_size(size)} freed).")
    except docker.errors.ImageNotFound:
        pass
    except Exception as e:
        emit(f"  (old image not removed: {e})")


def _sweep_backups(client, rollbacks: dict, host_id: str, cleanup_images: bool,
                   log=print) -> list[str]:
    """Retire kept backups on one host. Returns the names whose rollback entry
    should be dropped from that host's state.

    - `{name}_old` already gone → the entry is stale; drop it.
    - Past `expires_at` → remove `{name}_old` (and its image, if cleanup is on).
    - Held *only* because a healthcheck hadn't passed yet (retention off,
      `reason == "health"`) and the replacement now reports `healthy` → release
      it now rather than at expiry. The update polls for ~4s and almost no
      healthcheck passes that fast, so without this every container with a
      HEALTHCHECK kept an unwanted backup for the full window (issue #28).
      An `unhealthy` replacement keeps its backup — that is exactly when it's
      needed.

    Containers with an operation in flight are skipped: a rollback may be
    promoting that very `_old` container.
    """
    tag = "local" if host_id == "local" else host_id
    now_iso = datetime.datetime.utcnow().isoformat() + "Z"
    drop = []
    for name, rb in list(rollbacks.items()):
        key = _container_key(name, host_id)
        with _logs_lock:
            if key in _update_running:
                continue
            _update_running.add(key)
        try:
            try:
                old_c = client.containers.get(_backup_name(name, rb))
            except docker.errors.NotFound:
                log(f"[cleanup:{tag}] Purging stale rollback (no {name}_old): {name}")
                drop.append(name)
                continue
            except Exception:
                continue  # transient error — never purge on a guess

            if not _verified_backup(old_c, name, rb):
                log(f"[cleanup:{tag}] Cannot verify {name}_old; leaving it for manual review")
                continue
            expired = rb.get("expires_at", "") <= now_iso
            released = False
            if not expired and rb.get("reason") == "health":
                try:
                    live = client.containers.get(name)
                    health = (((live.attrs.get("State") or {}).get("Health") or {})
                              .get("Status") or "").lower()
                    released = health == "healthy"
                except Exception:
                    released = False
            if not (expired or released):
                continue
            try:
                image_id = old_c.image.id
                old_c.remove()
                why = "expired" if expired else "replacement is now healthy"
                log(f"[cleanup:{tag}] Removed backup {name}_old ({why})")
                drop.append(name)
                if cleanup_images:
                    _cleanup_old_image(client, image_id, None, log)
            except Exception as e:
                log(f"[cleanup:{tag}] Error removing {name}_old: {e}")
        finally:
            _release_operation(key)
    return drop


def sweep_local_backups() -> None:
    """Retire kept backups on the local host — expired, stale, or held only for
    a healthcheck that has since passed. See _sweep_backups for the rules."""
    with _state_lock:
        state = load_state()
    try:
        records = {name: rb for name, rb in state.get("rollbacks", {}).items()
                   if name not in state.get("pending_operations", {})}
        drop = _sweep_backups(docker.from_env(), records, "local",
                              state.get("cleanup_images", False))
    except Exception as e:
        print(f"[cleanup] Docker unavailable: {e}")
        return
    if drop:
        with _state_lock:
            state = load_state()
            for name in drop:
                if state.get("rollbacks", {}).get(name) == records.get(name):
                    state.get("rollbacks", {}).pop(name, None)
            save_state(state)


def sweep_all_backups() -> None:
    """Timer entry point. /api/status sweeps the local host too, but only while
    someone has the dashboard open — on a headless install, a backup waiting on
    a healthcheck would otherwise sit there until the next page load."""
    sweep_local_backups()
    sweep_remote_backups()


def sweep_remote_backups() -> None:
    """Expire backups on remote hosts (issue #28).

    The sweep in /api/status only ever touched the local daemon and local
    state, so a backup made on a remote host was never expired, never shown,
    and never cleaned up — it lingered until someone deleted it by hand, which
    in turn orphaned its image. Runs on a timer rather than from /api/status,
    which the UI polls every few seconds: a remote host is usually SSH, and
    opening a connection per poll per host is not acceptable. Hosts with no
    kept backups are skipped without connecting at all.
    """
    with _state_lock:
        cleanup_images = load_state().get("cleanup_images", False)
    for host in load_hosts():
        host_id = host["id"]
        if not load_host_state(host_id).get("rollbacks"):
            continue
        try:
            client = get_docker_client(host.get("url"))
            client.ping()
        except Exception as e:
            print(f"[cleanup:{host_id}] unreachable, backup sweep skipped: {e}")
            continue
        records = load_host_state(host_id).get("rollbacks", {})
        drop = _sweep_backups(client, records, host_id, cleanup_images)
        if drop:
            with _state_lock:
                hs = load_host_state(host_id)
                for name in drop:
                    if hs.get("rollbacks", {}).get(name) == records.get(name):
                        hs.setdefault("rollbacks", {}).pop(name, None)
                save_host_state(host_id, hs)


def _is_own_container(container) -> bool:
    """True if this container is docker-updater itself (never restart it)."""
    try:
        cid = container.id or ""
        if _OWN_CONTAINER_ID and (cid == _OWN_CONTAINER_ID
                                  or cid.startswith(_OWN_CONTAINER_ID)):
            return True
        h = (container.attrs.get("Config") or {}).get("Hostname")
        return bool(_OWN_HOSTNAME and h == _OWN_HOSTNAME)
    except Exception:
        return False


def _schedule_stack_restart(client, host_id: str, project: str,
                            trigger_name: str, emit) -> None:
    """After a compose-stack member is updated, restart the OTHER members so they
    pick up the recreated container's new IP/DNS (issue #12). Debounced per stack:
    each update (re)starts a short timer, so a bulk update of several members only
    restarts the untouched siblings once, after the updates settle."""
    key = f"{host_id}:{project}"
    with _stack_lock:
        _stack_updated.setdefault(key, set()).add(trigger_name)
        old = _stack_timers.get(key)
        if old:
            old.cancel()
        timer = threading.Timer(STACK_RESTART_QUIET, _do_stack_restart,
                                args=(client, host_id, project, key))
        timer.daemon = True
        _stack_timers[key] = timer
        timer.start()
    emit(f"↻ Stack '{project}': other members will be restarted in "
         f"{STACK_RESTART_QUIET}s so they pick up the new container.")


def _do_stack_restart(client, host_id: str, project: str, key: str) -> None:
    with _stack_lock:
        _stack_timers.pop(key, None)
        updated = _stack_updated.pop(key, set())
    try:
        targets = []
        for c in client.containers.list():
            if _is_helper_container(c.name) or c.name in updated:
                continue
            if (c.labels or {}).get("com.docker.compose.project") != project:
                continue
            if _container_key(c.name, host_id) in _update_running:
                continue  # a member that's mid-update will start fresh anyway
            if host_id == "local" and _is_own_container(c):
                continue  # never restart docker-updater itself
            targets.append(c)
        if not targets:
            print(f"[stack-restart:{host_id}] {project}: no other members to restart",
                  flush=True)
            return
        print(f"[stack-restart:{host_id}] {project}: restarting "
              f"{', '.join(t.name for t in targets)}", flush=True)
        for c in targets:
            try:
                c.restart(timeout=30)
            except Exception as e:
                print(f"[stack-restart:{host_id}] {c.name} restart failed: {e}",
                      flush=True)
    except Exception as e:
        print(f"[stack-restart:{host_id}] {project}: enumerate failed: {e}", flush=True)


def _mark_current(store: dict, name: str) -> None:
    """A successful update pulled the tag, so the container now matches it. The
    entry is updated, not dropped: dropping it showed the container as unchecked
    until the next scan, and made a remote one vanish (issue #28).

    A deferral was about the update just installed, so it goes too: left in place
    it kept the container under Deferred and silenced newer updates."""
    (store.get("deferred") or {}).pop(name, None)
    entry = (store.get("available") or {}).get(name)
    if not entry:
        return
    entry["has_update"] = False
    if entry.get("remote_digest"):
        entry.pop("unchecked_reason", None)
        entry["local_digest"] = entry["remote_digest"]
        entry["checked_at"] = datetime.datetime.utcnow().isoformat() + "Z"
        for k in ("remote_size", "download_size", "layers_total", "layers_present"):
            entry[k] = None


def _mark_rolled_back(store: dict, name: str) -> None:
    """The container runs its older image again, so the last result no longer
    describes it. The next check does."""
    entry = (store.get("available") or {}).get(name)
    if not entry:
        return
    entry.update(has_update=False, unchecked_reason="rolled_back", checked_at=None,
                 download_size=None)


def _helper_write_state(name: str, history_entry: dict, rollback_entry: dict | None) -> None:
    """Write history + rollback entry to state.json from the self-update helper.
    Only meaningful when /app/data is mounted in the helper container."""
    if not os.path.exists(DATA_DIR):
        print("[self-update-helper] /app/data not mounted — skipping state.json update")
        return
    try:
        state = load_state()
        # A failed self-update restored the old container: its result still holds.
        if history_entry.get("status") == "success":
            _mark_current(state, name)
            state.get("pending_operations", {}).pop(name, None)
        state.setdefault("history", []).insert(0, history_entry)
        state["history"] = state["history"][:50]
        if rollback_entry:
            state.setdefault("rollbacks", {})[name] = rollback_entry
        else:
            state.setdefault("rollbacks", {}).pop(name, None)
        save_state(state)
        print("[self-update-helper] state.json updated.")
    except Exception as e:
        print(f"[self-update-helper] Failed to update state.json: {e}")


def _helper_reserve_backup(name: str, hours: int, policy: dict, container_id: str,
                           backup_name=None) -> None:
    """Keep the fallback visible while a replacement updater is starting."""
    if not os.path.exists(DATA_DIR):
        return
    try:
        state = load_state()
        state.setdefault("rollbacks", {})[name] = {
            "backed_up_at": datetime.datetime.utcnow().isoformat() + "Z",
            "expires_at": (datetime.datetime.utcnow()
                           + datetime.timedelta(hours=max(1, hours))).isoformat() + "Z",
            "restart_policy": policy, "container_id": container_id,
            "backup_name": backup_name or f"{name}_old",
        }
        save_state(state)
        print(f"[self-update-helper] Recorded '{name}_old' before verification.")
    except Exception as e:
        print(f"[self-update-helper] Could not reserve backup: {e}")


def _helper_drop_clone(clone) -> None:
    if clone is not None:
        try:
            clone.remove()
        except Exception as exc:
            print(f"[self-update-helper] Could not remove unused copy: {exc}")


def _arm_helper_recovery(client, name, marker):
    """A separate short-lived container can restore the updater if its helper dies."""
    helper = client.containers.get(socket.gethostname())
    marker["helper_id"] = helper.id
    volumes = {"/var/run/docker.sock": {"bind": "/var/run/docker.sock", "mode": "rw"}}
    for mount in helper.attrs.get("Mounts", []):
        if mount.get("Destination") == DATA_DIR:
            volumes[mount.get("Name") or mount["Source"]] = {"bind": DATA_DIR, "mode": "rw"}
            break
    watch = {"name": name, "marker": marker, "shared": len(volumes) > 1}
    client.containers.run(helper.attrs["Image"], detach=True, remove=True, volumes=volumes,
                          network_mode="none", environment={
                              "DOCKER_UPDATER_RECOVERY": json.dumps(watch)})


def _helper_alive(client, marker):
    helper_id = marker.get("helper_id")
    if not helper_id:
        return False
    try:
        return client.containers.get(helper_id).status not in ("exited", "dead", "removing")
    except docker.errors.NotFound:
        return False


def _watch_helper(client, watch):
    name, marker = watch["name"], watch["marker"]
    while _helper_alive(client, marker):
        time.sleep(2)
    if watch["shared"]:
        current = load_state().get("pending_operations", {}).get(name)
        if not current or current.get("operation") != marker["operation"]:
            return  # Helper already committed or rolled back.
    else:
        active = _find_container(client, name)
        if active is not None and active.status == "running":
            return
    _recover_operation(client, name, marker, persist=watch["shared"])


def _run_self_update_helper(*, supervised=False) -> None:
    """Called when DOCKER_UPDATER_SELF_UPDATE_SPEC_B64 is set in the environment.

    Runs inside a temporary helper container spawned by apply_update. Waits for
    the old container to finish, renames it to {name}_old (rollback point),
    recreates it from the new image, verifies it started, and auto-rolls back
    if the new container exits immediately.
    """
    spec_b64 = os.environ.get("DOCKER_UPDATER_SELF_UPDATE_SPEC_B64", "")
    if not spec_b64:
        print("[self-update-helper] ERROR: spec env var not set")
        return

    try:
        spec = json.loads(base64.b64decode(spec_b64))
    except Exception as e:
        print(f"[self-update-helper] Failed to decode spec: {e}")
        return

    name           = spec["name"]
    image_name     = spec["image"]
    cfg            = spec["cfg"]
    hcfg           = spec["hcfg"]
    full_nets      = spec["full_nets"]
    backup_enabled = spec.get("backup_enabled", False)
    backup_hours   = int(spec.get("backup_hours", 24))
    cleanup_images = spec.get("cleanup_images", False)
    old_image_id   = spec.get("old_image_id")
    clone_name     = spec.get("backup_clone")
    orig_policy    = hcfg.get("RestartPolicy", {"Name": "unless-stopped"})
    old_name       = f"{name}_old"

    print(f"[self-update-helper] Waiting 10s for {name} to exit...")
    time.sleep(10)

    client = get_docker_client()

    # A handoff cut short by a Docker or host restart can leave its record behind.
    # An older release has no screen to clear it, so it would block every later
    # upgrade. Once its helper is gone, settle it before starting a new one.
    with _state_lock:
        stale = load_state().get("pending_operations", {}).get(name)
    if stale and stale.get("self_update"):
        try:
            current = client.containers.get(name)
            if not _helper_alive(client, stale):
                if current.id == stale["id"]:
                    _recover_operation(client, name, stale)
                else:
                    _finish_recovery(name, stale)   # recreated by hand since
                print("[self-update-helper] Cleared the record of an earlier, cut-short upgrade.")
        except Exception as exc:
            print(f"[self-update-helper] Could not clear the earlier handoff: {exc}")

    prior = spec.get("previous_backup")
    if os.path.exists(DATA_DIR):
        prior = _rollbacks_for_host("local").get(name, prior)
    cutover = None
    clone = None
    if clone_name:
        try:
            candidate = client.containers.get(clone_name)
            if ((candidate.labels or {}).get(_BACKUP_OF_LABEL) == name
                    and candidate.status in ("created", "exited")
                    and candidate.id == spec.get("backup_clone_id", candidate.id)):
                clone = candidate
        except docker.errors.NotFound:
            pass
    print(f"[self-update-helper] Recreating {name} with {image_name}...")
    new_c = None
    dependents, previous_id = {}, ""

    def note(line: str) -> None:
        print(f"[self-update-helper] {line}")
    try:
        old_container = client.containers.get(name)
        if old_container.id != spec.get("container_id", old_container.id):
            raise RuntimeError("Updater identity changed before handoff")
        hcfg = _keep_anonymous_volumes({"HostConfig": hcfg,
                                        "Mounts": old_container.attrs.get("Mounts")})
        network_mode = hcfg.get("NetworkMode", "bridge")
        hc = client.api.create_host_config(
            binds=hcfg.get("Binds") or [],
            mounts=_mounts_from_hcfg(hcfg),
            port_bindings=hcfg.get("PortBindings") or {},
            network_mode=network_mode,
            restart_policy=orig_policy,
            cap_add=hcfg.get("CapAdd"), cap_drop=hcfg.get("CapDrop"),
            privileged=hcfg.get("Privileged", False),
            security_opt=hcfg.get("SecurityOpt"), devices=hcfg.get("Devices"),
            extra_hosts=hcfg.get("ExtraHosts"), dns=hcfg.get("Dns"),
            dns_search=hcfg.get("DnsSearch"), volumes_from=hcfg.get("VolumesFrom"),
            pid_mode=hcfg.get("PidMode") or "", ipc_mode=hcfg.get("IpcMode") or "",
            tmpfs=hcfg.get("Tmpfs"),
        )
        _carry_over_hostconfig(hc, hcfg)

        simple_net_name = next(iter(full_nets), None)
        simple_nc = None
        if simple_net_name:
            simple_nc = client.api.create_networking_config({
                simple_net_name: client.api.create_endpoint_config(
                    **_endpoint_kwargs(full_nets[simple_net_name]))
            })
        previous_id = old_container.id
        dependents = _namespace_dependents(client, name, previous_id, note)
        cutover = _Cutover(client, name, old_container, prior, print, track=True)
        cutover.supervised = supervised
        cutover.begin(self_update=True)
        old_name = cutover.park

        new_c = client.api.create_container(
            image=image_name, name=name,
            user=cfg.get("User", ""),
            detach=True, environment=cfg.get("Env"), command=cfg.get("Cmd"),
            entrypoint=cfg.get("Entrypoint"), labels=cutover.labels(cfg),
            volumes=list((cfg.get("Volumes") or {}).keys()) or None,
            working_dir=cfg.get("WorkingDir", ""),
            host_config=hc, networking_config=simple_nc,
            **_identity_kwargs(cfg, network_mode),
            **_container_extras(cfg, spec.get("healthcheck")),
        )

        if network_mode != "host" and len(full_nets) > 1:
            for net_name, net_info in full_nets.items():
                if net_name == simple_net_name:
                    continue
                client.api.connect_container_to_network(
                    new_c["Id"], net_name, **_endpoint_kwargs(net_info))

        # Publish the fallback identity before the replacement reads state.
        _helper_reserve_backup(name, backup_hours, orig_policy, old_container.id, old_name)

        client.api.start(new_c["Id"])
        # Same rule as a normal update: `restarting` is a crash loop, not
        # success, and an unproven replacement must keep its fallback.
        ok, health_ok, why = _container_is_up(client, name)
        if not ok:
            raise RuntimeError(f"new container did not stay up: {why}")
        started = client.containers.get(name)
        if started.id != new_c["Id"]:
            raise RuntimeError("Replacement identity changed during verification")

        # ── Success ───────────────────────────────────────────────────────────
        print(f"[self-update-helper] {name} is up ({why}).")
        now_iso = datetime.datetime.utcnow().isoformat() + "Z"
        backup_id = old_container.id
        if clone is not None and (backup_enabled or not health_ok):
            try:
                if _promote_backup_clone(client, clone, old_container, name,
                                         lambda m: print(f"[self-update-helper] {m}"), target=old_name):
                    backup_id = clone.id
                    clone = None
            except Exception as e:
                print(f"[self-update-helper] Compose-safe backup swap failed: {e}")
        if backup_enabled or not health_ok:
            expires_iso = (
                datetime.datetime.utcnow() + datetime.timedelta(hours=backup_hours)
            ).isoformat() + "Z"
            rollback_entry: dict | None = {
                "backed_up_at": now_iso, "expires_at": expires_iso,
                "restart_policy": orig_policy, "container_id": backup_id, "backup_name": old_name,
                "reason": "retention" if backup_enabled else "health",
            }
            if backup_enabled:
                print(f"[self-update-helper] Backup kept for {backup_hours}h.")
            else:
                print(f"[self-update-helper] {why} — keeping {old_name} as a "
                      f"backup for {backup_hours}h.")
        else:
            rollback_entry = prior if old_name != f"{name}_old" and prior and not prior.get("container_id") else None
            if old_container is not None:
                try:
                    old_container.remove()
                    print(f"[self-update-helper] Removed {old_name}.")
                except Exception as e:
                    print(f"[self-update-helper] Could not remove {old_name}: {e}")
            # Remove our own superseded image (issue #13). The normal update
            # path does this inline, but a self-update hands off to this helper
            # after the old process is gone — so without this, docker-updater
            # was the one container that always left its old image behind.
            if cleanup_images:
                _cleanup_old_image(client, old_image_id, started.attrs.get("Image"),
                                   lambda m: print(f"[self-update-helper] {m}"))

        history_entry = {
            "container": name, "image": image_name,
            "updated_at": now_iso, "status": "success", "host_id": "local",
        }
        _helper_write_state(name, history_entry, rollback_entry)
        cutover.marked = False  # Never roll back a verified replacement during cleanup.
        cutover.commit()
        _helper_drop_clone(clone)
        _rejoin_dependents(client, "local", name, dependents, previous_id, new_c["Id"], note)

    except Exception as recreate_err:
        # ── Failure: roll back to _old ────────────────────────────────────────
        print(f"[self-update-helper] Recreation failed: {recreate_err}")
        touched = cutover is not None and cutover.stopping
        if touched:
            print(f"[self-update-helper] Rolling back to previous container...")
        if cutover is not None:
            try:
                cutover.restore(new_c)
                print("[self-update-helper] Rollback successful — previous container restored."
                      if touched else f"[self-update-helper] {name} was not stopped or changed.")
                if touched:
                    _rejoin_dependents(client, "local", name, dependents,
                                       previous_id, previous_id, note)
            except Exception as rb_err:
                print(f"[self-update-helper] Rollback also failed: {rb_err}")

        now_iso = datetime.datetime.utcnow().isoformat() + "Z"
        history_entry = {
            "container": name, "image": image_name,
            "updated_at": now_iso,
            "status": f"error: {recreate_err}", "host_id": "local",
        }
        _helper_write_state(name, history_entry, prior)
        _helper_drop_clone(clone)


def _log_path(name: str, host_id: str = "local") -> str:
    """Return the filesystem path for a container's persisted update log."""
    prefix = f"{host_id}__{name}" if host_id != "local" else name
    safe   = re.sub(r"[^a-zA-Z0-9._-]", "_", prefix)
    return os.path.join(LOG_DIR, f"{safe}.log")


def _persist_log(key: str, name: str, host_id: str) -> None:
    """Write the in-memory update log for *key* to disk (best-effort)."""
    try:
        os.makedirs(LOG_DIR, exist_ok=True)
        with _logs_lock:
            lines = list(_update_logs.get(key, []))
        with open(_log_path(name, host_id), "w") as fh:
            fh.write("\n".join(lines))
    except Exception:
        pass


# ── Notifications ─────────────────────────────────────────────────────────────

def get_effective_notify_url() -> str:
    if NOTIFY_URL:
        return NOTIFY_URL
    with _state_lock:
        state = load_state()
        if not state.get("notify_url"):
            topic = f"du-{secrets.token_hex(4)}"
            state["notify_url"] = f"ntfy://ntfy.sh/{topic}"
            save_state(state)
            print(f"[notify] Auto-generated private topic: ntfy.sh/{topic}")
        return state["notify_url"]


def get_notify_info() -> dict | None:
    url = get_effective_notify_url()
    if not url or not url.startswith("ntfy://"):
        return None
    subscribe = url.replace("ntfy://", "")
    return {"subscribe": subscribe, "auto": not bool(NOTIFY_URL)}


def send_notification(title: str, body: str) -> bool:
    """Send a push notification. Returns True only if it was handed to Apprise,
    so callers that track "already told the user" don't record a send that
    never happened."""
    url = get_effective_notify_url()
    if not url:
        return False
    try:
        a = apprise.Apprise()
        a.add(url)
        ok = a.notify(title=title, body=body)
        print(f"[notify] Sent: {title!r}")
        return True if ok is None else bool(ok)
    except Exception as e:
        print(f"[notify] Failed: {e}")
        return False



# ── UI language (notifications) ─────────────────────────────────────────────

_I18N_MESSAGES: dict | None = None


def _load_i18n_messages() -> dict:
    global _I18N_MESSAGES
    if _I18N_MESSAGES is not None:
        return _I18N_MESSAGES
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static", "i18n_messages.json")
    # Build into a local first: assigning the Optional global inside try/except
    # leaves a type checker unable to prove the return is non-None.
    try:
        with open(path, "r", encoding="utf-8") as f:
            messages = json.load(f)
    except Exception as e:
        print(f"[i18n] Could not load messages: {e}")
        messages = {"en": {}, "zh-CN": {}, "de": {}}
    _I18N_MESSAGES = messages
    return messages


_UI_LANGS = ("en", "zh-CN", "de")


def get_ui_lang() -> str:
    """Language for server-side strings (push notifications)."""
    with _state_lock:
        state = load_state()
    lang = state.get("ui_language") or state.get("client_lang") or "en"
    if isinstance(lang, str):
        low = lang.lower()
        if low.startswith("zh"):
            return "zh-CN"
        # German is offered only once its block of strings is filled in.
        if low.startswith("de") and _load_i18n_messages().get("de"):
            return "de"
    return "en"


def ui_t(key: str, **kwargs) -> str:
    msgs = _load_i18n_messages()
    lang = get_ui_lang()
    pack = msgs.get(lang) or msgs.get("en") or {}
    s = pack.get(key) or (msgs.get("en") or {}).get(key) or key
    if kwargs:
        try:
            for k, v in kwargs.items():
                s = s.replace("{" + k + "}", str(v))
        except Exception:
            pass
    return s


def _const_eq(a: str, b: str) -> bool:
    """Length-safe constant-time string compare."""
    ab, bb = a.encode("utf-8"), b.encode("utf-8")
    if len(ab) != len(bb):
        hmac.compare_digest(ab, ab)
        return False
    return hmac.compare_digest(ab, bb)


# ── Registry helpers ──────────────────────────────────────────────────────────

MANIFEST_ACCEPT = ", ".join([
    "application/vnd.docker.distribution.manifest.list.v2+json",
    "application/vnd.docker.distribution.manifest.v2+json",
    "application/vnd.oci.image.index.v1+json",
    "application/vnd.oci.image.manifest.v1+json",
])


# Only registry-1.docker.io serves the Registry v2 API; the other spellings are
# how people write Docker Hub in image references and must be normalised to it.
_DOCKERHUB_API_HOST = "registry-1.docker.io"
_DOCKERHUB_ALIASES = ("docker.io", "index.docker.io", "registry.hub.docker.com",
                      _DOCKERHUB_API_HOST)


def parse_image(image_name: str) -> tuple[str, str, str]:
    tag = "latest"
    name = image_name
    last_slash = image_name.rfind("/")
    last_colon = image_name.rfind(":")
    if last_colon > last_slash:
        name, tag = image_name[:last_colon], image_name[last_colon + 1:]
    parts = name.split("/")
    first = parts[0]
    if "." in first or ":" in first or first == "localhost":
        registry = first
        repo = "/".join(parts[1:])
    else:
        registry = _DOCKERHUB_API_HOST
        repo = name
    # Docker Hub can be written several ways, but only registry-1.docker.io
    # serves the v2 API — `docker.io/...` (as Compose files often spell it)
    # would 404 and the container was then dropped from the list entirely
    # rather than reported (issue #19). Official images also need the implicit
    # `library/` namespace, whichever spelling was used.
    if registry.lower() in _DOCKERHUB_ALIASES:
        registry = _DOCKERHUB_API_HOST
    if registry == _DOCKERHUB_API_HOST and "/" not in repo:
        repo = f"library/{repo}"
    return registry, repo, tag


def _digest_from_ref(ref: str | None) -> str | None:
    if not ref:
        return None
    return ref.split("@", 1)[-1]


def _docker_repo_candidates(registry: str, repo: str) -> set[str]:
    candidates = {repo, f"{registry}/{repo}"}
    if registry == "registry-1.docker.io":
        candidates.add(f"docker.io/{repo}")
        if repo.startswith("library/"):
            short = repo.split("/", 1)[1]
            candidates.update({
                short,
                f"docker.io/{short}",
                f"registry-1.docker.io/{short}",
            })
    return candidates


def _manifest_matches_platform(manifest: dict, platform: dict | None) -> bool:
    if not platform:
        return False
    candidate = manifest.get("platform") or {}
    if candidate.get("os") == "unknown" or candidate.get("architecture") == "unknown":
        return False
    for key in ("os", "architecture"):
        wanted = platform.get(key)
        if wanted and candidate.get(key) != wanted:
            return False
    wanted_variant = platform.get("variant")
    if wanted_variant and candidate.get("variant") != wanted_variant:
        return False
    return True


def _registry_credentials(registry: str | None) -> tuple[str, str] | None:
    """Credentials to authenticate a registry token request, if configured.

    Only Docker Hub today — that's where the anonymous rate limit actually
    bites, because a digest check costs one manifest request per container per
    check (issue #17). Structured so other registries can be added without
    touching the callers.
    """
    if registry and registry.lower() in _DOCKERHUB_ALIASES:
        if DOCKERHUB_USERNAME and DOCKERHUB_TOKEN:
            return DOCKERHUB_USERNAME, DOCKERHUB_TOKEN
    return None


def _token_from_challenge(www_auth: str, registry: str | None = None) -> str | None:
    params: dict[str, str] = {}
    for m in re.finditer(r'(\w+)="([^"]*)"', www_auth):
        params[m.group(1)] = m.group(2)
    realm = params.pop("realm", None)
    if not realm:
        return None
    # Presenting credentials here is what raises the rate limit: the registry
    # issues a token tied to the account rather than to the caller's IP.
    creds = _registry_credentials(registry)
    try:
        r = requests.get(realm, params=params, timeout=10, auth=creds)
        if r.status_code in (401, 403) and creds:
            print(f"[registry] {registry}: credentials rejected ({r.status_code}) "
                  f"— falling back to anonymous access")
            r = requests.get(realm, params=params, timeout=10)
        data = r.json()
        return data.get("token") or data.get("access_token")
    except Exception:
        return None


_rate_limit_seen: dict[str, str] = {}


def _note_rate_limit(registry: str, response) -> None:
    """Record the registry's advertised rate limit, if it sends one.

    Docker Hub returns RateLimit-Limit / RateLimit-Remaining on manifest
    requests. Surfacing it is the difference between "checks mysteriously stop
    working" and "you have 4 pulls left" (issue #17). Logged only when the
    remaining count changes bucket, so it doesn't spam every check.
    """
    try:
        remaining = response.headers.get("RateLimit-Remaining")
        limit = response.headers.get("RateLimit-Limit")
        if not remaining:
            return
        # Values look like "76;w=21600" — the count is before the semicolon.
        left = remaining.split(";")[0].strip()
        total = (limit or "").split(";")[0].strip()
        summary = f"{left}/{total}" if total else left
        _rate_limit_seen[registry] = summary
        if left.isdigit() and int(left) <= 10:
            print(f"[registry] {registry}: only {summary} manifest requests left "
                  f"in this window")
    except Exception:
        pass


# Why the last registry lookup for an image gave nothing, so the dashboard can say
# more than "Not Checked".
_lookup_failures: dict[str, str] = {}


def _is_digest_pinned(image_name: str | None) -> bool:
    """`repo@sha256:...` names one exact image, so there is no newer one to find."""
    return "@" in (image_name or "")


def get_remote_digest(
    image_name: str,
    local_digest: str | None = None,
    local_image_id: str | None = None,
    local_platform: dict | None = None,
) -> str | None:
    _lookup_failures.pop(image_name, None)
    try:
        registry, repo, tag = parse_image(image_name)
        url = f"https://{registry}/v2/{repo}/manifests/{tag}"
        headers = {"Accept": MANIFEST_ACCEPT}
        r = requests.head(url, headers=headers, timeout=10, allow_redirects=True)
        if r.status_code == 401:
            token = _token_from_challenge(r.headers.get("WWW-Authenticate", ""), registry)
            if token:
                headers["Authorization"] = f"Bearer {token}"
                r = requests.head(url, headers=headers, timeout=10, allow_redirects=True)
        if r.status_code == 405:
            r = requests.get(url, headers=headers, timeout=10, allow_redirects=True)
        _note_rate_limit(registry, r)
        if r.status_code == 429:
            _lookup_failures[image_name] = "rate_limited"
            print(f"[registry] {registry}: rate limited (HTTP 429) checking "
                  f"{image_name}. Set DOCKERHUB_USERNAME/DOCKERHUB_TOKEN to "
                  f"authenticate and raise the limit.")
            return None
        if r.status_code == 200:
            remote = r.headers.get("Docker-Content-Digest")
            ct = r.headers.get("Content-Type", "")
            if (remote and local_digest and remote != local_digest
                    and ("manifest.list" in ct or "image.index" in ct)):
                try:
                    body = requests.get(url, headers=headers, timeout=10, allow_redirects=True).json()
                    manifests = body.get("manifests", [])
                    platform_digests = {m.get("digest") for m in manifests}
                    if local_digest in platform_digests:
                        return local_digest
                    if local_image_id and local_platform:
                        platform_manifest = next(
                            (m for m in manifests if _manifest_matches_platform(m, local_platform)),
                            None,
                        )
                        platform_digest = (platform_manifest or {}).get("digest")
                        if platform_digest:
                            manifest_url = f"https://{registry}/v2/{repo}/manifests/{platform_digest}"
                            manifest = requests.get(
                                manifest_url, headers=headers, timeout=10, allow_redirects=True,
                            ).json()
                            remote_image_id = (manifest.get("config") or {}).get("digest")
                            if remote_image_id == local_image_id:
                                return local_digest
                except Exception:
                    pass
            return remote
        if r.status_code in (401, 403, 404):
            _lookup_failures[image_name] = "not_found"
    except Exception as e:
        print(f"[checker] registry error for {image_name}: {e}")
    return None


def _fetch_platform_manifest_ctx(
    image_name: str, local_platform: dict | None = None
) -> tuple[dict | None, str | None, str | None, str | None]:
    """Like `_fetch_platform_manifest`, but also return the (registry, repo,
    token) used to fetch it, so callers can pull sibling blobs (e.g. the image
    config) on the same authorization. Returns (manifest, registry, repo, token)."""
    try:
        registry, repo, tag = parse_image(image_name)
        headers = {"Accept": MANIFEST_ACCEPT}
        url = f"https://{registry}/v2/{repo}/manifests/{tag}"
        token = None
        r = requests.get(url, headers=headers, timeout=10, allow_redirects=True)
        if r.status_code == 401:
            token = _token_from_challenge(r.headers.get("WWW-Authenticate", ""), registry)
            if token:
                headers["Authorization"] = f"Bearer {token}"
                r = requests.get(url, headers=headers, timeout=10, allow_redirects=True)
        _note_rate_limit(registry, r)
        if r.status_code != 200:
            return None, registry, repo, token
        body = r.json()
        if body.get("manifests"):  # manifest list — descend to our platform
            match = next(
                (m for m in body["manifests"]
                 if _manifest_matches_platform(m, local_platform)),
                None,
            )
            digest = (match or {}).get("digest")
            if not digest:
                return None, registry, repo, token
            r = requests.get(f"https://{registry}/v2/{repo}/manifests/{digest}",
                             headers=headers, timeout=10, allow_redirects=True)
            if r.status_code != 200:
                return None, registry, repo, token
            body = r.json()
        return body, registry, repo, token
    except Exception as e:
        print(f"[checker] registry error fetching manifest for {image_name}: {e}")
    return None, None, None, None


def _fetch_platform_manifest(image_name: str, local_platform: dict | None = None) -> dict | None:
    """Return the single-platform image manifest for `image_name` — descending
    through a manifest list / OCI index to the platform we're running on."""
    return _fetch_platform_manifest_ctx(image_name, local_platform)[0]


def _fetch_config_diff_ids(
    registry: str, repo: str, manifest: dict, token: str | None = None
) -> list[str] | None:
    """Fetch the image config blob and return its rootfs.diff_ids — the
    uncompressed layer digests, in the same order as the manifest's `layers`.
    These are the values Docker stores as a local image's RootFS.Layers, so
    they can be compared directly to decide which layers are already present."""
    cfg_digest = (manifest.get("config") or {}).get("digest")
    if not cfg_digest:
        return None
    try:
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        r = requests.get(f"https://{registry}/v2/{repo}/blobs/{cfg_digest}",
                         headers=headers, timeout=10, allow_redirects=True)
        if r.status_code != 200:
            return None
        return ((r.json().get("rootfs") or {}).get("diff_ids")) or None
    except Exception as e:
        print(f"[checker] registry error fetching config for {repo}: {e}")
        return None


def _manifest_download_size(manifest: dict | None) -> int | None:
    """Compressed bytes a pull of this manifest transfers: config + every layer.
    Not comparable with the on-disk `Size` of a local image, which is
    uncompressed — the two are shown side by side but labelled differently."""
    if not manifest:
        return None
    try:
        total = int((manifest.get("config") or {}).get("size") or 0)
        for layer in manifest.get("layers") or []:
            total += int(layer.get("size") or 0)
        return total or None
    except Exception:
        return None


def get_remote_image_id(image_name: str, local_platform: dict | None = None) -> str | None:
    """Return the registry's image *ID* — the manifest's config digest — for the
    platform we're running on.

    Needed when the local image carries no RepoDigests to compare against. A
    config digest is exactly the value Docker reports as an image's Id, so a
    stale container is still detectable without one (issue #23).
    """
    manifest = _fetch_platform_manifest(image_name, local_platform)
    return ((manifest or {}).get("config") or {}).get("digest")


def get_remote_image_size(image_name: str, local_platform: dict | None = None) -> int | None:
    """Download size of the registry's current image for our platform (#24)."""
    return _manifest_download_size(_fetch_platform_manifest(image_name, local_platform))


def get_remote_download_analysis(
    image_name: str,
    local_platform: dict | None = None,
    local_diff_ids: set[str] | None = None,
) -> dict | None:
    """Split the pending pull into bytes that must actually be downloaded versus
    layers already present locally.

    The manifest lists each layer's compressed size keyed by its *compressed*
    digest; the config lists the *uncompressed* diff_ids in the same order. A
    layer whose diff_id is already among `local_diff_ids` is one Docker reports
    as "Already exists" and does not transfer. Returns total_size (full
    compressed pull), download_size (only the missing layers), layers_total and
    layers_present — or None if the manifest can't be read. download_size /
    layers_present are None when the breakdown can't be computed."""
    manifest, registry, repo, token = _fetch_platform_manifest_ctx(image_name, local_platform)
    if not manifest or not registry or not repo:
        return None
    layers = manifest.get("layers") or []
    result = {
        "total_size": _manifest_download_size(manifest),
        "download_size": None,
        "layers_total": len(layers) or None,
        "layers_present": None,
    }
    if not layers or local_diff_ids is None:
        return result
    diff_ids = _fetch_config_diff_ids(registry, repo, manifest, token)
    if not diff_ids or len(diff_ids) != len(layers):
        return result
    present = 0
    download = 0
    for layer, diff_id in zip(layers, diff_ids):
        if diff_id in local_diff_ids:
            present += 1
        else:
            download += int(layer.get("size") or 0)
    result["download_size"] = download
    result["layers_present"] = present
    return result


def _collect_local_diff_ids(client) -> set[str]:
    """Union of every local image's layer diff_ids — the set of layer contents
    this host already has, used to estimate how much of an update Docker will
    really download. Each image must be inspected individually; the image list
    summary omits RootFS."""
    ids: set[str] = set()
    try:
        for img in client.images.list():
            try:
                info = client.api.inspect_image(img.id)
            except Exception:
                continue
            for layer in (info.get("RootFS") or {}).get("Layers") or []:
                ids.add(layer)
    except Exception:
        pass
    return ids


def get_local_image_size(container) -> int | None:
    try:
        size = container.image.attrs.get("Size")
        return int(size) if size else None
    except Exception:
        return None


def get_local_digest(container, image_name: str | None = None) -> str | None:
    try:
        digests = container.image.attrs.get("RepoDigests", [])
        if digests:
            if image_name:
                registry, repo, _tag = parse_image(image_name)
                candidates = _docker_repo_candidates(registry, repo)
                for digest_ref in digests:
                    repo_ref = digest_ref.split("@", 1)[0]
                    if repo_ref in candidates:
                        return _digest_from_ref(digest_ref)
            return _digest_from_ref(digests[0])
    except Exception:
        pass
    return None


def get_local_image_id(container) -> str | None:
    try:
        return _digest_from_ref(container.image.attrs.get("Id"))
    except Exception:
        return None


def get_local_platform(container) -> dict | None:
    try:
        attrs = container.image.attrs
        platform = {
            "os": attrs.get("Os"),
            "architecture": attrs.get("Architecture"),
            "variant": attrs.get("Variant"),
        }
        return platform if platform["os"] or platform["architecture"] else None
    except Exception:
        return None


def _has_changelog(container) -> bool:
    try:
        labels = (container.image.attrs.get("Config") or {}).get("Labels") or {}
        if _github_repo_from_labels(labels) is not None:
            return True
        image = container.attrs["Config"]["Image"]
        return _github_repo_from_image(image) is not None
    except Exception:
        return False


def is_locally_built(container) -> bool:
    """Tagged images without RepoDigests may be local builds or offline imports.

    An orphaned pull can lose both its tags and digests when the tag moves on.
    Keep checking those images, and images that cannot be inspected (#23).
    """
    try:
        attrs = container.image.attrs
        if attrs.get("RepoDigests"):
            return False
        return bool(attrs.get("RepoTags"))
    except Exception:
        return False


def images_without_digest_enabled(state: dict | None = None) -> bool:
    """A saved choice takes precedence over the environment's initial default."""
    if state is None:
        with _state_lock:
            state = load_state()
    if "check_images_without_digest" in state:
        return bool(state["check_images_without_digest"])
    return CHECK_IMAGES_WITHOUT_DIGEST


# ── Update checking ───────────────────────────────────────────────────────────

def _scan_host(client, host_id: str) -> dict:
    """Scan one Docker host for image updates. Returns available dict."""
    available = {}
    check_without_digest = images_without_digest_enabled()
    _local_diff_ids: set[str] | None = None  # union of local layer diff_ids, built on first update
    for container in client.containers.list():
        name = container.name
        if _is_helper_container(name):
            continue  # skip helper containers created by docker-updater
        image_name = container.attrs["Config"]["Image"]
        local_build = is_locally_built(container)

        def unchecked(reason: str) -> dict:
            # Remote dashboards only have the cached scan, so a container that
            # can't be checked still needs an entry or it vanishes from them.
            return {
                "image": image_name,
                "has_update": False,
                "locally_built": local_build,
                "unchecked_reason": reason,
                "checked_at": None,
                "compose_project": (container.labels or {}).get("com.docker.compose.project"),
                "image_size": get_local_image_size(container),
                "auto_remove": _auto_remove(container.attrs),
            }

        if _is_digest_pinned(image_name):
            available[name] = unchecked("pinned_digest")
            print(f"[checker:{host_id}] {name}: [pinned]")
            continue
        if local_build:
            available[name] = unchecked("no_registry_digest")
        if local_build and not check_without_digest:
            continue
        local_platform = get_local_platform(container)
        local_image_id = get_local_image_id(container)
        local_digest = get_local_digest(container, image_name)

        if local_digest:
            remote_digest = get_remote_digest(
                image_name, local_digest, local_image_id, local_platform,
            )
        else:
            # Imported images and orphaned pulls can lack RepoDigests. Tags
            # don't distinguish these from local builds; compare config IDs.
            local_digest = local_image_id
            remote_digest = get_remote_image_id(image_name, local_platform)

        if not local_digest:
            # Nothing to compare against. Saying "ok" here claimed the container
            # was up to date on no evidence; the Unchecked tab is the honest answer.
            available.setdefault(name, unchecked("no_local_image"))
            print(f"[checker:{host_id}] {name}: [unknown] could not read the local "
                  f"image for {image_name} — is it still present on this host?")
            continue

        has_update = bool(remote_digest and local_digest != remote_digest)
        flag = "UPDATE" if has_update else ("no digest" if not remote_digest else "ok")
        print(f"[checker:{host_id}] {name}: [{flag}]")
        if not remote_digest:
            # An imported or local image keeps its "no registry digest" entry.
            available.setdefault(
                name, unchecked(_lookup_failures.get(image_name, "lookup_failed")))
        else:
            # The download size costs a manifest GET (which Docker Hub counts
            # against the pull rate limit), so only look it up when there is
            # actually something to download (#24). The layer breakdown adds one
            # config-blob GET, comparing the update's diff_ids against the layers
            # this host already has.
            remote_size = None
            download_size = None
            layers_total = None
            layers_present = None
            if has_update:
                if _local_diff_ids is None:
                    _local_diff_ids = _collect_local_diff_ids(client)
                analysis = get_remote_download_analysis(image_name, local_platform, _local_diff_ids)
                if analysis:
                    remote_size    = analysis["total_size"]
                    download_size  = analysis["download_size"]
                    layers_total   = analysis["layers_total"]
                    layers_present = analysis["layers_present"]
            labels = container.labels or {}
            available[name] = {
                "image": image_name,
                "local_digest": local_digest,
                "remote_digest": remote_digest,
                "has_update": has_update,
                "locally_built": local_build,
                "checked_at": datetime.datetime.utcnow().isoformat() + "Z",
                "compose_project": labels.get("com.docker.compose.project"),
                "image_size": get_local_image_size(container),
                "remote_size": remote_size,
                "download_size": download_size,
                "layers_total": layers_total,
                "layers_present": layers_present,
                "auto_remove": _auto_remove(container.attrs),
            }
    return available


def unused_images_enabled(state: dict | None = None) -> bool:
    """Whether to look at images no running container uses. Off by default, and
    while it is off nothing about it is scanned, stored, returned or shown. A
    choice saved in Settings wins over the CHECK_UNRUNNING_IMAGES default."""
    if state is None:
        with _state_lock:
            state = load_state()
    if "check_unused_images" in state:
        return bool(state["check_unused_images"])
    return CHECK_UNRUNNING_IMAGES


def _local_digest_for_tag(attrs: dict, tag: str) -> str | None:
    """The digest this host recorded for the repository `tag` belongs to.

    Stricter than get_local_digest(), which falls back to the first digest of
    any repository: an image can carry digests for several, and comparing the
    wrong one against a tag's registry would report an update that isn't."""
    registry, repo, _t = parse_image(tag)
    candidates = _docker_repo_candidates(registry, repo)
    for ref in attrs.get("RepoDigests") or []:
        if ref.split("@", 1)[0] in candidates:
            return _digest_from_ref(ref)
    return None


def _scan_unused_images(client, host_id: str) -> dict:
    """Tagged images on this host that no running container uses, each compared
    with its registry. Returns {tag: info}.

    Strictly informational (issue #31): nothing here is ever pulled for you.
    An old image may belong to something you haven't run for a long time — a
    database, say — and a newer version can refuse the data the old one wrote,
    so telling you is the whole job and the decision stays yours.

    What counts as unused: any image carrying a tag that no *running* container
    uses (running ones are already covered by the normal scan). Left out on
    purpose:
      * untagged images — what every update leaves behind, and pure noise here;
      * images with no RepoDigests, unless checking them is explicitly enabled;
      * anything a running container is using, matched both by image ID and by
        the reference the container was created from, so a quirk in how a
        daemon reports IDs can't make a running container's own image appear
        here as if it were unused."""
    used_ids: set[str] = set()
    used_refs: set[tuple[str, str, str]] = set()
    check_without_digest = images_without_digest_enabled()
    for c in client.containers.list():
        if c.attrs.get("Image"):
            used_ids.add(c.attrs["Image"])
        ref = (c.attrs.get("Config") or {}).get("Image")
        if ref:
            used_refs.add(parse_image(ref))

    found: dict[str, dict] = {}
    for image in client.images.list():
        attrs = image.attrs or {}
        if attrs.get("Id") in used_ids:
            continue
        tags = [t for t in (attrs.get("RepoTags") or []) if t and "<none>" not in t]
        if not tags:
            continue
        holder = types.SimpleNamespace(image=image)   # what the get_local_* helpers read
        local_build = is_locally_built(holder)
        if local_build and not check_without_digest:
            continue
        image_id = get_local_image_id(holder)
        platform = get_local_platform(holder)
        for tag in tags:
            if parse_image(tag) in used_refs:
                continue
            local_digest = _local_digest_for_tag(attrs, tag)
            if local_digest:
                remote_digest = get_remote_digest(tag, local_digest, image_id, platform)
            elif not attrs.get("RepoDigests") and image_id:
                local_digest = image_id
                remote_digest = get_remote_image_id(tag, platform)
            else:
                print(f"[checker:{host_id}] unused image {tag}: "
                      "[unknown] no matching local digest or image ID")
                continue
            has_update = bool(remote_digest and remote_digest != local_digest)
            print(f"[checker:{host_id}] unused image {tag}: "
                  f"[{'UPDATE' if has_update else 'ok' if remote_digest else 'no digest'}]")
            found[tag] = {
                "image": tag,
                "local_digest": local_digest,
                "remote_digest": remote_digest,
                "has_update": has_update,
                "locally_built": local_build,
                "checked": remote_digest is not None,
                "checked_at": datetime.datetime.utcnow().isoformat() + "Z",
                "size": attrs.get("Size"),
            }
    return found


def _note_unused_images(found: dict, host_id: str, host_label: str | None,
                        all_updates: list, active_keys: dict) -> None:
    """Fold unused images with an update into the notification list. They are
    keyed `host:image:tag` — a container name can't contain `:`, so these never
    collide with containers — and must count as "still pending" for pruning, or
    their notified records would be dropped every check and re-announced."""
    for tag, info in found.items():
        if not info.get("has_update"):
            continue
        key = f"{host_id}:image:{tag}"
        active_keys.setdefault(host_id, set()).add(key)
        all_updates.append((host_label, ui_t("notify.unused_image_item", name=tag),
                            key, info.get("remote_digest")))


# Between hosts in a notification. The middle line holds a no-break space, not nothing:
# Telegram (through apprise) squeezes empty lines out.
_HOST_GAP = "\n\u00a0\n"


def _notification_body(by_host: dict[str, list[str]]) -> str:
    """One name per line, so a long list stays readable at a glance (issue #31).

    With a single host the names stand alone; with several, each host's names
    follow a "Host:" line and the hosts are separated by a blank line. The
    blank line holds a no-break space rather than nothing: Telegram (through
    apprise) squeezes an empty line out, which ran the hosts together.
    """
    if len(by_host) == 1:
        return "\n".join(sorted(next(iter(by_host.values()))))
    return _HOST_GAP.join(
        f"{host}:\n" + "\n".join(sorted(names)) for host, names in by_host.items()
    )


def _record_notified(delivered: list, active_keys: dict) -> None:
    """Remember which update (by registry digest) each container was last
    notified about, and forget containers that no longer have one pending.

    Recorded on every notifying check, not only when "only notify about new
    updates" is on, so switching the option on later doesn't re-announce
    everything that is already known."""
    with _state_lock:
        state = load_state()
        notified = dict(state.get("notified") or {})
        for host_id, keys in active_keys.items():
            for k in [k for k in notified if k.startswith(f"{host_id}:") and k not in keys]:
                del notified[k]
        for _label, _name, key, digest in delivered:
            if digest:
                notified[key] = digest
        state["notified"] = notified
        save_state(state)


# ── System updates (optional; off unless switched on in Settings) ─────────────
# Package updates for the machines themselves (apt for now), next to the container
# updates. Each machine is reached over SSH with a restricted key whose forced command
# is contrib/dock-sysupdate: it can list, fetch a changelog, upgrade and reboot, and
# nothing else. See README, "System updates".
# <system-updates>

SYSUPDATE_FILE        = os.path.join(DATA_DIR, "sysupdate_targets.json")
SYSUPDATE_STATE_DIR   = os.path.join(DATA_DIR, "sysupdate")
SYSUPDATE_DEFAULT_KEY = "/root/.ssh/sysupdate_ed25519"
CHECK_SYSTEM_UPDATES  = os.environ.get("CHECK_SYSTEM_UPDATES", "").strip().lower() in (
    "1", "true", "yes", "on")
SYS_CHECK_TIMEOUT     = 420      # apt-get update + a simulated upgrade
SYS_UPGRADE_TIMEOUT   = 3600
SYS_OWRT_POLL         = 10       # seconds between asks after a router connection drops
SYS_LOG_LINES         = 2000
# Both halves must START with a letter or digit: a leading "-" would be read by ssh as an option
# (-oProxyCommand=...), which is code execution. The command line also puts "--" before it.
_SYS_ADDR_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,31}@[A-Za-z0-9][A-Za-z0-9._-]{0,252}$")
_SYS_ALREADY_PREFIX = "refused: not upgradable: "      # what dock-sysupdate says about a package that is already current
_SYS_PKG_RE  = re.compile(r"^[a-z0-9][a-z0-9+.\-]{0,99}(:[a-z0-9]{1,16})?$")
_sys_lock    = threading.Lock()                 # guards _sys_logs and _sys_running
_sys_logs: dict[str, list[str]] = {}
_sys_running: set[str] = set()


def system_updates_enabled(state: dict | None = None) -> bool:
    """Off by default. The env var only sets the initial default; a choice
    saved in Settings wins."""
    if state is None:
        with _state_lock:
            state = load_state()
    if "check_system_updates" in state:
        return bool(state["check_system_updates"])
    return CHECK_SYSTEM_UPDATES


def load_sys_targets() -> list:
    if os.path.exists(SYSUPDATE_FILE):
        try:
            with open(SYSUPDATE_FILE) as f:
                data = json.load(f)
            return data if isinstance(data, list) else []
        except Exception:
            pass
    return []


def save_sys_targets(targets: list) -> None:
    os.makedirs(DATA_DIR, exist_ok=True)
    with open(SYSUPDATE_FILE, "w") as f:
        json.dump(targets, f, indent=2)


def _sys_state_path(target_id: str) -> str:
    return os.path.join(SYSUPDATE_STATE_DIR, f"{target_id}.json")


def load_sys_state(target_id: str) -> dict:
    try:
        with open(_sys_state_path(target_id)) as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def save_sys_state(target_id: str, st: dict) -> None:
    os.makedirs(SYSUPDATE_STATE_DIR, exist_ok=True)
    with open(_sys_state_path(target_id), "w") as f:
        json.dump(st, f, indent=2, default=str)


def _forget_system_updates() -> None:
    """Switching the option off removes what it stored (the machine list stays,
    it is configuration), so switching back on announces afresh."""
    try:
        for fn in os.listdir(SYSUPDATE_STATE_DIR):
            if fn.endswith(".json"):
                os.remove(os.path.join(SYSUPDATE_STATE_DIR, fn))
    except OSError:
        pass


def _sys_ssh_cmd(target: dict, verb_args: list[str]) -> list[str]:
    """The ssh command line for one dock-sysupdate verb. No shell is involved on
    our side, and the remote end only accepts its fixed verbs anyway."""
    if not _SYS_ADDR_RE.match(str(target.get("address", ""))):     # also guards a hand-edited targets file
        raise ValueError("invalid machine address")
    port, key = int(target.get("port") or 22), target.get("key") or SYSUPDATE_DEFAULT_KEY
    return ["ssh", "-T", "-i", key, "-o", "IdentitiesOnly=yes", "-o", "BatchMode=yes",
            "-o", "ConnectTimeout=10", "-p", str(port), "--", target["address"],
            " ".join(shlex.quote(a) for a in verb_args)]


def _sys_run(target: dict, verb_args: list[str], timeout: int) -> tuple[int, str, str]:
    """Run one verb to completion; (exit code, stdout, stderr)."""
    r = subprocess.run(_sys_ssh_cmd(target, verb_args), capture_output=True, text=True, timeout=timeout)
    return r.returncode, r.stdout, r.stderr


SYS_REBOOT_GRACE = 15 * 60       # how long a machine we asked to reboot may stay unreachable before it is a fault


def _rebooting_recently(st: dict) -> bool:
    """True while a reboot we asked for is still within its grace period. Without the limit a machine that
    never came back would read "Rebooting" for ever instead of raising the alarm as offline."""
    since = st.get("rebooting_since")
    if not since:
        return False
    try:
        began = datetime.datetime.fromisoformat(str(since).rstrip("Z"))
    except ValueError:
        return False
    return (datetime.datetime.utcnow() - began).total_seconds() < SYS_REBOOT_GRACE


DSM_STALE_AFTER = 12 * 3600      # the NAS writes its file from a scheduled task; older than this = it stopped


def _syno_vkey(v) -> list[int]:
    """'7.3.2-86009' / '1.2.3-0456' -> [7, 3, 2, 86009]; compares the way Synology numbers versions."""
    return [int(x) for x in re.findall(r"\d+", str(v or ""))]


def _file_age(data: dict) -> tuple:
    """(when the machine wrote its status file, whether that is too long ago). The file comes from a
    scheduled task on the machine, so an old one means the task has stopped."""
    written = data.get("time") if isinstance(data.get("time"), (int, float)) else None
    return written, bool(written is not None and time.time() - written > DSM_STALE_AFTER)


def _win_normalise(data: dict) -> dict:
    """The Windows status file -> the same shape an apt machine reports, so the System tab can show it.
    Read-only, like a Synology: updates are installed in Windows Update itself."""
    if data.get("error"):
        raise ValueError(f"the machine could not collect its status: {data['error']}")
    updates = data.get("updates")
    if not isinstance(updates, list):
        raise ValueError("unexpected reply from the machine (is dock-winstatus current?)")
    pk = []
    for u in updates:
        if not isinstance(u, dict):
            continue
        title = str(u.get("title") or u.get("kb") or "Windows update")
        pk.append({"name": title, "from": "", "to": str(u.get("kb") or title), "suites": [],
                   "security": bool(u.get("security")), "held_back": False,
                   "reboot_hint": bool(u.get("reboot_hint"))})
    reasons = [str(r) for r in (data.get("reboot_reasons") or [])]
    written, stale = _file_age(data)
    return {"schema": 1, "kind": "windows", "read_only": True, "hostname": data.get("hostname") or "",
            "os": data.get("os") or "Windows", "kernel": "", "reboot_required": bool(data.get("reboot_required")),
            "reboot_reasons": reasons, "services_need_restart": [], "unattended_upgrades": None,
            "packages": pk, "data_time": written, "stale": stale}


def _dsm_normalise(data: dict) -> dict:
    """The Synology status file -> the same shape an apt machine reports, so the System tab can show it.
    Read-only: `read_only` tells the UI and the API not to offer an Update, and there is no reboot."""
    if data.get("error"):
        raise ValueError(f"the NAS could not collect its status: {data['error']}")
    installed, server = data.get("installed"), data.get("server")
    if not isinstance(installed, list) or not isinstance(server, list):
        raise ValueError("unexpected reply from the NAS (is dock-dsmstatus current?)")
    # A package can be listed several times (a beta beside the stable release). Package Center only offers
    # beta builds if you opt in, so only stable entries count; a missing `beta` key means stable.
    latest: dict = {}
    known: set = set()
    for e in server:
        if not isinstance(e, dict) or not e.get("id"):
            continue
        known.add(e["id"])
        if e.get("beta"):
            continue
        best = latest.get(e["id"])
        if best is None or _syno_vkey(e.get("version")) > _syno_vkey(best.get("version")):
            latest[e["id"]] = e
    pk = []
    unchecked = []                       # installed, but in no package source DSM could see
    raw_dsm = data.get("dsm")
    dsm: dict = raw_dsm if isinstance(raw_dsm, dict) else {}
    if dsm.get("available"):
        to = dsm.get("version") or dsm.get("version_string") or ""
        pk.append({"name": "DSM", "from": data.get("os") or "", "to": str(to) or "new version",
                   "suites": [], "security": False, "held_back": False, "reboot_hint": False})
    for p in installed:
        if not isinstance(p, dict):
            continue
        new = latest.get(p.get("id"))
        if not new and p.get("id") not in known:        # only a beta on offer = checked, nothing stable newer
            unchecked.append(str(p.get("name") or p.get("id")))
        if new and _syno_vkey(new.get("version")) > _syno_vkey(p.get("version")):
            pk.append({"name": str(p.get("name") or new.get("dname") or p["id"]),
                       "from": str(p.get("version") or ""), "to": str(new.get("version")),
                       "suites": [], "security": bool(new.get("is_security_version")),
                       "held_back": False, "reboot_hint": False})
    written, stale = _file_age(data)
    return {"schema": 1, "kind": "dsm", "read_only": True, "hostname": data.get("hostname") or "",
            "os": data.get("os") or "DSM", "kernel": "", "reboot_required": False, "reboot_reasons": [],
            "services_need_restart": [], "unattended_upgrades": None, "packages": pk,
            "unchecked": unchecked, "data_time": written, "stale": stale}


_OWRT_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9+._-]{0,99}$")
_OWRT_VERSION_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9+._~:-]{0,99}$")
_OWRT_OP_RE = re.compile(r"^\s*\(\s*(\d{1,6})/(\d{1,6})\)\s+([A-Za-z]{3,20})\s+(\S+)(?:\s+\((\S+?)(?:\s+->\s+(\S+))?\))?\s*$")
_OWRT_UPDATE_OK_RE = re.compile(r"^OK: [\d,.]+ distinct packages?( available)?\s*$")
_OWRT_SIM_OK_RE = re.compile(r"^OK: .+ in \d+ packages?\s*$")
_OWRT_RC_RE = re.compile(r"^##(updaterc|simrc)=(\d{1,3})$")
_OWRT_MARKERS = ("v1", "release", "model", "host", "update", "simulate", "helper", "end")
# Packages whose update can interrupt Wi-Fi or the internet connection, or needs a restart to take effect.
_OWRT_RISKY_RE = re.compile(r"^(kmod-|kernel$|base-files$|busybox$|libc$|procd|netifd$|ubus|ubox$|fstools$|mac80211|"
                            r"wireless-regdb$|hostapd|wpad|wpa-|libiwinfo|iwinfo|dnsmasq|odhcp|firewall|nftables|libnftnl|"
                            r"dropbear|adguardhome|wireguard|ppp|libmbedtls|mbedtls)")
_OWRT_ORDER = ["v1", "release", "model", "host", "update", "updaterc", "simulate", "simrc", "end"]
_OWRT_ORDER_REFRESH_FAILED = ["v1", "release", "model", "host", "update", "updaterc", "simulate", "end"]
OWRT_MAX_REPLY = 400_000          # bytes; the command itself prints far less
OWRT_SIM_LINES = 2000             # the command cuts the simulation here (head -n 2000)


def _owrt_safe(text: str, limit: int) -> str:
    """Router text that ends up on the page or in a notification: a URL is cut down to its host (no
    credentials, no query string), only plain characters stay, and it is short."""
    text = re.sub(r"[A-Za-z][A-Za-z0-9+.-]*://(?:[^/@\s]*@)?([^/\s?#:]+)\S*", r"\1", text)
    return re.sub(r"[^A-Za-z0-9 ._+~:/()-]", "", text).strip()[:limit]


def _owrt_parse(text: str) -> dict:
    """What a router's locked SSH key prints (the one-line command in contrib/dock-owrtstatus.command) -> the
    same shape an apt machine reports. The router sends apk's own words and this decides what they mean, and
    refuses to call anything "up to date" unless every step is accounted for: the framing must be exactly as
    expected, both exit statuses must be 0, and every numbered step of the simulation must be understood.
    Read-only, like a Synology: it only says what `apk upgrade` would do, and you install that on the router."""
    incomplete = ValueError("incomplete reply from the router (is the key's command line current? see the README)")
    if len(text) > OWRT_MAX_REPLY:
        raise ValueError("the router's reply is too large to read")
    sections: dict[str, list[str]] = {}
    events: list[str] = []
    rcs: dict[str, int] = {}
    current = None
    for raw in text.splitlines():
        line = raw.rstrip("\r")
        rc = _OWRT_RC_RE.match(line)
        if rc:
            events.append(rc.group(1))
            rcs[rc.group(1)] = int(rc.group(2))
            current = None
        elif line.startswith("##"):
            if line[2:] not in _OWRT_MARKERS:
                raise incomplete                               # an unexpected protocol line
            events.append(line[2:])
            sections[line[2:]] = []
            current = None if line[2:] == "end" else line[2:]
        elif current:
            sections[current].append(line)
        elif line.strip():
            raise incomplete                                   # output outside any section
    # A router with the update helper (contrib/dock-owrt) adds one section of its own, just before the end.
    helper: dict[str, str] = {}
    if len(events) > 1 and events[-2] == "helper":
        del events[-2]
        helper = dict(ln.split("=", 1) for ln in sections.pop("helper") if "=" in ln)
    if events != _OWRT_ORDER and events != _OWRT_ORDER_REFRESH_FAILED:
        raise incomplete

    def last(name: str) -> str:
        return next((ln for ln in reversed(sections.get(name, [])) if ln.strip()), "")

    # apk update prints "OK: n distinct packages available" only when every repository answered; with one
    # missing it says "n errors; ..." instead. A stale package list must not read as "up to date".
    if rcs["updaterc"] != 0 or not any(_OWRT_UPDATE_OK_RE.match(ln) for ln in sections["update"]):
        raise ValueError("the router could not refresh its package lists: " + (_owrt_safe(last("update"), 160) or "no answer"))
    if events != _OWRT_ORDER:
        raise incomplete                                       # the refresh worked, so the simulation must have run
    if len(sections["simulate"]) >= OWRT_SIM_LINES:
        raise ValueError("the router's upgrade list is too long to read")
    if rcs["simrc"] != 0 or not any(_OWRT_SIM_OK_RE.match(ln) for ln in sections["simulate"]):
        raise ValueError("the router could not work out its upgrades: " + (_owrt_safe(last("simulate"), 160) or "no answer"))
    # Every numbered step of the simulation must be accounted for, so a line this version cannot read can
    # never turn into a clean result.
    ops = []
    for ln in sections["simulate"]:
        if ln.lstrip().startswith("("):
            m = _OWRT_OP_RE.match(ln)
            if not m:
                raise ValueError("the router's upgrade simulation could not be read completely")
            ops.append(m)
    if ops and ({int(m.group(2)) for m in ops} != {len(ops)}
                or sorted(int(m.group(1)) for m in ops) != list(range(1, len(ops) + 1))):
        raise ValueError("the router's upgrade simulation could not be read completely")
    pk = []
    for m in ops:
        verb, name, first, second = m.group(3).lower(), m.group(4), m.group(5) or "", m.group(6) or ""
        versions = [v for v in (first, second) if v]
        if not _OWRT_NAME_RE.match(name) or not all(_OWRT_VERSION_RE.match(v) for v in versions):
            raise ValueError("the router's upgrade simulation could not be read completely")
        if verb == "upgrading" and first and second:
            old, new = first, second
        elif verb == "installing" and first and not second:
            old, new = "", first                        # a new package the upgrades need
        elif verb in ("upgrading", "installing"):
            raise ValueError("the router's upgrade simulation could not be read completely")
        else:
            old, new = "", verb                         # reinstalling, purging, ...: shown, never hidden
        pk.append({"name": name, "from": old, "to": new, "suites": [], "security": False,
                   "held_back": False, "reboot_hint": False})
    release = "\n".join(sections["release"])
    m = re.search(r"^DISTRIB_DESCRIPTION=['\"]?([^'\"\n]*)", release, re.M)
    os_name = (_owrt_safe(m.group(1), 80) if m else "") or "OpenWrt"
    model = _owrt_safe(last("model"), 80)
    rel = re.search(r"^DISTRIB_RELEASE=['\"]?([0-9][0-9.]{0,20}(?:-rc\d{1,3})?)['\"]?\s*$", release, re.M)
    updatable = helper.get("version") == "1"
    plan = sorted(f"{p['name']}={p['to']}\n" for p in pk)          # the same lines the helper makes
    return {"schema": 1, "kind": "openwrt", "read_only": not updatable, "hostname": _owrt_safe(last("host"), 63),
            "risk": any(_OWRT_RISKY_RE.match(p["name"]) for p in pk),
            "digest": hashlib.sha256("".join(plan).encode()).hexdigest() if updatable else "",
            "release": rel.group(1) if rel else "",     # "SNAPSHOT" and anything odd stay empty: no firmware check
            "os": f"{os_name} · {model}" if model else os_name, "kernel": "",
            "reboot_required": updatable and helper.get("reboot") == "1",
            "healthy": updatable and helper.get("healthy") == "1",
            "reboot_reasons": [], "services_need_restart": [], "unattended_upgrades": None,
            "packages": pk, "stale": False,
            # apk says its own upgrade comes first: the list may change once that has been installed
            "preupgrade": any("preupgrade" in ln.lower() for ln in sections["simulate"])}


OWRT_VERSIONS_URL = "https://downloads.openwrt.org/.versions.json"
_OWRT_REL_RE = re.compile(r"^(\d{1,3})\.(\d{1,3})\.(\d{1,3})(?:-rc(\d{1,3}))?$")
_owrt_versions_cache: dict = {"at": 0.0, "data": None}
_owrt_versions_lock = threading.Lock()


def _owrt_ver_key(v: str):
    m = _OWRT_REL_RE.match(v or "")
    if not m:
        return None
    a, b, c, rc = m.groups()
    return (int(a), int(b), int(c), 0 if rc is not None else 1, int(rc or 0))


def _owrt_versions() -> dict | None:
    """OpenWrt's public list of releases: {"stable": "25.12.6", "final": [every non-rc version]}, or None when it
    cannot be had. One small request at most every 6 hours (15 minutes after a failure), nothing about the
    router is sent, and a failure never breaks a router check."""
    with _owrt_versions_lock:
        now = time.time()
        cached = _owrt_versions_cache
        if cached["data"] is not None and now - cached["at"] < 6 * 3600:
            return cached["data"]
        if cached["data"] is None and cached["at"] and now - cached["at"] < 900:
            return None
        cached["at"] = now
        try:
            with requests.get(OWRT_VERSIONS_URL, timeout=10, stream=True,
                              headers={"User-Agent": "docker-updater"}) as r:
                r.raise_for_status()
                body = r.raw.read(200_000 + 1, decode_content=True)
            if len(body) > 200_000:
                raise ValueError("too large")
            doc = json.loads(body)
            stable = doc["stable_version"]
            listed = doc["versions_list"]
            skey = _owrt_ver_key(stable) if isinstance(stable, str) else None
            if skey is None or skey[3] != 1 or not isinstance(listed, list) or len(listed) > 1000:
                raise ValueError("unexpected shape")
            final = [v for v in listed if isinstance(v, str) and (k := _owrt_ver_key(v)) and k[3] == 1]
            cached["data"] = {"stable": stable, "final": final}
        except Exception as e:
            print(f"[checker:sys] OpenWrt release list unavailable: {e}")
            # keep the last good copy (if any) and try again later
        return cached["data"]


def _owrt_firmware(release: str, versions: dict | None) -> dict | None:
    """Is there a newer OpenWrt firmware than `release`? A newer version of the same series wins (25.12.6 ->
    25.12.7); otherwise a newer stable series is mentioned (24.10.8 -> 25.12.6). None when current, unknown, or
    when the list could not be read. Notice only: this app never flashes a router."""
    cur = _owrt_ver_key(release)
    if not cur or not versions:
        return None
    same = [v for v in versions["final"] if (k := _owrt_ver_key(v)) and k[:2] == cur[:2] and k > cur]
    if same:
        return {"current": release, "latest": max(same, key=lambda v: _owrt_ver_key(v) or (0, 0, 0, 0, 0)), "new_series": False}
    stable = versions["stable"]
    sk = _owrt_ver_key(stable)
    if sk is not None and sk[:2] > cur[:2]:
        return {"current": release, "latest": stable, "new_series": True}
    return None


def _sys_parse_status(stdout: str, kind: str = "apt") -> dict:
    if kind == "openwrt":                    # a router prints text, not JSON: it has no helper program
        return _owrt_parse(stdout)
    data = json.loads(stdout)
    if isinstance(data, dict) and data.get("schema") == 1 and data.get("kind") == "dsm":
        return _dsm_normalise(data)
    if isinstance(data, dict) and data.get("schema") == 1 and data.get("kind") == "windows":
        return _win_normalise(data)
    if not isinstance(data, dict) or data.get("schema") != 1 or not isinstance(data.get("packages"), list):
        raise ValueError("unexpected reply from the machine (is dock-sysupdate current?)")
    # Names come from the remote machine and end up in buttons and in the commands sent back, so only
    # well-formed Debian package names are kept.
    data["packages"] = [p for p in data["packages"]
                        if isinstance(p, dict) and isinstance(p.get("name"), str) and _SYS_PKG_RE.match(p["name"])]
    return data


def _sys_fingerprint(info: dict) -> str:
    """What 'already told you' means: the exact set of versions on offer, plus
    whether a reboot is pending. Empty when there is nothing to announce."""
    pk = sorted(f"{p.get('name')}={p.get('to')}" for p in info.get("packages", []))
    if info.get("reboot_required"):
        pk.append("REBOOT")
    if (info.get("firmware") or {}).get("latest"):
        pk.append(f"FIRMWARE={info['firmware']['latest']}")
    return "|".join(pk)


def check_system_target(target: dict, refresh: bool = True) -> dict:
    """Ask one machine for its state and store it. Never raises."""
    tid = target["id"]
    st = load_sys_state(tid)
    try:
        # `refresh` asks the machine for fresh data: apt-get update on Linux, and on Windows "run your
        # scheduled status task now, then print the file". A Synology has no such verb - its key can only
        # print the file its own root task wrote - so it always gets `status`.
        verb = "refresh" if refresh and target.get("kind", "apt") in ("apt", "windows") else "status"
        rc, out, err = _sys_run(target, [verb], SYS_CHECK_TIMEOUT)
        if rc != 0:
            raise RuntimeError((err or out).strip()[-300:] or f"exit status {rc}")
        st["info"] = _sys_parse_status(out, target.get("kind", "apt"))
        if st["info"].get("kind") == "openwrt":
            fw = _owrt_firmware(st["info"].get("release", ""), _owrt_versions())
            if fw:
                st["info"]["firmware"] = fw
        st["status"] = "online"
        # A router's failed update is over once nothing is left to install and its own tests pass again.
        if (st["info"].get("healthy") and not st["info"].get("packages")
                and (st.get("last_update") or {}).get("ok") is False):
            del st["last_update"]
        st.pop("last_error", None)
        st.pop("rebooting_since", None)
    except subprocess.TimeoutExpired:
        st["status"], st["last_error"] = "offline", "timed out"
    except Exception as e:
        # A machine we just asked to reboot is expected to be unreachable for a bit.
        st["status"] = "rebooting" if _rebooting_recently(st) else "offline"
        if st["status"] == "offline":
            st.pop("rebooting_since", None)
        st["last_error"] = str(e)
    st["last_check"] = datetime.datetime.utcnow().isoformat() + "Z"
    save_sys_state(tid, st)
    return st


def _sys_notification(target: dict, info: dict) -> tuple[str, str]:
    pk = info.get("packages", [])
    n, sec = len(pk), sum(1 for p in pk if p.get("security"))
    host = target.get("name") or info.get("hostname") or target["id"]
    fw = info.get("firmware") or {}
    if n:
        title = ui_t("notify.sys_title_plural" if n != 1 else "notify.sys_title", host=host, count=n)
    elif fw.get("latest") and not info.get("reboot_required"):
        title = ui_t("notify.sys_firmware_title", host=host, latest=fw["latest"])
    else:
        title = ui_t("notify.sys_reboot_title", host=host)
    lines = [", ".join(p["name"] for p in pk[:12]) + (" …" if n > 12 else "")] if n else []
    if fw.get("latest") and n:
        lines.append(ui_t("notify.sys_firmware", latest=fw["latest"]))
    if sec:
        lines.append(ui_t("notify.sys_security", count=sec))
    if info.get("reboot_required"):
        lines.append(ui_t("notify.sys_reboot"))
    return title, "\n".join(lines)


def check_system_updates(notify: bool = False) -> None:
    """Check every machine; on a notifying check, announce each machine's set of
    updates once (and a pending reboot), not on every run."""
    # The list is read again after each pass: a machine added while a check is running would
    # otherwise wait for the next one, because a second manual check does not start.
    checked: set[str] = set()
    while targets := [t for t in load_sys_targets() if t["id"] not in checked]:
        for target in targets:
            checked.add(target["id"])
            with _sys_lock:
                updating = target["id"] in _sys_running
            if updating and target.get("kind") == "openwrt":
                continue                        # it re-reads itself when its update ends
            try:
                st = check_system_target(target)
                info = st.get("info") or {}
                fp = _sys_fingerprint(info) if st.get("status") == "online" else None
                print(f"[checker:sys:{target['id']}] {st.get('status')} — "
                      f"{len(info.get('packages', []))} package update(s)"
                      + (", reboot pending" if info.get("reboot_required") else ""))
                if fp is None:
                    continue
                if not fp:
                    if st.pop("notified_fp", None) is not None:
                        save_sys_state(target["id"], st)
                    continue
                if notify and st.get("notified_fp") != fp:
                    title, body = _sys_notification(target, info)
                    if send_notification(title=title, body=body):
                        st["notified_fp"] = fp
                        save_sys_state(target["id"], st)
            except Exception as e:
                print(f"[checker:sys:{target.get('id')}] failed: {e}")


_sys_check_lock = threading.Lock()
_sys_check_thread: threading.Thread | None = None


def _run_system_check(notify: bool) -> None:
    # A notifying (scheduled) run waits its turn so its announcement is not lost; a manual run that
    # finds one already going simply lets it finish.
    if not _sys_check_lock.acquire(blocking=notify):
        return
    try:
        check_system_updates(notify=notify)
    except Exception as e:
        print(f"[checker:sys] failed: {e}")
    finally:
        _sys_check_lock.release()


def system_check_running() -> bool:
    t = _sys_check_thread
    return _sys_check_lock.locked() or bool(t and t.is_alive())


def start_system_check(notify: bool = False) -> threading.Thread:
    """Run the System check in the background, independent of the container check."""
    global _sys_check_thread
    t = threading.Thread(target=_run_system_check, args=(notify,), daemon=True)
    _sys_check_thread = t
    t.start()
    return t


_local_docker_name_cache: str | None = None


def _local_docker_name() -> str | None:
    """The hostname of the machine whose Docker docker-updater is using, i.e. the
    machine it runs on. Only a successful answer is kept; None if it cannot be read."""
    global _local_docker_name_cache
    if _local_docker_name_cache:
        return _local_docker_name_cache
    try:
        name = get_docker_client(timeout=5).info().get("Name")
    except Exception:
        return None
    if isinstance(name, str) and name:
        _local_docker_name_cache = name
        return name
    return None


def _runs_here(info: dict | None) -> bool | None:
    """Is this the machine docker-updater itself runs on? True/False, or None when it cannot be told.
    The page uses it to warn only where updating Docker would cut docker-updater off from Docker."""
    host = (info or {}).get("hostname")
    local = _local_docker_name()
    if not host or not local:
        return None
    return host.strip().lower() == local.strip().lower()


def _sys_view() -> list:
    """What /api/status reports for the System tab."""
    out = []
    with _sys_lock:
        running = set(_sys_running)
    targets = load_sys_targets()
    updatable = {t["id"]: t["name"] for t in targets if _owrt_updatable(t)}
    for t in targets:
        st = load_sys_state(t["id"])
        out.append({"id": t["id"], "name": t["name"], "address": t["address"], "kind": t.get("kind", "apt"),
                    "status": st.get("status", "unknown"), "last_check": st.get("last_check"),
                    "last_error": st.get("last_error"), "info": st.get("info"),
                    "updating": t["id"] in running,
                    **({"after": t.get("after") or "", "blocked_by": _owrt_blocker(t, targets),
                        "last_update": st.get("last_update"),
                        "after_options": [{"id": i, "name": n} for i, n in updatable.items()
                                          if i != t["id"] and not _owrt_waits_on(i, t["id"], targets)]}
                       if t["id"] in updatable else {}),
                    "runs_here": _runs_here(st.get("info")) if t.get("kind", "apt") == "apt" else False})
    return out


def _sys_target_or_404(target_id: str):
    t = next((x for x in load_sys_targets() if x["id"] == target_id), None)
    if t is None:
        return None, (jsonify({"error": "Machine not found"}), 404)
    return t, None


def _run_system_upgrade(target: dict, pkgs: list[str]) -> None:
    """Worker thread: stream the upgrade into the log, then re-read the machine."""
    tid = target["id"]

    def log(line: str) -> None:
        with _sys_lock:
            lines = _sys_logs.setdefault(tid, [])
            lines.append(line)
            del lines[:-SYS_LOG_LINES]

    rc = -1
    try:
        log(f"▶ {', '.join(pkgs) if pkgs != ['all'] else 'all upgradable packages'}")
        p = subprocess.Popen(_sys_ssh_cmd(target, ["upgrade"] + pkgs), stdout=subprocess.PIPE,
                             stderr=subprocess.STDOUT, text=True)
        killer = threading.Timer(SYS_UPGRADE_TIMEOUT, p.kill)
        killer.start()
        already: list[str] = []
        try:
            assert p.stdout is not None
            for line in p.stdout:
                log(line.rstrip())
                if line.startswith(_SYS_ALREADY_PREFIX):
                    already.append(line[len(_SYS_ALREADY_PREFIX):].strip())
            rc = p.wait()
        finally:
            killer.cancel()
        if rc == 0:
            log("✔ finished")
        elif already and rc == 2:
            # The machine refuses a package that is no longer upgradable - usually because its own automatic
            # updates installed it after the list was read. Nothing was run, and nothing is wrong.
            if pkgs == ["all"] or len(pkgs) > 1:
                log(f"✔ nothing was installed: {already[0]} is already up to date (the machine updated it itself). "
                    "The list has been refreshed - press Update again for what is left.")
            else:
                log(f"✔ {already[0]} is already up to date (the machine updated it itself) - nothing to do.")
        else:
            log(f"✘ failed (exit status {rc})")
    except Exception as e:
        log(f"✘ {e}")
    finally:
        try:
            check_system_target(target, refresh=False)
        except Exception as e:
            log(f"✘ could not re-read the machine: {e}")
        with _sys_lock:
            _sys_running.discard(tid)


def _owrt_updatable(target: dict) -> bool:
    """A router whose key runs the update helper. Without it a router is only ever checked."""
    if target.get("kind") != "openwrt":
        return False
    info = load_sys_state(target["id"]).get("info") or {}
    return info.get("read_only") is False


def _owrt_waits_on(first: str, other: str, targets: list) -> bool:
    """Does `first` wait for `other`, directly or through others? Used to refuse a circle."""
    after = {t["id"]: t.get("after") for t in targets}
    seen: set = set()
    while first in after and first not in seen:
        seen.add(first)
        first = after[first] or ""
        if first == other:
            return True
    return False


def _owrt_blocker(target: dict, targets: list) -> str:
    """"Update only after X": the name of X while it still has updates, is unreachable or its last update
    failed, else an empty string."""
    first = next((t for t in targets if t["id"] == target.get("after")), None)
    if first is None:
        return ""
    st = load_sys_state(first["id"])
    info = st.get("info") or {}
    passed = (st.get("status") == "online" and not info.get("packages")
              and (st.get("last_update") or {}).get("ok") is not False)
    return "" if passed else first["name"]


def _run_owrt_upgrade(target: dict, digest: str) -> None:
    """Worker thread for a router. The update runs on the router in its own session and ends its log with
    ##result=ok or ##result=fail, so a dropped connection only means asking for that log again."""
    tid = target["id"]
    result = ""

    def log(line: str) -> None:
        with _sys_lock:
            lines = _sys_logs.setdefault(tid, [])
            lines.append(line)
            del lines[:-SYS_LOG_LINES]

    deadline = time.time() + SYS_UPGRADE_TIMEOUT
    try:
        p = subprocess.Popen(_sys_ssh_cmd(target, ["upgrade", digest]), stdout=subprocess.PIPE,
                             stderr=subprocess.STDOUT, text=True, errors="replace")
        killer = threading.Timer(SYS_UPGRADE_TIMEOUT, p.kill)
        killer.start()
        try:
            assert p.stdout is not None
            for line in p.stdout:
                line = line.rstrip()
                if line.startswith("##result="):
                    result = line.split("=", 1)[1]
                else:
                    log(line)
            p.wait()
        finally:
            killer.cancel()
        if not result:
            log("… the connection to the router ended early; asking it how the update is going")
        while not result and time.time() < deadline:
            time.sleep(SYS_OWRT_POLL)
            try:
                rc, out, _ = _sys_run(target, ["log"], 60)
            except subprocess.TimeoutExpired:
                continue
            if rc == 255:                                  # ssh itself could not connect
                continue
            lines = out.splitlines()
            ended = next((ln for ln in lines if ln.startswith("##result=")), "")
            if ended or "##running=0" in lines or "##running=1" not in lines:
                result = ended.split("=", 1)[1] if ended else "fail"
                with _sys_lock:
                    _sys_logs[tid] = [ln for ln in lines if not ln.startswith("##")][-SYS_LOG_LINES:]
        if not result:
            log("✘ no answer from the router about how the update ended")
    except Exception as e:
        log(f"✘ {e}")
    finally:
        ok = result == "ok"
        try:
            check_system_target(target, refresh=False)
        except Exception as e:
            log(f"✘ could not re-read the router: {e}")
        try:
            # Saved after that re-read, so only a later check can clear a failure.
            st = load_sys_state(tid)
            with _sys_lock:
                tail = list(_sys_logs.get(tid, []))[-40:]
            st["last_update"] = {"ok": ok, "at": datetime.datetime.utcnow().isoformat() + "Z", "log": tail}
            save_sys_state(tid, st)
            if not ok:
                why = next((ln for ln in reversed(tail) if ln.startswith("✘")), "")
                send_notification(title=ui_t("notify.owrt_failed_title", host=target["name"]), body=why[:300])
        except Exception as e:
            log(f"✘ could not record how the update ended: {e}")
        with _sys_lock:
            _sys_running.discard(tid)


def _api_owrt_upgrade(target: dict, data: dict):
    """"Update all" on a router: one router at a time, and only the list the page showed."""
    info = load_sys_state(target["id"]).get("info") or {}
    if info.get("read_only") is not False:
        return jsonify({"error": "This router is read-only here - install its updates on the router itself."}), 400
    if data.get("packages") != "all":
        return jsonify({"error": "A router's updates are installed all together."}), 400
    if info.get("preupgrade") or not info.get("packages"):
        return jsonify({"error": "There is nothing that can be installed from here."}), 400
    if data.get("digest") != info.get("digest"):
        return jsonify({"error": "The list of updates has changed. Look at it again, then update."}), 409
    targets = load_sys_targets()
    blocker = _owrt_blocker(target, targets)
    if blocker:
        return jsonify({"error": f"Update {blocker} first: this router is set to wait for it."}), 409
    with _sys_lock:
        routers = {t["id"] for t in targets if t.get("kind") == "openwrt"}
        if _sys_running & routers:
            return jsonify({"error": "A router is already updating; wait for it to finish."}), 409
        _sys_running.add(target["id"])
        _sys_logs[target["id"]] = []
    threading.Thread(target=_run_owrt_upgrade, args=(target, info["digest"]), daemon=True).start()
    return jsonify({"ok": True})


@app.before_request
def _sysupdate_off_means_absent():
    """While the option is off every /api/sysupdate/* endpoint answers 404 — as if the feature did not
    exist — so nothing can be added, run, or rebooted until it is switched on in Settings."""
    if (request.path or "").startswith("/api/sysupdate/") and not system_updates_enabled():
        return jsonify({"error": "Not found"}), 404
    return None


@app.route("/api/sysupdate/targets", methods=["GET"])
def api_sysupdate_targets():
    return jsonify({"enabled": system_updates_enabled(), "targets": _sys_view()})


@app.route("/api/sysupdate/targets", methods=["POST"])
def api_sysupdate_add():
    data = request.get_json() or {}
    name = str(data.get("name", "")).strip()
    address = str(data.get("address", "")).strip()
    key = str(data.get("key") or SYSUPDATE_DEFAULT_KEY).strip()
    raw_port = data.get("port")
    try:
        port = 22 if raw_port in (None, "") else int(raw_port)
    except (TypeError, ValueError):
        return jsonify({"error": "port must be a number"}), 400
    kind = str(data.get("kind") or "apt")
    if kind not in ("apt", "dsm", "windows", "openwrt"):
        return jsonify({"error": "kind must be apt, dsm, windows or openwrt"}), 400
    if not name or not address:
        return jsonify({"error": "name and address are required"}), 400
    if not _SYS_ADDR_RE.match(address) or not 1 <= port <= 65535 or not key.startswith("/"):
        return jsonify({"error": "address must look like user@host (letters, digits, . _ -), "
                                 "port 1-65535, key an absolute path"}), 400
    targets = load_sys_targets()
    tid = re.sub(r"[^a-z0-9-]", "-", name.lower()).strip("-")[:32] or "machine"
    existing, base, i = {t["id"] for t in targets}, tid, 1
    while tid in existing:
        tid = f"{base}-{i}"; i += 1
    targets.append({"id": tid, "name": name, "address": address, "port": port, "key": key, "kind": kind})
    save_sys_targets(targets)
    return jsonify({"ok": True, "id": tid})


@app.route("/api/sysupdate/targets/<target_id>", methods=["DELETE"])
def api_sysupdate_delete(target_id):
    save_sys_targets([t for t in load_sys_targets() if t["id"] != target_id])
    try:
        os.remove(_sys_state_path(target_id))
    except OSError:
        pass
    return jsonify({"ok": True})


@app.route("/api/sysupdate/targets/<target_id>/test", methods=["POST"])
def api_sysupdate_test(target_id):
    t, err = _sys_target_or_404(target_id)
    if err:
        return err
    assert t is not None
    accepted = False
    try:
        rc, out, e = _sys_run(t, ["status"], 120)
        if rc != 0 and "Host key verification failed" in e:
            # Trust on first use, exactly as for Docker hosts.
            if _ssh_keyscan_and_accept(f"ssh://{t['address']}:{t.get('port') or 22}"):
                accepted = True
                rc, out, e = _sys_run(t, ["status"], 120)
        if rc != 0:
            return jsonify({"ok": False, "error": (e or out).strip()[-300:] or f"exit status {rc}"})
        info = _sys_parse_status(out, t.get("kind", "apt"))
        return jsonify({"ok": True, "os": info.get("os"), "hostname": info.get("hostname"),
                        "packages": len(info["packages"]), "accepted_key": accepted})
    except Exception as ex:
        return jsonify({"ok": False, "error": str(ex)})


@app.route("/api/sysupdate/check", methods=["POST"])
def api_sysupdate_check():
    if not system_updates_enabled():
        return jsonify({"error": "System updates are switched off in Settings."}), 400
    start_system_check(notify=False)
    return jsonify({"ok": True})


@app.route("/api/sysupdate/<target_id>/upgrade", methods=["POST"])
def api_sysupdate_upgrade(target_id):
    t, err = _sys_target_or_404(target_id)
    if err:
        return err
    assert t is not None
    if t.get("kind") == "openwrt":
        return _api_owrt_upgrade(t, request.get_json() or {})
    if t.get("kind", "apt") != "apt":
        return jsonify({"error": "This machine is read-only here - install its updates on the machine itself "
                                 "(DSM, Windows Update, or the router's own software page)."}), 400
    pkgs = (request.get_json() or {}).get("packages")
    if pkgs != "all":
        if not isinstance(pkgs, list) or not pkgs or len(pkgs) > 200 or \
                not all(isinstance(p, str) and _SYS_PKG_RE.match(p) for p in pkgs):
            return jsonify({"error": "packages must be \"all\" or a list of package names"}), 400
    wanted = ["all"] if pkgs == "all" else list(pkgs)
    with _sys_lock:
        if target_id in _sys_running:
            return jsonify({"error": "Already updating"}), 409
        _sys_running.add(target_id)
        _sys_logs[target_id] = []
    threading.Thread(target=_run_system_upgrade, args=(t, wanted), daemon=True).start()
    return jsonify({"ok": True})


@app.route("/api/sysupdate/<target_id>/after", methods=["POST"])
def api_sysupdate_after(target_id):
    """"Update this router only after that one" (the less important router first). Empty = no order."""
    t, err = _sys_target_or_404(target_id)
    if err:
        return err
    assert t is not None
    after = str((request.get_json() or {}).get("after") or "")
    targets = load_sys_targets()
    if after and (t.get("kind") != "openwrt" or after == target_id
                  or not any(x["id"] == after and x.get("kind") == "openwrt" for x in targets)
                  or _owrt_waits_on(after, target_id, targets)):
        return jsonify({"error": "Choose another router that is not itself waiting for this one."}), 400
    for x in targets:
        if x["id"] == target_id:
            x["after"] = after
    save_sys_targets(targets)
    return jsonify({"ok": True})


@app.route("/api/sysupdate/<target_id>/log", methods=["GET"])
def api_sysupdate_log(target_id):
    with _sys_lock:
        return jsonify({"running": target_id in _sys_running, "lines": list(_sys_logs.get(target_id, []))})


@app.route("/api/sysupdate/<target_id>/changelog/<pkg>", methods=["GET"])
def api_sysupdate_changelog(target_id, pkg):
    t, err = _sys_target_or_404(target_id)
    if err:
        return err
    assert t is not None
    if t.get("kind", "apt") != "apt":
        return jsonify({"error": "This machine is read-only here - install its updates on the machine itself "
                                 "(DSM, Windows Update, or the router's own software page)."}), 400
    if not _SYS_PKG_RE.match(pkg):
        return jsonify({"error": "invalid package name"}), 400
    try:
        rc, out, e = _sys_run(t, ["changelog", pkg], 90)
        return jsonify({"ok": rc == 0, "text": (out or e).strip()[:20000]})
    except Exception as ex:
        return jsonify({"ok": False, "text": str(ex)})


@app.route("/api/sysupdate/<target_id>/reboot", methods=["POST"])
def api_sysupdate_reboot(target_id):
    t, err = _sys_target_or_404(target_id)
    if err:
        return err
    assert t is not None
    if t.get("kind", "apt") != "apt" and not _owrt_updatable(t):
        return jsonify({"error": "This machine is read-only here - install its updates on the machine itself "
                                 "(DSM, Windows Update, or the router's own software page)."}), 400
    if (request.get_json() or {}).get("confirm") is not True:
        return jsonify({"error": "Rebooting needs {\"confirm\": true}."}), 400
    with _sys_lock:
        if target_id in _sys_running:
            return jsonify({"error": "An update is running; wait for it to finish."}), 409
    try:
        rc, out, e = _sys_run(t, ["reboot"], 60)
    except Exception as ex:
        return jsonify({"ok": False, "error": str(ex)}), 200
    if rc != 0:
        return jsonify({"ok": False, "error": (e or out).strip()[-300:]}), 200
    st = load_sys_state(target_id)
    st["rebooting_since"] = datetime.datetime.utcnow().isoformat() + "Z"
    st["status"] = "rebooting"
    st.pop("notified_fp", None)
    save_sys_state(target_id, st)
    return jsonify({"ok": True})

# </system-updates>


def check_for_updates(notify: bool = False, include_system: bool = True) -> None:
    global _check_running
    if not _check_lock.acquire(blocking=False):
        return
    _check_running = True
    print(f"[checker] Starting digest check (notify={notify})...")
    # System (OS package) updates — optional, announced separately. Started HERE, at the beginning, in
    # its own thread with its own lock, so the two run side by side: an `apt-get update` on a slow or
    # unreachable machine can never hold up the container check, its banner or its notification.
    if include_system and system_updates_enabled():
        start_system_check(notify=notify)

    # Collect all updates for notification: (host_label, container_name,
    # notified-key, remote_digest). The key/digest let "only notify about new
    # updates" tell an update it already announced from one that just arrived.
    all_updates: list[tuple[str | None, str, str, str | None]] = []
    # Per scanned host: keys of every container that still has an update
    # (deferred ones included), so stale "already notified" records get pruned.
    active_keys: dict[str, set[str]] = {}
    # Deferring a container should mean "stop telling me about this one", not
    # just move it to another tab — so the notification list uses the same
    # active-deferral rule as the dashboard (issue #20). Deferrals still expire
    # normally, at which point the container starts being reported again.
    _today = datetime.date.today().isoformat()
    deferred_count = 0
    _unused_on = unused_images_enabled()

    def _not_deferred(deferred: dict, name: str) -> bool:
        d = (deferred or {}).get(name)
        return not (d and d.get("until", "") > _today)

    try:
        # ── Local host (existing behaviour, completely unchanged) ─────────────
        try:
            local_client = docker.from_env()
            local_available = _scan_host(local_client, "local")
            with _state_lock:
                state = load_state()
                state["available"] = local_available
                state["last_check"] = datetime.datetime.utcnow().isoformat() + "Z"
                save_state(state)
            _local_deferred = state.get("deferred", {})
            updates = [n for n, v in local_available.items() if v["has_update"]]
            notify_updates = [n for n in updates if _not_deferred(_local_deferred, n)]
            all_updates.extend([(None, n, f"local:{n}", local_available[n].get("remote_digest"))
                                for n in notify_updates])
            active_keys["local"] = {f"local:{n}" for n in updates}
            _held = len(updates) - len(notify_updates)
            deferred_count += _held
            print(f"[checker:local] Done — {len(updates)} update(s)."
                  + (f" {_held} deferred, not notified." if _held else ""))
            if _unused_on:
                try:
                    _found = _scan_unused_images(local_client, "local")
                    with _state_lock:
                        _s = load_state()
                        _s["unused_images"] = _found
                        save_state(_s)
                    _note_unused_images(_found, "local", None, all_updates, active_keys)
                except Exception as e:
                    print(f"[checker:local] Unused-image scan failed: {e}")
        except Exception as e:
            print(f"[checker:local] Fatal: {e}")

        # ── Remote hosts ───────────────────────────────────────────────────────
        for host in load_hosts():
            host_id   = host["id"]
            host_name = host["name"]
            try:
                client = get_docker_client(host.get("url"))
                client.ping()
                available = _scan_host(client, host_id)
                # Do all Docker I/O before reading the state we are about to modify.
                unused = None
                if _unused_on:
                    try:
                        unused = _scan_unused_images(client, host_id)
                        _note_unused_images(unused, host_id, host_name, all_updates, active_keys)
                    except Exception as e:
                        print(f"[checker:{host_id}] Unused-image scan failed: {e}")
                with _state_lock:
                    hs = load_host_state(host_id)
                    hs["available"] = available
                    hs["last_check"] = datetime.datetime.utcnow().isoformat() + "Z"
                    hs["status"] = "online"
                    hs.pop("last_error", None)
                    if unused is not None and unused_images_enabled(load_state()):
                        hs["unused_images"] = unused
                    save_host_state(host_id, hs)
                updates = [n for n, v in available.items() if v["has_update"]]
                notify_updates = [n for n in updates
                                  if _not_deferred(hs.get("deferred", {}), n)]
                all_updates.extend([(host_name, n, f"{host_id}:{n}", available[n].get("remote_digest"))
                                    for n in notify_updates])
                active_keys[host_id] = {f"{host_id}:{n}" for n in updates}
                _held = len(updates) - len(notify_updates)
                deferred_count += _held
                print(f"[checker:{host_id}] Done — {len(updates)} update(s)."
                      + (f" {_held} deferred, not notified." if _held else ""))
            except Exception as e:
                print(f"[checker:{host_id}] Offline: {e}")
                with _state_lock:
                    hs = load_host_state(host_id)
                    hs["status"]     = "offline"
                    hs["last_error"] = str(e)
                    save_host_state(host_id, hs)

        count = len(all_updates)
        _rl = ", ".join(f"{h}: {v} left" for h, v in _rate_limit_seen.items())
        print(f"[checker] Complete — {count} total update(s)."
              + (f" Registry rate limit — {_rl}." if _rl else ""))

        delivered: list[tuple[str | None, str, str, str | None]] = []
        if notify and count > 0:
            with _state_lock:
                _st = load_state()
            _notified = _st.get("notified") or {}
            if _st.get("notify_new_only", False):
                # An update is "new" if its registry digest differs from the one
                # we last told the user about. No digest -> can't tell -> report.
                fresh = [u for u in all_updates if not (u[3] and _notified.get(u[2]) == u[3])]
            else:
                fresh = list(all_updates)
            earlier = count - len(fresh)
        else:
            fresh, earlier = [], 0

        if fresh:
            # Group by host label for a clean notification body
            by_host: dict[str, list[str]] = {}
            for host_label, cname, _k, _d in fresh:
                display_label = ui_t("notify.local_host") if host_label is None else host_label
                by_host.setdefault(display_label, []).append(cname)

            body = _notification_body(by_host)
            # Deferred containers aren't listed, but say how many are being held
            # back — otherwise a shorter notification looks like updates went
            # missing, and something deferred months ago becomes invisible.
            if deferred_count:
                body += "\n" + ui_t("notify.deferred_held", count=deferred_count)
            # Likewise for updates left out because we already announced them.
            if earlier:
                body += "\n" + ui_t("notify.earlier_pending", count=earlier)
            n_fresh = len(fresh)
            if send_notification(
                title=(ui_t("notify.updates_title_plural", count=n_fresh) if n_fresh != 1 else ui_t("notify.updates_title", count=n_fresh)),
                body=body,
            ):
                delivered = fresh

        if notify:
            _record_notified(delivered, active_keys)

    except Exception as e:
        print(f"[checker] Fatal error: {e}")
    finally:
        _check_running = False
        _check_lock.release()


# ── Container recreation (Watchtower pattern) ─────────────────────────────────

def _exposed_ports(cfg: dict) -> list:
    """Convert a container's ExposedPorts dict ({"7575/tcp": {}}) into the
    (port, proto) tuples docker-py's create_container expects. Passing the raw
    "PORT/proto" strings makes docker-py re-append the protocol, producing a
    bogus "PORT/proto/proto" exposed port that no longer matches PortBindings,
    which silently breaks host-port publishing on user-defined networks."""
    out = []
    for key in (cfg.get("ExposedPorts") or {}).keys():
        port, _, proto = key.partition("/")
        try:
            port = int(port)
        except ValueError:
            pass
        out.append((port, proto or "tcp"))
    return out


def _expected_download_bytes(container_name: str, host_id: str,
                             client=None, image_name: str | None = None) -> int | None:
    """The checker's compressed-download estimate for this container, if it has
    one. Read from state (a file read, not a registry call), so it costs nothing
    at pull time. None when the check hasn't sized the pull, or it's zero.

    The estimate goes stale when another container pulls the same tag first:
    four containers share `nginx:alpine`, so after one updated the other three
    still carried a 25MB estimate for a pull that would download nothing — and
    because Docker sends no per-layer events for an already-current image,
    nothing replaced it, so the entry sat at `0 / 25MB, 0%` until it vanished.
    When the digest the check saw is already among the local image's
    RepoDigests, the pull is a no-op and there is no estimate to give."""
    try:
        if host_id == "local":
            with _state_lock:
                entry = load_state().get("available", {}).get(container_name)
        else:
            entry = load_host_state(host_id).get("available", {}).get(container_name)
        entry = entry or {}
        size = entry.get("download_size")
        if not (isinstance(size, int) and not isinstance(size, bool) and size > 0):
            return None
        remote_digest = entry.get("remote_digest")
        if client is not None and image_name and remote_digest:
            try:
                local = client.images.get(image_name).attrs.get("RepoDigests") or []
                if any(str(d).endswith("@" + remote_digest) for d in local):
                    return None
            except Exception:
                pass  # can't tell — keep the estimate rather than guess
        return size
    except Exception:
        return None


# Docker's per-layer events, mapped to the stage each puts a layer in. Order
# matters: a layer's stage only ever moves forward.
_LAYER_STAGE = {
    "Pulling fs layer": "queued", "Waiting": "queued",
    "Downloading": "downloading",
    "Verifying Checksum": "downloaded", "Download complete": "downloaded",
    "Extracting": "extracting",
    "Pull complete": "done", "Already exists": "done",
}
_STAGE_ORDER = ("queued", "downloading", "downloaded", "extracting", "done")


def _pull_phase(layers: dict, current: str = "starting") -> str:
    """Where a whole pull is, from its layers: still `downloading` while any
    layer is queued or in flight; `extracting` once nothing is left to download
    but layers are still being unpacked.

    The byte counts stop at 100% when the download ends, but unpacking a large
    image can take far longer than downloading it (53s after a 13s download on
    this NAS; minutes for Open WebUI), and the entry lives until it's finished.
    Without a phase that reads as stuck.

    `finishing` is never inferred here — only Docker's closing "Status:" line
    sets it. When every layer seen so far is done we can't tell whether the pull
    is ending or more layers are about to be announced: a partly cached image
    opens with a run of "Already exists", and on a loaded host the rest can be
    seconds behind. The first version called that `finishing` and then went back
    to `downloading` nine seconds later, found only by pulling a real image. So
    with nothing to go on, the phase holds."""
    stages = [layer["stage"] for layer in layers.values()]
    if not stages:
        return "starting"
    if any(s in ("queued", "downloading") for s in stages):
        return "downloading"
    if any(s in ("downloaded", "extracting") for s in stages):
        return "extracting"
    return current


def _record_pull_progress(pull: dict, layers: dict, chunk: dict,
                          expected_bytes: int | None = None) -> None:
    """Aggregate download bytes, not extraction bytes or repeated layer events.

    Docker downloads a few layers at a time and a layer only reports its size
    once it starts, so the stream alone can't give a total until the last layer
    begins — on a real 8-layer pull that was the first 57% of the transfer. If
    the checker already sized this pull (`expected_bytes`), use it as the total
    until the stream's own is complete, flagged `total_estimated`, and cap the
    percentage at 99 so an estimate never claims the download is finished."""
    layer_id = chunk.get("id")
    status = chunk.get("status", "")
    if not layer_id and status.startswith("Status:"):
        # Docker's closing line ("Image is up to date" / "Downloaded newer
        # image"): every layer is done, only the end of the stream is left.
        pull["phase"] = "finishing"
        return
    if not layer_id or status not in _LAYER_STAGE:
        return
    layer = layers.setdefault(layer_id, {"current": 0, "total": None, "stage": "queued"})
    if _STAGE_ORDER.index(_LAYER_STAGE[status]) >= _STAGE_ORDER.index(layer["stage"]):
        layer["stage"] = _LAYER_STAGE[status]
    if status == "Already exists":
        layer.update(current=0, total=0)
    elif status == "Downloading":
        detail = chunk.get("progressDetail") or {}
        total = detail.get("total")
        current = detail.get("current")
        if isinstance(total, int) and total >= 0:
            layer["total"] = total
        if isinstance(current, int) and current >= 0:
            layer["current"] = current
        if layer["total"] is not None:
            layer["current"] = min(layer["current"], layer["total"])
    elif status in ("Verifying Checksum", "Download complete", "Extracting", "Pull complete"):
        if layer["total"] is not None:
            layer["current"] = layer["total"]

    progress_bytes = sum(layer["current"] for layer in layers.values())
    total_bytes = (
        sum(layer["total"] for layer in layers.values())
        if all(layer["total"] is not None for layer in layers.values()) else None
    )
    estimated = False
    if total_bytes is None and expected_bytes:
        # never let the estimate sit below what has already arrived
        total_bytes, estimated = max(expected_bytes, progress_bytes), True
    percent = (
        None if total_bytes is None else
        round(100 * progress_bytes / total_bytes, 2) if total_bytes else 100.0
    )
    if estimated and percent is not None:
        percent = min(percent, 99.0)
    pull.update(
        progress_bytes=progress_bytes,
        total_bytes=total_bytes,
        percent_complete=percent,
        total_estimated=estimated,
        phase=_pull_phase(layers, pull.get("phase", "starting")),
        # Layers Docker has announced so far, and how many are fully unpacked.
        # Unpacking has no byte count of its own, so this is the only honest
        # progress there is while a big image is being extracted.
        layers_done=sum(1 for layer in layers.values() if layer["stage"] == "done"),
        layers_total=len(layers),
    )


def _pull_image(client, image_name: str, container_name: str, host_id: str,
                expected_bytes: int | None = None):
    """Track a streamed pull until it finishes, fails, or is closed by cancellation."""
    key = _container_key(container_name, host_id)
    pull = {
        "id": key, "image": image_name, "container": container_name,
        "host_id": host_id,
        "started_at": datetime.datetime.utcnow().isoformat() + "Z",
        "progress_bytes": 0, "total_bytes": None, "percent_complete": None,
        "total_estimated": False, "phase": "starting",
        "layers_done": 0, "layers_total": 0,
    }
    if expected_bytes:
        pull.update(total_bytes=expected_bytes, percent_complete=0.0, total_estimated=True)
    layers: dict[str, dict] = {}
    stream = None
    with _pulls_lock:
        _active_pulls[key] = pull
    try:
        stream = client.api.pull(image_name, stream=True, decode=True)
        for chunk in stream:
            with _pulls_lock:
                _record_pull_progress(pull, layers, chunk, expected_bytes)
            yield chunk
    finally:
        with _pulls_lock:
            _active_pulls.pop(key, None)
        if stream is not None:
            close = getattr(stream, "close", None)
            if close is not None:
                close()


def apply_update(container_name: str, host_id: str = "local",
                 reserved: bool = False) -> None:
    # `reserved=True` means the caller already claimed this container via
    # _reserve_operation (the API routes do, to close the double-start race).
    key = _container_key(container_name, host_id)
    if not reserved and _reserve_operation(container_name, host_id) is None:
        print(f"[update:{host_id}:{container_name}] already in progress — skipping")
        return
    with _logs_lock:
        _update_logs.setdefault(key, [])
    log = _update_logs[key]

    image_name = "?"  # will be overwritten once container config is read
    _backup_clone = None          # Compose-safe backup copy, see _create_backup_clone
    _clone_in_use = False         # promoted to the backup, or handed to the self-update helper

    def emit(line: str) -> None:
        print(f"[update:{host_id}:{container_name}] {line}")
        log.append(line)

    try:
        # Resolve Docker client (generous timeout — pulls can be slow)
        if host_id == "local":
            client = get_docker_client()
        else:
            hosts = load_hosts()
            host = next((h for h in hosts if h["id"] == host_id), None)
            if not host:
                emit(f"\nERROR: Host '{host_id}' not found.")
                return
            client = get_docker_client(host.get("url"))

        if host_id == "local":
            with _state_lock:
                if container_name in load_state().get("pending_operations", {}):
                    raise RuntimeError("Resolve the interrupted operation before updating.")
        container   = client.containers.get(container_name)
        old_id      = container.id
        attrs       = container.attrs
        cfg         = attrs["Config"]
        hcfg        = _keep_anonymous_volumes(attrs)
        nets        = attrs["NetworkSettings"]["Networks"]
        image_name  = cfg.get("Image", "?")
        old_image_id = attrs.get("Image")
        if _auto_remove(attrs):
            emit(f"'{container_name}' was started with --rm, so Docker would delete it as soon "
                 "as it stopped. It has not been touched. Recreate it yourself to update it.")
            raise RuntimeError("not updated: started with --rm (auto-remove)")
        # Read now, while the old image can still be looked up (issue #40).
        _hc_override = _own_healthcheck(client, cfg, old_image_id)

        emit(f"Container : {container_name}")
        emit(f"Host      : {host_id}")
        emit(f"Image     : {image_name}")
        emit("")
        dependents = _namespace_dependents(client, container_name, old_id, emit)
        if dependents:
            emit(f"Note: {', '.join(dependents)} share(s) this container's network or "
                 f"namespace and will be reconnected afterwards.")
        if _compose_project(cfg):
            emit("▶ Preparing a Compose-safe backup copy...")
            _backup_clone = _create_backup_clone(client, container_name, cfg, hcfg, nets,
                                                 image_name, old_id, old_image_id, emit)
        emit("▶ Pulling latest image...")

        # Docker reports pull failures as an `error` field inside the stream
        # rather than raising, so this must be treated as fatal — otherwise a
        # failed pull (bad auth, missing tag, network drop) would fall through
        # and we'd replace a working container using whatever image is present.
        # Cancellation is only honoured here, during the pull, because nothing
        # has been touched yet. Once we move on to stop/rename/recreate below,
        # interrupting would risk leaving the container half-swapped.
        _pull_error = None
        _pull_cancelled = False
        with closing(_pull_image(client, image_name, container_name, host_id,
                                 _expected_download_bytes(container_name, host_id,
                                                          client, image_name))) as pull:
            for chunk in pull:
                with _logs_lock:
                    _pull_cancelled = key in _update_cancel
                if _pull_cancelled:
                    break
                status = chunk.get("status", "")
                detail = chunk.get("progress", "") or chunk.get("error", "")
                if status in ("Pulling from", "Status: Image is up to date for",
                              "Status: Downloaded newer image for") or "Pull complete" in status:
                    emit(f"  {status} {detail}".rstrip())
                if "error" in chunk:
                    _pull_error = chunk.get("error") or str(chunk.get("errorDetail") or "unknown")
                    emit(f"  ERROR: {_pull_error}")
        if _pull_cancelled:
            emit("\nCANCELLED: Pull cancelled — no change to the container.")
            emit(f"  '{container_name}' has NOT been touched and is still running.")
            return
        if _pull_error:
            emit("\nERROR: Pull failed — aborting before any change to the container.")
            emit(f"  {_pull_error}")
            emit(f"  '{container_name}' has NOT been touched and is still running.")
            raise RuntimeError(f"pull failed: {_pull_error}")

        # Confirm the tag actually resolves to a local image now. A pull that
        # reported no error but left nothing usable must not proceed either.
        try:
            _pulled = client.images.get(image_name)
            _new_image_id = _pulled.id
        except docker.errors.ImageNotFound:
            emit(f"\nERROR: Image '{image_name}' is not available locally after the pull.")
            emit(f"  '{container_name}' has NOT been touched and is still running.")
            raise RuntimeError(f"image unavailable after pull: {image_name}")
        if old_image_id and _new_image_id == old_image_id:
            emit("  (image unchanged — recreating with the same image)")

        # ── Self-update detection ─────────────────────────────────────────────
        # If we're updating our own container, we can't do the stop/rename/
        # recreate ourselves — that would kill the process mid-flight. Instead
        # spawn a helper container using the just-pulled new image; it waits
        # for us to exit, then renames us to _old (rollback point), recreates
        # us with the new image, and rolls back automatically if it fails.
        _is_self = host_id == "local" and (
            (_OWN_CONTAINER_ID and (old_id == _OWN_CONTAINER_ID
                                    or old_id.startswith(_OWN_CONTAINER_ID)))
            or (_OWN_HOSTNAME and cfg.get("Hostname") == _OWN_HOSTNAME)
        )
        if _is_self:
            emit("\n♻ Self-update detected — docker-updater is updating itself.")
            emit("  Preparing handoff to helper container...")
            _su_nets = _network_specs(nets, old_id)
            # Read backup settings and include in spec so the helper knows
            # whether to keep or remove the _old container after a successful update.
            with _state_lock:
                _su_bst = load_state()
            _su_backup_enabled = _su_bst.get("backup_enabled", False)
            _su_backup_hours   = int(_su_bst.get("backup_hours", 24))
            _su_cleanup_images = _su_bst.get("cleanup_images", False)

            # Find the host-side path for /app/data so the helper can mount it
            # and write the rollback entry + history to state.json.
            _su_data_host = None
            for _bind in (hcfg.get("Binds") or []):
                _parts = _bind.split(":")
                if len(_parts) >= 2 and _parts[1] == "/app/data":
                    _su_data_host = _parts[0]
                    break

            for mount in attrs.get("Mounts", []):
                if mount.get("Destination") == DATA_DIR:
                    _su_data_host = mount.get("Name") or mount.get("Source") or _su_data_host
                    break
            _su_spec = json.dumps({
                "name": container_name, "image": image_name,
                "cfg": cfg, "hcfg": hcfg, "full_nets": _su_nets,
                "backup_enabled": _su_backup_enabled,
                "backup_hours": _su_backup_hours,
                "cleanup_images": _su_cleanup_images,
                "old_image_id": old_image_id,
                "healthcheck": _hc_override,
                "container_id": old_id,
                "previous_backup": _su_bst.get("rollbacks", {}).get(container_name),
                "backup_clone_id": _backup_clone.id if _backup_clone is not None else None,
                "backup_clone": _backup_clone.name if _backup_clone is not None else None,
            })
            _su_spec_b64 = base64.b64encode(_su_spec.encode()).decode()
            _su_volumes = {
                "/var/run/docker.sock": {"bind": "/var/run/docker.sock", "mode": "rw"},
            }
            if _su_data_host:
                _su_volumes[_su_data_host] = {"bind": "/app/data", "mode": "rw"}
                emit("  Data volume found — rollback + history will be recorded.")
            else:
                emit("  Data volume path not detected — rollback won't appear in UI")
            try:
                client.containers.run(
                    image_name,
                    environment={"DOCKER_UPDATER_SELF_UPDATE_SPEC_B64": _su_spec_b64},
                    volumes=_su_volumes,
                    detach=True,
                    remove=True,
                )
                _clone_in_use = _backup_clone is not None   # the helper now owns it
                emit("  Helper spawned — docker-updater will restart in ~10 seconds.")
                emit("\nSUCCESS: Self-update handed off. The page will be unreachable")
                emit("  briefly while the new container starts. Refresh after 30s.")
            except Exception as su_err:
                emit(f"\nERROR spawning self-update helper: {su_err}")
                emit("  Pull succeeded — to finish the update, manually recreate this")
                emit(f"  container using image: {image_name}")
            return
        # ─────────────────────────────────────────────────────────────────────
        old_name = _backup_name(container_name, _rollbacks_for_host(host_id).get(container_name))
        old_container = container
        # Read backup setting before recreation so we know what to do on success
        with _state_lock:
            _bst = load_state()
        _backup_enabled = _bst.get("backup_enabled", False)
        _backup_hours   = int(_bst.get("backup_hours", 24))
        _cleanup_images = _bst.get("cleanup_images", False)

        emit("▶ Recreating container...")

        hcfg = _remap_namespaces(hcfg)
        network_mode = hcfg.get("NetworkMode", "bridge")
        hc = client.api.create_host_config(
            binds=hcfg.get("Binds") or [],
            mounts=_mounts_from_hcfg(hcfg),
            port_bindings=hcfg.get("PortBindings") or {},
            network_mode=network_mode,
            restart_policy=hcfg.get("RestartPolicy"),
            cap_add=hcfg.get("CapAdd"), cap_drop=hcfg.get("CapDrop"),
            privileged=hcfg.get("Privileged", False),
            security_opt=hcfg.get("SecurityOpt"), devices=hcfg.get("Devices"),
            extra_hosts=hcfg.get("ExtraHosts"), dns=hcfg.get("Dns"),
            dns_search=hcfg.get("DnsSearch"), volumes_from=hcfg.get("VolumesFrom"),
            pid_mode=hcfg.get("PidMode") or "", ipc_mode=hcfg.get("IpcMode") or "",
            tmpfs=hcfg.get("Tmpfs"),
        )
        _carry_over_hostconfig(hc, hcfg)

        full_nets = _network_specs(nets, old_id)

        simple_net_name = next(iter(full_nets), None)
        simple_nc = None
        if simple_net_name:
            simple_nc = client.api.create_networking_config({
                simple_net_name: client.api.create_endpoint_config(
                    **_endpoint_kwargs(full_nets[simple_net_name]))
            })

        # ── Recreation with rollback ──────────────────────────────────────────
        cutover = _Cutover(client, container_name, container,
                            _rollbacks_for_host(host_id).get(container_name), emit,
                            track=host_id == "local")
        new_c = None
        try:
            emit("▶ Stopping old container...")
            cutover.begin()
            new_c = client.api.create_container(
                image=image_name, name=container_name,
                user=cfg.get("User", ""),
                detach=True, environment=cfg.get("Env"), command=cfg.get("Cmd"),
                entrypoint=cfg.get("Entrypoint"), labels=cutover.labels(cfg),
                volumes=list((cfg.get("Volumes") or {}).keys()) or None,
                working_dir=cfg.get("WorkingDir", ""),
                host_config=hc, networking_config=simple_nc,
                **_identity_kwargs(cfg, network_mode),
                **_container_extras(cfg, _hc_override),
            )

            # The primary network (simple_net_name) is already attached at create
            # time via networking_config, carrying its static IP and aliases, and
            # NetworkMode matches it so published ports bind correctly. Only
            # connect any *additional* networks here — never disconnect/reconnect
            # the primary, as that tears down port publishing on user-defined nets.
            if network_mode != "host" and full_nets:
                for net_name, net_info in full_nets.items():
                    if net_name == simple_net_name:
                        continue
                    client.api.connect_container_to_network(
                        new_c["Id"], net_name, **_endpoint_kwargs(net_info))

            client.api.start(new_c["Id"])

            # Verify the new container actually stayed up.
            emit("▶ Verifying the new container...")
            _ok, _health_ok, _why = _container_is_up(client, container_name)
            if not _ok:
                raise RuntimeError(f"new container did not stay up: {_why}")
            started = client.containers.get(container_name)
            if started.id != new_c["Id"]:
                raise RuntimeError("Replacement identity changed during verification")

            # Keep the old container if retention is on, or if we could not
            # positively confirm the new one is healthy — never remove the only
            # way back on the strength of an unproven replacement.
            _keep_backup = _backup_enabled or not _health_ok
            # Bound unconditionally: it is only read when _keep_backup is true,
            # but that correlation isn't provable by a type checker.
            _expires = None
            if _keep_backup:
                _expires = (datetime.datetime.utcnow() + datetime.timedelta(hours=_backup_hours)).isoformat() + "Z"
                if _backup_enabled:
                    emit(f"  Backup '{old_name}' kept for {_backup_hours}h — rollback available.")
                else:
                    emit(f"  {_why.capitalize()} — keeping '{old_name}' until the "
                         f"new container reports healthy (at most {_backup_hours}h), "
                         f"rather than removing the only way back now.")
                if _backup_clone is not None and _promote_backup_clone(
                        client, _backup_clone, old_container, container_name, emit, target=old_name):
                    _clone_in_use = True
                if _cleanup_images:
                    emit("  Old image kept while that backup exists. It will be "
                         "removed when the backup is released, deleted or expires.")
            else:
                emit("▶ Removing old container...")
                try:
                    old_container.remove()
                except Exception as exc:
                    emit(f"  {old_name} needs manual cleanup: {exc}")
                if _cleanup_images:
                    _cleanup_old_image(client, old_image_id, started.attrs.get("Image"), emit)
            emit(f"\nSUCCESS: {container_name} updated and running.")

        except Exception as recreate_err:
            emit(f"\nERROR during recreation: {recreate_err}")
            touched = cutover.stopping
            if touched:
                emit("▶ Rolling back to previous container...")
            try:
                cutover.restore(new_c)
                emit("  Rollback successful — previous container restored." if touched
                     else f"  '{container_name}' was not stopped or changed.")
                if touched:   # a restart gives it a new namespace
                    _rejoin_dependents(client, host_id, container_name, dependents,
                                       old_id, old_id, emit)
            except _OriginalGone as gone:
                emit(f"  {gone}")
            except Exception as rb_err:
                emit(f"  Manual intervention required: {rb_err}. Check '{old_name}'.")
            raise
        # ── End rollback block ────────────────────────────────────────────────

        history_entry = {
            "container": container_name, "image": image_name,
            "updated_at": datetime.datetime.utcnow().isoformat() + "Z",
            "status": "success", "host_id": host_id,
        }
        rollback_entry = {
            "container_id": _backup_clone.id if _clone_in_use else old_id,
            "backup_name": old_name,
            "backed_up_at": datetime.datetime.utcnow().isoformat() + "Z",
            "expires_at": _expires,
            "restart_policy": hcfg.get("RestartPolicy", {"Name": "unless-stopped"}),
            # "health": kept only because the healthcheck hadn't passed yet, so
            # the sweep may release it early once it does. "retention": the
            # user asked for backups — keep for the full window regardless.
            "reason": "retention" if _backup_enabled else "health",
        } if _keep_backup else None
        if host_id == "local":
            with _state_lock:
                state = load_state()
                _mark_current(state, container_name)
                state["history"].insert(0, history_entry)
                state["history"] = state["history"][:50]
                if rollback_entry:
                    state.setdefault("rollbacks", {})[container_name] = rollback_entry
                else:
                    state.setdefault("rollbacks", {}).pop(container_name, None)
                state.get("pending_operations", {}).pop(container_name, None)
                save_state(state)
                cutover.marked = False
        else:
            with _state_lock:
                hs = load_host_state(host_id)
                _mark_current(hs, container_name)
                hs.setdefault("history", []).insert(0, history_entry)
                hs["history"] = hs["history"][:50]
                if rollback_entry:
                    hs.setdefault("rollbacks", {})[container_name] = rollback_entry
                else:
                    hs.setdefault("rollbacks", {}).pop(container_name, None)
                save_host_state(host_id, hs)
        cutover.commit()
        _rejoin_dependents(client, host_id, container_name, dependents,
                           old_id, new_c["Id"], emit)
        # ── Restart sibling compose-stack members (opt-in, issue #12) ─────────
        try:
            with _state_lock:
                _rs_enabled = load_state().get("restart_stack", False)
            _proj = (cfg.get("Labels") or {}).get("com.docker.compose.project")
            if _rs_enabled and _proj:
                _schedule_stack_restart(client, host_id, _proj, container_name, emit)
        except Exception as _rs_err:
            print(f"[stack-restart] schedule error: {_rs_err}")

    except Exception as e:
        emit(f"\nERROR: {e}")
        history_entry = {
            "container": container_name, "image": image_name,
            "updated_at": datetime.datetime.utcnow().isoformat() + "Z",
            "status": f"error: {e}", "host_id": host_id,
        }
        if host_id == "local":
            with _state_lock:
                state = load_state()
                state["history"].insert(0, history_entry)
                state["history"] = state["history"][:50]
                save_state(state)
        else:
            with _state_lock:
                hs = load_host_state(host_id)
                hs.setdefault("history", []).insert(0, history_entry)
                hs["history"] = hs["history"][:50]
                save_host_state(host_id, hs)
    finally:
        if _backup_clone is not None and not _clone_in_use:
            try:
                _backup_clone.remove()
            except Exception:
                pass
        _persist_log(key, container_name, host_id)
        with _logs_lock:
            _update_running.discard(key)
            _update_cancel.discard(key)


# ── Rollback ─────────────────────────────────────────────────────────────────

def apply_rollback(container_name: str, host_id: str = "local",
                   reserved: bool = False) -> None:
    key = _container_key(container_name, host_id)
    if not reserved and _reserve_operation(container_name, host_id) is None:
        print(f"[rollback:{host_id}:{container_name}] already in progress — skipping")
        return
    with _logs_lock:
        _update_logs.setdefault(key, [])
    log = _update_logs[key]

    outgoing_copy = None

    def emit(line: str) -> None:
        print(f"[rollback:{host_id}:{container_name}] {line}")
        log.append(line)

    try:
        if host_id == "local":
            client = get_docker_client()
        else:
            hosts = load_hosts()
            host = next((h for h in hosts if h["id"] == host_id), None)
            if not host:
                emit(f"\nERROR: Host '{host_id}' not found.")
                return
            client = get_docker_client(host.get("url"))

        old_name = _backup_name(container_name, _rollbacks_for_host(host_id).get(container_name))
        emit(f"Container : {container_name}")
        emit(f"Host      : {host_id}")
        emit("")

        # ── Preflight ─────────────────────────────────────────────────────────
        # Verify the backup is actually usable BEFORE touching the live
        # container. Previously the current container was stopped and removed
        # first, so a missing/unusable backup left the service destroyed with
        # nothing to restore. Never take the service down on a hope.
        emit("▶ Verifying backup before making any changes...")
        try:
            old_container = client.containers.get(old_name)
        except docker.errors.NotFound:
            emit(f"\nERROR: No backup container '{old_name}' found.")
            emit("  The current container has NOT been touched and is still running.")
            raise RuntimeError(f"rollback aborted — backup '{old_name}' not found")

        if not _verified_backup(old_container, container_name, _rollbacks_for_host(host_id).get(container_name)):
            raise RuntimeError(f"Cannot verify backup {old_name}; check it in Docker before rolling back.")
        _bk_image = (old_container.attrs.get("Config") or {}).get("Image")
        _bk_image_id = old_container.attrs.get("Image")
        if not _bk_image_id:
            emit("\nERROR: Backup container has no image reference.")
            emit("  The current container has NOT been touched and is still running.")
            raise RuntimeError("rollback aborted — backup has no image reference")
        try:
            client.images.get(_bk_image_id)
        except docker.errors.ImageNotFound:
            if not _containerd_image_store(client):
                emit(f"\nERROR: The backup's image is no longer present ({_bk_image}).")
                emit("  It was probably removed by an image cleanup.")
                emit("  The current container has NOT been touched and is still running.")
                raise RuntimeError("rollback aborted — backup image missing")
            # On the containerd image store (the default for new Docker 29
            # installs) the superseded image stops being addressable once its tag
            # has moved, although the backup container still has its filesystem and
            # starts fine. Aborting here made every rollback fail on such hosts. If
            # it genuinely can't start, the recovery below puts the current
            # container straight back.
            emit("  Note: the backup's image can't be looked up any more (normal on the "
                 "containerd image store). Continuing: if the backup does not start, "
                 "the current container is restored.")
        _dead = _missing_namespace(client, old_container.attrs.get("HostConfig") or {})
        if _dead:
            emit(f"\nERROR: The backup joins the network or namespace of container {_dead[:12]}, "
                 "which no longer exists or is stopped, so it could not start.")
            emit("  The current container has NOT been touched.")
            raise RuntimeError("rollback aborted — the backup's shared container is gone")
        emit(f"  Backup OK — '{old_name}' ({_bk_image}).")

        with _state_lock:
            settings = load_state()
        keep_for_retention = settings.get("backup_enabled", False)
        backup_hours = int(settings.get("backup_hours", 24))
        if host_id == "local" and container_name in settings.get("pending_operations", {}):
            raise RuntimeError("Resolve the interrupted operation before rollback.")
        emit("▶ Stopping current container...")
        cutover = None
        dependents, outgoing_id = {}, ""
        try:
            current = client.containers.get(container_name)
        except docker.errors.NotFound:
            emit("  Current container not found, continuing...")
        else:
            if _auto_remove(current.attrs):
                raise RuntimeError(f"'{container_name}' was started with --rm; stopping it would delete "
                                   "it, so it has not been touched.")
            cfg = current.attrs["Config"]
            outgoing_id = current.id
            dependents = _namespace_dependents(client, container_name, outgoing_id, emit)
            if dependents:
                emit(f"Note: {', '.join(dependents)} share(s) this container's network or "
                     f"namespace and will be reconnected afterwards.")
            if _compose_project(cfg):
                outgoing_copy = _create_backup_clone(
                    client, container_name, cfg, _keep_anonymous_volumes(current.attrs),
                    current.attrs["NetworkSettings"]["Networks"], cfg["Image"],
                    current.id, current.attrs.get("Image"), emit, rollback=True)
                if outgoing_copy is None:
                    raise RuntimeError("Cannot prepare a Compose-safe rollback. Current service left untouched.")
            cutover = _Cutover(client, container_name, current, None, emit,
                                track=host_id == "local", rollback=True)
            try:
                cutover.begin()
            except Exception:
                cutover.restore()
                raise

        def _unpark(why: str) -> None:
            if cutover is not None:
                emit(why)
                cutover.restore()
                emit("  Previous container is running again.")
                _rejoin_dependents(client, host_id, container_name, dependents,
                                   outgoing_id, outgoing_id, emit)

        emit("▶ Restoring previous container...")
        _compose_safe = bool((old_container.attrs.get("Config", {}).get("Labels") or {})
                             .get(_BACKUP_OF_LABEL))
        try:
            old_container.rename(container_name)
        except Exception as _promote_err:
            # The backup could not take over the name. Nothing is serving it, so
            # put the container we parked back before giving up.
            emit(f"\nERROR: Could not promote the backup: {_promote_err}")
            _unpark("Restoring the container we rolled back from...")
            raise RuntimeError(f"rollback aborted — could not promote backup: {_promote_err}")
        # Restore the original restart policy (was set to "no" when backup was made).
        try:
            if host_id == "local":
                _rb_state = load_state()
            else:
                _rb_state = load_host_state(host_id)
            _orig_policy = (_rb_state.get("rollbacks", {})
                            .get(container_name, {})
                            .get("restart_policy", {"Name": "unless-stopped"}))
            client.api.update_container(old_container.id, restart_policy=_orig_policy)
        except Exception:
            pass
        _health_ok = False
        try:
            if _compose_safe:
                _restore_backup_networks(client, old_container, emit)
            old_container.start()
            _ok, _health_ok, _why = _container_is_up(client, container_name)
            if not _ok:
                raise RuntimeError(_why)
            if client.containers.get(container_name).id != old_container.id:
                raise RuntimeError("Restored container identity changed")
        except Exception as _start_err:
            # The backup didn't come up. Undo the cutover and put the container
            # we were rolling back FROM back into service, rather than leaving
            # nothing running.
            emit(f"\nERROR: The backup did not come up: {_start_err}")
            _demoted = False
            try:
                # Stop it first. An unhealthy or crash-looping container still
                # holds its published ports, and renaming does not release them
                # — so the container we're about to restore would fail to bind.
                try:
                    old_container.stop(timeout=30)
                except Exception:
                    pass
                old_container.rename(old_name)
                _demoted = True
                # It is a backup again, so put its restart policy back to "no";
                # leaving the live policy on it would let a host reboot start it
                # alongside the real container.
                try:
                    client.api.update_container(old_container.id,
                                                restart_policy={"Name": "no"})
                except Exception as e:
                    emit(f"  Note: could not reset backup restart policy: {e}")
            except Exception as e:
                emit(f"  Note: could not return it to '{old_name}': {e}")
            if _demoted:
                _unpark("Restoring the container we rolled back from...")
            else:
                # It still owns the name, so the parked container cannot take it
                # back. Start it so something is serving, and say so plainly.
                emit("  It still holds the name, so the previous container cannot "
                     "take it back — starting it so something is serving.")
                emit(f"  Please check '{container_name}' manually.")
                try:
                    old_container.start()
                except Exception as e:
                    emit(f"  Could not start it either: {e}")
            raise RuntimeError(f"rollback failed, backup would not start: {_start_err}")

        # Retention is a global setting, including for remote hosts. Only a
        # temporary health hold should be released when the service turns healthy.
        _kept_entry = None
        _park = f"{container_name}_rollingback"
        if _health_ok and not keep_for_retention:
            try:
                if cutover:
                    cutover.original.remove()
            except docker.errors.NotFound:
                pass
            except Exception as _rm_err:
                emit(f"  Note: could not remove '{_park}': {_rm_err}")
        elif cutover:
            try:
                if outgoing_copy is not None:
                    outgoing_copy.rename(old_name)
                    _kept, outgoing_copy = outgoing_copy, None
                    try:
                        cutover.original.remove()
                    except Exception as exc:
                        emit(f"  Check {_park} manually: could not remove Compose original: {exc}")
                else:
                    _kept = cutover.original
                    _kept.rename(old_name)
                # begin() disabled restart on the original. Copies are created with restart=no.
                _kept_entry = {
                    "backed_up_at": datetime.datetime.utcnow().isoformat() + "Z",
                    "expires_at": (datetime.datetime.utcnow()
                                   + datetime.timedelta(hours=backup_hours)).isoformat() + "Z",
                    # The policy belongs to the container being kept, not the
                    # one we just promoted.
                    "container_id": _kept.id,
                    "backup_name": old_name,
                    "restart_policy": cutover.policy,
                    "reason": "retention" if keep_for_retention else "health",
                }
                emit(f"  {_why.capitalize()} — kept the previous container "
                     f"as backup '{old_name}'.")
            except docker.errors.NotFound:
                pass
            except Exception as _kp_err:
                emit(f"  Note: could not keep the previous container: {_kp_err}")
        emit(f"\nSUCCESS: {container_name} rolled back to previous version.")
        if _compose_safe:
            emit("  Note: this container came from a backup copy, and a backup can't carry")
            emit("  Docker Compose's labels, so Compose no longer recognises it. `docker compose")
            emit(f"  up` will report that the name '{container_name}' is in use. To hand it back")
            emit("  to Compose, pin the previous image in your compose file, remove this")
            emit(f"  container (`docker rm -f {container_name}`) and run `docker compose up -d`.")

        history_entry = {
            "container": container_name, "image": "↩ rollback",
            "updated_at": datetime.datetime.utcnow().isoformat() + "Z",
            "status": "success", "host_id": host_id,
        }
        if host_id == "local":
            with _state_lock:
                state = load_state()
                _mark_rolled_back(state, container_name)
                if _kept_entry:
                    state.setdefault("rollbacks", {})[container_name] = _kept_entry
                else:
                    state.setdefault("rollbacks", {}).pop(container_name, None)
                state["history"].insert(0, history_entry)
                state["history"] = state["history"][:50]
                state.get("pending_operations", {}).pop(container_name, None)
                save_state(state)
        else:
            with _state_lock:
                hs = load_host_state(host_id)
                _mark_rolled_back(hs, container_name)
                if _kept_entry:
                    hs.setdefault("rollbacks", {})[container_name] = _kept_entry
                else:
                    hs.setdefault("rollbacks", {}).pop(container_name, None)
                hs.setdefault("history", []).insert(0, history_entry)
                hs["history"] = hs["history"][:50]
                save_host_state(host_id, hs)
        _rejoin_dependents(client, host_id, container_name, dependents,
                           outgoing_id, old_container.id, emit)

    except Exception as e:
        emit(f"\nERROR: {e}")
    finally:
        if outgoing_copy is not None:
            try:
                outgoing_copy.remove()
            except Exception as exc:
                emit(f"  Unused rollback copy needs cleanup: {exc}")
        _persist_log(key, container_name, host_id)
        with _logs_lock:
            _update_running.discard(key)


# ── Changelog ─────────────────────────────────────────────────────────────────

def _github_repo_from_labels(labels: dict) -> str | None:
    for key in ("org.opencontainers.image.source", "org.opencontainers.image.url"):
        url = labels.get(key, "")
        m = re.match(r"https?://github\.com/([^/]+/[^/\s]+?)(?:\.git)?/?$", url)
        if m:
            return m.group(1)
    return None


def _github_repo_from_url(url: str) -> str | None:
    """Parse a GitHub URL (repo page, releases page, etc.) into owner/repo."""
    m = re.match(r"https?://github\.com/([^/]+/[^/\s]+?)(?:\.git|/releases|/tags|/)?$", url.strip())
    return m.group(1) if m else None


def _github_repo_from_image(image: str) -> str | None:
    """Parse a GHCR image name into a GitHub owner/repo string.
    Only applied to ghcr.io images — those map 1:1 to a GitHub repo."""
    name = re.split(r"[:@]", image)[0]
    parts = name.split("/")
    if len(parts) >= 3 and parts[0] == "ghcr.io":
        return f"{parts[1]}/{parts[2]}"
    return None


def fetch_changelog(container_name: str, host_id: str = "local") -> dict:
    if host_id == "local":
        client = docker.from_env()
        _cl_state = load_state()
    else:
        hosts = load_hosts()
        host = next((h for h in hosts if h["id"] == host_id), None)
        if not host:
            return {"error": f"Host '{host_id}' not found.", "releases": []}
        client = get_docker_client(host.get("url"))
        _cl_state = load_host_state(host_id)

    container = client.containers.get(container_name)
    labels    = (container.image.attrs.get("Config") or {}).get("Labels") or {}
    repo       = _github_repo_from_labels(labels)
    source_url = labels.get("org.opencontainers.image.source", "")

    # Fall back to manual override if no OCI label
    if not repo:
        override = _cl_state.get("changelog_urls", {}).get(container_name, "")
        if override:
            repo = _github_repo_from_url(override)
            source_url = override

    # Auto-detect GHCR images: ghcr.io/owner/repo always maps to github.com/owner/repo
    if not repo:
        image_name = container.attrs["Config"]["Image"]
        repo = _github_repo_from_image(image_name)
        if repo:
            source_url = f"https://github.com/{repo}"

    if not repo:
        return {"repo": None, "source_url": source_url or None, "releases": [],
                "error": "No GitHub source URL found in image labels."}
    try:
        r = requests.get(
            f"https://api.github.com/repos/{repo}/releases",
            params={"per_page": 5},
            headers={"Accept": "application/vnd.github.v3+json"},
            timeout=10,
        )
        if r.status_code == 404:
            return {"repo": repo, "source_url": source_url, "releases": [],
                    "error": "No releases found on GitHub for this repo."}
        if r.status_code != 200:
            return {"repo": repo, "source_url": source_url, "releases": [],
                    "error": f"GitHub API error {r.status_code}."}
        releases = []
        for rel in r.json()[:5]:
            releases.append({
                "name": rel.get("name") or rel.get("tag_name", ""),
                "tag":  rel.get("tag_name", ""),
                "date": rel.get("published_at", ""),
                "body": rel.get("body") or "",
                "url":  rel.get("html_url", ""),
                "prerelease": rel.get("prerelease", False),
            })
        return {"repo": repo, "source_url": source_url, "releases": releases}
    except Exception as e:
        return {"repo": repo, "source_url": source_url, "releases": [], "error": str(e)}


# ── GitHub webhook ────────────────────────────────────────────────────────────

@app.route("/webhook/github", methods=["POST"])
def webhook_github():
    if GITHUB_WEBHOOK_SECRET:
        sig      = request.headers.get("X-Hub-Signature-256", "")
        expected = "sha256=" + hmac.new(
            GITHUB_WEBHOOK_SECRET.encode(), request.data, hashlib.sha256
        ).hexdigest()
        if not hmac.compare_digest(sig, expected):
            return jsonify({"error": "Invalid signature"}), 401

    event   = request.headers.get("X-GitHub-Event", "")
    payload = request.get_json(silent=True) or {}
    repo    = payload.get("repository", {}).get("full_name", "unknown")
    sender  = payload.get("sender", {}).get("login", "someone")
    title   = body = None

    if event == "issues":
        action = payload.get("action", "")
        issue  = payload.get("issue", {})
        if action == "opened":
            title = ui_t("webhook.issue_opened_title", repo=repo)
            body  = (f"#{issue.get('number')}: {issue.get('title')}\n"
                     f"{ui_t('webhook.opened_by', user=sender)}\n"
                     f"{issue.get('html_url','')}")
        elif action == "closed":
            title = ui_t("webhook.issue_closed_title", repo=repo)
            body  = f"#{issue.get('number')}: {issue.get('title')}"
    elif event == "pull_request":
        action = payload.get("action", "")
        pr     = payload.get("pull_request", {})
        if action == "opened":
            title = ui_t("webhook.pr_opened_title", repo=repo)
            body  = (f"#{pr.get('number')}: {pr.get('title')}\n"
                     f"{ui_t('webhook.opened_by', user=sender)}\n"
                     f"{pr.get('html_url','')}")
        elif action == "closed" and pr.get("merged"):
            title = ui_t("webhook.pr_merged_title", repo=repo)
            body  = f"#{pr.get('number')}: {pr.get('title')}"
    elif event == "watch":
        if payload.get("action") == "started":
            count = payload.get("repository", {}).get("stargazers_count", "?")
            title = ui_t("webhook.star_title", repo=repo)
            body  = ui_t("webhook.starred", user=sender, count=count)
    elif event == "push":
        branch = payload.get("ref", "").replace("refs/heads/", "")
        if branch in ("main", "master"):
            commits = payload.get("commits", [])
            pusher = payload.get("pusher", {}).get("name", "someone")
            title = ui_t("webhook.push_title", branch=branch, repo=repo)
            body = (ui_t("webhook.pushed_one", user=pusher) if len(commits) == 1
                    else ui_t("webhook.pushed_many", user=pusher, count=len(commits)))
            if commits:
                body += f"\n↳ {commits[-1].get('message','').splitlines()[0]}"
    elif event == "release":
        if payload.get("action") == "published":
            rel   = payload.get("release", {})
            title = ui_t("webhook.release_title", repo=repo)
            body  = f"{rel.get('tag_name','')}: {rel.get('name','')}\n{rel.get('html_url','')}"
    elif event == "issue_comment":
        if payload.get("action") == "created":
            issue   = payload.get("issue", {})
            comment = payload.get("comment", {})
            title   = ui_t("webhook.comment_title", repo=repo)
            body    = (f"#{issue.get('number')}: {issue.get('title')}\n"
                       f"{ui_t('webhook.commented_by', user=sender)} {comment.get('body','')[:120]}")

    if title and body:
        # repr() keeps Windows consoles with a legacy code page from failing
        # solely because a notification title contains emoji.
        print(f"[github] {event} -> {title!r}")
        send_notification(title, body)
    return jsonify({"ok": True})


# ── Flask routes ──────────────────────────────────────────────────────────────


# ── Auth ─────────────────────────────────────────────────────────────────────

def _theme_from_state() -> str:
    with _state_lock:
        theme = load_state().get("theme", DEFAULT_THEME)
    if theme not in THEMES:
        theme = DEFAULT_THEME
    return theme


def _api_key_allows(req) -> bool:
    """True for a valid read-only API key on the one endpoint it covers."""
    if not API_KEY or req.method != "GET" or req.path != "/api/status":
        return False
    header = req.headers.get("Authorization", "")
    scheme, _, token = header.partition(" ")
    return scheme.lower() == "bearer" and _const_eq(token.strip(), API_KEY)


@app.before_request
def _require_auth():
    if not AUTH_ENABLED:
        return None
    endpoint = request.endpoint or ""
    path = request.path or ""
    if endpoint in ("login", "logout", "static", "webhook_github"):
        return None
    if path.startswith("/static/"):
        return None
    if session.get("authenticated"):
        return None
    if _api_key_allows(request):
        return None
    if path.startswith("/api/"):
        return jsonify({"error": "Unauthorized"}), 401
    return redirect(url_for("login", next=request.path))


def _safe_next_path(value: str | None) -> str:
    """Return a local absolute path, or the dashboard for unsafe redirects."""
    fallback = url_for("index")
    if not value or not value.startswith("/") or value.startswith("//"):
        return fallback
    if "\\" in value or any(ord(char) < 32 for char in value):
        return fallback
    parsed = urlsplit(value)
    if parsed.scheme or parsed.netloc:
        return fallback
    return value


@app.route("/login", methods=["GET", "POST"])
def login():
    if not AUTH_ENABLED:
        return redirect(url_for("index"))
    if session.get("authenticated"):
        return redirect(url_for("index"))
    error = False
    if request.method == "POST":
        username = request.form.get("username", "")
        password = request.form.get("password", "")
        if _const_eq(username, AUTH_USERNAME) and _const_eq(password, AUTH_PASSWORD):
            session.clear()
            session.permanent = True
            session["authenticated"] = True
            return redirect(_safe_next_path(request.args.get("next")))
        error = True
    return render_template(
        "login.html",
        version=APP_VERSION,
        theme=_theme_from_state(),
        error=error,
        i18n_messages=_load_i18n_messages(),
    )


@app.route("/logout", methods=["POST"])
def logout():
    session.clear()
    if not AUTH_ENABLED:
        return redirect(url_for("index"))
    return redirect(url_for("login"))


@app.route("/")
def index():
    with _state_lock:
        theme = load_state().get("theme", DEFAULT_THEME)
    if theme not in THEMES:
        theme = DEFAULT_THEME
    return render_template(
        "index.html",
        version=APP_VERSION,
        theme=theme,
        auth_enabled=AUTH_ENABLED,
        i18n_messages=_load_i18n_messages(),
    )


@app.route("/api/pulls")
def api_pulls():
    with _pulls_lock:
        pulls = [dict(pull) for pull in _active_pulls.values()]
    response = jsonify({"pulls": pulls})
    response.headers["Cache-Control"] = "no-store"
    return response


def _unused_images_view(state: dict, remote_hosts_info: list) -> list:
    """Unused images from every host's last check, updates first."""
    rows = []
    check_without_digest = images_without_digest_enabled(state)
    def add(host_id, host_name, store):
        for tag, info in (store or {}).items():
            if info.get("locally_built") and not check_without_digest:
                continue
            rows.append({
                "image": tag, "host_id": host_id, "host_name": host_name,
                "status": ("update" if info.get("has_update") else
                           "ok" if info.get("checked") else "unknown"),
                "checked_at": info.get("checked_at"), "size": info.get("size"),
            })
    add("local", "Local", state.get("unused_images"))
    for h in remote_hosts_info:
        add(h["id"], h["name"], load_host_state(h["id"]).get("unused_images"))
    order = {"update": 0, "unknown": 1, "ok": 2}
    rows.sort(key=lambda r: (order.get(r["status"], 9), r["host_name"], r["image"]))
    return rows


def _legacy_backups(state):
    # Include records for stopped services, which do not appear in the live list.
    return {name for name, record in state.get("rollbacks", {}).items()
            if record and not record.get("container_id")
            and name not in state.get("pending_operations", {})}


@app.route("/api/status")
def api_status():
    today = datetime.date.today().isoformat()

    # ── Local state ────────────────────────────────────────────────────────────
    with _state_lock:
        state = load_state()

    check_without_digest = images_without_digest_enabled(state)
    expired = [n for n, d in state.get("deferred", {}).items()
               if d.get("until", "") <= today]
    if expired:
        with _state_lock:
            s = load_state()
            for n in expired:
                s["deferred"].pop(n, None)
            save_state(s)
        with _state_lock:
            state = load_state()

    containers = []
    reviews = _legacy_backups(state)
    offline_backups = []
    pending = state.get("pending_operations", {})
    try:
        client = docker.from_env()
        for container in client.containers.list():
            name       = container.name
            if _is_helper_container(name):
                continue  # skip helper containers created by docker-updater
            image_name = container.attrs["Config"]["Image"]
            info  = state["available"].get(name, {})
            unchecked_reason = (
                "pinned_digest" if _is_digest_pinned(image_name)
                else "no_registry_digest"
                if not check_without_digest and is_locally_built(container)
                else info.get("unchecked_reason")
            )
            defer = state["deferred"].get(name)
            is_deferred = bool(not unchecked_reason and defer and defer.get("until", "") > today)
            if unchecked_reason:
                status = "unknown"
            elif info:
                status = "update" if info.get("has_update") and not is_deferred else (
                         "deferred" if is_deferred else "ok")
            else:
                status = "unknown"
            key = name  # local uses plain name
            with _logs_lock:
                is_updating = key in _update_running
                has_logs    = key in _update_logs
            now_iso = datetime.datetime.utcnow().isoformat() + "Z"
            rb = state.get("rollbacks", {}).get(name)
            has_rollback = bool(rb and rb.get("expires_at", "") > now_iso
                                and name not in state.get("pending_operations", {}))
            if has_rollback:
                try:
                    has_rollback = _verified_backup(client.containers.get(_backup_name(name, rb)), name, rb)
                    if has_rollback:
                        reviews.discard(name)
                except docker.errors.NotFound:
                    reviews.discard(name)
                    has_rollback = False
                except Exception:
                    has_rollback = False
            _cl_override = state.get("changelog_urls", {}).get(name)
            _compose = (container.labels or {}).get("com.docker.compose.project")
            containers.append({
                "name": name, "image": image_name, "status": status,
                "unchecked_reason": unchecked_reason,
                "defer_until": defer.get("until") if is_deferred else None,
                "checked_at": None if unchecked_reason else info.get("checked_at"),
                "updating": is_updating,
                "has_logs": has_logs,
                "has_changelog": _has_changelog(container) or bool(_cl_override),
                "changelog_url": _cl_override,
                "has_rollback": has_rollback,
                "rollback_expires": rb.get("expires_at") if has_rollback else None,
                "compose_project": _compose,
                "auto_remove": _auto_remove(container.attrs),
                "image_size": get_local_image_size(container),
                "remote_size": info.get("remote_size") if status in ("update", "deferred") else None,
                "download_size": info.get("download_size") if status in ("update", "deferred") else None,
                "layers_total": info.get("layers_total") if status in ("update", "deferred") else None,
                "layers_present": info.get("layers_present") if status in ("update", "deferred") else None,
                "host_id": "local", "host_name": "Local",
            })
    except Exception as e:
        return jsonify({"error": str(e)}), 500

    shown = {c["name"] for c in containers}
    for name, record in state.get("rollbacks", {}).items():
        if name in shown or name in pending or name in reviews:
            continue
        if record.get("expires_at", "") <= datetime.datetime.utcnow().isoformat() + "Z":
            continue
        try:
            saved = client.containers.get(_backup_name(name, record))
            if _verified_backup(saved, name, record):
                offline_backups.append({"name": name, "host_id": "local", "host_name": "Local",
                                        "image": saved.attrs["Config"]["Image"],
                                        "rollback_expires": record["expires_at"]})
        except docker.errors.NotFound:
            pass
        except Exception as exc:
            print(f"[backups] Could not inspect {name}: {exc}")

    # ── Remote hosts (from cached state — no live Docker calls) ───────────────
    remote_hosts_info = []
    all_history = list(state.get("history", []))

    for host in load_hosts():
        host_id   = host["id"]
        host_name = host["name"]
        hs        = load_host_state(host_id)
        host_status = hs.get("status", "unknown")

        remote_hosts_info.append({
            "id": host_id, "name": host_name,
            "url": host.get("url", ""),
            "status": host_status,
            "last_check": hs.get("last_check"),
            "last_error": hs.get("last_error"),
            "backup_reviews": sorted(_legacy_backups(hs)),
        })

        for name, record in hs.get("rollbacks", {}).items():
            if (name not in hs.get("available", {}) and record.get("container_id")
                    and record.get("expires_at", "") > datetime.datetime.utcnow().isoformat() + "Z"):
                offline_backups.append({"name": name, "host_id": host_id, "host_name": host_name,
                                        "image": record.get("image", ""),
                                        "rollback_expires": record["expires_at"]})

        # Expire deferred for this host
        h_deferred = hs.get("deferred", {})
        h_expired  = [n for n, d in h_deferred.items() if d.get("until","") <= today]
        if h_expired:
            with _state_lock:
                hs = load_host_state(host_id)
                h_deferred = hs.get("deferred", {})
                for n in h_expired:
                    if h_deferred.get(n, {}).get("until", "") <= today:
                        h_deferred.pop(n, None)
                save_host_state(host_id, hs)

        for cname, cinfo in hs.get("available", {}).items():
            unchecked_reason = (
                "pinned_digest" if _is_digest_pinned(cinfo.get("image"))
                else "no_registry_digest"
                if cinfo.get("locally_built") and not check_without_digest
                else cinfo.get("unchecked_reason")
            )
            defer = h_deferred.get(cname)
            is_deferred_c = bool(not unchecked_reason and defer and defer.get("until", "") > today)
            has_update = cinfo.get("has_update", False)
            if unchecked_reason:
                cstatus = "unknown"
            elif has_update and not is_deferred_c:
                cstatus = "update"
            elif is_deferred_c:
                cstatus = "deferred"
            else:
                cstatus = "ok"
            key = _container_key(cname, host_id)
            with _logs_lock:
                is_updating = key in _update_running
                has_logs    = key in _update_logs
            _h_cl_override = hs.get("changelog_urls", {}).get(cname)
            # Remote backups were never surfaced, so they had no Rollback or
            # Delete-backup button and couldn't be seen at all (issue #28).
            # Not verified against the remote daemon here — that would mean a
            # connection per host per poll; sweep_remote_backups() purges any
            # entry whose _old has gone.
            _h_rb = hs.get("rollbacks", {}).get(cname)
            _h_now = datetime.datetime.utcnow().isoformat() + "Z"
            _h_has_rb = bool(_h_rb and _h_rb.get("container_id") and _h_rb.get("expires_at", "") > _h_now)
            containers.append({
                "name": cname, "image": cinfo.get("image", ""),
                "status": cstatus,
                "unchecked_reason": unchecked_reason,
                "defer_until": defer.get("until") if is_deferred_c else None,
                "checked_at": None if unchecked_reason else cinfo.get("checked_at"),
                "updating": is_updating,
                "has_logs": has_logs,
                "has_changelog": bool(_h_cl_override),
                "changelog_url": _h_cl_override,
                "compose_project": cinfo.get("compose_project"),
                "auto_remove": bool(cinfo.get("auto_remove")),
                "image_size": cinfo.get("image_size"),
                "remote_size": cinfo.get("remote_size") if cstatus in ("update", "deferred") else None,
                "download_size": cinfo.get("download_size") if cstatus in ("update", "deferred") else None,
                "layers_total": cinfo.get("layers_total") if cstatus in ("update", "deferred") else None,
                "layers_present": cinfo.get("layers_present") if cstatus in ("update", "deferred") else None,
                "has_rollback": _h_has_rb,
                "rollback_expires": _h_rb.get("expires_at") if _h_has_rb and _h_rb else None,
                "host_id": host_id, "host_name": host_name,
            })

        all_history.extend(hs.get("history", []))

    # Keep the Backups tab honest on every load. Cheap — it's the local socket.
    # The same sweep also runs on a timer (sweep_all_backups), so nothing waits
    # for someone to open the dashboard; remote hosts are only swept there.
    sweep_local_backups()

    ORDER = {"update": 0, "deferred": 1, "unknown": 2, "ok": 3}
    containers.sort(key=lambda c: (ORDER.get(c["status"], 9), c["host_name"], c["name"]))
    all_history.sort(key=lambda h: h.get("updated_at", ""), reverse=True)

    with _logs_lock:
        busy = set(_update_running)
    hosts_full = [{"id": "local", "name": "Local",
                   "url": "unix:///var/run/docker.sock",
                   "status": "online", "last_check": state.get("last_check"),
                   "builtin": True, "backup_reviews": sorted(reviews),
                   "pending_recovery": sorted(set(pending) - busy),
                   "review_names": {n: _backup_name(n, state["rollbacks"][n]) for n in reviews}}
                  ] + remote_hosts_info

    for h in hosts_full:
        h["offline_backups"] = [b for b in offline_backups if b["host_id"] == h["id"]]
    payload = {
        "containers":   containers,
        "last_check":   state.get("last_check"),
        "check_running": _check_running,
        "history":      all_history[:20],
        "next_check":   _next_check_time(),
        "notify":       get_notify_info(),
        "hosts":        hosts_full,
    }
    # Absent — not empty — while the option is off, so nothing in the page can
    # tell the feature exists until it has been switched on.
    if unused_images_enabled(state):
        payload["unused_images"] = _unused_images_view(state, remote_hosts_info)
    # likewise absent while the option is off. Also withheld from the read-only API key: it is meant for
    # a status widget, and which machines you manage, what they run and their pending security fixes
    # are not that. Only a logged-in session (or an instance with no login at all) sees it.
    if system_updates_enabled(state) and (not AUTH_ENABLED or session.get("authenticated")):
        payload["system_updates"] = _sys_view()
        payload["system_updates_open"] = not AUTH_ENABLED   # the UI warns when anyone can reach this
        payload["system_check_running"] = system_check_running()
    return jsonify(payload)


@app.route("/api/check", methods=["POST"])
def api_check():
    # The dashboard's Docker button checks containers only; the System tab has its own button.
    threading.Thread(target=check_for_updates, args=(False, False), daemon=True).start()
    return jsonify({"ok": True})


@app.route("/api/update/<name>", methods=["POST"])
def api_update(name):
    host_id = request.args.get("host", "local")
    # Claim the container before spawning the worker, so two rapid requests
    # can't both pass the check and start duplicate operations.
    if _reserve_operation(name, host_id) is None:
        return jsonify({"error": "Already updating"}), 409
    threading.Thread(target=apply_update, args=(name, host_id),
                     kwargs={"reserved": True}, daemon=True).start()
    return jsonify({"ok": True})


@app.route("/api/update/<name>/cancel", methods=["POST"])
def api_update_cancel(name):
    """Ask an in-flight update to abort. Only effective during the image pull:
    once recreation has begun there's no safe stop point, so a late request is
    accepted but simply finds no pull left to interrupt."""
    host_id = request.args.get("host", "local")
    key     = _container_key(name, host_id)
    with _logs_lock:
        running = key in _update_running
        if running:
            _update_cancel.add(key)
    if not running:
        return jsonify({"error": "No update in progress"}), 404
    return jsonify({"ok": True})


@app.route("/api/rollback/<name>", methods=["POST"])
def api_rollback(name):
    host_id = request.args.get("host", "local")
    if _reserve_operation(name, host_id) is None:
        return jsonify({"error": "Operation already in progress"}), 409
    threading.Thread(target=apply_rollback, args=(name, host_id),
                     kwargs={"reserved": True}, daemon=True).start()
    return jsonify({"ok": True})


@app.route("/api/recovery/<name>", methods=["GET", "POST"])
def api_recovery(name):
    """Explicitly accept the live service after an interrupted local operation."""
    key = _container_key(name, "local")
    with _logs_lock:
        if key in _update_running:
            return jsonify(error="Operation in progress."), 409
        _update_running.add(key)
    try:
        with _state_lock:
            marker = load_state().get("pending_operations", {}).get(name)
        if not marker:
            return jsonify(error="No interrupted operation."), 404
        client = docker.from_env()
        if _helper_alive(client, marker):
            return jsonify(error="The self-update helper is still running."), 409
        active = _find_container(client, name)
        if active is None or active.id == marker["id"]:
            review = {"retry": True, "original": marker["id"], "operation": marker.get("operation")}
            if request.method == "POST":
                if request.get_json(silent=True) != review:
                    return jsonify(error="Recovery changed. Review it again."), 409
                _recover_operation(client, name, marker)
            return jsonify(review)
        health = ((active.attrs.get("State") or {}).get("Health") or {}).get("Status")
        if active.status != "running" or health not in (None, "healthy"):
            return jsonify(error="Check the current service in Docker. It must be running and healthy."), 409
        park = marker["park"]
        fallback = _find_container(client, park)
        review = {"current": active.id, "original": marker["id"], "park": park,
                  "parked": fallback.id if fallback else None, "operation": marker.get("operation"),
                  "previous": marker.get("previous_name")}
        if request.method == "GET":
            return jsonify(review)
        if request.get_json(silent=True) != review:
            return jsonify(error="The containers changed. Review them again."), 409
        # Acceptance is non-destructive. Never assign ownership of a name collision.
        if (fallback and fallback.id == marker["id"] and park == f"{name}_rollingback"
                and fallback.status in ("exited", "created")):
            park = f"{name}_old"
            if _find_container(client, park) is not None:
                return jsonify(error="Backup name occupied. Review both containers in Docker."), 409
            fallback.rename(park)
        with _state_lock:
            state = load_state()
            if state.get("pending_operations", {}).get(name) != marker:
                return jsonify(error="Recovery record changed."), 409
            records = state.setdefault("rollbacks", {})
            if fallback and fallback.id == marker["id"] and fallback.status in ("exited", "created"):
                # Make this a reviewed backup, never schedule automatic deletion here.
                records[name] = {"backup_name": park, "restart_policy": marker["policy"],
                                 "review_id": marker["id"], "expires_at": ""}
            elif records.get(name, {}).get("container_id") == active.id:
                records.pop(name, None)
            state["pending_operations"].pop(name)
            state.setdefault("history", []).insert(0, {
                "container": name, "host_id": "local", "image": active.attrs["Config"]["Image"],
                "status": "success", "updated_at": datetime.datetime.utcnow().isoformat() + "Z",
                "recovery": review})
            state["history"] = state["history"][:50]
            save_state(state)
        return jsonify(ok=True)
    except Exception as exc:
        return jsonify(error=f"Could not resolve the interrupted operation: {exc}"), 500
    finally:
        _release_operation(key)


@app.route("/api/backup/<name>/review", methods=["GET", "POST"])
def api_backup_review(name):
    """Bind an older backup only after the operator confirms its inspected ID."""
    host_id = request.args.get("host", "local")
    key = _container_key(name, host_id)
    with _logs_lock:
        if key in _update_running:
            return jsonify(error="Operation in progress."), 409
        _update_running.add(key)
    try:
        if host_id != "local" and not any(h["id"] == host_id for h in load_hosts()):
            return jsonify(error="Host not found."), 404
        with _state_lock:
            state = load_state() if host_id == "local" else load_host_state(host_id)
            if name not in _legacy_backups(state):
                return jsonify(error="No older backup awaiting review."), 409
            record = dict(state["rollbacks"][name])
        candidate = _client_for_host(host_id).containers.get(_backup_name(name, record))
        if record.get("review_id") and record["review_id"] != candidate.id:
            return jsonify(error="Backup identity changed. Check the parked container in Docker."), 409
        owner = (candidate.labels or {}).get(_BACKUP_OF_LABEL)
        if candidate.status not in ("exited", "created") or (owner and owner != name):
            return jsonify(error="Container is active or belongs to a different service."), 409
        if request.method == "GET":
            return jsonify(container_id=candidate.id, backup_name=candidate.name, image=candidate.attrs["Config"]["Image"],
                           backed_up_at=record.get("backed_up_at"))
        body = request.get_json(silent=True)
        if not isinstance(body, dict) or body.get("container_id") != candidate.id:
            return jsonify(error="Container identity changed. Review the backup again."), 409
        with _state_lock:
            settings = load_state()
            state = settings if host_id == "local" else load_host_state(host_id)
            if name not in _legacy_backups(state) or state["rollbacks"][name] != record:
                return jsonify(error="Backup record changed. Review the backup again."), 409
            now = datetime.datetime.utcnow()
            # Never expire a newly confirmed legacy record on the next poll.
            if record.get("expires_at", "") <= now.isoformat() + "Z":
                hours = max(1, int(settings.get("backup_hours", 24)))
                record["expires_at"] = (now + datetime.timedelta(hours=hours)).isoformat() + "Z"
            record.pop("review_id", None)
            record.update(container_id=candidate.id, reason="retention", image=candidate.attrs["Config"]["Image"])
            state["rollbacks"][name] = record
            if host_id == "local":
                save_state(state)
            else:
                save_host_state(host_id, state)
        return jsonify(ok=True)
    except docker.errors.NotFound:
        return jsonify(error="Backup container is missing."), 404
    except Exception as exc:
        return jsonify(error=f"Could not review backup: {exc}"), 500
    finally:
        _release_operation(key)


@app.route("/api/backup/<name>", methods=["DELETE"])
def api_backup_delete(name):
    """Manually delete a kept backup (the <name>_old container) and clear its
    rollback entry, letting users reclaim disk space before retention expiry."""
    host_id = request.args.get("host", "local")
    key = _container_key(name, host_id)
    with _logs_lock:
        if key in _update_running:
            return jsonify({"error": "Operation in progress — try again shortly."}), 409
        _update_running.add(key)
    try:
        return _delete_backup(name, host_id)
    finally:
        _release_operation(key)


def _delete_backup(name, host_id):
    if host_id == "local":
        with _state_lock:
            if name in load_state().get("pending_operations", {}):
                return jsonify({"error": "Resolve the interrupted operation before deletion."}), 409
    old_name = _backup_name(name, _rollbacks_for_host(host_id).get(name))
    try:
        if host_id == "local":
            client = docker.from_env()
        else:
            host = next((h for h in load_hosts() if h["id"] == host_id), None)
            if not host:
                return jsonify({"error": f"Host '{host_id}' not found."}), 404
            client = get_docker_client(host.get("url"))
    except Exception as e:
        return jsonify({"error": f"Docker unavailable: {e}"}), 500
    try:
        _bkc = client.containers.get(old_name)
        if not _verified_backup(_bkc, name, _rollbacks_for_host(host_id).get(name)):
            return jsonify({"error": "Backup identity could not be verified. Review it in Docker."}), 409
        _bkc_image_id = _bkc.image.id
        _bkc.remove()
        print(f"[backup] Deleted backup container {old_name}")
        with _state_lock:
            if load_state().get("cleanup_images", False):
                _cleanup_old_image(client, _bkc_image_id, None, print)
    except docker.errors.NotFound:
        pass
    except Exception as e:
        return jsonify({"error": f"Could not remove {old_name}: {e}"}), 500
    if host_id == "local":
        with _state_lock:
            state = load_state()
            state.setdefault("rollbacks", {}).pop(name, None)
            save_state(state)
    else:
        with _state_lock:
            hs = load_host_state(host_id)
            hs.setdefault("rollbacks", {}).pop(name, None)
            save_host_state(host_id, hs)
    return jsonify({"ok": True})


def _writable_data_mounts(attrs: dict) -> list[dict]:
    """The mounts a rollback will NOT revert: writable bind mounts and volumes.

    Rollback swaps the container back to the previous image and config, but
    anything the newer version wrote into a mount stays as it is. Apps that
    migrate their database on first start (Homarr, Sonarr/Radarr, Immich,
    Nextcloud, ...) can then leave the old version unable to read its own
    data. Read-only mounts can't have been changed, tmpfs isn't persisted, and
    a socket isn't data, so none of those are worth warning about.
    """
    out = []
    for m in attrs.get("Mounts") or []:
        kind = m.get("Type")
        if kind not in ("bind", "volume") or not m.get("RW", True):
            continue
        src = (m.get("Name") if kind == "volume" else None) or m.get("Source") or ""
        dst = m.get("Destination") or ""
        if src.endswith(".sock") or dst.endswith(".sock"):
            continue
        out.append({"type": kind, "source": src, "destination": dst})
    return out


@app.route("/api/backup/<name>/mounts", methods=["GET"])
def api_backup_mounts(name):
    """Writable data mounts of the backup a rollback would restore, so the
    Rollback dialog can say what it won't revert. Called when Rollback is
    clicked rather than on every status poll — for a remote host that means
    one connection on demand, not one per poll."""
    host_id = request.args.get("host", "local")
    try:
        if host_id == "local":
            client = docker.from_env()
        else:
            host = next((h for h in load_hosts() if h["id"] == host_id), None)
            if not host:
                return jsonify({"error": f"Host '{host_id}' not found."}), 404
            client = get_docker_client(host.get("url"))
        # The backup is what will run after a rollback; it was recreated with
        # the same mounts, but read it rather than assume.
        try:
            c = client.containers.get(_backup_name(name, _rollbacks_for_host(host_id).get(name)))
        except docker.errors.NotFound:
            c = client.containers.get(name)
        return jsonify({"mounts": _writable_data_mounts(c.attrs)})
    except docker.errors.NotFound:
        return jsonify({"error": f"No container '{name}' or '{name}_old'."}), 404
    except Exception as e:
        return jsonify({"error": f"Could not read mounts: {e}"}), 500


def _forget_unused_images(state: dict) -> None:
    """Switching the option off removes what it stored, so nothing about it
    lingers in state.json — and switching it back on starts from a clean slate,
    announcing whatever is still out of date afresh."""
    state.pop("unused_images", None)
    notified = state.get("notified") or {}
    for key in [k for k in notified if ":image:" in k]:
        del notified[key]


@app.route("/api/settings", methods=["GET"])
def api_settings_get():
    with _state_lock:
        state = load_state()
    return jsonify({
        "backup_enabled": state.get("backup_enabled", False),
        "backup_hours":   state.get("backup_hours", 24),
        "restart_stack":  state.get("restart_stack", False),
        "cleanup_images": state.get("cleanup_images", False),
        "notify_new_only": state.get("notify_new_only", False),
        "check_unused_images": unused_images_enabled(state),
        "check_system_updates": system_updates_enabled(state),
        "check_images_without_digest": images_without_digest_enabled(state),
        "theme":          state.get("theme", DEFAULT_THEME),
        "themes":         THEMES,
        "show_summary":   state.get("show_summary", True),
        "check_schedule": state.get("check_schedule") or _default_schedule_from_env(),
        "schedule_source": "settings" if state.get("check_schedule") else "env",
        "check_time_env": CHECK_TIME.strip(),
        "next_check":     _next_check_time(),
        "ui_language":    state.get("ui_language"),
        "client_lang":    state.get("client_lang"),
        "auth_enabled":   AUTH_ENABLED,
    })


@app.route("/api/settings", methods=["POST"])
def api_settings_post():
    data = request.get_json() or {}
    if "check_schedule" in data:
        # Reject a bad schedule up front rather than silently falling back to
        # the 03:00 default and leaving the user wondering why it didn't stick.
        cron = _schedule_to_cron(data["check_schedule"])
        if not cron:
            return jsonify({"error": "Invalid schedule."}), 400
        try:
            CronTrigger.from_crontab(cron, timezone=TIMEZONE)
        except Exception as e:
            return jsonify({"error": f"Invalid cron expression '{cron}': {e}"}), 400
    with _state_lock:
        state = load_state()
        if "backup_enabled" in data:
            state["backup_enabled"] = bool(data["backup_enabled"])
        if "backup_hours" in data:
            state["backup_hours"] = int(data["backup_hours"])
        if "restart_stack" in data:
            state["restart_stack"] = bool(data["restart_stack"])
        if "cleanup_images" in data:
            state["cleanup_images"] = bool(data["cleanup_images"])
        if "notify_new_only" in data:
            state["notify_new_only"] = bool(data["notify_new_only"])
        if "check_images_without_digest" in data:
            state["check_images_without_digest"] = bool(data["check_images_without_digest"])
        if "check_unused_images" in data:
            state["check_unused_images"] = bool(data["check_unused_images"])
            if not state["check_unused_images"]:
                _forget_unused_images(state)
        if "check_system_updates" in data:
            state["check_system_updates"] = bool(data["check_system_updates"])
            if not state["check_system_updates"]:
                _forget_system_updates()
        if "theme" in data and data["theme"] in THEMES:
            state["theme"] = data["theme"]
        if "show_summary" in data:
            state["show_summary"] = bool(data["show_summary"])
        if "check_schedule" in data:
            state["check_schedule"] = data["check_schedule"]
        # Language: ui_language is a manual override (en/zh-CN/de); null clears it.
        # client_lang is a passive browser hint used when ui_language is unset.
        if "ui_language" in data:
            val = data.get("ui_language")
            if val in (None, "", "auto"):
                state.pop("ui_language", None)
            elif val in _UI_LANGS:
                state["ui_language"] = val
        if "client_lang" in data:
            cl = data.get("client_lang")
            if cl in _UI_LANGS:
                state["client_lang"] = cl
        save_state(state)
    if "check_unused_images" in data and not data["check_unused_images"]:
        for host in load_hosts():     # remote hosts keep their own copy
            with _state_lock:
                hs = load_host_state(host["id"])
                if hs.pop("unused_images", None) is not None:
                    save_host_state(host["id"], hs)
    if "check_schedule" in data:
        _reschedule_check()  # outside the lock — _build_check_trigger takes it too
    return jsonify({"ok": True, "next_check": _next_check_time()})


def _client_for_host(host_id: str, timeout: int | None = None):
    """A client for `host_id`. `timeout` is how long a single request to the
    daemon may take; docker.from_env() gives up after 60 s, which is far too
    short for removing a multi-GB image on a NAS."""
    if host_id == "local":
        return docker.from_env(timeout=timeout) if timeout else docker.from_env()
    host = next((h for h in load_hosts() if h["id"] == host_id), None)
    if not host:
        raise ValueError(f"Host '{host_id}' not found.")
    if timeout:
        return get_docker_client(host.get("url"), timeout=timeout)
    return get_docker_client(host.get("url"))


def _repo_name_from_image(img) -> str | None:
    """Best-guess repository name for a dangling (untagged) image. Docker
    drops the human-readable tag once an image is superseded, but a
    RepoDigests entry (the digest-pinned reference recorded at pull time)
    usually survives — so 'owner/repo' can still be shown even though the
    :tag is gone (same trick Portainer uses)."""
    for ref in (img.attrs.get("RepoDigests") or []):
        repo = ref.split("@")[0]
        if repo:
            return repo
    return None


def _rollbacks_for_host(host_id: str) -> dict:
    """The rollback (backup) records kept for a host, keyed by container name."""
    try:
        if host_id == "local":
            with _state_lock:
                return dict(load_state().get("rollbacks") or {})
        return dict(load_host_state(host_id).get("rollbacks") or {})
    except Exception:
        return {}


def _holders_by_image(client, host_id: str) -> dict[str, list[dict]]:
    """Which containers, in any state, keep each image alive.

    Docker refuses to remove an image a container still uses, so listing such an
    image as deletable only to have the delete skipped is misleading. Backups
    kept for rollback are the usual holders (`<name>_old`): once the backup
    expires or is removed, its image becomes reclaimable.
    """
    rollbacks = _rollbacks_for_host(host_id)
    by_name = {_backup_name(n, rec): rec for n, rec in rollbacks.items()}
    holders: dict[str, list[dict]] = {}
    for c in client.containers.list(all=True):
        attrs = c.attrs or {}
        image_id = attrs.get("Image")
        if not image_id:
            continue
        name = c.name or ""
        record = by_name.get(name)
        holders.setdefault(image_id, []).append({
            "name": name,
            "state": (attrs.get("State") or {}).get("Status") or "unknown",
            "backup": record is not None,
            "expires_at": (record or {}).get("expires_at"),
        })
    return holders


@app.route("/api/dangling-images", methods=["GET"])
def api_dangling_images():
    """List dangling (untagged) images so the user can see and choose what to
    remove, rather than pruning blind (issue #13)."""
    host_id = request.args.get("host", "local")
    try:
        client = _client_for_host(host_id)
        images = client.images.list(filters={"dangling": True})
        try:
            holders = _holders_by_image(client, host_id)
        except Exception as e:
            # Better an unannotated list than no list.
            print(f"[reclaim] could not work out which containers hold images: {e}")
            holders = {}
        out = [{
            "id": img.id,
            "short_id": img.short_id.split(":")[-1][:12],
            "repo": _repo_name_from_image(img),
            "size": img.attrs.get("Size", 0),
            "size_human": _human_size(img.attrs.get("Size", 0)),
            "created": img.attrs.get("Created"),
            "held_by": holders.get(img.id or "", []),
        } for img in images]
        out.sort(key=lambda x: x["size"], reverse=True)
        return jsonify({"ok": True, "images": out})
    except ValueError as e:
        # Unknown host — a 404, matching /api/prune-images. Reachable now that
        # the reclaim list has a host selector and a host can be removed while
        # a stale page still has it selected.
        return jsonify({"error": str(e)}), 404
    except Exception as e:
        return jsonify({"error": f"Docker unavailable: {e}"}), 500


# A finished reclaim stays retrievable (and is shown again if the page was left
# or reloaded) until it is dismissed or this long has passed.
_PRUNE_KEEP_SECONDS = 3600
# How long to wait for a daemon that timed out to finish removing an image.
_PRUNE_SLOW_WAIT = 120
# Per-request timeout for the removal client: deleting a multi-GB image on a NAS
# can take minutes, and the default 60 s reported those as failures.
_PRUNE_REQUEST_TIMEOUT = 900


def _prune_skip(client, exc, rollbacks: dict | None = None) -> dict:
    """Describe why Docker refused to remove an image, in a form the page can
    translate: a `kind` plus the details, with an English `reason` as fallback."""
    explanation = getattr(exc, "explanation", None) or str(exc)
    if isinstance(explanation, bytes):
        explanation = explanation.decode(errors="ignore")
    m = re.search(r"used by (running|stopped) container ([0-9a-f]+)", explanation)
    if m:
        state, cid = m.groups()
        try:
            name = client.containers.get(cid).name
        except Exception:
            name = cid[:12]
        backup = any(name == _backup_name(n, rec) for n, rec in (rollbacks or {}).items())
        return {"kind": "container", "state": state, "name": name, "backup": backup,
                "reason": f"still used by {state} container '{name}'"}
    if "dependent child images" in explanation:
        return {"kind": "dependents",
                "reason": "still has dependent images that reference it"}
    return {"kind": "other", "reason": explanation.split("(")[0].strip() or "in use"}


def _friendly_skip_reason(client, exc) -> str:
    """Turn Docker's raw 'must be forced' conflict into a message that names
    the actual blocking container, instead of a generic 'still in use'."""
    return _prune_skip(client, exc)["reason"]


def _removal_finished(client, image_id: str, wait: float | None = None,
                      step: float = 3) -> bool:
    """After a request timed out, did the daemon finish the removal anyway?
    Polls for up to `wait` seconds (default `_PRUNE_SLOW_WAIT`)."""
    deadline = time.monotonic() + (_PRUNE_SLOW_WAIT if wait is None else wait)
    while True:
        try:
            client.images.get(image_id)
        except docker.errors.ImageNotFound:
            return True
        except Exception:
            pass  # daemon busy — keep waiting
        if time.monotonic() >= deadline:
            return False
        time.sleep(step)


def _prune_update(job_id: str, **fields) -> bool:
    """Update a job's fields. False when the job no longer exists."""
    with _prune_lock:
        job = _prune_jobs.get(job_id)
        if job is None:
            return False
        job.update(fields)
        return True


def _run_prune_job(job_id: str, client, ids: list, host_id: str = "local") -> None:
    removed, freed, skipped = 0, 0, []
    rollbacks = _rollbacks_for_host(host_id)
    for n, image_id in enumerate(ids, start=1):
        size = 0
        try:
            size = client.images.get(image_id).attrs.get("Size", 0)
            if not _prune_update(job_id, current=image_id[:19],
                                 current_size=_human_size(size)):
                return  # job was cleared (e.g. app restarted) — stop quietly
            client.images.remove(image_id, force=False)
            removed += 1
            freed += size
        except docker.errors.ImageNotFound:
            pass  # already gone — fine
        except (requests.exceptions.Timeout, requests.exceptions.ConnectionError):
            # The daemon was slow, not necessarily unwilling: removal often
            # completes server-side after the request gives up.
            if _removal_finished(client, image_id):
                removed += 1
                freed += size
            else:
                skipped.append({
                    "id": image_id[:19], "kind": "slow",
                    "reason": "Docker is still removing this image — check again shortly",
                })
        except Exception as e:
            skipped.append({"id": image_id[:19], **_prune_skip(client, e, rollbacks)})
        if not _prune_update(job_id, done=n):
            return
    _prune_update(job_id, status="done", count=removed, freed=_human_size(freed),
                  skipped=skipped, current=None, current_size=None,
                  finished_at=datetime.datetime.utcnow().isoformat() + "Z",
                  finished_ts=time.time())


def _prune_expire_locked() -> None:
    """Drop finished jobs that were dismissed or are past their keep time."""
    now = time.time()
    for job_id in [j for j, job in _prune_jobs.items()
                   if job.get("status") == "done"
                   and (job.get("dismissed")
                        or now - job.get("finished_ts", now) > _PRUNE_KEEP_SECONDS)]:
        _prune_jobs.pop(job_id, None)


def _prune_public(job_id: str, job: dict) -> dict:
    out = {k: v for k, v in job.items() if k not in ("finished_ts", "dismissed")}
    out["job_id"] = job_id
    return out


@app.route("/api/prune-images", methods=["POST"])
def api_prune_images():
    """Start a background job removing specific dangling images the user
    selected (issue #13). Runs in a thread and is polled via GET, rather than
    completing within one request — a "select all" batch of many multi-GB
    images can easily outlast a reverse proxy's read timeout, and the deletes
    would otherwise keep running server-side with the UI none the wiser.
    Removes each image individually (not a blanket prune) so one still-in-use
    image (e.g. referenced by a kept backup) is skipped with a reason rather
    than blocking the rest — and, as a bonus, this sidesteps Docker's global
    prune lock, so it can't collide with the NAS's own background cleanup.

    The job outlives the page: it keeps running if the user leaves, and a
    finished job stays retrievable (`/api/prune-job`) until dismissed."""
    data = request.get_json(silent=True) or {}
    host_id = data.get("host_id", "local")
    ids = data.get("ids") or []
    if not ids:
        return jsonify({"error": "No images selected."}), 400
    try:
        client = _client_for_host(host_id, timeout=_PRUNE_REQUEST_TIMEOUT)
    except ValueError as e:
        return jsonify({"error": str(e)}), 404
    except Exception as e:
        return jsonify({"error": f"Docker unavailable: {e}"}), 500
    job_id = secrets.token_hex(8)
    with _prune_lock:
        _prune_expire_locked()
        running = next((j for j, job in _prune_jobs.items()
                        if job.get("host_id") == host_id and job.get("status") == "running"), None)
        if running is not None:
            return jsonify({"error": "A reclaim is already running on this host.",
                            "job_id": running}), 409
        _prune_jobs[job_id] = {
            "status": "running", "total": len(ids), "done": 0, "host_id": host_id,
            "started_at": datetime.datetime.utcnow().isoformat() + "Z",
            "current": None, "current_size": None,
        }
    threading.Thread(target=_run_prune_job, args=(job_id, client, ids, host_id),
                     daemon=True).start()
    return jsonify({"ok": True, "job_id": job_id})


@app.route("/api/prune-images/<job_id>", methods=["GET"])
def api_prune_images_status(job_id):
    with _prune_lock:
        _prune_expire_locked()
        job = _prune_jobs.get(job_id)
        if job is None:
            return jsonify({"error": "Job not found."}), 404
        return jsonify(_prune_public(job_id, job))


@app.route("/api/prune-job", methods=["GET"])
def api_prune_job_latest():
    """The reclaim job a returning page should show for a host: one still
    running, else the most recent finished one nobody has dismissed."""
    host_id = request.args.get("host", "local")
    with _prune_lock:
        _prune_expire_locked()
        mine = [(j, job) for j, job in _prune_jobs.items() if job.get("host_id") == host_id]
        running = [x for x in mine if x[1].get("status") == "running"]
        pool = running or mine
        if not pool:
            return jsonify({"job": None})
        job_id, job = max(pool, key=lambda x: x[1].get("started_at", ""))
        return jsonify({"job": _prune_public(job_id, job)})


@app.route("/api/prune-images/<job_id>/dismiss", methods=["POST"])
def api_prune_images_dismiss(job_id):
    with _prune_lock:
        job = _prune_jobs.get(job_id)
        if job is None:
            return jsonify({"ok": True})  # already gone — nothing to dismiss
        if job.get("status") == "running":
            return jsonify({"error": "That reclaim is still running."}), 409
        _prune_jobs.pop(job_id, None)
    return jsonify({"ok": True})


@app.route("/api/defer/<name>", methods=["POST"])
def api_defer(name):
    host_id = request.args.get("host", "local")
    data    = request.get_json() or {}
    days    = int(data.get("days", 7))
    until   = (datetime.date.today() + datetime.timedelta(days=days)).isoformat()
    if host_id == "local":
        with _state_lock:
            state = load_state()
            state["deferred"][name] = {"until": until}
            save_state(state)
    else:
        with _state_lock:
            hs = load_host_state(host_id)
            hs.setdefault("deferred", {})[name] = {"until": until}
            save_host_state(host_id, hs)
    return jsonify({"ok": True, "until": until})


@app.route("/api/undefer/<name>", methods=["POST"])
def api_undefer(name):
    host_id = request.args.get("host", "local")
    if host_id == "local":
        with _state_lock:
            state = load_state()
            state["deferred"].pop(name, None)
            save_state(state)
    else:
        with _state_lock:
            hs = load_host_state(host_id)
            hs.get("deferred", {}).pop(name, None)
            save_host_state(host_id, hs)
    return jsonify({"ok": True})


@app.route("/api/logs/<name>")
def api_logs(name):
    host_id = request.args.get("host", "local")
    key     = _container_key(name, host_id)
    with _logs_lock:
        logs    = list(_update_logs.get(key) or _update_logs.get(name, []))
        running = key in _update_running or name in _update_running
    return jsonify({"logs": logs, "running": running})


@app.route("/api/changelog/<name>")
def api_changelog(name):
    host_id = request.args.get("host", "local")
    try:
        return jsonify(fetch_changelog(name, host_id))
    except Exception as e:
        return jsonify({"error": str(e), "releases": []}), 500


# ── Container & update log routes ────────────────────────────────────────────

@app.route("/api/update-log/<name>")
def api_update_log(name):
    """Return the persisted update/rollback log for a container (survives restarts)."""
    host_id = request.args.get("host_id", "local")
    path    = _log_path(name, host_id)
    if not os.path.exists(path):
        return jsonify({"found": False, "logs": []}), 200
    try:
        with open(path) as fh:
            lines = fh.read().splitlines()
        return jsonify({"found": True, "logs": lines})
    except Exception as e:
        return jsonify({"found": False, "error": str(e)}), 500




@app.route("/api/container/<name>/logs")
def api_container_logs(name):
    """Return the last N lines of a container's docker logs plus its status."""
    host_id = request.args.get("host_id", "local")
    tail    = min(int(request.args.get("tail", 200)), 2000)
    try:
        if host_id == "local":
            client = docker.from_env()
        else:
            hosts = load_hosts()
            host  = next((h for h in hosts if h["id"] == host_id), None)
            if not host:
                return jsonify({"error": f"Host '{host_id}' not found"}), 404
            client = get_docker_client(host.get("url"))
        container  = client.containers.get(name)
        logs       = container.logs(tail=tail, timestamps=True).decode("utf-8", errors="replace")
        state      = container.attrs.get("State", {})
        return jsonify({
            "logs":      logs,
            "status":    container.status,
            "exit_code": state.get("ExitCode"),
        })
    except docker.errors.NotFound:
        return jsonify({"error": f"Container '{name}' not found"}), 404
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/container/<name>/changelog-url", methods=["POST"])
def api_set_changelog_url(name):
    """Save or clear a manual changelog URL override for a container."""
    data    = request.get_json(silent=True) or {}
    url     = (data.get("url") or "").strip()
    host_id = data.get("host_id", "local")
    if url and not re.match(r"https?://github\.com/[^/]+/[^/\s]+", url):
        return jsonify({"error": "URL must be a GitHub repository URL"}), 400
    if host_id == "local":
        with _state_lock:
            state = load_state()
            if url:
                state.setdefault("changelog_urls", {})[name] = url
            else:
                state.setdefault("changelog_urls", {}).pop(name, None)
            save_state(state)
    else:
        with _state_lock:
            hs = load_host_state(host_id)
            if url:
                hs.setdefault("changelog_urls", {})[name] = url
            else:
                hs.setdefault("changelog_urls", {}).pop(name, None)
            save_host_state(host_id, hs)
    return jsonify({"ok": True})


# ── Host management routes ────────────────────────────────────────────────────

@app.route("/api/hosts", methods=["GET"])
def api_hosts_list():
    hosts = load_hosts()
    result = []
    for h in hosts:
        hs = load_host_state(h["id"])
        result.append({**h, "status": hs.get("status", "unknown"),
                       "last_check": hs.get("last_check"),
                       "last_error": hs.get("last_error")})
    return jsonify({"hosts": result})


@app.route("/api/hosts", methods=["POST"])
def api_hosts_add():
    data = request.get_json() or {}
    name = data.get("name", "").strip()
    url  = data.get("url", "").strip()
    if not name or not url:
        return jsonify({"error": "name and url are required"}), 400
    hosts  = load_hosts()
    host_id = re.sub(r"[^a-z0-9_-]", "-", name.lower())[:32]
    # ensure unique id ('local' is reserved for the built-in host)
    existing_ids = {h["id"] for h in hosts} | {"local"}
    base_id, i = host_id, 1
    while host_id in existing_ids:
        host_id = f"{base_id}-{i}"; i += 1
    hosts.append({"id": host_id, "name": name, "url": url})
    save_hosts(hosts)
    return jsonify({"ok": True, "id": host_id})


@app.route("/api/hosts/<host_id>", methods=["DELETE"])
def api_hosts_delete(host_id):
    hosts = [h for h in load_hosts() if h["id"] != host_id]
    save_hosts(hosts)
    # clean up state file
    path = os.path.join(HOSTS_STATE_DIR, f"{host_id}.json")
    if os.path.exists(path):
        os.remove(path)
    return jsonify({"ok": True})


@app.route("/api/hosts/<host_id>/test", methods=["POST"])
def api_hosts_test(host_id):
    hosts = load_hosts()
    host  = next((h for h in hosts if h["id"] == host_id), None)
    if not host:
        return jsonify({"error": "Host not found"}), 404
    url = host.get("url", "")
    try:
        client = get_docker_client(url)
        info   = client.info()
        return jsonify({"ok": True, "version": info.get("ServerVersion", "?"),
                        "containers": info.get("Containers", "?")})
    except Exception as e:
        err_str = str(e)
        # Auto-accept SSH host key on first connection (Trust On First Use).
        # If the connection fails because the host isn't in known_hosts, run
        # ssh-keyscan to fetch and save the key, then retry once.
        if url.startswith("ssh://") and "known_hosts" in err_str:
            try:
                if _ssh_keyscan_and_accept(url):
                    client = get_docker_client(url)
                    info   = client.info()
                    return jsonify({
                        "ok": True,
                        "version":      info.get("ServerVersion", "?"),
                        "containers":   info.get("Containers", "?"),
                        "accepted_key": True,
                    })
            except Exception as e2:
                err_str = str(e2)
        return jsonify({"ok": False, "error": err_str}), 200


# ── Scheduler ─────────────────────────────────────────────────────────────────

_scheduler: BackgroundScheduler | None = None


def _schedule_to_cron(sched: dict | None) -> str | None:
    """Turn a saved UI schedule into a cron expression (issue #14)."""
    preset = (sched or {}).get("preset")
    if not preset:
        return None
    if preset == "custom":
        return ((sched.get("cron") or "").strip()) or None
    try:
        hh, mm = map(int, (sched.get("time") or "03:00").split(":"))
    except Exception:
        hh, mm = 3, 0
    if preset == "6h":
        return f"{mm} */6 * * *"
    if preset == "12h":
        return f"{mm} */12 * * *"
    if preset == "daily":
        return f"{mm} {hh} * * *"
    if preset == "weekly":
        return f"{mm} {hh} * * {sched.get('day_of_week', '0')}"
    if preset == "monthly":
        return f"{mm} {hh} {sched.get('day_of_month', '1')} * *"
    return None


def _default_schedule_from_env() -> dict:
    """Seed the UI schedule from CHECK_TIME, so a fresh install (or one that has
    never touched Settings) behaves exactly as its env var says."""
    base = {"preset": "daily", "time": "03:00", "day_of_week": "0",
            "day_of_month": "1", "cron": ""}
    spec = CHECK_TIME.strip()
    if len(spec.split()) == 5:
        base.update(preset="custom", cron=spec)
    elif re.match(r"^\d{1,2}:\d{2}$", spec):
        base["time"] = spec
    return base


def _active_check_spec() -> tuple[str, str]:
    """The schedule actually in force, and where it came from. A schedule saved
    from Settings lives in state.json (so it survives restarts, recreation and
    updates) and takes precedence; CHECK_TIME is only the initial default."""
    with _state_lock:
        sched = load_state().get("check_schedule")
    cron = _schedule_to_cron(sched)
    if cron:
        return cron, "settings"
    return CHECK_TIME.strip(), "env"


def _build_check_trigger() -> CronTrigger:
    """Build the scheduler trigger (issue #14). Accepts either "HH:MM" for a
    plain daily check, or a full 5-field cron expression (e.g. "0 3 * * 0" for
    weekly). Falls back to 03:00 daily if unparsable, so a bad value can't stop
    the container from starting."""
    spec, source = _active_check_spec()
    try:
        if len(spec.split()) == 5:
            return CronTrigger.from_crontab(spec, timezone=TIMEZONE)
        hour, minute = map(int, spec.split(":"))
        return CronTrigger(hour=hour, minute=minute, timezone=TIMEZONE)
    except Exception as e:
        print(f"[scheduler] Invalid check schedule '{spec}' (from {source}): {e} "
              f"— falling back to 03:00 daily")
        return CronTrigger(hour=3, minute=0, timezone=TIMEZONE)


def _reschedule_check() -> None:
    """Apply a schedule change to the running scheduler — no restart needed.
    Must be called outside _state_lock: _build_check_trigger takes it too, and
    threading.Lock is not reentrant."""
    if _scheduler is None:
        return
    try:
        _scheduler.reschedule_job("update_check", trigger=_build_check_trigger())
        print(f"[scheduler] Rescheduled — next run: {_next_check_time()}")
    except Exception as e:
        print(f"[scheduler] Could not reschedule: {e}")


def _next_check_time() -> str | None:
    if _scheduler is None:
        return None
    try:
        # By id, not get_jobs()[0]: that returns whichever job runs soonest,
        # and the 15-minute backup sweep (issue #28) always beats a daily check
        # — so the dashboard reported the next check as 15 minutes away.
        job = _scheduler.get_job("update_check")
        nf  = job.next_run_time if job else None
        return nf.isoformat() if nf else None
    except Exception:
        return None


# ── Entry point ───────────────────────────────────────────────────────────────

# Updating Docker itself replaces the socket file. A container that was given the
# file (rather than its folder) keeps the old, dead one until it is restarted.
SOCKET_WATCH_INTERVAL = 15     # seconds between looks at the socket
SOCKET_WATCH_FAILURES = 4      # dead this many times in a row (about a minute)
_RESTARTING_POLICIES = ("always", "unless-stopped", "on-failure")


def _local_socket_path() -> str | None:
    """The Unix socket the local Docker is reached through; None if it is TCP etc."""
    host = os.environ.get("DOCKER_HOST", "").strip()
    if not host:
        return "/var/run/docker.sock"
    if host.startswith("unix://"):
        return host[len("unix://"):] or "/var/run/docker.sock"
    return None


def _socket_is_dead(path: str) -> bool:
    """True only if nothing can be listening: refused, or the file is gone. A slow
    or busy Docker, or any other error, does not count."""
    family = getattr(socket, "AF_UNIX", None)
    if family is None:
        return False
    s = socket.socket(family, socket.SOCK_STREAM)
    try:
        s.settimeout(5)
        s.connect(path)
        return False
    except (ConnectionRefusedError, FileNotFoundError):
        return True
    except OSError:
        return False
    finally:
        s.close()


def _own_restart_policy() -> str | None:
    """Our own container's restart policy, or None if it cannot be read."""
    if not _OWN_CONTAINER_ID:
        return None
    try:
        attrs = docker.from_env(timeout=10).containers.get(_OWN_CONTAINER_ID).attrs
        return ((attrs.get("HostConfig") or {}).get("RestartPolicy") or {}).get("Name") or "no"
    except Exception:
        return None


def _job_in_progress() -> bool:
    """Anything a restart would cut off. A System update counts: it runs over SSH
    and is usually the very thing that is updating Docker."""
    with _logs_lock:
        if _update_running:
            return True
    with _sys_lock:
        if _sys_running:
            return True
    with _prune_lock:
        if any(job.get("status") == "running" for job in _prune_jobs.values()):
            return True
    return _check_running or system_check_running()


class _SocketWatch:
    """Decides when a lost Docker socket should be cured by exiting, so that
    Docker's restart policy starts us again with the new socket."""

    def __init__(self, path: str):
        self.path = path
        self.policy: str | None = None   # stays None until Docker has answered once
        self.failures = 0
        self.said: str | None = None     # last reason logged for not restarting

    def _say(self, message: str) -> None:
        if message != self.said:
            self.said = message
            print(f"[docker-socket] {message}", flush=True)

    def tick(self) -> bool:
        """One look at the socket. True means: exit now."""
        if not _socket_is_dead(self.path):
            self.failures = 0
            self.said = None
            self.policy = _own_restart_policy() or self.policy
            return False
        # Never reached Docker, or not in a container we can inspect: a restart
        # is not known to help, and might not be undone.
        if self.policy is None:
            return False
        self.failures += 1
        if self.failures < SOCKET_WATCH_FAILURES:
            return False
        if self.policy not in _RESTARTING_POLICIES:
            self._say("Lost the connection to Docker. This container has no restart "
                      "policy, so restart it yourself.")
            return False
        if _job_in_progress():
            self._say("Lost the connection to Docker. Restarting when the running "
                      "job has finished.")
            return False
        return True


def watch_docker_socket() -> None:
    path = _local_socket_path()
    if not path:
        return
    watch = _SocketWatch(path)
    while True:
        try:
            if watch.tick():
                print("[docker-socket] Lost the connection to Docker (updating Docker "
                      "does this). Exiting so Docker restarts this container.", flush=True)
                os._exit(1)
        except Exception as e:
            print(f"[docker-socket] check failed: {e}", flush=True)
        time.sleep(SOCKET_WATCH_INTERVAL)


def _find_container(client, name):
    try:
        return client.containers.get(name)
    except docker.errors.NotFound:
        return None


def _recover_operation(client, name, marker, *, persist=True):
    """Restore a parked original, never evict a service just because of its name."""
    park = marker["park"]
    if not re.fullmatch(re.escape(name) + r"(?:_rollingback|(?:_[0-9a-f]{16})?_old)", park):
        raise ValueError("Unexpected parking name")
    if _helper_alive(client, marker):
        return  # The replacement updater boots while its helper is verifying it.
    original = _find_container(client, name)
    if (original is None or original.id != marker["id"]) and _find_container(client, marker["id"]) is None:
        # Deleted outside our control (or by --rm). Keeping the record would block
        # this name for ever; only an earlier backup may still need putting back.
        print(f"[recover] {name}: the original container no longer exists; nothing to restore.")
        _restore_previous_backup(client, park, marker)
        if persist:
            _finish_recovery(name, marker)
        return
    if original is None or original.id != marker["id"]:
        parked = _find_container(client, park)
        if parked is None or parked.id != marker["id"]:
            raise ValueError("Original container is missing or has a different ID")
        if original is not None:
            if original.status != "created" or not _belongs_to_operation(original, marker):
                print(f"[recover] {name} is occupied. Review it in Backups.")
                return
            # A created, never-started replacement with the exact operation label.
            original.remove()
        parked.rename(name)
        original = parked
    client.api.update_container(original.id, restart_policy=marker["policy"])
    if marker["running"] and original.status in ("exited", "created"):
        original.start()
    _restore_previous_backup(client, park, marker)
    if persist:
        _finish_recovery(name, marker)
    print(f"[recover] Restored {name} after interrupted operation")


def _restore_previous_backup(client, park, marker):
    if not marker.get("previous_id"):
        return
    previous = _find_container(client, park)
    if previous is None:
        previous = client.containers.get(marker["previous_name"])
        if previous.id != marker["previous_id"]:
            raise ValueError("Previous backup identity changed")
        previous.rename(park)
    elif previous.id != marker["previous_id"]:
        raise ValueError("Backup name is occupied")


def _finish_recovery(name, marker):
    with _state_lock:
        state = load_state()
        if state.get("pending_operations", {}).get(name) != marker:
            return
        state["pending_operations"].pop(name)
        if marker.get("self_update"):
            if marker.get("prior"):
                state.setdefault("rollbacks", {})[name] = marker["prior"]
            else:
                state.get("rollbacks", {}).pop(name, None)
        save_state(state)


def recover_interrupted_operations() -> None:
    """Only recover interrupted local operations with a matching saved identity."""
    try:
        client = docker.from_env()
    except Exception as e:
        print(f"[recover] Docker unavailable, skipping recovery: {e}")
        return

    with _state_lock:
        pending = dict(load_state().get("pending_operations", {}))
    for name, marker in pending.items():
        try:
            _recover_operation(client, name, marker)
        except Exception as exc:
            print(f"[recover] Manual review required for {name}: {exc}")

    # A Compose-safe backup copy that never became the backup (docker-updater was
    # stopped mid-update). Only copies old enough that no update can still be
    # preparing them, or a self-update helper be about to swap one in.
    try:
        for _c in client.containers.list(all=True):
            if not (_c.name or "").endswith(_BACKUP_TMP_SUFFIX):
                continue
            owner = (_c.labels or {}).get(_BACKUP_OF_LABEL)
            if not owner or not re.fullmatch(re.escape(owner) + r"(?:_[0-9a-f]{16})?_oldtmp", _c.name or ""):
                continue
            try:
                _born = datetime.datetime.strptime(
                    (_c.attrs.get("Created") or "")[:19], "%Y-%m-%dT%H:%M:%S")
            except ValueError:
                continue
            if (_c.status in ("created", "exited")
                    and datetime.datetime.utcnow() - _born > _BACKUP_TMP_MAX_AGE):
                _c.remove()
                print(f"[recover] Removed unfinished backup copy '{_c.name}'")
    except Exception as e:
        print(f"[recover] Could not tidy backup copies: {e}")


if __name__ == "__main__":
    # Self-update helper mode — runs inside a temporary helper container that
    # was spawned by apply_update when docker-updater updated itself.
    # Must be checked before any other startup code.
    if os.environ.get("DOCKER_UPDATER_RECOVERY"):
        _watch_helper(get_docker_client(), json.loads(os.environ["DOCKER_UPDATER_RECOVERY"]))
        sys.exit(0)
    if os.environ.get("DOCKER_UPDATER_SELF_UPDATE_SPEC_B64"):
        _run_self_update_helper(supervised=True)
        sys.exit(0)

    _scheduler = BackgroundScheduler(daemon=True, timezone=TIMEZONE)
    _scheduler.add_job(
        check_for_updates, _build_check_trigger(),
        id="update_check", replace_existing=True,
        kwargs={"notify": True},
    )
    # Retire kept backups on every host (issue #28). Only connects to remote
    # hosts that actually have a backup outstanding, so it's usually a no-op.
    _scheduler.add_job(
        sweep_all_backups, "interval", minutes=15,
        id="backup_sweep", replace_existing=True,
    )
    _scheduler.start()
    _spec, _source = _active_check_spec()
    print(f"[scheduler] Check scheduled: '{_spec}' (from {_source}) {TIMEZONE} "
          f"(next run: {_next_check_time()})")

    notify_info = get_notify_info()
    if notify_info:
        prefix = "Auto-generated" if notify_info["auto"] else "Configured"
        print(f"[notify] {prefix} topic: {notify_info['subscribe']}")

    if GITHUB_WEBHOOK_SECRET:
        print(f"[github] Webhook endpoint active at /webhook/github")
    if AUTH_ENABLED:
        print(f"[auth] Login required (user={AUTH_USERNAME!r})")
    else:
        print("[auth] Open access (set AUTH_USERNAME and AUTH_PASSWORD to enable login)")
    if DOCKERHUB_USERNAME and DOCKERHUB_TOKEN:
        print(f"[registry] Docker Hub: authenticating as {DOCKERHUB_USERNAME!r}")
    elif DOCKERHUB_USERNAME or DOCKERHUB_TOKEN:
        print("[registry] WARNING: set both DOCKERHUB_USERNAME and DOCKERHUB_TOKEN "
              "to authenticate to Docker Hub; ignoring the one that is set")
    else:
        print("[registry] Docker Hub: anonymous (set DOCKERHUB_USERNAME and "
              "DOCKERHUB_TOKEN to raise the rate limit)")


    remote_hosts = load_hosts()
    if remote_hosts:
        print(f"[hosts] {len(remote_hosts)} remote host(s) configured: "
              f"{', '.join(h['name'] for h in remote_hosts)}")

    _setup_ssh_config()
    _detect_own_container()
    threading.Thread(target=watch_docker_socket, daemon=True).start()

    print("[recover] Checking for interrupted operations...")
    recover_interrupted_operations()

    threading.Thread(target=check_for_updates, args=(False,), daemon=True).start()
    app.run(host="0.0.0.0", port=9090, debug=False, threaded=True)
