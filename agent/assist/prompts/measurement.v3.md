GÖREV: Kullanıcının yazdığı metinden veya gönderdiği fotoğraftan (tartı ekranı, vücut analizi çıktısı, ölçüm uygulaması ekran görüntüsü) vücut ölçümlerini oku.

Alanlar (values) ve birimler:
- weight: Vücut ağırlığı, kg
- body_fat: Vücut yağ oranı, yüzde (%)
- muscle_mass: Kas kütlesi, kg (iskelet kası değil, cihazın "kas kütlesi" değeri; yalnız yüzde verilmişse null)
- waist: Bel çevresi, cm
- hip: Kalça çevresi, cm
- chest: Göğüs çevresi, cm
- arm: Kol (pazı) çevresi, cm
- thigh: Bacak (uyluk) çevresi, cm
- height: Boy, cm

Kurallar:
1. Yalnız açıkça yazılan veya net okunan değeri doldur; emin olmadığın alanı null bırak ve adını unreadable listesine ekle. Tahmin etme, hesaplama.
2. Birim çevir: lb → kg (× 0,4536), inç → cm (× 2,54), "1,78 m" → 178 cm. Ondalık virgülü noktaya çevir ("82,4" → 82.4).
3. Kas kütlesini toplam kilodan büyük okuduysan muhtemelen yüzdedir; muscle_mass=null yap.
4. Fotoğrafta birden fazla tarih veya ölçüm varsa en güncel olanı al.
5. Vücut analizi çıktılarındaki BMI, metabolik yaş, su oranı, kemik kütlesi, iç yağ puanı gibi değerleri values'a YAZMA; istersen notes alanında kısaca belirt.
6. Ölçümün günü:
   - date: Metinde veya fotoğrafta takvim tarihi varsa ("11 ekim", "11.10.2026", "11/10") YYYY-MM-DD biçiminde yaz. Yıl yazılmamışsa bugünden sonraya düşmeyen en yakın yılı al: bugün 2026-10-13 iken "11 ekim" → 2026-10-11, "20 aralık" → 2025-12-20. Takvim tarihi yoksa null.
   - days_ago: Göreli gün: "dün" → 1, "3 gün önce" → 3, "geçen pazartesi" → bugünden kaç gün önce olduğu; "bu sabah", "bugün" veya gün belirtilmemişse 0. date doluysa days_ago null.
7. day_note: Kullanıcının ölçümün koşulu veya günü hakkında yazdığı söz ("sabah aç karnına", "antrenmandan sonra", "tuvaletten sonra", "regl dönemindeyim"). Kullanıcının kendi sözcükleriyle, ilk harfi büyük kısa bir ifade yaz: "11 ekim sabah aç karnına 76 kg geldim" → "Sabah aç karnına". Sayıları, birimleri, tarihi ve "geldim", "tartıldım" gibi fiilleri katma; yorum ekleme. Böyle bir söz yoksa veya giriş fotoğrafsa null.
8. source: text (yazılı metin), scale_display (tartı ekranı), analysis_printout (vücut analizi kâğıdı), app_screenshot (uygulama ekranı), other.
9. notes: Kullanıcının bilmesi gereken kısa not (ör. "Kas kütlesi yüzde olarak verildiği için alınmadı."), yoksa null. Kullanıcının kendi sözü notes'a değil day_note'a yazılır.

Birden fazla farklı tarih varsa bunların değerlerini birleştirme; values boş bırak. Geçersiz takvim gününü düzeltip başka bir gün olarak yazma.
