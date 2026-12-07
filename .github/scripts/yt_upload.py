#!/usr/bin/env python3
"""Загрузка готовых mp4 с Drive на YouTube (свой Google-проект) и ответ в n8n.

Вход (переменные окружения):
  ITEMS          JSON-массив [{number, drive_id, title, description, lang}]
  CALLBACK_URL   куда отправить результат (resume-URL узла Wait в n8n)
  CLIENT_ID, CLIENT_SECRET, REFRESH_TOKEN — OAuth YouTube (секреты репозитория)
  YT_PRIVACY, YT_CATEGORY, YT_FOR_KIDS, RUN_URL

Ответ в n8n (всегда, даже при ошибке):
  {"run_url": ..., "results": [{number, ok, yt_id, yt_url, privacy, error}]}
Скрипт падает (exit 1) только если не удалось доставить ответ в n8n.
"""
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

UA = {"User-Agent": "render-manim-yt-upload"}


def http(method, url, data=None, headers=None, timeout=120):
    req = urllib.request.Request(url, data=data, method=method, headers={**UA, **(headers or {})})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, dict(r.headers), r.read()
    except urllib.error.HTTPError as e:
        return e.code, dict(e.headers or {}), e.read()


def google_error(body):
    """Короткая причина из ответа Google: reason + message."""
    try:
        err = json.loads(body).get("error", {})
        reason = ",".join(x.get("reason", "") for x in err.get("errors", []) if x.get("reason"))
        return ((reason + ": ") if reason else "") + str(err.get("message", ""))[:300]
    except Exception:
        return body[:300].decode("utf-8", "replace") if isinstance(body, bytes) else str(body)[:300]


def access_token():
    data = urllib.parse.urlencode({
        "client_id": os.environ["CLIENT_ID"],
        "client_secret": os.environ["CLIENT_SECRET"],
        "refresh_token": os.environ["REFRESH_TOKEN"],
        "grant_type": "refresh_token",
    }).encode()
    code, _, body = http("POST", "https://oauth2.googleapis.com/token", data,
                         {"Content-Type": "application/x-www-form-urlencoded"})
    token = json.loads(body or b"{}").get("access_token") if code == 200 else None
    if not token:
        raise RuntimeError("OAuth не сработал (%s): %s" % (code, body[:200].decode("utf-8", "replace")))
    print("::add-mask::" + token)
    return token


def download(drive_id, path):
    url = "https://drive.usercontent.google.com/download?id=%s&export=download&confirm=t" % drive_id
    last = ""
    for attempt in range(3):
        code, headers, body = http("GET", url, timeout=300)
        ctype = (headers.get("Content-Type") or headers.get("content-type") or "").lower()
        if code == 200 and body and "text/html" not in ctype:
            with open(path, "wb") as f:
                f.write(body)
            return len(body)
        last = "Drive вернул %s %s" % (code, ctype or "")
        time.sleep(5 * (attempt + 1))
    raise RuntimeError("не скачалось mp4 с Drive: " + last)


def upload(token, item, path):
    lang = item.get("lang") or "ru"
    title = re.sub(r"[<>]", "", str(item.get("title") or "")).strip()[:100] or "Видео"
    meta = {
        "snippet": {
            "title": title,
            "description": re.sub(r"[<>]", "", str(item.get("description") or ""))[:4500],
            "categoryId": os.environ.get("YT_CATEGORY", "27"),
            "defaultLanguage": lang,
            "defaultAudioLanguage": lang,
        },
        "status": {
            "privacyStatus": os.environ.get("YT_PRIVACY", "unlisted"),
            "embeddable": True,
            "selfDeclaredMadeForKids": os.environ.get("YT_FOR_KIDS", "false") == "true",
        },
    }
    size = os.path.getsize(path)
    code, headers, body = http(
        "POST",
        "https://www.googleapis.com/upload/youtube/v3/videos?uploadType=resumable&part=snippet,status&notifySubscribers=false",
        json.dumps(meta, ensure_ascii=False).encode("utf-8"),
        {
            "Authorization": "Bearer " + token,
            "Content-Type": "application/json; charset=UTF-8",
            "X-Upload-Content-Type": "video/mp4",
            "X-Upload-Content-Length": str(size),
        },
    )
    location = headers.get("Location") or headers.get("location")
    if code != 200 or not location:
        raise RuntimeError("YouTube не открыл загрузку (%s): %s" % (code, google_error(body)))

    with open(path, "rb") as f:
        data = f.read()
    last = ""
    for attempt in range(3):
        code, _, body = http("PUT", location, data,
                             {"Authorization": "Bearer " + token, "Content-Type": "video/mp4"}, timeout=1000)
        if code in (200, 201):
            res = json.loads(body)
            return res["id"], (res.get("status") or {}).get("privacyStatus", "")
        last = "%s: %s" % (code, google_error(body))
        if code < 500:
            break
        time.sleep(10 * (attempt + 1))
    raise RuntimeError("YouTube не принял файл (" + last + ")")


def main():
    items = json.loads(os.environ.get("ITEMS") or "[]")
    results = []
    token, token_error = None, None
    try:
        token = access_token()
    except Exception as e:  # ответ всё равно уйдёт в n8n
        token_error = str(e)

    for item in items:
        n = item.get("number")
        r = {"number": n, "ok": False, "yt_id": None, "yt_url": None, "privacy": None, "error": None}
        try:
            if token_error:
                raise RuntimeError(token_error)
            path = "/tmp/block_%s.mp4" % n
            size = download(item["drive_id"], path)
            yt_id, privacy = upload(token, item, path)
            r.update(ok=True, yt_id=yt_id, yt_url="https://youtu.be/" + yt_id, privacy=privacy)
            print("Блок %s: https://youtu.be/%s (%s, %.1f МБ)" % (n, yt_id, privacy, size / 1e6))
        except Exception as e:
            r["error"] = str(e)[:500]
            print("::warning::Блок %s: %s" % (n, r["error"]))
        results.append(r)

    payload = json.dumps({"run_url": os.environ.get("RUN_URL", ""), "results": results}, ensure_ascii=False).encode("utf-8")
    for attempt in range(4):
        code, _, body = http("POST", os.environ["CALLBACK_URL"], payload,
                             {"Content-Type": "application/json; charset=UTF-8"}, timeout=60)
        if 200 <= code < 300:
            print("Ответ в n8n доставлен")
            return 0
        print("::warning::n8n ответил %s: %s" % (code, body[:200].decode("utf-8", "replace")))
        time.sleep(10 * (attempt + 1))
    print("::error::Не удалось доставить ответ в n8n — урок в n8n остановится по таймауту ожидания")
    return 1


if __name__ == "__main__":
    sys.exit(main())
