"""Yargıtay Karar Arama portalından (2026 arayüzü) karar indirir; gün gün tarar, günlük rapor yazar.

Tek sıra istek, en az 3 sn aralık, 429'da yavaşlar. 401/403/yönlendirme/captcha/HTML gelirse durur.
Engel aşma yöntemi içermez. ictihat_bot.py ile aynı klasörde durmalıdır.
"""
from __future__ import annotations

import argparse, base64, hashlib, json, os, shutil, sys, time
from datetime import date, datetime, timedelta
from pathlib import Path

import requests

import ictihat_bot as b

TABAN = "https://karararama-services.yargitay.gov.tr/api/kararlar"
SAYFA = 10          # portal arayüzünün kullandığı sayfa boyutu
KELIME = "karar"    # arayüzde gözlenen arama; kelimesiz istek doğrulanmadı
YENI_GUN, YENI_SAAT, ESKI_SAAT, EKSIK_SAAT = 60, 22, 30 * 24, 22


class Istemci:
    def __init__(self, aralik: float, bitis: float, oturum=None, uyu=time.sleep):
        self.aralik = self.taban = max(aralik, b.EN_AZ_ARALIK)
        self.bitis, self.uyu, self.son = bitis, uyu, 0.0
        self.basarili = self.istek_sayisi = 0
        self.nabiz = None
        self.s = oturum or requests.Session()
        depo = os.getenv("GITHUB_REPOSITORY", "ictihat-indirici")
        self.basliklar = {"User-Agent": f"ictihat-indirici/1.0 (+https://github.com/{depo})",
                          "Accept": "application/json"}

    bekle = b.Istemci.bekle

    def al(self, yol: str = "", **parametre) -> dict:
        sinir = hata = 0
        while True:
            if self.nabiz:
                self.nabiz()
            if time.monotonic() >= self.bitis:
                raise b.Ara("Süre doldu")
            kalan = self.son + self.aralik - time.monotonic()
            if kalan > 0:
                self.uyu(kalan)
            try:
                r = self.s.get(TABAN + yol, params=parametre, headers=self.basliklar,
                               timeout=(15, 60), allow_redirects=False)
            except requests.RequestException as e:
                self.son = time.monotonic()
                hata += 1
                if hata >= 5:
                    raise b.Ara(f"Bağlantı kurulamadı ({type(e).__name__})") from e
                self.bekle(15 * hata)
                continue
            self.son = time.monotonic()
            self.istek_sayisi += 1
            if r.status_code == 429:
                sinir += 1
                if sinir >= 5:
                    raise b.Ara("Art arda 5 kez HTTP 429 (hız sınırı)")
                ra = r.headers.get("Retry-After", "")
                self.aralik = min(self.aralik * 1.5, b.EN_COK_ARALIK)
                self.basarili = 0
                b.log(f"Hız sınırı; aralık {self.aralik:.1f} sn")
                self.bekle(max(int(ra) if ra.isdigit() else 0, 60))
                continue
            if r.status_code in (401, 403) or 300 <= r.status_code < 400:
                raise b.Engel(f"HTTP {r.status_code}")
            govde = r.text.lstrip()
            if govde.startswith("<"):
                raise b.Engel(f"JSON yerine HTML sayfası geldi (HTTP {r.status_code})")
            if r.status_code != 200 and "captcha" in govde.lower():
                raise b.Engel("Doğrulama (captcha) istendi")
            if r.status_code >= 500:
                hata += 1
                if hata >= 5:
                    raise b.Ara(f"Sunucu hatası HTTP {r.status_code}")
                self.bekle(15 * hata)
                continue
            if r.status_code != 200:
                raise b.KayitHatasi(f"HTTP {r.status_code}")
            try:
                cevap = r.json()
            except ValueError as e:
                # captcha ya da düz metin hata sayfası olabilir
                raise b.Engel("Geçersiz JSON yanıtı") from e
            if not isinstance(cevap, dict) or any("captcha" in a.lower() for a in cevap):
                raise b.Engel("Beklenmeyen yanıt ya da doğrulama isteği")
            self.basarili += 1
            if self.basarili >= 20:
                self.basarili = 0
                self.aralik = max(self.taban, 1 / min(1 / self.taban, 1 / self.aralik + 0.01))
            return cevap

    def ara(self, gun1: date, gun2: date, sayfa: int = 0) -> dict:
        c = self.al("", page=sayfa, size=SAYFA, searchText=KELIME,
                    kararTarihiMin=gun1.isoformat(), kararTarihiMax=gun2.isoformat())
        if not isinstance(c.get("content"), list) or not isinstance(c.get("totalElements"), int):
            raise b.Engel("Arama yanıtının yapısı değişmiş")
        for k in c["content"]:
            if not (gun1.isoformat() <= str(k.get("kararTarihi")) <= gun2.isoformat()):
                raise b.Ara("Tarih süzgeci beklendiği gibi çalışmıyor; tarama durduruldu")
        return c


def kunye(k: dict) -> dict:
    """ictihat_bot ile aynı alan adları: iki kaynağın kararları eşleştirilebilsin."""
    def no(yil, sira):
        return f"{yil}/{sira}" if yil and sira else None
    return {"birimAdi": k.get("daireAdi"), "esasNo": no(k.get("dosyaYil"), k.get("dosyaSira")),
            "kararNo": no(k.get("kararYil"), k.get("kararSira")),
            "ilkMahkeme": k.get("mahkemeAdi"), "il": k.get("ilTitle"),
            "davaTuru": k.get("davaTuruTitle"), "ustKararTuru": k.get("ustKararTuruTitle")}


def atlanacak(tarih: str, kunye_json: str, haric: set) -> bool:
    return (b.elde_var("yargitay", tarih, kunye_json)
            or b.sade(json.loads(kunye_json).get("birimAdi")) in haric)


def indir(ist: Istemci, depo: b.Depo, sayac: dict, idler: list | None, haric: set,
          parti: int, sinir: int | None = None) -> None:
    satirlar = depo.db.execute("SELECT id,tarih,kunye FROM karar WHERE indi=0 AND deneme<5 "
                               "ORDER BY tarih DESC, id").fetchall()
    tamponda = {k["id"] for liste in depo.tampon.values() for k in liste}
    denenen = sayac.setdefault("denenen", set())
    secili = None if idler is None else set(idler)
    satirlar = [r for r in satirlar if r[0] not in tamponda and r[0] not in denenen
                and (secili is None or r[0] in secili) and not atlanacak(r[1], r[2], haric)]
    for kid, tarih, kj in satirlar[:sinir]:
        denenen.add(kid)
        neden = None
        try:
            c = ist.al(f"/karar/{kid}", searchText=KELIME)
            ham_html = c.get("kvtcontent")
            if c.get("id") != kid or not ham_html:
                raise b.KayitHatasi("içerik boş ya da kimlik uyuşmuyor")
            metin = b.metne_cevir(ham_html)
            neden = b.cop_nedeni(ham_html, metin)
            if neden:
                raise b.KayitHatasi(neden)
        except b.KayitHatasi as e:
            depo.db.execute("UPDATE karar SET deneme=deneme+1 WHERE id=?", (kid,))
            sayac["hata"] += 1
            sayac["ust_uste"] = sayac.get("ust_uste", 0) + 1
            b.log(f"Belge hatası {kid}: {e}")
            if neden and sayac["ust_uste"] >= 5:
                raise b.Engel(f"art arda 5 karar yerine {neden} geldi")
            if sayac["ust_uste"] >= 20:
                raise b.Ara("Art arda 20 belge hatası")
            continue
        sayac["ust_uste"] = 0
        k = json.loads(kj)
        depo.ekle("yargitay", {
            "id": kid, "tur": "yargitay", "tarih": tarih, "mahkeme": k.get("birimAdi"),
            "esas_no": k.get("esasNo"), "karar_no": k.get("kararNo"),
            "ilk_mahkeme": k.get("ilkMahkeme"), "il": k.get("il"),
            "dava_turu": k.get("davaTuru"), "ust_karar_turu": k.get("ustKararTuru"),
            "kaynak": f"{TABAN}/karar/{kid}", "mime": "text/html", "metin": metin,
            "metin_sha256": hashlib.sha256(metin.encode()).hexdigest(),
            "mukerrer_anahtari": b.karar_anahtari("yargitay", k, tarih),
            "indirildi": datetime.now(b.TR).isoformat(timespec="seconds"),
            "_ham": base64.b64encode(ham_html.encode()).decode()})
        sayac["indirilen"] += 1
        if depo.bekleyen_yazim >= parti:
            depo.kaydet()
            b.log(f"Kaydedildi. Bu çalışmada indirilen: {sayac['indirilen']}")


def gun_satiri(depo: b.Depo, gun: str):
    return depo.db.execute("SELECT tarandi,beklenen,bulunan FROM pencere "
                           "WHERE tur='portal' AND ay=? AND daire=''", (gun,)).fetchone()


def gun_sirasi(depo: b.Depo, yil: int, bugun: date) -> list[date]:
    """Önce hiç taranmamış günler (yeniden eskiye), sonra yeniden bakılma zamanı gelenler."""
    gun, ilk = min(date(yil, 12, 31), bugun), date(yil, 1, 1)
    yeni, tekrar = [], []
    while gun >= ilk:
        s = gun_satiri(depo, gun.isoformat())
        if not s:
            yeni.append(gun)
        else:
            gecen = (datetime.now(b.TR) - datetime.fromisoformat(s[0])).total_seconds() / 3600
            vade = (EKSIK_SAAT if s[2] < s[1] else
                    YENI_SAAT if (bugun - gun).days <= YENI_GUN else ESKI_SAAT)
            if gecen >= vade:
                tekrar.append(gun)
        gun -= timedelta(days=1)
    return yeni + tekrar


def gunu_tara(ist: Istemci, depo: b.Depo, gun: date, sayac: dict, haric: set, parti: int) -> None:
    ad = gun.isoformat()
    onceki = gun_satiri(depo, ad)
    c = ist.ara(gun, gun)
    toplam = c["totalElements"]

    def gorulen_sayisi() -> int:
        return depo.db.execute("SELECT COUNT(*) FROM gorulen WHERE tur='portal' AND ay=?",
                               (ad,)).fetchone()[0]

    # Sayı değişmediyse ve gün eksiksizse tek istek yeter (ilk sayfadaki yeniler yine eklenir).
    degismedi = onceki and onceki[1] == toplam and onceki[2] >= toplam
    for gecis in (1, 2):  # sıralama sabit olmayabilir; eksik kalırsa bir kez daha geçilir
        sayfa = 0
        while True:
            if sayfa or gecis > 1:
                c = ist.ara(gun, gun, sayfa)
                toplam = max(toplam, c["totalElements"])
            idler = []
            for k in c["content"]:
                kid = str(k["id"])
                idler.append(kid)
                depo.db.execute("INSERT OR IGNORE INTO karar(id,tur,tarih,kunye) "
                                "VALUES(?,'yargitay',?,?)",
                                (kid, ad, json.dumps(kunye(k), ensure_ascii=False)))
                depo.db.execute("INSERT OR IGNORE INTO gorulen VALUES('portal',?,'',?)", (ad, kid))
            depo.db.commit()
            if idler:
                indir(ist, depo, sayac, idler, haric, parti)
            sayfa += 1
            if degismedi or not c["content"] or sayfa * SAYFA >= toplam:
                break
        if degismedi or gorulen_sayisi() >= toplam:
            break
    bulunan = gorulen_sayisi()
    b.pencere_yaz(depo, "portal", ad, "", toplam, bulunan)
    if bulunan < toplam:
        b.log(f"EKSİK GÜN {ad}: portal {toplam}, listelenen {bulunan}")


def calistir(ist: Istemci, depo: b.Depo, yil: int, sayac: dict, haric: set,
             deneme: bool = False, parti: int = 200, bugun: date | None = None) -> None:
    bugun = bugun or datetime.now(b.TR).date()
    ilk, son = date(yil, 1, 1), min(date(yil, 12, 31), bugun)
    toplam = ist.ara(ilk, son)["totalElements"]
    depo.ayar_yaz("portal_toplam", str(toplam))
    b.log(f"Portalın bildirdiği {yil} toplamı ('{KELIME}' araması): {toplam}")
    if deneme:
        for geri in range(1, 31):  # sonuç veren yakın bir gün
            gun = son - timedelta(days=geri)
            c = ist.ara(gun, gun)
            if c["totalElements"]:
                break
        else:
            raise b.Ara("Deneme: son 30 günde tek günlük arama sonuç vermedi")
        b.log(f"Tek günlük arama çalışıyor: {gun.isoformat()} için {c['totalElements']} sonuç")
        depo.db.execute("DELETE FROM karar")
        sayfa = uygun = 0
        while True:  # 3 uygun (atlanmayacak) karar bulunana kadar, en çok 5 sayfa
            for k in c["content"]:
                kj = json.dumps(kunye(k), ensure_ascii=False)
                depo.db.execute("INSERT OR IGNORE INTO karar(id,tur,tarih,kunye) "
                                "VALUES(?,'yargitay',?,?)", (str(k["id"]), gun.isoformat(), kj))
                uygun += not atlanacak(gun.isoformat(), kj, haric)
            sayfa += 1
            if uygun >= 3 or sayfa >= 5 or sayfa * SAYFA >= c["totalElements"]:
                break
            c = ist.ara(gun, gun, sayfa)
        indir(ist, depo, sayac, None, haric, parti, sinir=3)
        return
    indir(ist, depo, sayac, None, haric, parti)  # yarım kalan kuyruk
    for gun in gun_sirasi(depo, yil, bugun):
        gunu_tara(ist, depo, gun, sayac, haric, parti)


def rapor(depo: b.Depo, sayac: dict, sonuc: str, gecen_sn: float, haric: set) -> str:
    bugun = datetime.now(b.TR).date().isoformat()
    satirlar = depo.db.execute("SELECT tarih,kunye,indi,deneme FROM karar").fetchall()
    inen = sum(r[2] for r in satirlar)
    atlanan = sum(not r[2] and atlanacak(r[0], r[1], haric) for r in satirlar)
    vazgecilen = sum(not r[2] and r[3] >= 5 for r in satirlar)
    # günlük toplam: aynı gün içindeki turlar birikir
    eski = (depo.ayar("portal_gun") or "|0").split("|")
    gunluk = (int(eski[1]) if eski[0] == bugun else 0) + sayac["indirilen"]
    depo.ayar_yaz("portal_gun", f"{bugun}|{gunluk}")
    toplam = int(depo.ayar("portal_toplam") or 0)
    kalan = max(toplam - inen - atlanan, 0)
    metin = [f"Tarih: {bugun}", f"Sonuç: {sonuc}",
             f"Bugün inen: {gunluk} (bu turda {sayac['indirilen']})", f"Toplam inen: {inen}",
             f"Portal toplamı: {toplam}; tahmini kalan: {kalan}",
             f"Listelenip atlanan (elde olan / hariç daire): {atlanan}",
             f"Bu turda hata: {sayac['hata']}; 5 hatadan sonra bırakılan: {vazgecilen}"]
    if sayac["indirilen"] >= 50 and kalan:
        gun = kalan / (sayac["indirilen"] / gecen_sn) / 86400
        metin.append(f"Bu turun hızıyla, kesintisiz sürerse yaklaşık {gun:.1f} gün kaldı "
                     "(henüz listelenmemiş atlanacak kararlar kalana dahildir)")
    eksik = depo.db.execute("SELECT COUNT(*) FROM pencere WHERE tur='portal' AND bulunan<beklenen")
    metin.append(f"Eksik listelenen gün sayısı: {eksik.fetchone()[0]}")
    return "\n".join(metin)


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--yil", type=int, default=2026)
    p.add_argument("--sure", type=float, default=320, help="dakika")
    p.add_argument("--aralik", type=float, default=3.5, help="istekler arası saniye (en az 3)")
    p.add_argument("--kok", default="calisma_portal")
    p.add_argument("--uzak", help="rclone hedefi, ör. drive:Ictihat_portal")
    p.add_argument("--haric", default="", help="metni inmeyecek daireler, virgülle")
    p.add_argument("--deneme", action="store_true", help="3 karar")
    p.add_argument("--engeli-temizle", action="store_true")
    a = p.parse_args(argv)
    if a.uzak and not shutil.which("rclone"):
        p.error("rclone kurulu değil")
    if a.deneme and a.uzak and not a.uzak.rstrip("/").endswith("_deneme"):
        p.error("--deneme yalnız adı _deneme ile biten bir hedefle kullanılır")
    if a.uzak and not a.uzak.rstrip("/").split("/")[-1].split(":")[-1].startswith("Ictihat_portal"):
        p.error("hedef klasör adı Ictihat_portal ile başlamalı (eski botun durumuyla karışmasın)")
    if a.deneme and a.kok == "calisma_portal":
        a.kok = "calisma_portal_deneme"
    haric = {b.sade(x) for x in a.haric.split(",") if x.strip()}
    depo = b.Depo(Path(a.kok), a.uzak)
    if a.engeli_temizle:
        depo.ayar_yaz("engel", None)
    if depo.ayar("engel"):
        b.log(f"Önceki çalışma engel nedeniyle durdu: {depo.ayar('engel')}. İstek gönderilmedi.")
        return 3
    basla = time.monotonic()
    ist = Istemci(a.aralik, basla + a.sure * 60)
    sayac = {"indirilen": 0, "hata": 0}
    kod, sonuc, devam = 0, "Tarama tamamlandı", False
    b.nabiz_kur(ist, depo, sayac)
    try:
        calistir(ist, depo, a.yil, sayac, haric, a.deneme)
        if a.deneme and (sayac["hata"] or sayac["indirilen"] < 1):
            kod, sonuc = 1, "DENEME BAŞARISIZ"
        elif a.deneme:
            sonuc = "Deneme başarılı"
    except b.Ara as e:
        sonuc = str(e)
        if sonuc == "Süre doldu" and not a.deneme:
            devam = True
        else:
            kod = 1
    except b.Engel as e:
        depo.ayar_yaz("engel", f"{datetime.now(b.TR):%d.%m.%Y %H:%M} {e}")
        kod, sonuc = 3, f"ENGEL, bot durdu: {e}"
    except b.KayitHatasi as e:
        kod, sonuc = 1, f"Servis isteği kabul etmedi: {e}"
    depo.kaydet()
    metin = rapor(depo, sayac, sonuc, max(time.monotonic() - basla, 1), haric)
    depo.kaydet()  # rapordaki günlük sayaç duruma yazıldı
    yol = depo.kok / "rapor" / f"{datetime.now(b.TR):%Y-%m-%d}.txt"
    yol.parent.mkdir(parents=True, exist_ok=True)
    yol.write_text(metin + "\n", encoding="utf-8")
    if a.uzak and depo._rclone("copyto", str(yol), f"{a.uzak}/_rapor/{yol.name}").returncode:
        b.log("UYARI: günlük rapor Drive'a yüklenemedi")
    b.log("\n" + metin)
    if os.getenv("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as f:
            f.write("```\n" + metin + "\n```\n")
    if devam and os.getenv("GITHUB_OUTPUT"):
        with open(os.environ["GITHUB_OUTPUT"], "a") as f:
            f.write("devam=1\n")
    return kod


if __name__ == "__main__":
    sys.exit(main())
