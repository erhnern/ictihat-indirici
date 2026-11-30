#!/usr/bin/env python3
"""2026 Yargıtay ve BAM (istinaf hukuk) kararlarını Adalet Bakanlığı Bedesten servisinden indirir.

Yöntem: ay + daire pencereleri; her ayın sayısı servisin toplamıyla karşılaştırılır, daire
aramasının getirmediği kararlar dairesiz genel aramayla tamamlanır.

İlkeler: kendini tanıtan User-Agent, tek sıra, istekler arası en az 3 sn. 403, captcha veya
beklenmeyen sayfa gelirse bot DURUR; engeli aşmaya çalışmaz.
"""
from __future__ import annotations

import argparse, base64, gzip, hashlib, html, json, os, re, shutil, sqlite3, subprocess, sys, time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import requests

TABAN = "https://bedesten.adalet.gov.tr/emsal-karar"
TURLER = {"yargitay": "YARGITAYKARARI", "bam": "ISTINAFHUKUK"}
TR = timezone(timedelta(hours=3))
EN_AZ_ARALIK = 3.0
EN_COK_ARALIK = 30.0
NABIZ_SN = 600  # bu aralıkla durum günlüğe yazılır ve Drive'a kaydedilir
BOL_ESIGI = 500  # bundan çok sonuçlu pencere ikiye bölünür (derin sayfalamadan kaçınmak için)
# Başlangıç listesi; sonuçlarda görülen yeni daire adları kendiliğinden eklenir.
YARGITAY_DAIRELERI = ([f"{i}. Hukuk Dairesi" for i in range(1, 24)]
                      + [f"{i}. Ceza Dairesi" for i in range(1, 24)]
                      + ["Hukuk Genel Kurulu", "Ceza Genel Kurulu", "Büyük Genel Kurulu"])


# Kullanıcının elinde olan kararlar: bu dairede verilen tarihten SONRAKİ kararların metni
# indirilmez (o günün kendisi indirilir). Listeleme ve sayı kontrolü değişmez; kural
# kaldırılırsa bu kararlar sonraki çalışmada indirilir.
ELDE_OLAN = {("yargitay", "9. Hukuk Dairesi"): "2026-04-17"}


def elde_var(tur: str, tarih: str, kunye: str) -> bool:
    ad = sade(json.loads(kunye).get("birimAdi"))
    return any(t == tur and sade(daire) == ad and tarih > sinir_tarihi
               for (t, daire), sinir_tarihi in ELDE_OLAN.items())


# Önce ve arama kelimesi uygulanmadan alınacak: (tür, daire, yılın başı ... bu gün dahil)
ONCELIKLI = [("yargitay", "9. Hukuk Dairesi", (4, 17))]
# Servis kelimesiz aramayı kabul etmezse geniş kelimelerin birleşimi kullanılır.
YEDEK_KELIMELER = ["karar", "dava", "mahkeme", "daire", "hüküm"]


class Engel(Exception):
    """Site erişimi reddetti: kullanıcı bakana kadar yeniden denenmez."""


class Ara(Exception):
    """Geçici sorun ya da süre doldu: sonraki çalışmada devam edilir."""


class KayitHatasi(Exception):
    """Tek bir istek/belge hatalı."""


class SuzgecCalismiyor(Exception):
    """Servis daire süzgecini yok sayıyor."""


def log(msg: str) -> None:
    print(f"{datetime.now(TR):%H:%M:%S} {msg}", flush=True)


def metne_cevir(ham: str) -> str:
    s = re.sub(r"(?is)<(style|script|head)\b[^>]*>.*?</\1\s*>", "", ham)
    s = re.sub(r"(?i)<br\s*/?>|</(p|div|tr|li|h[1-6])\s*>", "\n", s)
    s = html.unescape(re.sub(r"<[^>]+>", "", s)).replace("\xa0", " ")
    s = re.sub(r"[ \t\r]+", " ", s)
    s = re.sub(r" ?\n ?", "\n", s)
    return re.sub(r"\n{3,}", "\n\n", s).strip()


# Yalnız yapısal izler ve sayfa başlığı aranır: kararda "captcha" ya da "hata" sözcüğünün
# geçmesi onu çöp yapmaz; kısa karar da çöp değildir.
_COP_YAPI = re.compile(
    r"""<[a-z][^>]*\b(class\s*=\s*["'][^"']*\b(g-recaptcha|h-captcha|cf-turnstile)\b|data-sitekey\s*=)"""
    r"""|grecaptcha\s*\.\s*(render|execute)\s*\("""
    r"""|<[a-z][^>]*\bid\s*=\s*["']?isDisplayCaptcha\b[^>]*>\s*true""", re.I)
_COP_BASLIK = re.compile(
    r"<title[^>]*>[^<]*(captcha|access denied|request rejected|just a moment|forbidden|not found|"
    r"service unavailable|bad gateway|internal server error|doğrulama|erişim engel|hata sayfası|"
    r"\b(403|404|429|500|502|503)\b)[^<]*</title>", re.I)
_COP_METIN = re.compile(
    r"^(access denied|request rejected|the requested url was rejected|too many requests|"
    r"service unavailable|bad gateway|internal server error|ben robot değilim|"
    r"lütfen doğrulama)", re.I)


def cop_nedeni(ham_html: str, metin: str) -> str | None:
    """Karar yerine bot denetimi ya da hata sayfası geldiyse nedenini döndürür."""
    if not metin:
        return "metin boş"
    if _COP_YAPI.search(ham_html):
        return "doğrulama (captcha) sayfası"
    if _COP_BASLIK.search(ham_html):
        return "hata/engel sayfası başlığı"
    if len(metin) < 600 and _COP_METIN.search(metin):
        return "hata/engel metni"
    return None


PARCA_HEDEF, PARCA_BINDIRME = 1200, 200  # karakter


def parcala(metin: str, hedef: int = PARCA_HEDEF, bindirme: int = PARCA_BINDIRME) -> list[str]:
    """Metni anlam araması için paragraf/cümle sınırlarından böler; hiçbir bölümü atmaz.

    Her parça en çok `hedef` karakterdir; ardışık parçalar son birim(ler)i paylaşır.
    """
    birimler: list[str] = []
    for paragraf in (p.strip() for p in metin.split("\n")):
        if not paragraf:
            continue
        adaylar = [paragraf] if len(paragraf) <= hedef else re.split(r"(?<=[.!?;:])\s+", paragraf)
        for c in adaylar:
            while len(c) > hedef:  # noktalamasız çok uzun bölüm: boşluktan kes
                kes = c.rfind(" ", 0, hedef + 1)
                kes = kes if kes > hedef // 2 else hedef
                birimler.append(c[:kes].strip())
                c = c[kes:].strip()
            if c:
                birimler.append(c)
    parcalar: list[str] = []
    simdiki: list[str] = []
    for b in birimler:
        if simdiki and len("\n".join([*simdiki, b])) > hedef:
            parcalar.append("\n".join(simdiki))
            kuyruk: list[str] = []
            for o in reversed(simdiki):
                if len("\n".join([o, *kuyruk])) > bindirme:
                    break
                kuyruk.insert(0, o)
            simdiki = kuyruk if len("\n".join([*kuyruk, b])) <= hedef else []
        simdiki.append(b)
    if simdiki:
        parcalar.append("\n".join(simdiki))
    return parcalar


def parca_kayitlari(k: dict) -> list[dict]:
    parcalar = parcala(k.get("metin") or "")
    tarih = ".".join(reversed(k["tarih"].split("-")))
    mahkeme = k.get("mahkeme") or ""
    if k["tur"] == "yargitay" and not mahkeme.startswith("Yargıtay"):
        mahkeme = f"Yargıtay {mahkeme}".strip()
    baslik = f"{mahkeme}, E. {k.get('esas_no')}, K. {k.get('karar_no')}, T. {tarih}"
    ortak_alan = {a: k.get(a) for a in ("tur", "mahkeme", "esas_no", "karar_no", "tarih", "kaynak",
                                        "mukerrer_anahtari", "metin_sha256")}
    return [{"parca_id": f"{k['id']}#{n:03d}", "karar_id": k["id"], "sira": n,
             "parca_sayisi": len(parcalar), "metin": m, "gomme_metni": f"{baslik}\n\n{m}",
             **ortak_alan} for n, m in enumerate(parcalar, 1)]


def jsonl_yaz(yol: Path, satirlar: list[dict]) -> None:
    yol.parent.mkdir(parents=True, exist_ok=True)
    with gzip.open(yol, "wt", encoding="utf-8") as f:
        for satir in satirlar:
            f.write(json.dumps(satir, ensure_ascii=False) + "\n")


def parca_dosyasi_yaz(kaynak: Path, hedef: Path) -> None:
    with gzip.open(kaynak, "rt", encoding="utf-8") as f:
        kayitlar = [json.loads(s) for s in f]
    jsonl_yaz(hedef, [p for k in kayitlar for p in parca_kayitlari(k)])


def sade(s: str | None) -> str:
    return " ".join((s or "").replace("İ", "i").replace("I", "ı").lower().split())


def karar_anahtari(tur: str, k: dict, tarih: str) -> str | None:
    """Olası mükerrerleri İŞARETLEMEK için (daire, esas, karar, tarih). Hiçbir kayıt silinmez."""
    alan = [sade(k.get("birimAdi")), sade(k.get("esasNo")), sade(k.get("kararNo"))]
    if not all(alan):
        return None
    return hashlib.sha256("|".join([tur, *alan, tarih]).encode()).hexdigest()[:20]


def karar_tarihi(k: dict) -> date | None:
    try:
        return datetime.strptime(k.get("kararTarihiStr") or "", "%d.%m.%Y").date()
    except ValueError:
        return None


class Istemci:
    def __init__(self, aralik: float, bitis: float, oturum=None, uyu=time.sleep):
        self.aralik = self.taban = max(aralik, EN_AZ_ARALIK)
        self.basarili = 0
        self.istek_sayisi = 0
        self.nabiz = None  # her istekten önce çağrılır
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
            if self.nabiz:
                self.nabiz()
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
            self.istek_sayisi += 1
            if r.status_code == 429:
                sinir += 1
                if sinir >= 5:
                    raise Ara("Art arda 5 kez HTTP 429 (hız sınırı)")
                ra = r.headers.get("Retry-After", "")
                self.aralik = min(self.aralik * 1.5, EN_COK_ARALIK)  # sert geri çekilme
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
            if self.basarili >= 20:  # AIMD: hız küçük, sabit adımlarla artar; tabanı aşmaz
                self.basarili = 0
                hiz = min(1 / self.taban, 1 / self.aralik + 0.01)
                self.aralik = max(self.taban, 1 / hiz)
            return cevap.get("data") or {}

    def ara(self, tur: str, gun1: date, gun2: date, sayfa: int, sorgu: str,
            birim: str | None = None, yon: str = "asc") -> dict:
        veri = {"phrase": sorgu, "itemTypeList": [TURLER[tur]], "pageSize": 10, "pageNumber": sayfa,
                "kararTarihiStart": f"{gun1.isoformat()}T00:00:00.000Z",
                "kararTarihiEnd": f"{gun2.isoformat()}T23:59:59.999Z",
                "sortFields": ["KARAR_TARIHI"], "sortDirection": yon}
        if sorgu is None:  # kelimesiz arama
            del veri["phrase"]
        if birim:
            veri["birimAdi"] = birim
        return self.post("searchDocuments", {"paging": True, "data": veri})


SEMA = """
CREATE TABLE IF NOT EXISTS karar(id TEXT PRIMARY KEY, tur TEXT, tarih TEXT, kunye TEXT,
  indi INTEGER DEFAULT 0, deneme INTEGER DEFAULT 0);
CREATE INDEX IF NOT EXISTS karar_bekleyen ON karar(indi, tur, tarih);
CREATE TABLE IF NOT EXISTS daire(tur TEXT, ad TEXT, PRIMARY KEY(tur, ad));
CREATE TABLE IF NOT EXISTS pencere(tur TEXT, ay TEXT, daire TEXT, tarandi TEXT,
  beklenen INTEGER, bulunan INTEGER, PRIMARY KEY(tur, ay, daire));
CREATE TABLE IF NOT EXISTS gorulen(tur TEXT, ay TEXT, daire TEXT, id TEXT,
  PRIMARY KEY(tur, ay, daire, id));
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
        self.parcalar = kok / "parcalar"
        self.ham = kok / "ham"
        self.cikti.mkdir(parents=True, exist_ok=True)
        self.durum.mkdir(parents=True, exist_ok=True)
        self.dbyolu = self.durum / "durum.sqlite"
        if uzak:
            self._durumu_al()
        self.db = sqlite3.connect(self.dbyolu)
        self.db.executescript(SEMA)  # eski sürümün karar tablosu ve ilerlemesi aynen kullanılır
        if "ham" not in [r[1] for r in self.db.execute("PRAGMA table_info(karar)")]:
            self.db.execute("ALTER TABLE karar ADD COLUMN ham INTEGER DEFAULT 0")
        self.db.executemany("INSERT OR IGNORE INTO daire VALUES('yargitay',?)",
                            [(a,) for a in YARGITAY_DAIRELERI])
        for tur, kunye in self.db.execute("SELECT tur, kunye FROM karar").fetchall():
            ad = json.loads(kunye).get("birimAdi")
            if ad:
                self.db.execute("INSERT OR IGNORE INTO daire VALUES(?,?)", (tur, ad))
        self.db.commit()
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
            yol = self.cikti / klasor / f"{damga}-{self.sira:04d}-{os.urandom(3).hex()}.jsonl.gz"
            temiz = [{a: v for a, v in k.items() if a != "_ham"} for k in kayitlar]
            # kaynaktan geldiği haliyle belge (base64): metin dönüşümü sonradan yinelenebilsin
            jsonl_yaz(self.ham / yol.relative_to(self.cikti),
                      [{"id": k["id"], "mime": k["mime"], "ham_base64": k["_ham"]} for k in kayitlar])
            jsonl_yaz(yol, temiz)
            # parça dosyası, kaynak dosyayla aynı göreli yolu taşır
            jsonl_yaz(self.parcalar / yol.relative_to(self.cikti),
                      [p for k in temiz for p in parca_kayitlari(k)])
        for klasor, kayitlar in self.tampon.items():
            self.db.executemany("UPDATE karar SET indi=1, ham=1 WHERE id=?", [(k["id"],) for k in kayitlar])
        self.tampon.clear()
        self.db.commit()
        if self.uzak:
            if any(self.ham.rglob("*.gz")):
                r = self._rclone("move", str(self.ham), f"{self.uzak}/ham")
                if r.returncode:
                    raise SystemExit("Ham belgelerin Drive'a yüklenmesi başarısız; durum yüklenmedi.")
            if any(self.cikti.rglob("*.gz")):
                r = self._rclone("move", str(self.cikti), f"{self.uzak}/veri")
                if r.returncode:
                    raise SystemExit("Drive'a yükleme başarısız; durum yüklenmedi.")
            if any(self.parcalar.rglob("*.gz")):
                r = self._rclone("move", str(self.parcalar), f"{self.uzak}/parcalar")
                if r.returncode:
                    raise SystemExit("Parçaların Drive'a yüklenmesi başarısız; durum yüklenmedi.")
            r = self._rclone("copyto", str(self.dbyolu), f"{self.uzak}/_durum/durum.sqlite")
            if r.returncode:
                raise SystemExit("Durum dosyası Drive'a yüklenemedi.")

    def eksik_parcalari_uret(self) -> int:
        """Parçası olmayan eski veri dosyaları (önceki sürüm) için siteye gitmeden parça üretir."""
        if not self.uzak:
            eksik = [y for y in self.cikti.rglob("*.gz")
                     if not (self.parcalar / y.relative_to(self.cikti)).exists()]
            for y in eksik:
                parca_dosyasi_yaz(y, self.parcalar / y.relative_to(self.cikti))
            return len(eksik)

        def liste(alt: str) -> set[str]:
            r = self._rclone("lsf", "-R", "--files-only", f"{self.uzak}/{alt}")
            if r.returncode not in (0, 3):
                raise SystemExit(f"Drive okunamadı: {alt}")
            return {x for x in r.stdout.splitlines() if x.endswith(".jsonl.gz")}

        eksik = sorted(liste("veri") - liste("parcalar"))
        gecici = self.kok / "eski_veri"
        for ad in eksik:
            if self._rclone("copyto", f"{self.uzak}/veri/{ad}", str(gecici / ad)).returncode:
                raise SystemExit("Eski veri dosyası alınamadı.")
            parca_dosyasi_yaz(gecici / ad, self.parcalar / ad)
            (gecici / ad).unlink()
        if eksik and self._rclone("move", str(self.parcalar), f"{self.uzak}/parcalar").returncode:
            raise SystemExit("Parçaların Drive'a yüklenmesi başarısız.")
        return len(eksik)

    def ayar(self, ad: str) -> str | None:
        r = self.db.execute("SELECT deger FROM ayar WHERE ad=?", (ad,)).fetchone()
        return r[0] if r else None

    def ayar_yaz(self, ad: str, deger: str | None) -> None:
        self.db.execute("INSERT OR REPLACE INTO ayar VALUES(?,?)", (ad, deger))
        self.db.commit()


def nabiz_kur(ist: Istemci, depo: Depo, sayac: dict, saat=time.monotonic) -> None:
    """Uzun beklemelerde de ilerleme görünsün ve kesilirse kaybolmasın."""
    son = [saat()]

    def nabiz() -> None:
        if saat() - son[0] < NABIZ_SN:
            return
        son[0] = saat()
        depo.kaydet()
        listelenen = depo.db.execute("SELECT COUNT(*) FROM karar").fetchone()[0]
        log(f"Durum: istek {ist.istek_sayisi}, listelenen {listelenen}, bu çalışmada indirilen "
            f"{sayac['indirilen']}, aralık {ist.aralik:.1f} sn. Kaydedildi.")

    ist.nabiz = nabiz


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


GENEL = ""  # dairesiz genel arama


def sayfayi_isle(depo: Depo, tur: str, ay: str, daire: str, liste: list, gun1: date, gun2: date,
                 yil: int) -> int:
    """Sonuç sayfasını kaydeder; bu pencerede ilk kez görülen kimlik sayısını döndürür."""
    yeni = 0
    for k in liste:
        kid, t = str(k.get("documentId") or ""), karar_tarihi(k)
        if not kid or t is None:
            continue
        if not gun1 - timedelta(days=1) <= t <= gun2 + timedelta(days=1):
            raise Ara("Tarih süzgeci beklendiği gibi çalışmıyor; istek biçimi değişmiş olabilir")
        if daire and sade(k.get("birimAdi")) != sade(daire):
            raise SuzgecCalismiyor(f"'{daire}' istendi, '{k.get('birimAdi')}' geldi")
        yeni += depo.db.execute("INSERT OR IGNORE INTO gorulen VALUES(?,?,?,?)",
                                (tur, ay, daire, kid)).rowcount
        if k.get("birimAdi"):
            depo.db.execute("INSERT OR IGNORE INTO daire VALUES(?,?)", (tur, k["birimAdi"]))
        if t.year == yil:
            depo.db.execute("INSERT OR IGNORE INTO karar(id,tur,tarih,kunye) VALUES(?,?,?,?)",
                            (kid, tur, t.isoformat(), json.dumps(k, ensure_ascii=False)))
    return yeni


def pencereyi_listele(ist: Istemci, depo: Depo, tur: str, ay: str, daire: str, gun1: date,
                      gun2: date, sorgu: str, yil: int, hedef: int | None = None,
                      sonra=None) -> None:
    """Pencereyi listeler; büyükse tarihçe böler, eksik kalırsa ters sırayla bir kez daha tarar.

    hedef verilirse (genel tamamlama) ayda o kadar farklı kimlik görülünce erken durur.
    """
    def ayda_gorulen() -> int:
        return depo.db.execute("SELECT COUNT(DISTINCT id) FROM gorulen WHERE tur=? AND ay=?",
                               (tur, ay)).fetchone()[0]

    if hedef is not None and ayda_gorulen() >= hedef:
        return
    pencerede: set[str] = set()
    for yon in ("asc", "desc"):
        sayfa = 1
        while True:
            veri = ist.ara(tur, gun1, gun2, sayfa, sorgu, daire or None, yon)
            liste, toplam = veri.get("emsalKararList") or [], veri.get("total", 0)
            sayfayi_isle(depo, tur, ay, daire, liste, gun1, gun2, yil)
            if sayfa == 1 and yon == "asc" and toplam > BOL_ESIGI and gun1 < gun2:
                orta = gun1 + (gun2 - gun1) // 2
                for a, z in ((orta + timedelta(days=1), gun2), (gun1, orta)):
                    pencereyi_listele(ist, depo, tur, ay, daire, a, z, sorgu, yil, hedef, sonra)
                return
            onceki = len(pencerede)
            pencerede.update(str(k.get("documentId")) for k in liste if k.get("documentId"))
            depo.db.commit()
            if sonra:  # bu sayfadakiler, listenin bitmesi beklenmeden indirilir
                sonra()
            if len(pencerede) >= toplam or not liste:
                return
            if hedef is not None and ayda_gorulen() >= hedef:
                return
            if len(pencerede) == onceki and yon == "asc":
                break
            if sayfa * 10 >= toplam:
                break
            sayfa += 1


def ay_pencereleri(yil: int, bugun: date) -> list[tuple[str, date, date]]:
    """Bitişik, çakışmayan pencereler (yeniden eskiye). Saat dilimi kayması için yılın iki
    ucunda birer günlük ek pencere vardır; yıl dışındaki kararlar kaydedilmez."""
    sonuc = [(f"{yil - 1}-12-31", date(yil - 1, 12, 31), date(yil - 1, 12, 31))]
    for ay in range(1, 13):
        a = date(yil, ay, 1)
        if a > bugun:
            break
        z = (date(yil + 1, 1, 1) if ay == 12 else date(yil, ay + 1, 1)) - timedelta(days=1)
        sonuc.append((f"{yil}-{ay:02d}", a, min(z, bugun)))
    if bugun >= date(yil + 1, 1, 1):
        sonuc.append((f"{yil + 1}-01-01", date(yil + 1, 1, 1), date(yil + 1, 1, 1)))
    return sonuc[::-1]


def vadesi_geldi(satir, gun2: date, bugun: date) -> bool:
    if not satir:
        return True
    tarandi, beklenen, bulunan = satir
    gecen = datetime.now(TR) - datetime.fromisoformat(tarandi)
    # Kararlar sonradan yayımlanabiliyor: yakın aylar ve eksik kalanlar her gün, diğerleri 30 günde bir.
    yakin = (bugun - gun2).days <= 60 or bulunan < beklenen
    return gecen > (timedelta(hours=22) if yakin else timedelta(days=30))


def pencere_satiri(depo: Depo, tur: str, ay: str, daire: str):
    return depo.db.execute("SELECT tarandi,beklenen,bulunan FROM pencere "
                           "WHERE tur=? AND ay=? AND daire=?", (tur, ay, daire)).fetchone()


def pencere_yaz(depo: Depo, tur: str, ay: str, daire: str, beklenen: int, bulunan: int) -> None:
    depo.db.execute("INSERT OR REPLACE INTO pencere VALUES(?,?,?,?,?,?)",
                    (tur, ay, daire, datetime.now(TR).isoformat(), beklenen, bulunan))
    depo.db.commit()


def ayi_tara(ist: Istemci, depo: Depo, tur: str, ay: str, gun1: date, gun2: date, sorgu: str,
             yil: int, sayac: dict, parti: int, bugun: date) -> None:
    """1) daire keşfi  2) daire daire tarama  3) servisin ay toplamıyla uzlaştırma."""
    if not vadesi_geldi(pencere_satiri(depo, tur, ay, "*"), gun2, bugun):
        return
    toplam = 0
    for yon in ("asc", "desc"):  # keşif: ayın iki ucundaki daire adları
        for sayfa in range(1, 4):
            veri = ist.ara(tur, gun1, gun2, sayfa, sorgu, yon=yon)
            toplam = veri.get("total", 0)
            sayfayi_isle(depo, tur, ay, GENEL, veri.get("emsalKararList") or [], gun1, gun2, yil)
            if sayfa * 10 >= toplam:
                break
        if toplam <= 30:
            break
    depo.db.commit()

    def say() -> int:
        return depo.db.execute("SELECT COUNT(DISTINCT id) FROM gorulen WHERE tur=? AND ay=?",
                               (tur, ay)).fetchone()[0]

    daireler = [r[0] for r in depo.db.execute("SELECT ad FROM daire WHERE tur=? ORDER BY ad", (tur,))]
    if toplam > say() and tur not in sayac["suzgecsiz"]:
        for daire in daireler:
            if not vadesi_geldi(pencere_satiri(depo, tur, ay, daire), gun2, bugun):
                continue
            try:
                ilk = ist.ara(tur, gun1, gun2, 1, sorgu, daire)
                sayfayi_isle(depo, tur, ay, daire, ilk.get("emsalKararList") or [], gun1, gun2, yil)
                beklenen = ilk.get("total", 0)
                if beklenen > len(ilk.get("emsalKararList") or []):
                    pencereyi_listele(ist, depo, tur, ay, daire, gun1, gun2, sorgu, yil,
                                      sonra=lambda: bekleyenleri_indir(
                                          ist, depo, sayac, parti, None, tur))
            except SuzgecCalismiyor as e:
                log(f"UYARI: {tur} daire süzgeci çalışmıyor ({e}); bu çalışmada genel arama kullanılacak.")
                sayac["suzgecsiz"].add(tur)
                break
            except KayitHatasi as e:
                log(f"UYARI: {tur} {ay} '{daire}' araması reddedildi: {e}")
                continue
            bulunan = depo.db.execute(
                "SELECT COUNT(*) FROM gorulen WHERE tur=? AND ay=? AND daire=?",
                (tur, ay, daire)).fetchone()[0]
            pencere_yaz(depo, tur, ay, daire, beklenen, bulunan)
            bekleyenleri_indir(ist, depo, sayac, parti, None, tur)

    if say() < toplam:  # daire aramasının getirmedikleri
        log(f"{tur} {ay}: daire aramaları sonrası {say()}/{toplam}; genel aramayla tamamlanıyor.")
        pencereyi_listele(ist, depo, tur, ay, GENEL, gun1, gun2, sorgu, yil, hedef=toplam,
                          sonra=lambda: bekleyenleri_indir(ist, depo, sayac, parti, None, tur))
    bulunan = say()
    pencere_yaz(depo, tur, ay, "*", toplam, bulunan)
    if bulunan < toplam:
        log(f"UYARI: {tur} {ay} EKSİK: servis {toplam}, listelenen {bulunan}")
    else:
        log(f"{tur} {ay}: sayı tuttu ({bulunan}/{toplam})")
    bekleyenleri_indir(ist, depo, sayac, parti, None, tur)
    if bulunan >= toplam:
        # Sonraki yeniden taramada sayım sıfırdan yapılsın (kaldırılan kayıtlar eksiği gizlemesin).
        depo.db.execute("DELETE FROM gorulen WHERE tur=? AND ay=?", (tur, ay))
        depo.db.commit()


def daire_suzgeci_dene(ist: Istemci, tur: str, ilk: date, son: date, sorgu: str, ornek: dict) -> bool:
    ad = ornek.get("birimAdi")
    if not ad:
        return False
    veri = ist.ara(tur, ilk, son, 1, sorgu, ad)
    liste = veri.get("emsalKararList") or []
    tamam = bool(liste) and all(sade(k.get("birimAdi")) == sade(ad) for k in liste)
    log(f"{tur}: daire süzgeci {'ÇALIŞIYOR' if tamam else 'ÇALIŞMIYOR'} "
        f"(örnek: {ad}, sonuç: {veri.get('total')})")
    return tamam


def kelimesiz_yokla(ist: Istemci, tur: str, daire: str, gun1: date, gun2: date):
    """(kullanılabilir kelimesiz sorgu ya da 'yok', onun toplamı, 'karar' ile toplam)."""
    kararli = ist.ara(tur, gun1, gun2, 1, "karar", daire).get("total", 0)
    for aday in (None, ""):
        try:
            toplam = ist.ara(tur, gun1, gun2, 1, aday, daire).get("total", 0)
        except KayitHatasi:
            continue
        if toplam > 0 and toplam >= kararli:
            log(f"{daire} {gun1}..{gun2}: kelimesiz arama KABUL EDİLDİ: {toplam} sonuç "
                f"('karar' ile {kararli})")
            return aday, toplam, kararli
    log(f"UYARI: {daire}: KELİMESİZ ARAMA YAPILAMADI ('karar' ile {kararli}). Geniş kelimelerin "
        "birleşimi kullanılacak; bu, filtresiz tam liste garantisi vermez.")
    return "yok", 0, kararli


def oncelikli_indir(ist: Istemci, depo: Depo, tur: str, daire: str, son: tuple, yil: int,
                    sayac: dict, parti: int, bugun: date) -> None:
    bitis = min(date(yil, *son), bugun)
    anahtar = f"oncelik:{daire}"

    def indir() -> None:
        bekleyenleri_indir(ist, depo, sayac, parti, None, tur,
                           yalniz=(sade(daire), bitis.isoformat()))

    satir = pencere_satiri(depo, tur, anahtar, daire)
    if vadesi_geldi(satir, bitis, bugun):
        # yılın ilk günü saat dilimi kaymasıyla bir önceki güne düşebilir
        gun1 = date(yil - 1, 12, 31)
        sorgu, beklenen, _ = kelimesiz_yokla(ist, tur, daire, gun1, bitis)
        kelimeler = YEDEK_KELIMELER if sorgu == "yok" else [sorgu]
        onceki = 0
        for kelime in kelimeler:
            # her kelime ayrı sayılır; kimlikler aynı anahtar altında birleşir
            pencereyi_listele(ist, depo, tur, anahtar, daire, gun1, bitis, kelime, yil, sonra=indir)
            n = depo.db.execute("SELECT COUNT(*) FROM gorulen WHERE tur=? AND ay=?",
                                (tur, anahtar)).fetchone()[0]
            if sorgu == "yok":
                log(f"{daire}: '{kelime}' ile {n - onceki} yeni karar (birleşim {n})")
            onceki = n
        beklenen = beklenen or onceki
        pencere_yaz(depo, tur, anahtar, daire, beklenen, onceki)
        log(f"{daire} öncelikli liste: {onceki}" + (f"/{beklenen}" if sorgu != "yok" else
                                                    " (toplam doğrulanamıyor)"))
        if onceki >= beklenen:
            depo.db.execute("DELETE FROM gorulen WHERE tur=? AND ay=?", (tur, anahtar))
            depo.db.commit()
    indir()


def bekleyenleri_indir(ist: Istemci, depo: Depo, sayac: dict, parti: int, sinir: int | None,
                       tur: str, yalniz: tuple | None = None) -> None:
    satirlar = depo.db.execute(
        "SELECT id,tarih,kunye FROM karar WHERE indi=0 AND deneme<5 AND tur=? "
        "ORDER BY tarih DESC", (tur,)).fetchall()
    tamponda = {k["id"] for liste in depo.tampon.values() for k in liste}
    denenen = sayac.setdefault("denenen", set())
    satirlar = [r for r in satirlar if r[0] not in tamponda and r[0] not in denenen]
    satirlar = [r for r in satirlar if not elde_var(tur, r[1], r[2])]
    if yalniz:
        satirlar = [r for r in satirlar if r[1] <= yalniz[1]
                    and sade(json.loads(r[2]).get("birimAdi")) == yalniz[0]]
    ust_uste = cop_ust_uste = 0
    for kid, tarih, kunye in satirlar[:sinir]:
        denenen.add(kid)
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
                 "mime": mime, "indirildi": datetime.now(TR).isoformat(timespec="seconds"),
                 "mukerrer_anahtari": karar_anahtari(tur, k, tarih),
                 "_ham": veri["content"]}
        if "html" in mime:
            ham_html = ham.decode("utf-8", "replace")
            kayit["metin"] = metne_cevir(ham_html)
            neden = cop_nedeni(ham_html, kayit["metin"])
            if neden:  # "indirildi" sayılmaz, sonraki çalışmada yeniden denenir
                sayac["cop"] += 1
                cop_ust_uste += 1
                if cop_ust_uste >= 5:
                    raise Engel(f"art arda 5 karar yerine {neden} geldi")
                depo.db.execute("UPDATE karar SET deneme=deneme+1 WHERE id=?", (kid,))
                log(f"Şüpheli içerik {kid}: {neden}")
                continue
            cop_ust_uste = 0
            kayit["metin_sha256"] = hashlib.sha256(kayit["metin"].encode()).hexdigest()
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
            # Örnekler, metni indirilecek kararlardan seçilir ("elinizde var" olanlar sayılmaz).
            secilen: list[tuple] = []
            sayfa_verisi, sayfa = veri, 1
            while True:
                for k in sayfa_verisi.get("emsalKararList") or []:
                    t = karar_tarihi(k)
                    if not t or t.year != yil:
                        raise Ara("Deneme: tarih süzgeci beklendiği gibi çalışmıyor")
                    satir = (str(k["documentId"]), tur, t.isoformat(),
                             json.dumps(k, ensure_ascii=False))
                    if len(secilen) < 3 and not elde_var(tur, satir[2], satir[3]):
                        secilen.append(satir)
                if len(secilen) >= 3 or sayfa >= 5:
                    break
                sayfa += 1
                sayfa_verisi = ist.ara(tur, ilk, son, sayfa, sorgu)
            if len(secilen) < 3 and tur == "yargitay":  # ilk sayfalar tümüyle elde olan daireden
                for k in ist.ara(tur, ilk, son, 1, sorgu, "3. Hukuk Dairesi").get("emsalKararList") or []:
                    t = karar_tarihi(k)
                    if len(secilen) < 3 and t and t.year == yil:
                        secilen.append((str(k["documentId"]), tur, t.isoformat(),
                                        json.dumps(k, ensure_ascii=False)))
            # Deneme yinelenebilir: bu türün eski deneme kayıtları yerine seçilenler yazılır.
            depo.db.execute("DELETE FROM karar WHERE tur=?", (tur,))
            depo.db.executemany("INSERT INTO karar(id,tur,tarih,kunye) VALUES(?,?,?,?)", secilen)
            bekleyenleri_indir(ist, depo, sayac, parti, 3, tur)
            liste = veri.get("emsalKararList") or []
            if liste:
                daire_suzgeci_dene(ist, tur, ilk, son, sorgu, liste[0])
        for tur, daire, son_gun in ONCELIKLI:
            if tur in turler:
                kelimesiz_yokla(ist, tur, daire, date(yil - 1, 12, 31),
                                min(date(yil, *son_gun), bugun))
        return
    for tur, daire, son_gun in ONCELIKLI:
        if tur in turler:
            try:
                oncelikli_indir(ist, depo, tur, daire, son_gun, yil, sayac, parti, bugun)
            except (SuzgecCalismiyor, KayitHatasi) as e:
                log(f"UYARI: {daire} öncelikli taraması yapılamadı: {e}. Genel taramaya geçiliyor.")
    for tur in turler:  # sonra kalan kuyruk
        bekleyenleri_indir(ist, depo, sayac, parti, None, tur)
    for ay, gun1, gun2 in ay_pencereleri(yil, bugun):
        for tur in turler:
            ayi_tara(ist, depo, tur, ay, gun1, gun2, sorgu, yil, sayac, parti, bugun)


def ozet(depo: Depo, sayac: dict, sonuc: str) -> str:
    satir = [f"Sonuç: {sonuc}", f"Bu çalışmada indirilen: {sayac['indirilen']}, "
             f"hata: {sayac['hata']}, şüpheli içerik: {sayac['cop']}"]
    for tur, top, indi, atlanan in depo.db.execute(
            "SELECT tur, COUNT(*), SUM(indi), SUM(indi=0 AND deneme>=5) FROM karar GROUP BY tur"):
        satir.append(f"{tur}: listelenen {top}, indirilen {indi}, 5 hatadan sonra atlanan {atlanan}")
    for tur, ay, beklenen, bulunan in depo.db.execute(
            "SELECT tur, ay, beklenen, bulunan FROM pencere WHERE daire='*' AND bulunan<beklenen "
            "ORDER BY tur, ay"):
        satir.append(f"EKSİK PENCERE {tur} {ay}: servis {beklenen}, listelenen {bulunan}")
    hamsiz = depo.db.execute("SELECT COUNT(*) FROM karar WHERE indi=1 AND ham=0").fetchone()[0]
    satir.append(f"Ham kopyası olmayan (önceki sürümle inen): {hamsiz}")
    anahtarlar: dict[str, int] = {}
    atlanan_elde = sum(elde_var(*r) for r in depo.db.execute(
        "SELECT tur, tarih, kunye FROM karar WHERE indi=0"))
    satir.append(f"Elinizde olduğu için metni indirilmeyen: {atlanan_elde}")
    for tur, tarih, kunye in depo.db.execute("SELECT tur, tarih, kunye FROM karar"):
        a = karar_anahtari(tur, json.loads(kunye), tarih)
        if a:
            anahtarlar[a] = anahtarlar.get(a, 0) + 1
    satir.append(f"Olası mükerrer grubu (silinmedi): {sum(n > 1 for n in anahtarlar.values())}")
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
    if a.deneme and a.uzak and not a.uzak.rstrip("/").endswith("_deneme"):
        p.error("--deneme yalnız adı _deneme ile biten bir hedefle kullanılır")
    if a.deneme and not a.uzak and a.kok == "calisma":
        a.kok = "calisma_deneme"
    depo = Depo(Path(a.kok), a.uzak)
    if a.engeli_temizle:
        depo.ayar_yaz("engel", None)
    if depo.ayar("engel"):
        log(f"Önceki çalışma engel nedeniyle durdu: {depo.ayar('engel')}. İstek gönderilmedi.")
        return 3
    ist = Istemci(a.aralik, time.monotonic() + a.sure * 60)
    sayac = {"indirilen": 0, "hata": 0, "cop": 0, "suzgecsiz": set()}
    kod, sonuc, devam = 0, "Tarama tamamlandı", False
    n = depo.eksik_parcalari_uret()
    if n:
        log(f"Önceki veri dosyalarından parça üretildi: {n} dosya")
    nabiz_kur(ist, depo, sayac)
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
