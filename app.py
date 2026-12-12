import os
import re
import time
import urllib.parse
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
        "ş": "s", "ç": "c", "ğ": "g", "tv": ""
    }
    for k, v in replacements.items():
        s = s.replace(k, v)
    s = re.sub(r"[^a-z0-9]", "", s)
    return s

def send_telegram_message(text: str):
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        return
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    # Telegram 4096 simvol limitinə görə hissələrə bölək
    chunks = [text[i:i+3900] for i in range(0, len(text), 3900)]
    for chunk in chunks:
        try:
            requests.post(url, json={
                "chat_id": TELEGRAM_CHAT_ID,
                "text": chunk,
                "disable_web_page_preview": True
            }, timeout=15)
        except Exception as e:
            print("Telegram xətası:", e)

def check_stream_working(stream_url: str) -> bool:
    if not stream_url or not stream_url.startswith("http"):
        return False
    try:
        r = requests.get(stream_url, headers=HEADERS, timeout=8, verify=False, stream=True)
        if r.status_code in (200, 206, 302):
            content_sample = ""
            for chunk in r.iter_content(chunk_size=512, decode_unicode=True):
                if chunk:
                    content_sample += str(chunk)
                    break
            r.close()
            if "#EXTM3U" in content_sample or "#EXT-X-" in content_sample or r.status_code == 200:
                return True
        r.close()
        return False
    except Exception:
        return False

def parse_m3u_content(content: str, origin_name: str):
    results = []
    lines = [line.strip() for line in content.splitlines() if line.strip()]
    current_name = None
    current_group = "Avtomatik"
    current_logo = ""

    for line in lines:
        if line.startswith("#EXTINF"):
            # Adı çıxar
            comma_idx = line.rfind(",")
            if comma_idx != -1:
                current_name = line[comma_idx + 1:].strip()
            # Qrup çıxar
            g_match = re.search(r'group-title="([^"]*)"', line)
            if g_match and g_match.group(1):
                current_group = g_match.group(1).strip()
            # Loqo çıxar
            l_match = re.search(r'tvg-logo="([^"]*)"', line)
            if l_match and l_match.group(1):
                current_logo = l_match.group(1).strip()
        elif line.startswith("http") and not line.startswith("#"):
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
        r = requests.get(page_url, headers=HEADERS, timeout=10, verify=False)
        html = r.text
        # 1. Birbaşa .m3u8 linkini axtar
        m3u8_matches = re.findall(r'https?://[^\s"\'<>\\]+\.m3u8[^\s"\'<>\\]*', html)
        if m3u8_matches:
            return m3u8_matches[0]

        # 2. iframe daxilinə bax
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
        r = requests.get(site_url, headers=HEADERS, timeout=12, verify=False)
        text = r.text

        # Əgər link özü M3U siyahısıdırsa
        if "#EXTINF" in text:
            return parse_m3u_content(text, origin_name)

        # Birbaşa səhifədə .m3u8 varsa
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

        # Portal səhifəsidirsə, daxili kanal linklərini yığ (maksimum 45 kanal səhifəsi)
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

        for label, ch_page, logo in candidate_links[:45]:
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
                n_name = normalize_name(item["name"])
                if not n_name:
                    continue
                all_fetched_items.append(item)
                pool_by_norm.setdefault(n_name, []).append(item)

        db.session.commit()

        # 2. Mövcud kanalları yoxla və işləməyənləri bərpa et
        existing_channels = Channel.query.all()
        working_list = []
        broken_list = []
        recovered_list = []

        for ch in existing_channels:
            ch.last_checked = now_str
            if check_stream_working(ch.stream_url):
                ch.is_working = True
                working_list.append(ch)
            else:
                ch.is_working = False
                # Bərpa etməyə çalış (hovuzdan uyğun kanal adı tap)
                n_name = normalize_name(ch.name)
                candidates = pool_by_norm.get(n_name, [])
                restored = False
                for cand in candidates:
                    if cand["url"] != ch.stream_url and check_stream_working(cand["url"]):
                        ch.stream_url = cand["url"]
                        ch.source_origin = cand["origin"]
                        ch.is_working = True
                        restored = True
                        recovered_list.append((ch.name, cand["url"]))
                        working_list.append(ch)
                        break
                if not restored:
                    broken_list.append(ch)

        # 3. Mənbələrdən gələn tamamilə YENİ kanalları siyahıya əlavə et
        existing_norms = {normalize_name(c.name) for c in Channel.query.all()}
        newly_added_list = []

        for item in all_fetched_items:
            n_name = normalize_name(item["name"])
            if not n_name or n_name in existing_norms:
                continue
            if check_stream_working(item["url"]):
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
                existing_norms.add(n_name)
                newly_added_list.append((item["name"], item["url"]))
                working_list.append(new_ch)

        db.session.commit()

        # 4. Hesabat hazırla və Telegram-a göndər
        report_lines = [
            f"📡 IPTV YENİLƏNMƏ HESABATI",
            f"🕒 Vaxt: {now_str} ({trigger_type})",
            f"✅ İşləyən kanallar: {len(working_list)}",
            f"❌ İşləməyən kanallar: {len(broken_list)}",
            f"🔄 Bərpa olunanlar: {len(recovered_list)}",
            f"🆕 Yeni əlavə olunanlar: {len(newly_added_list)}",
            ""
        ]

        if recovered_list:
            report_lines.append("🔄 BƏRPA OLUNAN KANALLAR:")
            for cname, curl in recovered_list:
                report_lines.append(f"• {cname}\n  {curl}")
            report_lines.append("")

        if newly_added_list:
            report_lines.append("🆕 MƏNBƏLƏRDƏN ƏLAVƏ OLUNAN YENİ KANALLAR:")
            for cname, curl in newly_added_list:
                report_lines.append(f"• {cname}\n  {curl}")
            report_lines.append("")

        if broken_list:
            report_lines.append("❌ HƏLƏ DƏ İŞLƏMƏYƏN KANALLAR:")
            for bch in broken_list:
                report_lines.append(f"• {bch.name}")
            report_lines.append("")

        full_report = "\n".join(report_lines).strip()

        log = SystemLog(created_at=now_str, summary=full_report)
        db.session.add(log)
        db.session.commit()

        send_telegram_message(full_report)

# Scheduler: hər 3 saatdan bir işə düşsün
scheduler = BackgroundScheduler()
scheduler.add_job(func=run_full_sync, trigger="interval", hours=3, id="iptv_3h_sync", replace_existing=True)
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

@app.route("/logout")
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
    only_working = request.args.get("all") != "1"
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
        mimetype="audio/x-mpegurl; charset=utf-8",
        headers={"Content-Disposition": "inline; filename=playlist.m3u"}
    )

@app.route("/add_source", methods=["POST"])
def add_source():
    if not is_logged_in():
        return redirect(url_for("login"))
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

@app.route("/delete_source/<int:src_id>", methods=["POST"])
def delete_source(src_id):
    if not is_logged_in():
        return redirect(url_for("login"))
    src = Source.query.get_or_404(src_id)
    db.session.delete(src)
    db.session.commit()
    flash("Mənbə silindi.", "success")
    return redirect(url_for("index"))

@app.route("/add_channel", methods=["POST"])
def add_channel():
    if not is_logged_in():
        return redirect(url_for("login"))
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

@app.route("/edit_channel/<int:ch_id>", methods=["POST"])
def edit_channel(ch_id):
    if not is_logged_in():
        return redirect(url_for("login"))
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

@app.route("/delete_channel/<int:ch_id>", methods=["POST"])
def delete_channel(ch_id):
    if not is_logged_in():
        return redirect(url_for("login"))
    ch = Channel.query.get_or_404(ch_id)
    db.session.delete(ch)
    db.session.commit()
    flash("Kanal silindi.", "success")
    return redirect(url_for("index"))

@app.route("/sync_now", methods=["POST"])
def sync_now():
    if not is_logged_in():
        return redirect(url_for("login"))
    run_full_sync(trigger_type="Əl ilə başladıldı")
    flash("Bütün mənbələr tarandı, kanallar yoxlanıldı və hesabat Telegram-a göndərildi!", "success")
    return redirect(url_for("index"))

if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    app.run(host="0.0.0.0", port=port)
