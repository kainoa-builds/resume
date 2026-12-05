"""Optional cloud copy of your Tailor data in Supabase.

How it works, in plain words:
- Your Mac keeps its own copy in data/ (fast, works offline, and acts as a backup).
- When SUPABASE_URL and SUPABASE_SECRET_KEY are set in .env, every save also
  goes to Supabase: text data into the `tailor_docs` table, files (PDF, .tex,
  cover letters) into a private Storage bucket called `tailor`.
- When the app starts, it compares both copies: whatever is missing on one side
  is copied over, and if both have something the newer one wins. So on a new
  computer, an empty data/ folder gets filled from the cloud.

If Supabase can't be reached, local saves still work; the problem is shown in
the top bar and the next start tries again.
"""

from __future__ import annotations

import hashlib
import json
import logging
import shutil
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote

import httpx

from app.config import Settings

log = logging.getLogger("tailor.cloud")

TABLE = "tailor_docs"
BUCKET = "tailor"

# Text documents kept in the table: key -> file name under data/.
TEXT_DOCS = {
    "master_resume": "experience_bank.yaml",
    "background": "background.md",
}
JSON_DOCS = {
    "profile": "profile.json",
    "master_versions": "master_versions.json",
    "matches": "matches.json",
}
APP_PREFIX = "application:"


class CloudError(RuntimeError):
    pass


class _State:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.status = "off"  # off | syncing | ok | error | setup
        self.detail = ""
        self.last_ok: str = ""


state = _State()


def enabled(settings: Settings) -> bool:
    return bool(settings.supabase_url and settings.supabase_secret_key)


def status(settings: Settings) -> dict[str, str]:
    if not enabled(settings):
        return {"status": "off", "detail": ""}
    return {"status": state.status, "detail": state.detail, "last_ok": state.last_ok}


def _set(status_: str, detail: str = "") -> None:
    with state.lock:
        state.status = status_
        state.detail = detail
        if status_ == "ok":
            state.last_ok = datetime.now(timezone.utc).isoformat()


# ------------------------------------------------------------------ HTTP


def _clean(value: str) -> str:
    return (value or "").strip().strip('"').strip("'").strip()


def base_url(settings: Settings) -> str:
    """Accept the URL however it was copied: with /rest/v1, a trailing slash, etc."""
    url = _clean(settings.supabase_url).rstrip("/")
    for suffix in ("/rest/v1", "/storage/v1", "/auth/v1"):
        if url.endswith(suffix):
            url = url[: -len(suffix)]
    if url and not url.startswith(("http://", "https://")):
        url = "https://" + url
    return url


def _client(settings: Settings) -> httpx.Client:
    key = _clean(settings.supabase_secret_key)
    headers = {"apikey": key}
    # Older "service_role" keys are JWTs and also want the Authorization header.
    if key.startswith("eyJ"):
        headers["Authorization"] = f"Bearer {key}"
    return httpx.Client(
        base_url=base_url(settings), headers=headers, timeout=20.0
    )


def _check(res: httpx.Response, what: str) -> httpx.Response:
    if res.status_code >= 400:
        body = res.text[:300]
        if res.status_code in (401, 403):
            raise CloudError(f"{what}: Supabase refused the key. Check SUPABASE_SECRET_KEY in .env.")
        if "tailor_docs" in body and ("does not exist" in body or "schema cache" in body):
            raise CloudError("setup")
        if "PGRST125" in body:
            raise CloudError(f"{what}: wrong address. SUPABASE_URL should look like https://xxxx.supabase.co with nothing after it.")
        raise CloudError(f"{what}: Supabase said {res.status_code}: {body}")
    return res


def _object_path(path: str) -> str:
    return "/".join(quote(part, safe="") for part in path.split("/"))


# ----------------------------------------------------------- table (docs)


def put_doc(c: httpx.Client, key: str, data: Any, updated_at: str | None = None) -> None:
    row = {"key": key, "data": data, "updated_at": updated_at or _now()}
    res = c.post(
        f"/rest/v1/{TABLE}",
        params={"on_conflict": "key"},
        json=row,
        headers={"Prefer": "resolution=merge-duplicates,return=minimal"},
    )
    _check(res, f"Saving {key}")


def all_docs(c: httpx.Client) -> dict[str, dict[str, Any]]:
    res = _check(c.get(f"/rest/v1/{TABLE}", params={"select": "key,data,updated_at"}), "Reading data")
    return {row["key"]: row for row in res.json()}


def delete_doc(c: httpx.Client, key: str) -> None:
    _check(c.delete(f"/rest/v1/{TABLE}", params={"key": f"eq.{key}"}), f"Deleting {key}")


# --------------------------------------------------------- storage (files)


def ensure_bucket(c: httpx.Client) -> None:
    res = c.get(f"/storage/v1/bucket/{BUCKET}")
    if res.status_code == 200:
        return
    res = c.post("/storage/v1/bucket", json={"id": BUCKET, "name": BUCKET, "public": False})
    if res.status_code >= 400 and "already exists" not in res.text.lower():
        _check(res, "Creating the file bucket")


def upload(c: httpx.Client, path: str, data: bytes) -> None:
    res = c.post(
        f"/storage/v1/object/{BUCKET}/{_object_path(path)}",
        content=data,
        headers={"x-upsert": "true", "Content-Type": "application/octet-stream"},
    )
    _check(res, f"Uploading {path}")


def download(c: httpx.Client, path: str) -> bytes:
    res = c.get(f"/storage/v1/object/{BUCKET}/{_object_path(path)}")
    return _check(res, f"Downloading {path}").content


def list_files(c: httpx.Client, folder: str) -> list[str]:
    res = c.post(
        f"/storage/v1/object/list/{BUCKET}",
        json={"prefix": folder, "limit": 1000, "offset": 0},
    )
    return [o["name"] for o in _check(res, f"Listing {folder}").json() if o.get("id")]


def remove_files(c: httpx.Client, paths: list[str]) -> None:
    if paths:
        _check(c.request("DELETE", f"/storage/v1/object/{BUCKET}", json={"prefixes": paths}), "Deleting files")


# ------------------------------------------------------------- helpers


def _hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _doc_text(key: str, data: Any) -> str:
    if key in JSON_DOCS:
        # The database may reorder JSON keys, so always write them sorted.
        return json.dumps(data, indent=2, ensure_ascii=False, sort_keys=True) + "\n"
    return (data or {}).get("text", "")


def _doc_data(key: str, text: str) -> Any:
    return json.loads(text) if key in JSON_DOCS else {"text": text}


def _marker_path(settings: Settings) -> Path:
    return settings.data_dir / ".cloud-sync.json"


def _load_marker(settings: Settings) -> dict[str, str]:
    try:
        return json.loads(_marker_path(settings).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _save_marker(settings: Settings, marker: dict[str, str]) -> None:
    _marker_path(settings).write_text(json.dumps(marker, indent=2) + "\n", encoding="utf-8")


def _remember(settings: Settings, key: str, text: str) -> None:
    marker = _load_marker(settings)
    marker[key] = _hash(text)
    _save_marker(settings, marker)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _mtime(path: Path) -> str:
    return datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc).isoformat()


def _newer(a: str, b: str) -> bool:
    try:
        return datetime.fromisoformat(a) > datetime.fromisoformat(b)
    except ValueError:
        return False


def _run(settings: Settings, what: str, fn) -> None:
    """Run one cloud write; never let a cloud problem break a local save."""
    if not enabled(settings):
        return
    try:
        with _client(settings) as c:
            fn(c)
        _set("ok")
    except CloudError as exc:
        msg = str(exc)
        _set("setup" if msg == "setup" else "error", "" if msg == "setup" else msg)
        log.warning("cloud %s failed: %s", what, exc)
    except httpx.HTTPError as exc:
        _set("error", f"Couldn't reach Supabase at {base_url(settings)} ({exc.__class__.__name__}). Check SUPABASE_URL in .env.")
        log.warning("cloud %s failed: %s", what, exc)
    except Exception as exc:  # noqa: BLE001 — never leave the status stuck on "syncing"
        _set("error", f"{what} failed: {exc}")
        log.exception("cloud %s failed", what)


# --------------------------------------------- write-through (called on save)


def push_text(settings: Settings, key: str) -> None:
    name = TEXT_DOCS[key]
    path = settings.data_dir / name
    if path.exists():
        text = path.read_text(encoding="utf-8")

        def go(c: httpx.Client) -> None:
            put_doc(c, key, {"text": text}, _mtime(path))
            _remember(settings, key, text)

        _run(settings, key, go)


def push_profile(settings: Settings) -> None:
    path = settings.profile_json_path
    if path.exists():
        text = path.read_text(encoding="utf-8")

        def go(c: httpx.Client) -> None:
            data = json.loads(text)
            put_doc(c, "profile", data, _mtime(path))
            _remember(settings, "profile", _doc_text("profile", data))

        _run(settings, "profile", go)


def push_json(settings: Settings, key: str) -> None:
    path = settings.data_dir / JSON_DOCS[key]
    if path.exists():
        text = path.read_text(encoding="utf-8")

        def go(c: httpx.Client) -> None:
            data = json.loads(text)
            put_doc(c, key, data, _mtime(path))
            _remember(settings, key, _doc_text(key, data))

        _run(settings, key, go)


def _push_app(c: httpx.Client, folder: Path) -> None:
    meta = json.loads((folder / "application.json").read_text(encoding="utf-8"))
    jd_path = folder / "job-description.txt"
    for f in folder.iterdir():
        if f.is_file() and f.name != "application.json":
            upload(c, f"applications/{folder.name}/{f.name}", f.read_bytes())
    doc = {"meta": meta, "job_description": jd_path.read_text(encoding="utf-8") if jd_path.exists() else ""}
    put_doc(c, APP_PREFIX + folder.name, doc, _mtime(folder / "application.json"))


def _remember_app(settings: Settings, app_id: str, present: bool) -> None:
    marker = _load_marker(settings)
    apps = set(marker.get("apps") or [])
    (apps.add if present else apps.discard)(app_id)
    marker["apps"] = sorted(apps)
    _save_marker(settings, marker)


def push_application(settings: Settings, folder: Path) -> None:
    def go(c: httpx.Client) -> None:
        ensure_bucket(c)
        _push_app(c, folder)
        _remember_app(settings, folder.name, True)

    _run(settings, f"application {folder.name}", go)


def remove_application(settings: Settings, app_id: str) -> None:
    def go(c: httpx.Client) -> None:
        folder = f"applications/{app_id}"
        remove_files(c, [f"{folder}/{n}" for n in list_files(c, folder)])
        delete_doc(c, APP_PREFIX + app_id)
        _remember_app(settings, app_id, False)

    _run(settings, f"delete {app_id}", go)


# --------------------------------------------------- full sync (on startup)


def sync_all(settings: Settings) -> dict[str, int]:
    """Two-way sync. Missing on one side -> copy; both present -> newer wins."""
    counts = {"uploaded": 0, "downloaded": 0, "removed": 0}
    if not enabled(settings):
        return counts
    _set("syncing")

    def go(c: httpx.Client) -> None:
        ensure_bucket(c)
        cloud = all_docs(c)
        data_dir = settings.data_dir
        data_dir.mkdir(parents=True, exist_ok=True)

        # Text + JSON documents. A small marker file remembers what each one
        # looked like at the last sync, so we can tell which side changed.
        marker = _load_marker(settings)
        for key, name in {**TEXT_DOCS, **JSON_DOCS}.items():
            path = data_dir / name
            row = cloud.get(key)
            local_text = path.read_text(encoding="utf-8") if path.exists() else None
            if local_text is not None and key in JSON_DOCS:
                local_text = _doc_text(key, json.loads(local_text))
            cloud_text = _doc_text(key, row["data"]) if row else None
            if local_text == cloud_text:
                if local_text is not None:
                    marker[key] = _hash(local_text)
                continue
            last = marker.get(key)
            local_changed = local_text is not None and _hash(local_text) != last
            cloud_changed = cloud_text is not None and _hash(cloud_text) != last
            if cloud_text is None or (local_changed and not cloud_changed):
                use_cloud = False
            elif local_text is None or (cloud_changed and not local_changed) or last is None:
                # Never synced on this computer: the cloud copy wins.
                use_cloud = True
            else:
                # Both changed since the last sync: the newer one wins.
                use_cloud = _newer(row["updated_at"], _mtime(path))
            if use_cloud:
                if local_text is not None:
                    path.with_name(path.name + ".before-cloud").write_text(local_text, encoding="utf-8")
                path.write_text(cloud_text, encoding="utf-8")
                marker[key] = _hash(cloud_text)
                counts["downloaded"] += 1
            else:
                put_doc(c, key, _doc_data(key, local_text), _mtime(path))
                marker[key] = _hash(local_text)
                counts["uploaded"] += 1
        _save_marker(settings, marker)

        # Applications: each is a folder locally, a row + files in the cloud.
        apps_dir = settings.applications_dir
        local_ids = (
            {p.name for p in apps_dir.iterdir() if (p / "application.json").is_file()}
            if apps_dir.is_dir()
            else set()
        )
        cloud_ids = {k[len(APP_PREFIX):] for k in cloud if k.startswith(APP_PREFIX)}
        # Applications seen at the last sync: if one is now gone from one side,
        # it was deleted there, so delete it on the other side too.
        # An empty cloud (e.g. a brand-new Supabase project) means "start
        # fresh": upload everything rather than treat anything as deleted.
        known = set(marker.get("apps") or []) if cloud else set()
        for app_id in sorted(local_ids - cloud_ids):
            if app_id in known:
                # Deleted on another computer. Keep a copy in data/trash just in case.
                trash = settings.data_dir / "trash"
                trash.mkdir(exist_ok=True)
                shutil.rmtree(trash / app_id, ignore_errors=True)
                shutil.move(str(apps_dir / app_id), str(trash / app_id))
                counts["removed"] += 1
            else:
                _push_app(c, apps_dir / app_id)
                counts["uploaded"] += 1
        for app_id in sorted(cloud_ids - local_ids):
            if "/" in app_id or ".." in app_id:
                continue
            if app_id in known:
                folder = f"applications/{app_id}"
                remove_files(c, [f"{folder}/{n}" for n in list_files(c, folder)])
                delete_doc(c, APP_PREFIX + app_id)
                counts["removed"] += 1
                continue
            folder = apps_dir / app_id
            folder.mkdir(parents=True, exist_ok=True)
            doc = cloud[APP_PREFIX + app_id]["data"]
            for name in list_files(c, f"applications/{app_id}"):
                if Path(name).name == name:
                    (folder / name).write_bytes(download(c, f"applications/{app_id}/{name}"))
            if doc.get("job_description") and not (folder / "job-description.txt").exists():
                (folder / "job-description.txt").write_text(doc["job_description"], encoding="utf-8")
            (folder / "application.json").write_text(
                json.dumps(doc.get("meta") or {}, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
            )
            counts["downloaded"] += 1
        marker = _load_marker(settings)
        marker["apps"] = sorted(
            p.name for p in apps_dir.iterdir() if (p / "application.json").is_file()
        ) if apps_dir.is_dir() else []
        _save_marker(settings, marker)

    _run(settings, "sync", go)
    log.info("cloud sync: %s (%s)", state.status, counts)
    return counts


def in_background(settings: Settings, fn, *args) -> None:
    """Send a change to the cloud without making the page wait."""
    if enabled(settings):
        threading.Thread(target=fn, args=(settings, *args), daemon=True).start()


def sync_in_background(settings: Settings) -> None:
    if enabled(settings):
        threading.Thread(target=sync_all, args=(settings,), daemon=True).start()
