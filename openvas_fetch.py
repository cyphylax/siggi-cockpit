#!/usr/bin/env python3
"""OpenVAS (gsad, CT 117) lesend abfragen und eine Zusammenfassung als JSON auf stdout ausgeben.

Läuft nur als Kindprozess unter `~/bin/netz-secret run openvas/gmp -- python3 openvas_fetch.py`,
damit das Passwort in der Vault bleibt. Gibt nie Zugangsdaten aus.
"""
import http.cookiejar, json, os, re, ssl, sys, time, urllib.parse, urllib.request
import xml.etree.ElementTree as ET

SEV = ("critical", "high", "medium", "low")


def num(x, d=0):
    try:
        return int(float(x))
    except (TypeError, ValueError):
        return d


def fnum(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


def main():
    base = os.environ["OPENVAS_BASE_URL"].rstrip("/")
    op = urllib.request.build_opener(urllib.request.HTTPSHandler(context=ssl._create_unverified_context()),
                                     urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
    body = op.open(base + "/login", data=urllib.parse.urlencode(
        {"login": os.environ["OPENVAS_USER"], "password": os.environ["OPENVAS_PASSWORD"]}).encode(), timeout=20).read().decode()
    m = re.search(r"<token>([^<]+)</token>", body)
    if not m:
        raise RuntimeError("Login ohne Token")
    tok = m.group(1)

    def get(**p):
        return ET.fromstring(op.open(base + "/gmp?" + urllib.parse.urlencode(dict(p, token=tok)), timeout=90).read())

    tasks = []
    for t in get(cmd="get_tasks", filter="rows=50").iter("task"):
        if not t.get("id") or t.find("name") is None:
            continue
        rep = t.find("last_report/report")
        cnt = {k: 0 for k in SEV}
        last = None
        if rep is not None:
            rc = rep.find("result_count")
            if rc is not None:
                for k in SEV:
                    cnt[k] = num(rc.findtext(k))
            last = {"ts": rep.findtext("timestamp") or "", "end": rep.findtext("scan_end") or "",
                    "severity": fnum(rep.findtext("severity"))}
        tasks.append({"name": t.findtext("name") or "?", "status": t.findtext("status") or "?",
                      "progress": num(t.findtext("progress"), -1), "scanner": t.findtext("scanner/name") or "",
                      "schedule": t.findtext("schedule/name") or "", "reports": num(t.findtext("report_count")),
                      "last": last, "counts": cnt})

    top, seen = [], set()
    for r in get(cmd="get_results", details="0",
                 filter="rows=100 apply_overrides=1 min_qod=70 severity>0 sort-reverse=severity").iter("result"):
        if not r.get("id"):
            continue
        name = (r.findtext("name") or "?").strip()
        host = (r.findtext("host") or "").strip()
        key = (name, host)
        if key in seen:
            continue
        seen.add(key)
        top.append({"name": name[:120], "host": host, "port": r.findtext("port") or "",
                    "severity": fnum(r.findtext("severity")), "time": r.findtext("creation_time") or ""})
        if len(top) >= 5:
            break

    print(json.dumps({"ok": True, "ts": int(time.time()), "tasks": tasks, "top": top}))


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        print(json.dumps({"ok": False, "ts": int(time.time()), "error": f"{type(e).__name__}: {e}"[:160]}))
        sys.exit(0)
