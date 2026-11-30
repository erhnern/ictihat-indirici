"""Sahte servisle uçtan uca testler (ağ gerektirmez)."""
import base64, gzip, json, sys, time
from datetime import date, datetime, timedelta
from pathlib import Path
sys.path.insert(0, str(Path(__file__).parents[1]))
import pytest, ictihat_bot as b

KARARLAR = {"YARGITAYKARARI": [(f"y{i}", date(2026, 1, 1 + i % 3)) for i in range(40)] + [("eski", date(2025, 12, 31))],
            "ISTINAFHUKUK": [(f"b{i}", date(2026, 1, 2)) for i in range(7)]}

class Cevap:
    def __init__(self, veri=None, kod=200, metin=None):
        self.status_code, self.headers = kod, {}
        self._v = veri; self.text = metin if metin is not None else json.dumps(veri)
    def json(self): return self._v

class Sahte:
    def __init__(self, once=()): self.once, self.n = list(once), 0
    def post(self, url, json=None, **kw):
        self.n += 1
        if self.once: return self.once.pop(0)
        d = json["data"]
        if url.endswith("searchDocuments"):
            a, z = (date.fromisoformat(d[k][:10]) for k in ("kararTarihiStart", "kararTarihiEnd"))
            l = sorted([x for x in KARARLAR[d["itemTypeList"][0]] if a <= x[1] <= z], key=lambda x: x[1])
            s = (d["pageNumber"] - 1) * 10
            return Cevap({"data": {"total": len(l), "emsalKararList": [
                {"documentId": i, "kararTarihiStr": t.strftime("%d.%m.%Y"), "birimAdi": "9. HD"} for i, t in l[s:s+10]]}})
        return Cevap({"data": {"mimeType": "text/html", "content": base64.b64encode("<p>Gerekçe &amp; hüküm</p>".encode()).decode()}})

def kur(tmp, oturum, sure=1000):
    return b.Istemci(3.5, time.monotonic() + sure, oturum, uyu=lambda s: None), b.Depo(tmp, None)

def oku(tmp):
    return [json.loads(s) for f in tmp.rglob("*.gz") for s in gzip.open(f, "rt", encoding="utf-8")]

def test_tam_indirme_ve_devam(tmp_path):
    ist, depo = kur(tmp_path, Sahte()); say = {"indirilen": 0, "hata": 0}
    b.calistir(ist, depo, 2026, ["yargitay", "bam"], say, False, parti=9, bugun=date(2026, 1, 5)); depo.kaydet()
    k = oku(tmp_path)
    assert len(k) == len({x["id"] for x in k}) == 47 and "eski" not in {x["id"] for x in k}
    assert k[0]["metin"] == "Gerekçe & hüküm"
    o = Sahte(); ist, depo = kur(tmp_path, o); say = {"indirilen": 0, "hata": 0}
    b.calistir(ist, depo, 2026, ["yargitay", "bam"], say, False, bugun=date(2026, 1, 5))
    assert say["indirilen"] == 0 and o.n == 1  # yalnız sorgu yoklaması

@pytest.mark.parametrize("c", [Cevap(kod=403, metin="x"), Cevap(metin="<html>captcha</html>"), Cevap(kod=302, metin="")])
def test_engelde_durur(tmp_path, c):
    o = Sahte([c]); ist, _ = kur(tmp_path, o)
    with pytest.raises(b.Engel): ist.post("searchDocuments", {})
    assert o.n == 1

def test_429_sinirli_deneme(tmp_path):
    o = Sahte([Cevap(kod=429, metin="")] * 9); ist, _ = kur(tmp_path, o)
    with pytest.raises(b.Ara): ist.post("searchDocuments", {})
    assert o.n == 5

def test_en_az_aralik_ve_sure(tmp_path):
    assert b.Istemci(0.1, 0, Sahte()).aralik == 3.0
    with pytest.raises(b.Ara): b.Istemci(3.5, 0, Sahte()).post("x", {})

def test_main_deneme_ve_engel_kalici(tmp_path, monkeypatch):
    gercek = b.Istemci
    o = Sahte()
    monkeypatch.setattr(b, "Istemci", lambda a, z: gercek(a, z, o, uyu=lambda s: None))
    assert b.main(["--kok", str(tmp_path / "d"), "--deneme"]) == 0
    assert len(oku(tmp_path / "d")) == 6
    assert b.main(["--kok", str(tmp_path / "d"), "--deneme"]) == 0  # deneme yinelenebilir
    o = Sahte([Cevap(kod=403, metin="x")])
    assert b.main(["--kok", str(tmp_path / "e")]) == 3
    n = o.n
    assert b.main(["--kok", str(tmp_path / "e")]) == 3 and o.n == n
