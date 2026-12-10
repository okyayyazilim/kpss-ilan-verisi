# KPSS Sayacı kamu ilanı akışı

Bu depo, KPSS Sayacı'nın tamamlayıcı ilan akışını yayımlar. Günlük iş Türkiye saatiyle 09.17'de başlatılmak üzere planlanmıştır. İlk taramayı **Actions → Kamu ilanlarını güncelle → Run workflow** ile de çalıştırabilirsiniz.

Tarayıcı, Polis Akademisi'nin kamuya açık duyuru listesini ve Resmî Gazete'nin çeşitli ilanlar bölümündeki PDF eklerini okur. ilan.gov.tr kategori yanıtında doğrudan ilan bağlantısı bulunursa kayıtları işler. Erişilemeyen veya okunamayan kaynaklar için `ilanlar.json` son başarılı kontrol zamanını saklar ve eksik kontrolü işaretler. Dosyada ilan başlığı, tarih, doğrulanabilen mezuniyet şartı ve resmî bağlantı bulunur.

Resmî Gazete PDF'lerinde kadro satırları ayrı değerlendirilir. Aynı sütun düzeniyle sonraki sayfaya devam eden tablolarda önceki sayfanın başlıkları kullanılır. Görüntü sayfaları Türkçe OCR'dan geçirilir. Taranmış tablolarda çizgilerin ayırdığı hücreler üzerinden unvan, öğrenim düzeyi ve özel şartlar aynı satıra bağlanır. Çizgisiz tablolarda metin kutularının konumu, sütun boşlukları ve kadro adedi veya ilan kodunun hizası birlikte doğrulanır. Kadro ve mezuniyet şartı doğrulandığında derece ve bölüm anahtarları, PDF sayfası ve okuma yöntemiyle birlikte `ilanlar.json` dosyasına yazılır. Uygulama, kullanıcının seçtiği bölümü telefonunda eşleştirir.

`public_job_programs.json`, Android projesindeki `app/src/main/assets/public_job_programs.json` ile aynı katalogdur. Android kataloğu değiştiğinde akışın kopyasını da güncelleyin.

Yerel doğrulama için depo dizininde `python -m pip install -r requirements.txt`, `npm ci --ignore-scripts` ve `python -m unittest -v` komutlarını çalıştırın. Bir akış anlık görüntüsündeki PDF'leri ağ kullanmadan doğrulamak için dosyaları resmî dosya adlarıyla bir dizine koyup `python update_feed.py --input ilanlar.json --output aday-ilanlar.json --replay-pdfs <pdf-dizini> --report kontrol.json` komutunu kullanın.

Android derlemesinde `kpssPublicJobRepository` Gradle özelliğine `hesap/depo` değerini girin. Uygulama deponun `main` dalındaki `ilanlar.json` dosyasını okur.
