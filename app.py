import os
import re
import threading
import urllib.parse
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone, timedelta
from flask import Flask, render_template, request, redirect, url_for, Response, session, flash
from flask_sqlalchemy import SQLAlchemy
from apscheduler.schedulers.background import BackgroundScheduler
from bs4 import BeautifulSoup
import requests
import urllib3

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

app = Flask(__name__)
app.secret_key = os.environ.get("SECRET_KEY", "orxan_usta_secret_2026")
ADMIN_PASSWORD = os.environ.get("ADMIN_PASSWORD", "12345")

# Telegram ayarları (Render Environment Variables-dan oxunacaq)
TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "").strip()

# M3U Başlıq ayarları
PLAYLIST_HEADER_TITLE = os.environ.get("PLAYLIST_TITLE", "ORXAN USTA 0508932436")

# Yeni kanalların yoxlama limitləri
MAX_NEW_STREAM_CHECKS = int(os.environ.get("MAX_NEW_STREAM_CHECKS", "950"))
STREAM_CHECK_TIMEOUT = float(os.environ.get("STREAM_CHECK_TIMEOUT", "4"))

# Verilənlər bazası (Render PostgreSQL və ya lokal SQLite)
database_url = os.environ.get("DATABASE_URL", "sqlite:///iptv.db")
if database_url.startswith("postgres://"):
    database_url = database_url.replace("postgres://", "postgresql://", 1)

app.config["SQLALCHEMY_DATABASE_URI"] = database_url
app.config["SQLALCHEMY_TRACK_MODIFICATIONS"] = False

db = SQLAlchemy(app)

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
    "Accept": "*/*"
}


# Bakı saatı (+4)
def baku_now():
    return datetime.now(timezone(timedelta(hours=4)))


# ==================== MODELLƏR ====================
class Source(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(150), nullable=False)
    url = db.Column(db.Text, nullable=False, unique=True)
    source_type = db.Column(db.String(30), default="auto")  # auto, m3u, web
    active = db.Column(db.Boolean, default=True)
    last_checked = db.Column(db.String(50), default="-")
    found_count = db.Column(db.Integer, default=0)


class Channel(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(150), nullable=False)
    norm_name = db.Column(db.String(150), index=True)
    group_title = db.Column(db.String(100), default="Ümumi")
    logo = db.Column(db.Text, default="")
    stream_url = db.Column(db.Text, nullable=False)
    source_origin = db.Column(db.String(150), default="Əl ilə")
    is_manual = db.Column(db.Boolean, default=False)
    is_working = db.Column(db.Boolean, default=True)
    last_checked = db.Column(db.String(50), default="-")


class SystemLog(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    created_at = db.Column(db.String(50))
    summary = db.Column(db.Text)


with app.app_context():
    db.create_all()


# ==================== KÖMƏKÇİ FUNKSİYALAR ====================
def normalize_name(name: str) -> str:
    if not name:
        return ""
    s = name.lower().strip()
    replacements = {
        "ə": "e", "ı": "i", "ö": "o", "ü": "u",
        "ş": "s", "ç": "c", "ğ": "g"
    }
    for k, v in replacements.items():
        s = s.replace(k, v)
    s = re.sub(r"[^a-z0-9]", "", s)
    return s


def send_telegram_message(text: str):
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        return
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    chunks = [text[i:i + 3900] for i in range(0, len(text), 3900)]
    for chunk in chunks:
        try:
            requests.post(
                url,
                json={
                    "chat_id": TELEGRAM_CHAT_ID,
                    "text": chunk,
                    "disable_web_page_preview": True
                },
                timeout=10
            )
        except Exception as e:
            print("Telegram xətası:", e)


def check_stream_working(stream_url: str, timeout: float = STREAM_CHECK_TIMEOUT) -> bool:
    if not stream_url or not stream_url.startswith(("http://", "https://")):
        return False
    try:
        r = requests.get(stream_url, headers=HEADERS, timeout=timeout, verify=False, stream=True)
        status = r.status_code
        if status in (200, 206, 301, 302):
            has_bytes = False
            for chunk in r.iter_content(chunk_size=512):
                if chunk:
                    has_bytes = True
                    break
            r.close()
            if status in (200, 206) and has_bytes:
                return True
            if status in (301, 302):
                return True
        r.close()
        return False
    except Exception:
        return False


def check_urls_parallel(urls: list[str], max_workers: int = 24) -> dict[str, bool]:
    results = {}
    unique_urls = list(dict.fromkeys([u.strip() for u in urls if u and u.strip()]))
    if not unique_urls:
        return results
    with ThreadPoolExecutor(max_workers=max_workers) as executor:
        future_map = {executor.submit(check_stream_working, u): u for u in unique_urls}
        for future in as_completed(future_map):
            u = future_map[future]
            try:
                results[u] = bool(future.result())
            except Exception:
                results[u] = False
    return results


def parse_m3u_content(content: str, origin_name: str):
    results = []
    lines = [line.strip() for line in content.splitlines() if line.strip()]
    current_name = None
    current_group = "Avtomatik"
    current_logo = ""

    for line in lines:
        if line.startswith("#EXTINF"):
            comma_idx = line.rfind(",")
            if comma_idx != -1:
                current_name = line[comma_idx + 1:].strip()
            g_match = re.search(r'group-title="([^"]*)"', line)
            if g_match and g_match.group(1):
                current_group = g_match.group(1).strip()
            l_match = re.search(r'tvg-logo="([^"]*)"', line)
            if l_match and l_match.group(1):
                current_logo = l_match.group(1).strip()
        elif line.startswith(("http://", "https://")) and not line.startswith("#"):
            if current_name:
                results.append({
                    "name": current_name,
                    "group": current_group,
                    "logo": current_logo,
                    "url": line,
                    "origin": origin_name
                })
            current_name = None
            current_group = "Avtomatik"
            current_logo = ""
    return results


def extract_m3u8_from_page(page_url: str, depth: int = 0) -> str | None:
    if depth > 2:
        return None
    try:
        r = requests.get(page_url, headers=HEADERS, timeout=8, verify=False)
        html = r.text
        m3u8_matches = re.findall(r'https?://[^\s"\'<>\\]+\.m3u8[^\s"\'<>\\]*', html)
        if m3u8_matches:
            return m3u8_matches[0]

        soup = BeautifulSoup(html, "html.parser")
        for iframe in soup.find_all("iframe", src=True):
            iframe_src = urllib.parse.urljoin(page_url, iframe["src"])
            if iframe_src != page_url:
                found = extract_m3u8_from_page(iframe_src, depth + 1)
                if found:
                    return found
    except Exception:
        pass
    return None


def scrape_website_channels(site_url: str, origin_name: str):
    results = []
    try:
        r = requests.get(site_url, headers=HEADERS, timeout=15, verify=False)
        text = r.text

        if "#EXTINF" in text:
            return parse_m3u_content(text, origin_name)

        direct_m3u8 = re.findall(r'https?://[^\s"\'<>\\]+\.m3u8[^\s"\'<>\\]*', text)
        if direct_m3u8 and len(direct_m3u8) == 1:
            soup = BeautifulSoup(text, "html.parser")
            title = soup.title.string.strip() if soup.title and soup.title.string else origin_name
            results.append({
                "name": title[:80],
                "group": "Veb Mənbə",
                "logo": "",
                "url": direct_m3u8[0],
                "origin": origin_name
            })
            return results

        soup = BeautifulSoup(text, "html.parser")
        base_domain = urllib.parse.urlparse(site_url).netloc
        visited = set()
        candidate_links = []

        for a in soup.find_all("a", href=True):
            full_url = urllib.parse.urljoin(site_url, a["href"]).split("#")[0]
            parsed = urllib.parse.urlparse(full_url)
            label = a.get_text(" ", strip=True)
            if (
                parsed.netloc == base_domain
                and full_url != site_url
                and full_url not in visited
                and label
                and 2 <= len(label) <= 45
                and not any(x in full_url.lower() for x in ["login", "register", "contact", "gizlilik", "hakkimizda", "iletisim", "category", "tag"])
            ):
                visited.add(full_url)
                img = a.find("img")
                logo = urllib.parse.urljoin(site_url, img["src"]) if img and img.get("src") else ""
                candidate_links.append((label, full_url, logo))

        for label, ch_page, logo in candidate_links[:40]:
            m3u8_link = extract_m3u8_from_page(ch_page)
            if m3u8_link:
                results.append({
                    "name": label,
                    "group": origin_name,
                    "logo": logo,
                    "url": m3u8_link,
                    "origin": origin_name
                })
    except Exception as e:
        print(f"Mənbə oxuma xətası ({site_url}):", e)
    return results


# ==================== ƏSAS 3 SAATLIQ YENİLƏMƏ SİKLİ ====================
def run_full_sync(trigger_type="Avtomatik (3 saatlıq)"):
    with app.app_context():
        now_str = baku_now().strftime("%d.%m.%Y %H:%M")
        sources = Source.query.filter_by(active=True).all()

        # 1. Bütün mənbələrdən təzə kanal hovuzu topla
        pool_by_norm = {}
        all_fetched_items = []

        for src in sources:
            items = scrape_website_channels(src.url, src.name)
            src.last_checked = now_str
            src.found_count = len(items)
            for item in items:
                clean_url = (item.get("url") or "").strip()
                clean_name = (item.get("name") or "").strip()
                if not clean_url or not clean_name:
                    continue
                item["url"] = clean_url
                item["name"] = clean_name
                n_name = normalize_name(clean_name)
                all_fetched_items.append(item)
                if n_name:
                    pool_by_norm.setdefault(n_name, []).append(item)

        db.session.commit()

        # 2. Mövcud kanalları paralel yoxla
        existing_channels = Channel.query.all()
        existing_status = check_urls_parallel([ch.stream_url for ch in existing_channels])

        working_list = []
        broken_list = []
        recovered_list = []
        recovery_candidates = []

        for ch in existing_channels:
            ch.last_checked = now_str
            if existing_status.get(ch.stream_url, False):
                ch.is_working = True
                working_list.append(ch)
            else:
                ch.is_working = False
                n_name = normalize_name(ch.name)
                for cand in pool_by_norm.get(n_name, []):
                    if cand["url"] and cand["url"] != ch.stream_url:
                        recovery_candidates.append((ch, cand))
                        break
                broken_list.append(ch)

        if recovery_candidates:
            cand_status = check_urls_parallel([cand["url"] for _, cand in recovery_candidates])
            for ch, cand in recovery_candidates:
                if cand_status.get(cand["url"], False):
                    ch.stream_url = cand["url"]
                    ch.source_origin = cand["origin"]
                    ch.is_working = True
                    recovered_list.append((ch.name, cand["url"]))
                    working_list.append(ch)
                    if ch in broken_list:
                        broken_list.remove(ch)

        # 3. Bazada olmayan bütün yeni URL-ləri əlavə et və eyni zamanda yoxla
        existing_urls = {(c.stream_url or "").strip() for c in Channel.query.all()}
        seen_batch_urls = set()
        candidate_new_items = []

        for item in all_fetched_items:
            u = item["url"]
            if not u or u in existing_urls or u in seen_batch_urls:
                continue
            seen_batch_urls.add(u)
            n_name = normalize_name(item["name"]) or re.sub(r"[^a-z0-9]", "", item["name"].lower())[:120]
            candidate_new_items.append((n_name, item))

        new_url_status = check_urls_parallel([item["url"] for _, item in candidate_new_items[:MAX_NEW_STREAM_CHECKS]])
        newly_added_list = []
        unverified_new_list = []

        for n_name, item in candidate_new_items:
            is_ok = new_url_status.get(item["url"], None)
            new_ch = Channel(
                name=item["name"],
                norm_name=n_name,
                group_title=item["group"] or "Ümumi",
                logo=item["logo"] or "",
                stream_url=item["url"],
                source_origin=item["origin"],
                is_manual=False,
                is_working=True,
                last_checked=now_str
            )
            db.session.add(new_ch)
            existing_urls.add(item["url"])
            newly_added_list.append((item["name"], item["url"]))
            working_list.append(new_ch)
            if is_ok is False:
                unverified_new_list.append((item["name"], item["url"]))

        db.session.commit()

        # 4. Hesabat hazırla və Telegram-a göndər
        report_lines = [
            "📡 IPTV YENİLƏNMƏ HESABATI",
            f"🕒 Vaxt: {now_str} ({trigger_type})",
            f"✅ Pleylistdəki ümumi kanallar: {len(working_list)}",
            f"❌ Köhnə işləməyən kanallar: {len(broken_list)}",
            f"⚠️ Cavab verməyən yeni linklər: {len(unverified_new_list)}",
            f"🔄 Bərpa olunanlar: {len(recovered_list)}",
            f"🆕 Yeni əlavə olunanlar: {len(newly_added_list)}",
            ""
        ]

        if recovered_list:
            report_lines.append("🔄 BƏRPA OLUNAN KANALLAR:")
            for cname, curl in recovered_list[:30]:
                report_lines.append(f"• {cname}\n  {curl}")
            report_lines.append("")

        if newly_added_list:
            report_lines.append("🆕 MƏNBƏLƏRDƏN ƏLAVƏ OLUNAN YENİ KANALLAR:")
            for cname, curl in newly_added_list[:40]:
                report_lines.append(f"• {cname}\n  {curl}")
            report_lines.append("")

        if unverified_new_list:
            report_lines.append("⚠️ YOXLAŞDA CAVAB VERMƏYƏN YENİ LİNKLƏR (PLEYLİSTƏ DAXİL EDİLİB):")
            for cname, curl in unverified_new_list[:40]:
                report_lines.append(f"• {cname}\n  {curl}")
            report_lines.append("")

        if broken_list:
            report_lines.append("❌ HƏLƏ DƏ İŞLƏMƏYƏN KÖHNƏ KANALLAR:")
            for bch in broken_list[:40]:
                report_lines.append(f"• {bch.name}")
            report_lines.append("")

        full_report = "\n".join(report_lines).strip()

        log = SystemLog(created_at=now_str, summary=full_report)
        db.session.add(log)
        db.session.commit()

        send_telegram_message(full_report)


sync_lock = threading.Lock()


def _background_sync(trigger_type: str):
    if not sync_lock.acquire(blocking=False):
        return
    try:
        run_full_sync(trigger_type=trigger_type)
    finally:
        sync_lock.release()


# Scheduler: hər 3 saatdan bir işə düşsün
scheduler = BackgroundScheduler()
scheduler.add_job(func=lambda: _background_sync("Avtomatik (3 saatlıq)"), trigger="interval", hours=3, id="iptv_3h_sync", replace_existing=True)
scheduler.start()


# ==================== VEB MARŞRUTLAR ====================
def is_logged_in():
    return session.get("logged_in") is True


@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        if request.form.get("password") == ADMIN_PASSWORD:
            session["logged_in"] = True
            return redirect(url_for("index"))
        flash("Şifrə yanlışdır!", "error")
    return render_template("index.html", login_mode=True)


@app.route("/logout", methods=["GET", "POST"])
def logout():
    session.clear()
    return redirect(url_for("login"))


@app.route("/")
def index():
    if not is_logged_in():
        return redirect(url_for("login"))
    channels = Channel.query.order_by(Channel.is_working.desc(), Channel.name.asc()).all()
    sources = Source.query.order_by(Source.id.desc()).all()
    logs = SystemLog.query.order_by(SystemLog.id.desc()).limit(5).all()
    m3u_link = request.url_root.rstrip("/") + "/playlist.m3u"
    return render_template(
        "index.html",
        login_mode=False,
        channels=channels,
        sources=sources,
        logs=logs,
        m3u_link=m3u_link
    )


@app.route("/playlist.m3u")
def playlist_m3u():
    # Bütün kanalları qaytar; yalnız islək olanları istəsən ?only_working=1 yaz
    only_working = request.args.get("only_working") == "1"
    query = Channel.query
    if only_working:
        query = query.filter_by(is_working=True)
    channels = query.order_by(Channel.group_title.asc(), Channel.name.asc()).all()

    output = [f'#EXTM3U x-tvg-url="" playlist-title="{PLAYLIST_HEADER_TITLE}"']
    output.append(f'#EXTINF:-1 tvg-name="{PLAYLIST_HEADER_TITLE}" group-title="MƏLUMAT",{PLAYLIST_HEADER_TITLE}')
    output.append("http://0.0.0.0/info.m3u8")

    for ch in channels:
        logo_attr = f' tvg-logo="{ch.logo}"' if ch.logo else ""
        grp_attr = f' group-title="{ch.group_title}"' if ch.group_title else ""
        output.append(f'#EXTINF:-1{logo_attr}{grp_attr},{ch.name}')
        output.append(ch.stream_url)

    m3u_text = "\n".join(output)
    return Response(
        m3u_text,
        mimetype="text/plain; charset=utf-8",
        headers={"Content-Disposition": "inline; filename=playlist.m3u"}
    )


@app.route("/add_source", methods=["GET", "POST"])
def add_source():
    if not is_logged_in():
        return redirect(url_for("login"))
    if request.method == "GET":
        return redirect(url_for("index"))
    name = request.form.get("name", "").strip() or "Mənbə"
    url = request.form.get("url", "").strip()
    if url:
        exists = Source.query.filter_by(url=url).first()
        if not exists:
            src = Source(name=name, url=url)
            db.session.add(src)
            db.session.commit()
            flash("Mənbə əlavə edildi! İndi 'İndi Yenilə' düyməsinə basıb kanalları çəkə bilərsiniz.", "success")
        else:
            flash("Bu mənbə artıq siyahıda var.", "error")
    return redirect(url_for("index"))


@app.route("/delete_source/<int:src_id>", methods=["GET", "POST"])
def delete_source(src_id):
    if not is_logged_in():
        return redirect(url_for("login"))
    if request.method == "GET":
        return redirect(url_for("index"))
    src = Source.query.get_or_404(src_id)
    db.session.delete(src)
    db.session.commit()
    flash("Mənbə silindi.", "success")
    return redirect(url_for("index"))


@app.route("/add_channel", methods=["GET", "POST"])
def add_channel():
    if not is_logged_in():
        return redirect(url_for("login"))
    if request.method == "GET":
        return redirect(url_for("index"))
    name = request.form.get("name", "").strip()
    stream_url = request.form.get("stream_url", "").strip()
    group_title = request.form.get("group_title", "").strip() or "Azərbaycan"
    logo = request.form.get("logo", "").strip()

    if name and stream_url:
        working = check_stream_working(stream_url)
        ch = Channel(
            name=name,
            norm_name=normalize_name(name),
            group_title=group_title,
            logo=logo,
            stream_url=stream_url,
            source_origin="Əl ilə",
            is_manual=True,
            is_working=working,
            last_checked=baku_now().strftime("%d.%m.%Y %H:%M")
        )
        db.session.add(ch)
        db.session.commit()
        flash(f"'{name}' əlavə edildi ({'İşləyir' if working else 'Link cavab vermədi'}).", "success")
    return redirect(url_for("index"))


@app.route("/edit_channel/<int:ch_id>", methods=["GET", "POST"])
def edit_channel(ch_id):
    if not is_logged_in():
        return redirect(url_for("login"))
    if request.method == "GET":
        return redirect(url_for("index"))
    ch = Channel.query.get_or_404(ch_id)
    ch.name = request.form.get("name", ch.name).strip()
    ch.norm_name = normalize_name(ch.name)
    ch.stream_url = request.form.get("stream_url", ch.stream_url).strip()
    ch.group_title = request.form.get("group_title", ch.group_title).strip()
    ch.is_working = check_stream_working(ch.stream_url)
    ch.last_checked = baku_now().strftime("%d.%m.%Y %H:%M")
    db.session.commit()
    flash(f"'{ch.name}' yeniləndi.", "success")
    return redirect(url_for("index"))


@app.route("/delete_channel/<int:ch_id>", methods=["GET", "POST"])
def delete_channel(ch_id):
    if not is_logged_in():
        return redirect(url_for("login"))
    if request.method == "GET":
        return redirect(url_for("index"))
    ch = Channel.query.get_or_404(ch_id)
    db.session.delete(ch)
    db.session.commit()
    flash("Kanal silindi.", "success")
    return redirect(url_for("index"))


@app.route("/sync_now", methods=["GET", "POST"])
def sync_now():
    if not is_logged_in():
        return redirect(url_for("login"))
    if request.method == "GET":
        return redirect(url_for("index"))

    if sync_lock.locked():
        flash("Yeniləmə artıq arxa fonda davam edir, bir qədər sonra səhifəni yenilə.", "success")
        return redirect(url_for("index"))

    t = threading.Thread(target=_background_sync, args=("Əl ilə başladıldı",), daemon=True)
    t.start()
    flash("Yeniləmə arxa fonda başladıldı! Bitəndə hesabat Telegram-a gələcək və səhifədə görünəcək.", "success")
    return redirect(url_for("index"))


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    app.run(host="0.0.0.0", port=port)
