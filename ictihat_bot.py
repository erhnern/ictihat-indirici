#!/usr/bin/env python3
"""2026 Yargıtay ve BAM (istinaf hukuk) kararlarını Adalet Bakanlığı Bedesten servisinden indirir.

İlkeler: kendini tanıtan User-Agent, tek sıra, istekler arası en az 3 sn. 403, captcha veya
beklenmeyen sayfa gelirse bot DURUR; engeli aşmaya çalışmaz.
"""
from __future__ import annotations

import argparse, base64, gzip, html, json, os, re, shutil, sqlite3, subprocess, sys, time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import requests

TABAN = "https://bedesten.adalet.gov.tr/emsal-karar"
TURLER = {"yargitay": "YARGITAYKARARI", "bam": "ISTINAFHUKUK"}
TR = timezone(timedelta(hours=3))
EN_AZ_ARALIK = 3.0


class Engel(Exception):
    """Site erişimi reddetti: kullanıcı bakana kadar yeniden denenmez."""


class Ara(Exception):
    """Geçici sorun ya da süre doldu: sonraki çalışmada devam edilir."""


class KayitHatasi(Exception):
    """Tek bir istek/belge hatalı."""


def log(msg: str) -> None:
    print(f"{datetime.now(TR):%H:%M:%S} {msg}", flush=True)


def metne_cevir(ham: str) -> str:
    s = re.sub(r"(?is)<(style|script|head)\b[^>]*>.*?</\1\s*>", "", ham)
    s = re.sub(r"(?i)<br\s*/?>|</(p|div|tr|li|h[1-6])\s*>", "\n", s)
    s = html.unescape(re.sub(r"<[^>]+>", "", s)).replace("\xa0", " ")
    s = re.sub(r"[ \t\r]+", " ", s)
    s = re.sub(r" ?\n ?", "\n", s)
    return re.sub(r"\n{3,}", "\n\n", s).strip()


def karar_tarihi(k: dict) -> date | None:
    try:
        return datetime.strptime(k.get("kararTarihiStr") or "", "%d.%m.%Y").date()
    except ValueError:
        return None


class Istemci:
    def __init__(self, aralik: float, bitis: float, oturum=None, uyu=time.sleep):
        self.aralik = self.taban = max(aralik, EN_AZ_ARALIK)
        self.basarili = 0
        self.bitis, self.uyu, self.son = bitis, uyu, 0.0
        self.s = oturum or requests.Session()
        depo = os.getenv("GITHUB_REPOSITORY", "ictihat-indirici")
        self.basliklar = {"User-Agent": f"ictihat-indirici/1.0 (+https://github.com/{depo})",
                          "Accept": "application/json",
                          "Content-Type": "application/json; charset=utf-8"}

    def bekle(self, sn: float) -> None:
        if time.monotonic() + sn >= self.bitis:
            raise Ara("Süre doldu")
        self.uyu(sn)

    def post(self, uc: str, govde: dict) -> dict:
        sinir = hata = 0
        while True:
            if time.monotonic() >= self.bitis:
                raise Ara("Süre doldu")
            kalan = self.son + self.aralik - time.monotonic()
            if kalan > 0:
                self.uyu(kalan)
            try:
                r = self.s.post(f"{TABAN}/{uc}", json=govde, headers=self.basliklar,
                                timeout=(15, 60), allow_redirects=False)
            except requests.RequestException as e:
                self.son = time.monotonic()
                hata += 1
                if hata >= 5:
                    raise Ara(f"Bağlantı kurulamadı ({type(e).__name__})") from e
                self.bekle(15 * hata)
                continue
            self.son = time.monotonic()
            if r.status_code == 429:
                sinir += 1
                if sinir >= 5:
                    raise Ara("Art arda 5 kez HTTP 429 (hız sınırı)")
                ra = r.headers.get("Retry-After", "")
                self.aralik = min(self.aralik * 1.25, 30)
                self.basarili = 0
                log(f"Hız sınırı; aralık {self.aralik:.1f} sn")
                self.bekle(max(int(ra) if ra.isdigit() else 0, 60))
                continue
            if r.status_code == 403 or 300 <= r.status_code < 400:
                raise Engel(f"HTTP {r.status_code}")
            if r.status_code >= 500:
                hata += 1
                if hata >= 5:
                    raise Ara(f"Sunucu hatası HTTP {r.status_code}")
                self.bekle(15 * hata)
                continue
            if r.text.lstrip().startswith("<"):
                raise Engel("JSON yerine HTML sayfası geldi (engel, captcha ya da bakım)")
            if r.status_code != 200:
                raise KayitHatasi(f"HTTP {r.status_code}")
            try:
                cevap = r.json()
            except ValueError as e:
                raise Engel("Geçersiz JSON yanıtı") from e
            meta = cevap.get("metadata") or {}
            if "captcha" in str(meta.get("FMTE", "")).lower():
                raise Engel("Doğrulama (captcha) istendi")
            if meta.get("FMTY") == "ERROR":
                raise KayitHatasi(str(meta.get("FMTE", "servis hatası"))[:200])
            self.basarili += 1
            if self.basarili >= 100:  # 100 sorunsuz istekten sonra yavaşça eski hıza dön
                self.basarili = 0
                self.aralik = max(self.taban, self.aralik * 0.9)
            return cevap.get("data") or {}

    def ara(self, tur: str, gun1: date, gun2: date, sayfa: int, sorgu: str) -> dict:
        return self.post("searchDocuments", {"paging": True, "data": {
            "phrase": sorgu, "itemTypeList": [TURLER[tur]], "pageSize": 10, "pageNumber": sayfa,
            "kararTarihiStart": f"{gun1.isoformat()}T00:00:00.000Z",
            "kararTarihiEnd": f"{gun2.isoformat()}T23:59:59.999Z",
            "sortFields": ["KARAR_TARIHI"], "sortDirection": "asc"}})


SEMA = """
CREATE TABLE IF NOT EXISTS karar(id TEXT PRIMARY KEY, tur TEXT, tarih TEXT, kunye TEXT,
  indi INTEGER DEFAULT 0, deneme INTEGER DEFAULT 0);
CREATE INDEX IF NOT EXISTS karar_bekleyen ON karar(indi, tur, tarih);
CREATE TABLE IF NOT EXISTS gun(tur TEXT, gun TEXT, tarandi TEXT, toplam INTEGER,
  PRIMARY KEY(tur, gun));
CREATE TABLE IF NOT EXISTS ayar(ad TEXT PRIMARY KEY, deger TEXT);
"""


class Depo:
    """Yerel durum + parça dosyaları; kontrol noktasında Drive'a yükler.

    Sıra önemlidir: önce parçalar, sonra durum yüklenir. Böylece Drive'daki durum, Drive'da
    olmayan bir kararı 'indi' göstermez.
    """

    def __init__(self, kok: Path, uzak: str | None):
        self.kok, self.uzak = kok, uzak
        self.cikti, self.durum = kok / "cikti", kok / "durum"
        self.cikti.mkdir(parents=True, exist_ok=True)
        self.durum.mkdir(parents=True, exist_ok=True)
        self.dbyolu = self.durum / "durum.sqlite"
        if uzak:
            self._durumu_al()
        self.db = sqlite3.connect(self.dbyolu)
        self.db.executescript(SEMA)
        self.tampon: dict[str, list[dict]] = {}
        self.sira = 0

    def _rclone(self, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run(["rclone", *args], capture_output=True, text=True)

    def _durumu_al(self) -> None:
        r = self._rclone("lsf", f"{self.uzak}/_durum/")
        if r.returncode == 0 and "durum.sqlite" in r.stdout.split():
            k = self._rclone("copyto", f"{self.uzak}/_durum/durum.sqlite", str(self.dbyolu))
            if k.returncode:
                raise SystemExit("Durum dosyası Drive'dan alınamadı.")
        elif r.returncode not in (0, 3):  # 3: klasör henüz yok
            raise SystemExit("Drive okunamadı. RCLONE_CONF ayarını kontrol edin.")

    def ekle(self, tur: str, kayit: dict) -> None:
        self.tampon.setdefault(f"{tur}/{kayit['tarih'][:7]}", []).append(kayit)

    @property
    def bekleyen_yazim(self) -> int:
        return sum(map(len, self.tampon.values()))

    def kaydet(self) -> None:
        damga = datetime.now(TR).strftime("%Y%m%d-%H%M%S")
        for klasor, kayitlar in self.tampon.items():
            self.sira += 1
            yol = self.cikti / klasor / f"{damga}-{self.sira:04d}.jsonl.gz"
            yol.parent.mkdir(parents=True, exist_ok=True)
            with gzip.open(yol, "wt", encoding="utf-8") as f:
                for k in kayitlar:
                    f.write(json.dumps(k, ensure_ascii=False) + "\n")
        for klasor, kayitlar in self.tampon.items():
            self.db.executemany("UPDATE karar SET indi=1 WHERE id=?", [(k["id"],) for k in kayitlar])
        self.tampon.clear()
        self.db.commit()
        if self.uzak:
            if any(self.cikti.rglob("*.gz")):
                r = self._rclone("move", str(self.cikti), f"{self.uzak}/veri")
                if r.returncode:
                    raise SystemExit("Drive'a yükleme başarısız; durum yüklenmedi.")
            r = self._rclone("copyto", str(self.dbyolu), f"{self.uzak}/_durum/durum.sqlite")
            if r.returncode:
                raise SystemExit("Durum dosyası Drive'a yüklenemedi.")

    def ayar(self, ad: str) -> str | None:
        r = self.db.execute("SELECT deger FROM ayar WHERE ad=?", (ad,)).fetchone()
        return r[0] if r else None

    def ayar_yaz(self, ad: str, deger: str | None) -> None:
        self.db.execute("INSERT OR REPLACE INTO ayar VALUES(?,?)", (ad, deger))
        self.db.commit()


def sorgu_belirle(ist: Istemci, bas: date, bit: date) -> str:
    """Boş sorgu kabul edilirse onu kullanır; edilmezse 'karar' kelimesine döner."""
    try:
        if ist.ara("yargitay", bas, bit, 1, "").get("total", 0) > 0:
            return ""
    except KayitHatasi:
        pass
    log("UYARI: boş sorgu sonuç vermedi; 'karar' kelimesi kullanılacak (bu kelimeyi içermeyen "
        "kararlar kapsam dışı kalabilir).")
    return "karar"


def gunu_listele(ist: Istemci, depo: Depo, tur: str, gun: date, sorgu: str, yil: int) -> None:
    gorulen: set[str] = set()
    sayfa, toplam = 1, 0
    while True:
        veri = ist.ara(tur, gun, gun, sayfa, sorgu)
        liste = veri.get("emsalKararList") or []
        toplam = veri.get("total", 0)
        yeni = 0
        for k in liste:
            kid, t = str(k.get("documentId") or ""), karar_tarihi(k)
            if not kid or t is None:
                continue
            if abs((t - gun).days) > 1:
                raise Ara("Tarih süzgeci beklendiği gibi çalışmıyor; istek biçimi değişmiş olabilir")
            if kid not in gorulen:
                gorulen.add(kid)
                yeni += 1
            if t.year == yil:
                depo.db.execute("INSERT OR IGNORE INTO karar(id,tur,tarih,kunye) VALUES(?,?,?,?)",
                                (kid, tur, t.isoformat(), json.dumps(k, ensure_ascii=False)))
        if not liste or not yeni or len(gorulen) >= toplam:
            break
        sayfa += 1
    if len(gorulen) >= toplam:
        depo.db.execute("INSERT OR REPLACE INTO gun VALUES(?,?,?,?)",
                        (tur, gun.isoformat(), datetime.now(TR).isoformat(), toplam))
    else:
        log(f"UYARI: {tur} {gun}: {toplam} sonuçtan {len(gorulen)} tanesi listelendi; "
            "gün sonra yeniden taranacak.")
    depo.db.commit()


def taranmali(depo: Depo, tur: str, gun: date, bugun: date) -> bool:
    r = depo.db.execute("SELECT tarandi FROM gun WHERE tur=? AND gun=?",
                        (tur, gun.isoformat())).fetchone()
    if not r:
        return True
    gecen = datetime.now(TR) - datetime.fromisoformat(r[0])
    # Kararlar sonradan yayımlanabiliyor: son 60 gün her gün, eskiler 30 günde bir.
    return gecen > (timedelta(hours=22) if (bugun - gun).days <= 60 else timedelta(days=30))


def bekleyenleri_indir(ist: Istemci, depo: Depo, sayac: dict, parti: int, sinir: int | None,
                       tur: str) -> None:
    satirlar = depo.db.execute(
        "SELECT id,tarih,kunye FROM karar WHERE indi=0 AND deneme<5 AND tur=? "
        "ORDER BY tarih DESC", (tur,)).fetchall()
    tamponda = {k["id"] for liste in depo.tampon.values() for k in liste}
    satirlar = [r for r in satirlar if r[0] not in tamponda]
    ust_uste = 0
    for kid, tarih, kunye in satirlar[:sinir]:
        try:
            veri = ist.post("getDocumentContent", {"data": {"documentId": kid}})
            if not veri.get("content"):
                raise KayitHatasi("içerik boş")
            ham = base64.b64decode(veri["content"])
        except (KayitHatasi, ValueError) as e:
            depo.db.execute("UPDATE karar SET deneme=deneme+1 WHERE id=?", (kid,))
            sayac["hata"] += 1
            ust_uste += 1
            log(f"Belge hatası {kid}: {e}")
            if ust_uste >= 20:
                raise Ara("Art arda 20 belge hatası")
            continue
        ust_uste = 0
        k = json.loads(kunye)
        mime = veri.get("mimeType") or ""
        kayit = {"id": kid, "tur": tur, "tarih": tarih, "mahkeme": k.get("birimAdi"),
                 "esas_no": k.get("esasNo"), "karar_no": k.get("kararNo"),
                 "kesinlesme": k.get("kesinlesmeDurumu"),
                 "kaynak": f"https://mevzuat.adalet.gov.tr/ictihat/{kid}",
                 "mime": mime, "indirildi": datetime.now(TR).isoformat(timespec="seconds")}
        if "html" in mime:
            kayit["metin"] = metne_cevir(ham.decode("utf-8", "replace"))
        else:
            kayit["ham_base64"] = veri["content"]
        depo.ekle(tur, kayit)
        sayac["indirilen"] += 1
        if depo.bekleyen_yazim >= parti:
            depo.kaydet()
            log(f"Kaydedildi. Bu çalışmada indirilen: {sayac['indirilen']}")


def calistir(ist: Istemci, depo: Depo, yil: int, turler: list[str], sayac: dict,
             deneme: bool, parti: int = 500, bugun: date | None = None) -> None:
    bugun = bugun or datetime.now(TR).date()
    ilk, son = date(yil, 1, 1), min(date(yil, 12, 31), bugun)
    sorgu = sorgu_belirle(ist, ilk, son)
    if deneme:
        for tur in turler:
            veri = ist.ara(tur, ilk, son, 1, sorgu)
            log(f"{tur}: servisin bildirdiği {yil} toplamı: {veri.get('total')}")
            for k in (veri.get("emsalKararList") or [])[:3]:
                t = karar_tarihi(k)
                if not t or t.year != yil:
                    raise Ara("Deneme: tarih süzgeci beklendiği gibi çalışmıyor")
                depo.db.execute("INSERT OR REPLACE INTO karar(id,tur,tarih,kunye) VALUES(?,?,?,?)",
                                (str(k["documentId"]), tur, t.isoformat(),
                                 json.dumps(k, ensure_ascii=False)))
            bekleyenleri_indir(ist, depo, sayac, parti, 3, tur)
        return
    for tur in turler:  # önce kalan kuyruk
        bekleyenleri_indir(ist, depo, sayac, parti, None, tur)
    # Saat dilimi kayması için pencere bir gün önceden başlar; yıl dışındakiler elenir.
    gun = min(date(yil + 1, 1, 1), bugun)
    while gun >= ilk - timedelta(days=1):
        for tur in turler:
            if taranmali(depo, tur, gun, bugun):
                gunu_listele(ist, depo, tur, gun, sorgu, yil)
                bekleyenleri_indir(ist, depo, sayac, parti, None, tur)
        gun -= timedelta(days=1)


def ozet(depo: Depo, sayac: dict, sonuc: str) -> str:
    satir = [f"Sonuç: {sonuc}", f"Bu çalışmada indirilen: {sayac['indirilen']}, hata: {sayac['hata']}"]
    for tur, top, indi, atlanan in depo.db.execute(
            "SELECT tur, COUNT(*), SUM(indi), SUM(indi=0 AND deneme>=5) FROM karar GROUP BY tur"):
        satir.append(f"{tur}: listelenen {top}, indirilen {indi}, 5 hatadan sonra atlanan {atlanan}")
    return "\n".join(satir)


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--yil", type=int, default=2026)
    p.add_argument("--turler", default="yargitay,bam")
    p.add_argument("--sure", type=float, default=320, help="dakika")
    p.add_argument("--aralik", type=float, default=3.5, help="istekler arası saniye (en az 3)")
    p.add_argument("--kok", default="calisma")
    p.add_argument("--uzak", help="rclone hedefi, ör. drive:Ictihat")
    p.add_argument("--deneme", action="store_true", help="her türden 3 karar")
    p.add_argument("--engeli-temizle", action="store_true")
    a = p.parse_args(argv)
    turler = [t.strip() for t in a.turler.split(",") if t.strip()]
    if set(turler) - set(TURLER):
        p.error("türler: yargitay, bam")
    if a.uzak and not shutil.which("rclone"):
        p.error("rclone kurulu değil")
    depo = Depo(Path(a.kok), a.uzak)
    if a.engeli_temizle:
        depo.ayar_yaz("engel", None)
    if depo.ayar("engel"):
        log(f"Önceki çalışma engel nedeniyle durdu: {depo.ayar('engel')}. İstek gönderilmedi.")
        return 3
    ist = Istemci(a.aralik, time.monotonic() + a.sure * 60)
    sayac = {"indirilen": 0, "hata": 0}
    kod, sonuc, devam = 0, "Tarama tamamlandı", False
    try:
        calistir(ist, depo, a.yil, turler, sayac, a.deneme)
        if a.deneme and (sayac["hata"] or sayac["indirilen"] < 3 * len(turler)):
            kod, sonuc = 1, "DENEME BAŞARISIZ: beklenen sayıda karar inmedi"
        elif a.deneme:
            sonuc = "Deneme başarılı"
    except Ara as e:
        sonuc = str(e)
        if sonuc == "Süre doldu" and not a.deneme:
            devam = True
        else:
            kod = 1
    except Engel as e:
        depo.ayar_yaz("engel", f"{datetime.now(TR):%d.%m.%Y %H:%M} {e}")
        kod, sonuc = 3, f"ENGEL, bot durdu: {e}"
    except KayitHatasi as e:
        kod, sonuc = 1, f"Servis isteği kabul etmedi: {e}"
    depo.kaydet()
    metin = ozet(depo, sayac, sonuc)
    log("\n" + metin)
    if os.getenv("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as f:
            f.write("```\n" + metin + "\n```\n")
    if devam and os.getenv("GITHUB_OUTPUT"):
        with open(os.environ["GITHUB_OUTPUT"], "a") as f:
            f.write("devam=1\n")
    return kod


if __name__ == "__main__":
    sys.exit(main())
