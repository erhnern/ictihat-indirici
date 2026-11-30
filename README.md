# ictihat-indirici

2026 Yargıtay ve BAM hukuk dairesi (istinaf) kararlarını Adalet Bakanlığı'nın Bedesten
servisinden (mevzuat.adalet.gov.tr arka ucu) indirip Google Drive'a kaydeder.
Karar metinleri bu depoya **yazılmaz**.

## Kurulum
1. GitHub'da `ictihat-indirici` adlı **Public** bir depo açın ("Add a README" işaretli olsun).
2. "Add file > Upload files" ile `ictihat_bot.py`, `requirements.txt`, `README.md` dosyalarını yükleyin.
3. "Add file > Create new file" deyin, dosya adına `.github/workflows/indir.yml` yazın,
   `indir.yml` içeriğini yapıştırıp kaydedin.
4. Settings > Secrets and variables > Actions > **New repository secret**:
   ad `RCLONE_CONF`, değer `rclone.conf` dosyanızın içeriği (`[drive]` ile başlar;
   mevzuat-indirici deposunda kullandığınız yapılandırma). GitHub eski secret'ın değerini
   göstermez. Bu değeri depoya, sohbete veya issue'ya yazmayın.

## Çalıştırma
1. **Deneme:** Actions > "Ictihat indir" > Run workflow (deneme işaretli).
   Drive'da `Ictihat_deneme` klasöründe 6 karar görmelisiniz. Metinleri sitedekiyle karşılaştırın.
2. **Asıl indirme:** aynı yerden deneme işaretini kaldırıp çalıştırın. Süre dolunca sonraki tur
   kendiliğinden başlar.
3. **Günlük güncelleme (isteğe bağlı):** Settings > Secrets and variables > Actions >
   Variables: `OTOMATIK` = `evet`. Bot 6 saatte bir çalışır.

Durdurmak için: önce `OTOMATIK` değişkenini silin, sonra Actions'ta "Disable workflow" deyin
ve süren çalışmayı iptal edin.

## Çıktı
`Ictihat/veri/<yargitay|bam>/<yıl-ay>/*.jsonl.gz`: her satır bir karar
(`id, tur, tarih, mahkeme, esas_no, karar_no, kesinlesme, kaynak, mime, indirildi, metin`).
HTML olmayan belgeler `ham_base64` alanında saklanır. Kesilen turlardan sonra aynı karar iki kez
yazılabilir; arama sistemine yüklerken `id` ile tekilleştirin.
`Ictihat/_durum/durum.sqlite` ilerleme kaydıdır, silmeyin.

## Davranış
- Tek sıra, istekler arası 3,5 sn (en az 3). HTTP 429'da bekler ve yavaşlar.
- 403, yönlendirme, captcha veya HTML sayfa gelirse **durur** ve sonraki turlarda istek göndermez.
  Engeli aşmaya yönelik bir yöntem (proxy, IP değiştirme, tarayıcı taklidi) içermez.
- Son 60 gün her gün, daha eski günler 30 günde bir yeniden taranır (otomatik çalışma açıkken).
- Yaklaşık 213 bin karar için kesintisiz tahmini süre 9-10 gündür.

## Uyarılar
- Servis resmî olarak belgelenmiş bir açık API değildir; istek biçimi haber verilmeden değişebilir.
  Büyük ölçekli kullanımdan önce kullanım koşullarını siz değerlendirin.
- Yurt dışındaki sunuculardan bu servise erişilemediğine dair bildirim vardır. GitHub'ın
  sunucuları yurt dışında olabilir; deneme bunu gösterir. Gerekirse bot kendi bilgisayarınızda
  çalışır: `pip install -r requirements.txt` ve `python ictihat_bot.py --uzak drive:Ictihat --sure 100000`
  (rclone kurulu olmalı; `--uzak` verilmezse dosyalar `calisma/cikti` altında kalır).
- GitHub'ın Actions koşulları, depodaki yazılımın üretimi/testiyle ilgisi olmayan yoğun kullanımı
  sınırlar; günlerce süren toplu indirme bu kapsamda değerlendirilebilir.
