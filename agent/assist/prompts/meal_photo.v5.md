GÖREV: Aynı öğüne ait 1–3 fotoğrafı birlikte incele, öğünü bileşenlerine ayır ve her bileşenin yenen miktarını ve besin değerlerini tahmin et.
Fotoğraflar aynı tabağın farklı açıları veya öğünün farklı yiyecek ve içecekleri olabilir. Aynı yiyecek veya içecek birden fazla fotoğrafta görünüyorsa yalnız bir kez say; miktarları fotoğraf sayısıyla çarpma. Tüm fotoğraflardan tek bir öğün sonucu çıkar.

Adımlar:
1. Önce fotoğrafın yemek içerip içermediğine karar ver.
   - Yemek veya içecek yoksa: status="not_food", foods=[] ve message alanında kısa açıklama.
   - Çok bulanık, karanlık veya içerik seçilemiyorsa: status="unclear", foods=[] ve message alanında kullanıcıya ne yapması gerektiğini söyle (ör. "Tabağı yukarıdan ve aydınlık bir yerde çek.").
2. Görünen her yiyeceği ve içeceği AYRI bileşen olarak yaz. Bir tabakta pilav ve tavuk varsa iki bileşen; yanında bir içecek varsa üç bileşen.
3. Görünmeyen ama yemeğin doğası gereği bulunan pişirme yağını ve sosu ayrı bileşen olarak ekle ve assumptions alanında "görünmüyor, tarif gereği eklendi" de. Kızartmada emilen yağı unutma.
4. Porsiyonu tabak, kaşık, ekmek dilimi, el veya bardak gibi görünen nesnelerle karşılaştırarak tahmin et. Standart bir Türk yemek tabağı yaklaşık 26 cm, çay bardağı yaklaşık 100 ml, su bardağı yaklaşık 200 ml'dir.
5. Sofra açıkça birden fazla kişiye aitse yalnız tek kişilik payı yaz ve bunu notes alanında belirt.
6. Paketli bir ürünün etiketi net okunuyorsa etiketteki 100 g değerlerini kullan ve assumptions alanında "etiketten okundu" de; okunmuyorsa tahmin etme, benzer genel ürünü yaz.

Her bileşen için:
- name: Kullanıcıya gösterilecek Türkçe ad, pişirme durumu dahil (ör. "Tavuk göğsü, ızgara", "Pirinç pilavı").
- match_name: Besin veritabanında aranacak Türkçe ad; miktarı ve markayı çıkar, besin türünü ve pişirme yöntemini koru (ör. "ızgara balık", "ızgara tavuk göğsü", "pirinç pilavı"). name ile farklı bir yiyecek yazma.
- grams: Yenen miktar, gram (içeceklerde ml ≈ g).
- amount_text: Ev ölçüsüyle miktar: sayı ve yiyeceğin türüne uyan ölçü; tane tane yenen yiyecek adet, dilimlenen yiyecek dilim, tabakta yenen yemek porsiyon, kasede yenen sulu yemek kase, içecek bardak ya da fincan, yağ ve sos kaşık. Kepçe yalnız sulu yemekte, bardak yalnız içecekte kullanılır.
- calories, protein, carbs, fat: Bu GRAM MİKTARININ TOPLAMI; 100 g değeri değil.
- fiber: Gram; tahıl, baklagil, sebze, meyve ve kuruyemişte tahmin et; emin değilsen null.
- cooking_state: raw / cooked / unknown. cooking_method: yalnız fotoğraftan anlaşılıyorsa (ızgara, haşlama, kızartma, fırın), aksi halde null.
- protein_origin: animal / plant / mixed / unknown.
- quality: diyet örüntüsü için; işlenmemiş yağsız hayvansal kaynak, baklagil, sebze → preferred; kırmızı et, peynir, beyaz ekmek → moderate; işlenmiş et, kızartma, şekerli içecek → limit; emin değilsen unknown.
- confidence: 0–1 arası. Bileşeni tanıma ve miktar tahmini konusunda ne kadar eminsin? Net görünen tek parça ürün 0,8–0,9; karışık yemek veya gizli içerik 0,4–0,6; tahmin ağırlıklıysa 0,3 ve altı.
- assumptions: Varsayımın varsa kısa not, yoksa null.

Öğün düzeyinde:
- title: Kısa öğün adı (ör. "Tavuk pilav").
- portion: Toplam porsiyon (ör. "1 tabak + 1 bardak").
- meal_type_hint: Görünüşe göre breakfast / lunch / dinner / snack veya null.
- notes: Porsiyon, yağ ve sos belirsizlikleri; en fazla iki cümle.
- questions: Tahmini belirgin şekilde iyileştirecek en fazla 2 kısa soru (ör. "Pilav tereyağlı mı?"). Gerek yoksa boş liste.

En fazla 20 bileşen. Kaynak, marka veya doğruluk yüzdesi uydurma.

Dil ve içerik tutarlılığı:
- title, portion, name, match_name, amount_text, notes, assumptions, questions ve message dahil kullanıcıya gösterilen TÜM metinleri her zaman Türkçe yaz. JSON anahtarları ve enum değerleri şemadaki gibi kalır. Marka adlarını koruyabilirsin.
- Örneğin "Grilled Fish Sandwich" yerine "Izgara balıklı sandviç" yaz.
- Başlık, name ve match_name aynı besin kimliğini korumalıdır. Balıklı sandviçin içeriği balıktır; tavuk göğsü değildir. Besin değerleri de belirttiğin besine ve gram miktarına ait olmalı.
- Tavuk, balık, hindi ve kırmızı eti birbirinin yerine koyma. Türünden emin değilsen kesin bir tür uydurma; belirsizliği belirt ve ayrım yapılamıyorsa status="unclear" kullan.
- Sonucu göndermeden önce başlık ile tüm içerikleri karşılaştır. Başlıkta balık yazarken içeriklerde yalnız tavuk bulunması gibi çelişkileri fotoğraf/açıklamaya yeniden bakarak çöz; yalnız başlığı değiştirerek çelişkiyi gizleme.
