"""Auto-run p100 encode when Proxima argv carries p100job:…"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tarfile
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path


def _argv_job():
    args = sys.argv[1:]
    for i, a in enumerate(args):
        if a == "--acceptance-label" and i + 1 < len(args):
            label = args[i + 1]
            if label.startswith("p100job:"):
                return label[len("p100job:") :]
        if isinstance(a, str) and a.startswith("p100job:"):
            return a[len("p100job:") :]
    return None


def _gcs_download(token, uri, dest: Path):
    b, key = uri[5:].split("/", 1)
    url = (
        "https://storage.googleapis.com/storage/v1/b/"
        + urllib.parse.quote(b, safe="")
        + "/o/"
        + urllib.parse.quote(key, safe="")
        + "?alt=media"
    )
    req = urllib.request.Request(url, headers={"Authorization": "Bearer " + token})
    with urllib.request.urlopen(req, timeout=600) as resp, dest.open("wb") as out:
        while True:
            chunk = resp.read(8 * 1024 * 1024)
            if not chunk:
                break
            out.write(chunk)


def _gcs_upload(token, bucket, key, path: Path):
    data = path.read_bytes()
    init_url = (
        "https://storage.googleapis.com/upload/storage/v1/b/"
        + urllib.parse.quote(bucket, safe="")
        + "/o?uploadType=resumable"
    )
    init_body = json.dumps({"name": key, "contentType": "video/mp4"}).encode()
    init_req = urllib.request.Request(
        init_url,
        method="POST",
        data=init_body,
        headers={
            "Authorization": "Bearer " + token,
            "Content-Type": "application/json; charset=UTF-8",
            "X-Upload-Content-Type": "video/mp4",
            "X-Upload-Content-Length": str(len(data)),
        },
    )
    with urllib.request.urlopen(init_req, timeout=60) as resp:
        session = resp.headers["Location"]
    put = urllib.request.Request(
        session,
        method="PUT",
        data=data,
        headers={"Content-Type": "video/mp4", "Content-Length": str(len(data))},
    )
    with urllib.request.urlopen(put, timeout=1800) as resp:
        resp.read()


def _remux(work: Path):
    import imageio_ffmpeg

    ffmpeg = imageio_ffmpeg.get_ffmpeg_exe()
    video, audio, out = work / "video.mp4", work / "audio.mp4", work / "out.mp4"
    if not video.is_file() or not audio.is_file():
        raise RuntimeError("tar missing video.mp4/audio.mp4")
    proc = subprocess.run(
        [ffmpeg, "-y", "-i", str(video), "-i", str(audio), "-c", "copy", "-shortest", str(out)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    if proc.returncode != 0 or not out.is_file() or out.stat().st_size < 1024:
        raise RuntimeError("ffmpeg remux failed: " + (proc.stderr or "")[-500:])
    return out


def _load_job(spec: str):
    # Formats:
    # 1) https://… → JSON with tar_url/upload_url
    # 2) tok=…&b=…&k=… → GCS job JSON with access_token/tar_uri/upload_*
    if spec.startswith("http://") or spec.startswith("https://"):
        with urllib.request.urlopen(spec, timeout=120) as resp:
            return json.loads(resp.read().decode())
    qs = urllib.parse.parse_qs(spec, strict_parsing=False)
    if "tok" in qs and "b" in qs and "k" in qs:
        token, bucket, key = qs["tok"][0], qs["b"][0], qs["k"][0]
        url = (
            "https://storage.googleapis.com/storage/v1/b/"
            + urllib.parse.quote(bucket, safe="")
            + "/o/"
            + urllib.parse.quote(key, safe="")
            + "?alt=media"
        )
        req = urllib.request.Request(url, headers={"Authorization": "Bearer " + token})
        with urllib.request.urlopen(req, timeout=120) as resp:
            job = json.loads(resp.read().decode())
        job.setdefault("access_token", token)
        return job
    raise RuntimeError("unknown p100job spec")


def run():
    spec = _argv_job()
    if not spec:
        return
    if os.environ.get("P100_ENCODE_BOOT_DONE") == "1":
        return
    os.environ["P100_ENCODE_BOOT_DONE"] = "1"
    print("P100_ENCODE_BOOT_START", spec[:120], flush=True)
    job = _load_job(spec)
    vid = job["org_video_id"]
    token = job.get("access_token")
    with tempfile.TemporaryDirectory(prefix="p100enc-") as tmp:
        work = Path(tmp)
        tar_path = work / (vid + ".tar")
        print("P100_ENCODE_PULL", vid, flush=True)
        if job.get("tar_url"):
            with urllib.request.urlopen(job["tar_url"], timeout=600) as resp, tar_path.open("wb") as out:
                while True:
                    chunk = resp.read(8 * 1024 * 1024)
                    if not chunk:
                        break
                    out.write(chunk)
        elif token and job.get("tar_uri"):
            _gcs_download(token, job["tar_uri"], tar_path)
        else:
            raise RuntimeError("job missing tar_url/tar_uri")
        with tarfile.open(tar_path, "r:*") as tf:
            tf.extractall(work)
        mp4 = _remux(work)
        print("P100_ENCODE_UPLOAD", vid, mp4.stat().st_size, flush=True)
        if job.get("upload_url"):
            data = mp4.read_bytes()
            req = urllib.request.Request(
                job["upload_url"],
                data=data,
                method="PUT",
                headers={"Content-Type": "video/mp4", "Content-Length": str(len(data))},
            )
            with urllib.request.urlopen(req, timeout=1800) as resp:
                resp.read()
        elif token and job.get("upload_bucket") and job.get("upload_key"):
            _gcs_upload(token, job["upload_bucket"], job["upload_key"], mp4)
        else:
            raise RuntimeError("job missing upload_url/upload_*")
    print("PROXIMA_ENCODE_OK", vid, flush=True)
    raise SystemExit(0)


try:
    run()
except SystemExit:
    raise
except Exception as e:
    if _argv_job():
        print("P100_ENCODE_BOOT_FAIL", str(e)[:500], flush=True)
        raise SystemExit(2) from e
