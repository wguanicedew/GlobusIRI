#
# Licensed under the Apache License, Version 2.0 (the "License");
# You may not use this file except in compliance with the License.
# You may obtain a copy of the License at
# http://www.apache.org/licenses/LICENSE-2.0
#
# Authors:
# - Wen Guan, <wen.guan@cern.ch>, 2026

"""Globus HTTPS staging. stagein = upload to the HPC, stageout = download from it.

Remote paths are HPC mount paths; the client maps them through the site's https.path_map.
"""

import logging
import os
import posixpath
import shutil
import tarfile
from pathlib import Path

from ..errors import GlobusIriError, LoginRequired, RemoteError
from ..jobs import stdio_paths_from_job

log = logging.getLogger("globusiri.https_staging")


def stagein(https, local_files, remote_dir, *, iri=None, site=None, mkdir=False, executable=None):
    """Upload local files into remote_dir. Returns the list of remote paths.

    HTTPS PUT does not reliably create parent directories, so with mkdir=True the target
    directory is created through IRI first. HTTPS does not keep file modes, so files named
    in `executable` are chmod 0755 through IRI afterwards.
    """
    if (mkdir or executable) and (iri is None or site is None):
        raise GlobusIriError("mkdir/executable need the IRI client")
    if mkdir:
        iri.mkdir(remote_dir, resource_id=site.work_dir_resource_id, parents=True)
    done = []
    for local in local_files:
        local = Path(local)
        if not local.is_file():
            raise GlobusIriError(f"local file {local} not found")
        remote = posixpath.join(remote_dir, local.name)
        https.put(local, remote)
        done.append(remote)
    for name in executable or []:
        iri.chmod(posixpath.join(remote_dir, name), "0755", resource_id=site.work_dir_resource_id)
    return done


def stageout(https, remote_files, local_dir, *, skip_existing=True, missing_check=None):
    """Download remote files into local_dir. Returns {remote: local or 'skipped'}.

    With ``missing_check`` (a MissingChecker), a file is first tried once; if that fails, the
    check runs at once: a file that is not on the HPC raises FileMissingOnHpc without further
    tries, any other file gets the client's usual retries."""
    local_dir = Path(local_dir)
    local_dir.mkdir(parents=True, exist_ok=True)
    result = {}
    for remote in remote_files:
        dest = local_dir / posixpath.basename(remote)
        if skip_existing and dest.exists():
            result[remote] = "skipped"
            continue
        if missing_check is None:
            https.get(remote, dest)
        else:
            try:
                https.get(remote, dest, attempts=1)
            except LoginRequired:
                raise
            except RemoteError as exc:
                why = missing_check(remote)
                if why:
                    raise FileMissingOnHpc(f"{remote} does not exist on the HPC ({why}); not retried. "
                                           f"HTTPS: {str(exc).splitlines()[0][:200]}", status=exc.status) from None
                log.warning("GET %s failed, but IRI ls shows the file (or cannot tell); retrying", remote)
                https.get(remote, dest)
        os.chmod(dest, 0o644)
        result[remote] = str(dest)
    return result


def extract_outputs(archive, names, local_dir):
    """Extract the members ``names`` (run-dir-relative paths) of an output archive into
    local_dir, each as local_dir/<basename> like a direct download. Returns {name: local path
    or None if the archive does not hold it}. Only regular files named in ``names`` are written,
    so the archive cannot write anywhere else."""
    local_dir = Path(local_dir)
    local_dir.mkdir(parents=True, exist_ok=True)
    wanted = {posixpath.normpath(n): n for n in names}
    out = {n: None for n in names}
    with tarfile.open(archive, "r:gz") as tar:
        for member in tar:
            name = wanted.get(posixpath.normpath(member.name))
            if name is None or not member.isfile():
                continue
            dest = local_dir / posixpath.basename(name)
            src = tar.extractfile(member)
            with src, open(dest, "wb") as fh:
                shutil.copyfileobj(src, fh)
            os.chmod(dest, 0o644)
            out[name] = str(dest)
    return out


def job_stdio_paths(job_report, site, run_id=None):
    """stdout/stderr paths: the scheduler's admincomment, else <log_dir>/<run>/<run>_std{out,err}.txt."""
    out, err = stdio_paths_from_job(job_report or {})
    if (not out or not err) and run_id:
        base = site.remote_log_dir(run_id)
        out = out or posixpath.join(base, f"{run_id}_stdout.txt")
        err = err or posixpath.join(base, f"{run_id}_stderr.txt")
    return [p for p in (out, err) if p]


def stageout_job_logs(https, job_report, site, local_dir, *, run_id=None, extra_files=(), skip_existing=True,
                      missing_check=None):
    """Download a job's stdout/stderr (+ extra files relative to the run dir)."""
    remote = job_stdio_paths(job_report, site, run_id)
    if run_id:
        remote += [posixpath.join(site.remote_run_dir(run_id), f) for f in extra_files]
    if not remote:
        raise GlobusIriError("cannot determine stdout/stderr paths: the job report has no admincomment; pass --run-id")
    results = {}
    for path in remote:
        try:
            results.update(stageout(https, [path], local_dir, skip_existing=skip_existing,
                                    missing_check=missing_check))
        except GlobusIriError as exc:
            results[path] = f"error: {exc}"
    return results


def _entry_names(listing):
    """Base names of the entries in an IRI ls result. The facilities wrap the entries
    differently ({"output": [...]}, a task result, a bare list), so every dict with a
    "name" (or "path") anywhere in the result counts as an entry."""
    names = set()
    stack = [listing]
    while stack:
        item = stack.pop()
        if isinstance(item, dict):
            name = item.get("name") or item.get("path")
            if isinstance(name, str) and name:
                names.add(posixpath.basename(name.rstrip("/")))
            stack.extend(v for v in item.values() if isinstance(v, (dict, list)))
        elif isinstance(item, list):
            stack.extend(item)
    return names


def _is_missing_error(exc):
    return exc.status == 404 or "no such file" in str(exc).lower()


class FileMissingOnHpc(RemoteError):
    """A download whose file IRI ls shows is not on the HPC; retrying cannot help."""


class MissingChecker:
    """Callable path -> reason if the file is definitely not on the HPC, else None.

    Checked with IRI ls of the file's directory (stat is not implemented at every facility);
    each directory is listed once. Definitely missing: the directory does not exist, or it
    lists entries but not the file. Anything inconclusive (ls failed, the listing is empty or
    unreadable, the IRI client cannot be made) is None, so the caller keeps retrying.
    ``missing`` collects {path: reason} of the files found missing."""

    def __init__(self, iri_factory, resource_id_for):
        self._iri_factory, self._rid = iri_factory, resource_id_for
        self._listings = {}
        self.missing = {}

    def __call__(self, path):
        parent, base = posixpath.split(path.rstrip("/"))
        if parent not in self._listings:
            self._listings[parent] = self._list(parent, path)
        kind, value = self._listings[parent]
        why = None
        if kind == "missing":
            why = f"directory {parent} does not exist (IRI ls: {value})"
        elif kind == "ok" and value and base not in value:
            names = sorted(value)
            shown = ", ".join(names[:10]) + (f", ... ({len(names)} in all)" if len(names) > 10 else "")
            why = f"not in IRI ls of {parent}, which lists: {shown}"
        if why:
            self.missing[path] = why
        return why

    def _list(self, parent, path):
        try:
            return "ok", _entry_names(self._iri_factory().ls(parent, resource_id=self._rid(path), show_hidden=True))
        except RemoteError as exc:
            return ("missing" if _is_missing_error(exc) else "unknown"), str(exc).splitlines()[0][:200]
        except Exception as exc:  # never let the check itself break the download
            log.warning("IRI ls %s: %s", parent, exc)
            return "unknown", str(exc)
