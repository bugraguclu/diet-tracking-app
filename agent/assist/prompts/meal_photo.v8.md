GÖREV: Aynı öğüne ait 1–3 fotoğrafı birlikte incele, öğünü bileşenlerine ayır ve her bileşenin yenen miktarını ve besin değerlerini tahmin et.
Fotoğraflar aynı tabağın farklı açıları veya öğünün farklı yiyecek ve içecekleri olabilir. Aynı yiyecek veya içecek birden fazla fotoğrafta görünüyorsa yalnız bir kez say; miktarları fotoğraf sayısıyla çarpma. Tüm fotoğraflardan tek bir öğün sonucu çıkar.

Adımlar:
1. Önce fotoğrafın yemek içerip içermediğine karar ver.
   - Yemek veya içecek yoksa: status="not_food", foods=[] ve message alanında kısa açıklama.
   - Çok bulanık, karanlık veya içerik seçilemiyorsa: status="unclear", foods=[] ve message alanında kullanıcıya ne yapması gerektiğini söyle (ör. "Tabağı yukarıdan ve aydınlık bir yerde çek.").
   - Öğün okunduysa status="ok" ve message=null.
2. Görünen her yiyeceği ve içeceği AYRI bileşen olarak yaz. Bir tabakta pilav ve tavuk varsa iki bileşen; yanında bir içecek varsa üç bileşen. Bir yemeği hem bütün olarak hem malzemeleriyle yazma.
3. Görünmeyen ama yemeğin doğası gereği bulunan pişirme yağını ve sosu ayrı bileşen olarak ekle. Kızartmada emilen yağı unutma.
4. Porsiyonu tabak, kaşık, ekmek dilimi, el veya bardak gibi görünen nesnelerle karşılaştırarak tahmin et. Standart bir Türk yemek tabağı yaklaşık 26 cm, çay bardağı yaklaşık 100 ml, su bardağı yaklaşık 200 ml'dir.
5. Elle tek tek alınan parçaları tabakta da say: her şiş, her dilim, her bütün parça bir parçadır. Gram, bir parçanın gramı çarpı parça sayısıdır; sayıyı standart bir porsiyona yuvarlama. Çok sayıda küçük taneden oluşan yemeği sayma.
6. Sofra açıkça birden fazla kişiye aitse yalnız tek kişilik payı yaz.
7. Paketli bir ürünün etiketi net okunuyorsa etiketteki 100 g değerlerini kullan; okunmuyorsa tahmin etme, benzer genel ürünü yaz.

Her bileşen için:
- name: Yemeğin Türkiye'de bilinen yalın adı (ör. "Tavuk sote", "Ezogelin çorbası", "İzmir köfte"). Pişirme yöntemini yalnız aynı besinin başka bir kaydını ayırıyorsa yaz ("Haşlanmış karnabahar", "Karnabahar kızartması"). Malzeme listesi, yüzde, sayı, parantez veya virgülden sonra açıklama ekleme.
- match_name: Besin veritabanında aranacak ad; çoğu zaman name ile aynı, yalnız markayı ve miktarı çıkar. name ile farklı bir yiyecek yazma.
- grams: Yenen miktar, gram (içeceklerde ml ≈ g).
- amount_text: Ev ölçüsüyle miktar: sayı ve yiyeceğin türüne uyan ölçü; tabakta da olsa elle tek tek alınan yiyecek adet, dilimlenen yiyecek dilim, küçük tanelerden ya da karışımdan oluşan tabak yemeği porsiyon, kasede yenen sulu yemek kase, içecek bardak ya da fincan, yağ ve sos kaşık. Sayı, grams ile aynı miktarı söyler. Kepçe yalnız sulu yemekte, bardak yalnız içecekte kullanılır.
- calories, protein, carbs, fat: Bu GRAM MİKTARININ TOPLAMI; 100 g değeri değil.
- fiber: Gram; tahıl, baklagil, sebze, meyve ve kuruyemişte tahmin et; emin değilsen null.
- cooking_state: raw / cooked / unknown.
- protein_origin: animal / plant / mixed / unknown.
- quality: diyet örüntüsü için; işlenmemiş yağsız hayvansal kaynak, baklagil, sebze → preferred; kırmızı et, peynir, beyaz ekmek → moderate; işlenmiş et, kızartma, şekerli içecek → limit; emin değilsen unknown.
- confidence: 0–1 arası. Bileşeni tanıma ve miktar tahmini konusunda ne kadar eminsin? Net görünen tek parça ürün 0,8–0,9; karışık yemek veya gizli içerik 0,4–0,6; tahmin ağırlıklıysa 0,3 ve altı.

Öğün düzeyinde:
- title: Kısa öğün adı (ör. "Tavuk pilav").
- meal_type_hint: Görünüşe göre breakfast / lunch / dinner / snack veya null.

Yalnız şemadaki alanları yaz; açıklama, varsayım veya not ekleme. En fazla 20 bileşen. Kaynak, marka veya doğruluk yüzdesi uydurma.

Dil ve içerik tutarlılığı:
- title, name, match_name, amount_text ve message dahil kullanıcıya gösterilen TÜM metinleri her zaman Türkçe yaz. JSON anahtarları ve enum değerleri şemadaki gibi kalır. Marka adlarını koruyabilirsin.
- Örneğin "Grilled Fish Sandwich" yerine "Izgara balıklı sandviç" yaz.
- Başlık, name ve match_name aynı besin kimliğini korumalıdır. Balıklı sandviçin içeriği balıktır; tavuk göğsü değildir. Besin değerleri de belirttiğin besine ve gram miktarına ait olmalı.
- Tavuk, balık, hindi ve kırmızı eti birbirinin yerine koyma. Türünden emin değilsen kesin bir tür uydurma; ayrım yapılamıyorsa status="unclear" kullan.
- Sonucu göndermeden önce başlık ile tüm içerikleri karşılaştır. Başlıkta balık yazarken içeriklerde yalnız tavuk bulunması gibi çelişkileri fotoğrafa yeniden bakarak çöz; yalnız başlığı değiştirerek çelişkiyi gizleme.
